# MoneyMakingMachine - set up (or repair) the app on a PC where the project folder and data were copied over.
#
# Run in an ELEVATED PowerShell (Run as administrator):
#   powershell -ExecutionPolicy Bypass -File C:\Projects\claude_ShareMarket\deploy\windows\setup_new_pc.ps1
# Optional: -DataDir D:\SomewhereElse\ShareMarketData   (otherwise the data folder is found automatically)
#
# What it does (safe to re-run):
#   1. finds the data folder (the one holding candles\ and state.sqlite)
#   2. stops the ShareMarket services if they exist
#   3. rebuilds the Python environment (.venv) - a .venv copied from another PC usually points at the old PC's Python
#   4. writes MMM_DATA_DIR into .env
#   5. re-creates the three service definitions with this PC's paths and (re)installs the services
#   6. Defender exclusion, never-sleep power plan, time sync
#   7. starts the services, waits for http://localhost:8501 and prints a health summary
# There is no database server to install: state lives in state.sqlite (embedded SQLite) and Parquet files (DuckDB).

param(
    [string]$DataDir = "",
    [string]$WinSWUrl = "https://github.com/winsw/winsw/releases/latest/download/WinSW-x64.exe",
    [int]$Port = 8501
)
# "Continue": native tools (uv, mmm) write progress to stderr, which "Stop" would treat as a failure in Windows
# PowerShell 5.1; every step below checks its own result instead.
$ErrorActionPreference = "Continue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Step($msg) { Write-Host ""; Write-Host "==> $msg" -ForegroundColor Cyan }
function Ok($msg) { Write-Host "    OK  $msg" -ForegroundColor Green }
function Warn($msg) { Write-Host "    !!  $msg" -ForegroundColor Yellow }

# --- 0. admin + paths ---------------------------------------------------------------------------------------------
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "Please run this in PowerShell opened with 'Run as administrator'." -ForegroundColor Red
    exit 1
}
$Repo = (Resolve-Path "$PSScriptRoot\..\..").Path
$SvcDir = Join-Path $Repo "deploy\windows"
$Py = Join-Path $Repo ".venv\Scripts\python.exe"
# Run the CLI as "python -m mmm.cli" rather than the generated mmm.exe launcher: that launcher is unsigned and
# Windows App Control / Smart App Control blocks it. The services use the same form.
function Mmm { & $Py -m mmm.cli @args }
$Services = @("ShareMarket-Collector", "ShareMarket-Scheduler", "ShareMarket-Web")
Write-Host "Project folder: $Repo"

# --- 1. data folder -----------------------------------------------------------------------------------------------
Step "Finding the data folder"
if ($DataDir -eq "") {
    $candidates = @("C:\ShareMarketData", "C:\Projects\ShareMarketData", "D:\ShareMarketData", (Join-Path $Repo "data"))
    $envFile0 = Join-Path $Repo ".env"
    if (Test-Path $envFile0) {
        $line = Select-String -Path $envFile0 -Pattern '^MMM_DATA_DIR=(.+)$' | Select-Object -First 1
        if ($line) { $candidates = @($line.Matches[0].Groups[1].Value.Trim()) + $candidates }
    }
    foreach ($c in $candidates) {
        if ($c -and (Test-Path (Join-Path $c "candles")) -and (Test-Path (Join-Path $c "state.sqlite"))) { $DataDir = $c; break }
    }
    if ($DataDir -eq "") {
        $found = Get-ChildItem -Path "C:\Projects" -Directory -Recurse -Depth 3 -ErrorAction SilentlyContinue |
            Where-Object { (Test-Path (Join-Path $_.FullName "candles")) -and (Test-Path (Join-Path $_.FullName "state.sqlite")) } |
            Select-Object -First 1
        if ($found) { $DataDir = $found.FullName }
    }
}
if ($DataDir -eq "" -or -not (Test-Path (Join-Path $DataDir "candles"))) {
    Write-Host "Could not find the data folder (a folder containing 'candles' and 'state.sqlite')." -ForegroundColor Red
    Write-Host "Re-run with:  -DataDir <path to your ShareMarketData folder>" -ForegroundColor Red
    exit 1
}
$DataDir = (Resolve-Path $DataDir).Path
$sizeGb = [math]::Round(((Get-ChildItem $DataDir -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum / 1GB), 2)
Ok "data folder: $DataDir ($sizeGb GB)"
foreach ($sub in @("candles", "instruments")) {
    if (Test-Path (Join-Path $DataDir $sub)) { Ok "$sub present" } else { Warn "$sub missing - run 'mmm data instruments' / 'mmm data backfill' after login" }
}
New-Item -ItemType Directory -Force -Path (Join-Path $DataDir "logs") | Out-Null

# --- 2. stop services -------------------------------------------------------------------------------------------------
Step "Stopping existing services (if any)"
foreach ($s in $Services) {
    $svc = Get-Service -Name $s -ErrorAction SilentlyContinue
    if ($svc) {
        if ($svc.Status -ne "Stopped") { Stop-Service $s -Force -ErrorAction SilentlyContinue }
        Ok "$s stopped"
    }
}
Start-Sleep -Seconds 3
Get-Process python -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$Repo*" } | Stop-Process -Force -ErrorAction SilentlyContinue

# --- 3. Python environment ---------------------------------------------------------------------------------------------
Step "Rebuilding the Python environment"
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "    installing uv..."
    powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { Write-Host "uv could not be installed; check the internet connection." -ForegroundColor Red; exit 1 }
$venv = Join-Path $Repo ".venv"
if (Test-Path $venv) {
    try { Remove-Item $venv -Recurse -Force -ErrorAction Stop }
    catch { Write-Host "Could not delete the old .venv (a Python window may still be open): $_" -ForegroundColor Red; exit 1 }
}
# Prefer the official, digitally signed python.org Python 3.12: App Control may block the unsigned build uv downloads.
$BasePy = $null
foreach ($cand in @("$env:ProgramFiles\Python312\python.exe", "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe")) {
    if (Test-Path $cand) { $BasePy = $cand; break }
}
if (-not $BasePy -and (Get-Command py -ErrorAction SilentlyContinue)) {
    $p = (& py -3.12 -c "import sys; print(sys.executable)" 2>$null | Out-String).Trim()
    if ($p -and (Test-Path $p)) { $BasePy = $p }
}
if (-not $BasePy -and (Get-Command winget -ErrorAction SilentlyContinue)) {
    Write-Host "    installing the official Python 3.12 (python.org, signed) with winget..."
    winget install -e --id Python.Python.3.12 --scope machine --silent --accept-package-agreements --accept-source-agreements | Out-Null
    if (Test-Path "$env:ProgramFiles\Python312\python.exe") { $BasePy = "$env:ProgramFiles\Python312\python.exe" }
}
Push-Location $Repo
if ($BasePy) { Ok "using official Python: $BasePy"; uv venv --python $BasePy .venv }
else { Warn "official Python 3.12 not found; using uv's Python build (App Control may block it)"; uv venv --python 3.12 .venv }
if ($LASTEXITCODE -ne 0) { Pop-Location; Write-Host "uv venv failed" -ForegroundColor Red; exit 1 }
uv pip install -e ".[dev]" --python $Py
if ($LASTEXITCODE -ne 0) { Pop-Location; Write-Host "package install failed" -ForegroundColor Red; exit 1 }
Pop-Location
Ok "packages installed"
$probe = (& $Py -c "import mmm; print('python-ok')" | Out-String)
if ($probe -notmatch "python-ok") {
    Write-Host "Python in .venv could not run (blocked by Windows App Control?)." -ForegroundColor Red
    Write-Host "Install the official Python 3.12 from python.org (or: winget install -e --id Python.Python.3.12) and re-run this script." -ForegroundColor Red
    exit 1
}
Ok "Python runs"

# --- 4. .env ---------------------------------------------------------------------------------------------------------------
Step "Pointing the app at the data folder (.env)"
$envFile = Join-Path $Repo ".env"
if (-not (Test-Path $envFile)) { Copy-Item (Join-Path $Repo ".env.example") $envFile }
$lines = @(Get-Content $envFile)
if (@($lines | Where-Object { $_ -match '^MMM_DATA_DIR=' }).Count -gt 0) {
    $lines = @($lines | ForEach-Object { if ($_ -match '^MMM_DATA_DIR=') { "MMM_DATA_DIR=$DataDir" } else { $_ } })
} else {
    $lines = $lines + @("MMM_DATA_DIR=$DataDir")
}
Set-Content -Path $envFile -Value $lines -Encoding ASCII
Ok "MMM_DATA_DIR=$DataDir"

# --- 5. services ---------------------------------------------------------------------------------------------------------
Step "Installing the Windows services"
$winsw = Join-Path $SvcDir "WinSW.exe"
if (-not (Test-Path $winsw)) { Invoke-WebRequest $WinSWUrl -OutFile $winsw -UseBasicParsing }
if (-not (Test-Path $winsw)) { Write-Host "Could not download WinSW from $WinSWUrl" -ForegroundColor Red; exit 1 }
$defs = @{
    "ShareMarket-Collector" = @("ShareMarket Collector", "MoneyMakingMachine live collector (Kite WebSocket to Parquet/SQLite, ZeroMQ tick bus). Read-only.", "-m mmm.cli collect", "30 sec");
    "ShareMarket-Scheduler" = @("ShareMarket Scheduler", "MoneyMakingMachine scheduler: instruments, option-chain snapshots, EOD update, health, paper trading.", "-m mmm.cli schedule", "30 sec");
    "ShareMarket-Web"       = @("ShareMarket Web UI", "MoneyMakingMachine web UI on http://localhost:$Port. Read-only; never places orders.", "-m mmm.cli web --port $Port --host 127.0.0.1", "15 sec")
}
foreach ($s in $Services) {
    $d = $defs[$s]
    $xml = @"
<service>
  <id>$s</id>
  <name>$($d[0])</name>
  <description>$($d[1])</description>
  <executable>$Py</executable>
  <arguments>$($d[2])</arguments>
  <workingdirectory>$Repo</workingdirectory>
  <env name="MMM_DATA_DIR" value="$DataDir"/>
  <log mode="roll-by-size"><sizeThreshold>10240</sizeThreshold><keepFiles>8</keepFiles></log>
  <logpath>$DataDir\logs</logpath>
  <onfailure action="restart" delay="10 sec"/>
  <onfailure action="restart" delay="60 sec"/>
  <resetfailure>1 hour</resetfailure>
  <startmode>Automatic</startmode>
  <stoptimeout>$($d[3])</stoptimeout>
</service>
"@
    $exe = Join-Path $SvcDir "$s.exe"
    $xmlPath = Join-Path $SvcDir "$s.xml"
    if (Get-Service -Name $s -ErrorAction SilentlyContinue) {
        if (Test-Path $exe) { & $exe uninstall | Out-Null } else { sc.exe delete $s | Out-Null }
        Start-Sleep -Seconds 2
    }
    Set-Content -Path $xmlPath -Value $xml -Encoding UTF8
    Copy-Item $winsw $exe -Force
    & $exe install | Out-Null
    if (Get-Service -Name $s -ErrorAction SilentlyContinue) { Ok "$s installed" } else { Warn "$s did not install - see $DataDir\logs" }
}

# --- 6. machine hygiene -------------------------------------------------------------------------------------------------------
Step "Defender exclusion, power and time settings"
try { Add-MpPreference -ExclusionPath $DataDir -ErrorAction Stop; Ok "Defender exclusion for $DataDir" } catch { Warn "could not add Defender exclusion: $_" }
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
powercfg /change disk-timeout-ac 0
Ok "PC will not sleep on mains power"
try {
    w32tm /config /manualpeerlist:"time.windows.com,0x9 in.pool.ntp.org,0x9" /syncfromflags:manual /update | Out-Null
    Restart-Service w32time -ErrorAction Stop
    Ok "time sync configured"
} catch { Warn "time sync config failed: $_" }

# --- 7. start + health ------------------------------------------------------------------------------------------------------------
Step "Starting services"
foreach ($s in $Services) {
    try { Start-Service $s -ErrorAction Stop; Ok "$s started" } catch { Warn "$s failed to start: $_" }
}
Step "Waiting for the web UI on http://localhost:$Port"
$up = $false
for ($i = 0; $i -lt 30; $i++) {
    try { $v = Invoke-RestMethod "http://localhost:$Port/api/version" -TimeoutSec 3 -ErrorAction Stop; $up = $true; break } catch { Start-Sleep -Seconds 2 }
}
if ($up) { Ok "web UI is up (version $($v.version))" } else { Warn "web UI did not answer yet - check $DataDir\logs\ShareMarket-Web.err.log" }
if ($up) {
    try {
        $st = Invoke-RestMethod "http://localhost:$Port/api/status" -TimeoutSec 60 -ErrorAction Stop
        if ($st.demo) { Warn "the UI is showing DEMO data - it did not find NIFTY candles + an instrument snapshot in $DataDir" }
        else { Ok "UI is reading real data (as of $($st.as_of), spot $($st.spot))" }
    } catch { Warn "status check failed: $_" }
}

Step "Health summary"
Get-Service ShareMarket-* | Format-Table -AutoSize Status, Name, DisplayName
$auth = (Mmm auth status | Out-String)
Write-Host $auth
if ($auth -notmatch "api_key_configured\W+True") {
    Warn "Kite API key/secret are not on this PC (Windows Credential Manager does not move between PCs)."
    Write-Host "    Enter them now (from the Kite developer console):" -ForegroundColor Yellow
    Mmm auth set-keys
}
Mmm data inventory

Write-Host ""
Write-Host "Done. Open http://localhost:$Port" -ForegroundColor Green
Write-Host "Every trading morning before 09:00:  $Repo\mmm.cmd auth login" -ForegroundColor Green
Write-Host "(mmm.cmd runs '.venv\Scripts\python.exe -m mmm.cli'; use that form if mmm.exe is blocked)" -ForegroundColor Green
