"""Command-line entry point: `mmm --help`."""

from __future__ import annotations

from datetime import date, timedelta

import typer

app = typer.Typer(help="MoneyMakingMachine - Zerodha-only NIFTY intelligence (read-only, no order execution)", no_args_is_help=True)
auth_app = typer.Typer(help="Kite login & secrets")
data_app = typer.Typer(help="Instrument snapshots and historical backfill")
app.add_typer(auth_app, name="auth")
app.add_typer(data_app, name="data")


@auth_app.command("set-keys")
def set_keys(api_key: str = typer.Option(..., prompt=True), api_secret: str = typer.Option(..., prompt=True, hide_input=True)) -> None:
    """Store the Kite API key/secret in the OS credential store (Windows Credential Manager)."""
    from mmm.broker.auth import TokenStore

    TokenStore().set_keys(api_key, api_secret)
    typer.echo("Stored.")


@auth_app.command("login")
def login(no_browser: bool = typer.Option(False, help="Print the URL instead of opening a browser")) -> None:
    """Daily Kite login: opens the login page, captures the redirect, stores today's access token."""
    from mmm.broker.auth import login_interactive

    login_interactive(open_browser=not no_browser)
    typer.echo("Access token stored for today.")


@auth_app.command("token")
def token(request_token: str) -> None:
    """Exchange a request_token pasted from the redirect URL (headless fallback)."""
    from mmm.broker.auth import exchange_request_token

    exchange_request_token(request_token)
    typer.echo("Access token stored for today.")


@auth_app.command("status")
def status() -> None:
    from mmm.broker.auth import auth_status

    for k, v in auth_status().items():
        typer.echo(f"{k}: {v}")


@data_app.command("instruments")
def instruments() -> None:
    """Download and archive today's instrument master; print the NIFTY universe summary."""
    from mmm.broker.auth import get_client
    from mmm.data.instruments import build_universe, snapshot_instruments
    from mmm.settings import get_config

    client = get_client()
    df = snapshot_instruments(client)
    cfg = get_config().universe
    spot = None
    try:
        q = client.ltp([f"{cfg.index_exchange}:{cfg.index_symbol}"])
        spot = list(q.values())[0]["last_price"]
    except Exception as exc:  # non-fatal: universe falls back to last_price in the master
        typer.echo(f"LTP unavailable: {exc}")
    from mmm.data.instruments import fetch_spots
    from mmm.data.nse import load_index_members

    uni = build_universe(df, spot, with_extra=True, spots=fetch_spots(client), index_members=load_index_members())
    typer.echo(f"Instrument master: {len(df):,} rows saved\n")
    typer.echo(f"  {'NIFTY':12s} price={spot} futures={len(uni.futures)} options={len(uni.options)} expiries={[str(e) for e in uni.expiries]}"
               f"  + VIX {'yes' if uni.vix is not None else 'MISSING'}, {len(uni.constituents)} constituents")
    src = "NSE's published NIFTY 50 list" if uni.constituents_source == "nse" else "the configured list (NSE list not downloaded yet)"
    typer.echo(f"  {'':12s} constituents from {src}: {len(uni.constituents)} of {len(uni.constituent_symbols)} found")
    if uni.missing_constituents:
        typer.echo(f"  !! not in Kite's instrument master: {', '.join(uni.missing_constituents)}"
                   + ("" if uni.constituents_source == "nse" else "  (run `mmm data nse-daily --dataset index_members` to refresh the list)"))
    if uni.index is None:
        typer.echo("  !! NIFTY 50 index not found in the instrument master")
    if uni.extra is not None:
        for u in uni.extra.sets:
            typer.echo(f"  {u.name:12s} price={u.ref_price} futures={len(u.futures)} options={len(u.options)} expiries={[str(e) for e in u.expiries]}")
        typer.echo(f"  cash-only names: {len(uni.extra.cash)}\n\nTotal live instruments: {len(uni.all_tokens())}")


@data_app.command("backfill")
def backfill(years: float = typer.Option(3.0, help="Years of history for the index"), intervals: str = "minute,5minute,15minute,60minute,day",
             include_constituents: bool = False) -> None:
    """Backfill NIFTY index (and optionally constituent) candles into the Parquet archive."""
    from mmm.broker.auth import get_client
    from mmm.data.historical import backfill as _bf
    from mmm.data.instruments import build_universe, load_instruments
    from mmm.settings import get_config

    client = get_client()
    inst = load_instruments()
    if inst.empty:
        raise typer.BadParameter("No instrument snapshot; run `mmm data instruments` first")
    uni = build_universe(inst, None)
    cfg = get_config()
    start = date.today() - timedelta(days=int(years * 365))
    targets = []
    if uni.index is not None:
        targets.append((int(uni.index["instrument_token"]), cfg.universe.index_symbol))
    if uni.vix is not None:
        targets.append((int(uni.vix["instrument_token"]), cfg.universe.vix_symbol))
    for r in uni.futures.itertuples():
        targets.append((int(r.instrument_token), r.tradingsymbol))
    if include_constituents:
        targets += [(int(r.instrument_token), r.tradingsymbol) for r in uni.constituents.itertuples()]
    for tok, name in targets:
        for iv in intervals.split(","):
            n = _bf(client, tok, iv.strip(), start)
            typer.echo(f"{name} {iv}: {n} rows")


@data_app.command("update")
def update(intervals: str = "minute,5minute,15minute,60minute,day") -> None:
    """Incremental update from the last stored candle to now: index, VIX, futures, BANKNIFTY and the F&O stocks."""
    from mmm.broker.auth import get_client
    from mmm.data.historical import incremental_update
    from mmm.data.instruments import build_universe, load_instruments
    from mmm.scheduler import eod_tokens

    client = get_client()
    uni = build_universe(load_instruments(), None, with_extra=True)
    for tok in eod_tokens(uni):
        for iv in intervals.split(","):
            typer.echo(f"{tok} {iv}: {incremental_update(client, tok, iv.strip())} rows")


@data_app.command("options-snapshot")
def options_snapshot() -> None:
    """One REST snapshot of the configured option chain into the state DB + archive (useful off-market or as a fallback)."""
    from mmm.scheduler import snapshot_option_chain

    typer.echo(f"{snapshot_option_chain()} contracts")


@data_app.command("backfill-options")
def backfill_options_cmd(days: int = typer.Option(60, help="Days of history per active contract"),
                         interval: str = "minute",
                         underlying: str = typer.Option("NIFTY", help="NIFTY, BANKNIFTY, a stock (e.g. RELIANCE), STOCKS or ALL")) -> None:
    """Backfill candles+OI for the currently active option contracts (only possible while they are alive)."""
    from mmm.broker.auth import get_client
    from mmm.data.historical import backfill_options
    from mmm.data.instruments import build_universe, load_instruments

    client = get_client()
    inst = load_instruments()
    if inst.empty:
        raise typer.BadParameter("No instrument snapshot; run `mmm data instruments` first")
    cfg = get_config_universe()
    spot = None
    try:
        spot = list(client.ltp([f"{cfg.index_exchange}:{cfg.index_symbol}"]).values())[0]["last_price"]
    except Exception as exc:
        typer.echo(f"LTP unavailable ({exc}); using master last_price")
    from mmm.data.instruments import fetch_spots
    from mmm.data.nse import load_index_members

    want = underlying.upper()
    uni = build_universe(inst, spot, with_extra=want != "NIFTY", spots=fetch_spots(client), index_members=load_index_members())
    frames = []
    if want in ("NIFTY", "ALL"):
        frames.append(uni.options)
    if uni.extra is not None:
        for u in uni.extra.sets:
            if want == "ALL" or want == u.name or (want == "STOCKS" and u.kind == "stock"):
                frames.append(u.options)
    import pandas as pd

    rows = pd.concat([f for f in frames if not f.empty], ignore_index=True) if any(not f.empty for f in frames) else pd.DataFrame()
    if rows.empty:
        raise typer.BadParameter(f"No option contracts selected for {underlying!r}")
    typer.echo(f"{len(rows)} contracts ({underlying})")
    res = backfill_options(client, rows, interval, days, progress=lambda s, n: typer.echo(f"  {s}: {n}"))
    typer.echo(f"total rows: {sum(res.values()):,}")


@data_app.command("backfill-universe")
def backfill_universe(years: float = typer.Option(0, help="Years of index history (0 = historical.backfill_years_index)"),
                      stock_years: float = typer.Option(0, help="Years of stock history (0 = historical.backfill_years_stocks)"),
                      options_days: int = typer.Option(60, help="Days of history for the live option contracts (0 = skip)")) -> None:
    """One command for the full history of everything captured: NIFTY, VIX, BANKNIFTY, futures, the F&O stocks and the
    cash names, on every configured interval, then the live option contracts. Safe to stop and re-run: it only
    fetches what is missing."""
    import pandas as pd

    from mmm.broker.auth import get_client
    from mmm.data.historical import backfill_options, ensure_history
    from mmm.data.instruments import build_universe, fetch_spots, load_instruments
    from mmm.data.nse import load_index_members
    from mmm.settings import get_config

    cfg = get_config()
    client = get_client()
    inst = load_instruments()
    if inst.empty:
        raise typer.BadParameter("No instrument snapshot; run `mmm data instruments` first")
    spots = fetch_spots(client)
    uni = build_universe(inst, None, with_extra=True, spots=spots, index_members=load_index_members())
    today = date.today()
    i_start = today - timedelta(days=int((years or cfg.historical.backfill_years_index) * 365))
    s_start = today - timedelta(days=int((stock_years or cfg.historical.backfill_years_stocks) * 365))
    fut_start = today - timedelta(days=120)
    jobs: list[tuple[int, str, list[str], date]] = []
    if uni.index is not None:
        jobs.append((int(uni.index["instrument_token"]), cfg.universe.index_symbol, cfg.historical.intervals, i_start))
    if uni.vix is not None:
        jobs.append((int(uni.vix["instrument_token"]), cfg.universe.vix_symbol, cfg.historical.intervals, i_start))
    jobs += [(int(r.instrument_token), r.tradingsymbol, cfg.historical.intervals, fut_start) for r in uni.futures.itertuples()]
    ex = uni.extra
    if ex is not None:
        for u in ex.sets:
            if u.spot is not None:
                jobs.append((int(u.spot["instrument_token"]), str(u.spot["tradingsymbol"]), cfg.historical.intervals,
                             i_start if u.kind == "index" else s_start))
            jobs += [(int(r.instrument_token), r.tradingsymbol, cfg.historical.intervals, fut_start) for r in u.futures.itertuples()]
        jobs += [(int(r.instrument_token), r.tradingsymbol, ["minute", "day"], s_start) for r in ex.cash.itertuples()]
    typer.echo(f"{len(jobs)} instruments x intervals; index from {i_start}, stocks from {s_start}. Kite allows ~3 requests/s, "
               "so a first run takes hours; re-running continues where it stopped.")
    total = 0
    for k, (tok, name, intervals, st) in enumerate(jobs, 1):
        for iv in intervals:
            n = ensure_history(client, tok, iv, st)
            total += n
            typer.echo(f"[{k}/{len(jobs)}] {name} {iv}: +{n:,} rows")
    if options_days > 0:
        frames = [uni.options] + ([u.options for u in ex.sets] if ex is not None else [])
        rows = pd.concat([f for f in frames if not f.empty], ignore_index=True) if any(not f.empty for f in frames) else pd.DataFrame()
        if not rows.empty:
            typer.echo(f"Option contracts: {len(rows)} (live contracts only; Kite has no expired ones)")
            failed: list[tuple[str, str]] = []
            res = backfill_options(client, rows, "minute", options_days, progress=lambda s, n: typer.echo(f"  {s}: {n}"),
                                   failures=failed)
            total += sum(res.values())
            if failed:
                typer.echo(f"\n{len(failed)} option contract(s) failed and were skipped: {', '.join(s for s, _ in failed[:10])}"
                           f"{' ...' if len(failed) > 10 else ''}\nRun the same command again to retry them; finished ones are not re-downloaded.")
    typer.echo(f"Done: {total:,} rows added. Check with `mmm data verify`.")


@data_app.command("nse-daily")
def nse_daily(day: str = typer.Option("", "--date", help="One trading day, YYYY-MM-DD (default: catch up recent days)"),
              days: int = typer.Option(0, help="Trading days to look back (default: nse.catch_up_days)"),
              dataset: str = typer.Option("", help="Only these, comma-separated: delivery,participant_oi,fo_ban,fii_dii,index_members"),
              force: bool = typer.Option(False, help="Download again even if a day is already OK"),
              show_status: bool = typer.Option(False, "--status", help="Only show what is downloaded and what is missing")) -> None:
    """Download the free NSE daily files (delivery %, participant-wise OI, F&O ban list, FII/DII, index members).

    Runs by itself at 18:30 and whenever the scheduler starts; use this when the PC was off. Missing days are
    fetched in one go; NSE serves FII/DII for the latest day only."""
    from mmm.data import nse
    from mmm.timeutil import now_ist

    if show_status:
        for line in nse.status_lines(nse.status()):
            typer.echo(line)
        return
    sel = [x.strip() for x in dataset.split(",") if x.strip()] or None
    if day:
        targets = [date.fromisoformat(day)]
    elif days:
        targets = nse.trading_days_back(days, now_ist().date())
    else:
        targets = None
    res = nse.run(days=targets, datasets=sel, force=force)
    typer.echo("Fetched in this run:" if res else "Fetched in this run: nothing (every recent day was already downloaded; --force fetches again)")
    for line in nse.summary_lines(res):
        typer.echo("  " + line)
    errs = [r for r in res if r.status == "ERROR"]
    typer.echo(f"  -> {sum(r.status == 'OK' for r in res)} OK, {sum(r.status == 'NOT_PUBLISHED' for r in res)} not published yet, "
               f"{len(errs)} errors\n\nStored so far:")
    for line in nse.status_lines(nse.status()):
        typer.echo("  " + line)
    if errs:
        raise typer.Exit(1)


def get_config_universe():
    from mmm.settings import get_config

    return get_config().universe


@data_app.command("verify")
def verify(repair: bool = typer.Option(False, help="Re-fetch missing/partial sessions from Kite"),
           years: float = typer.Option(3.0, help="How far back the index/VIX/futures history is expected to reach"),
           include_options: bool = typer.Option(True, help="Also check the active option contracts (minute)"),
           include_extra: bool = typer.Option(True, help="Also check BANKNIFTY, the F&O stocks and extra cash names")) -> None:
    """Check every tracked instrument/interval for missing or partial sessions; optionally repair them.

    Sessions come from the NIFTY 50 daily candles Kite served (not the holiday file). Option strikes are the
    same strikes around the current price that the collector captures. OK* = complete as far as Kite has data:
    the remaining short days were re-fetched and Kite confirmed it has no more bars for them.
    """
    from mmm.data.verify import run_verify

    try:
        run_verify(repair=repair, years=years, include_options=include_options, include_extra=include_extra, echo=typer.echo)
    except RuntimeError as exc:
        raise typer.BadParameter(str(exc)) from None


@data_app.command("probe-continuous")
def probe_continuous_cmd() -> None:
    """Check whether Kite serves continuous 1-minute NIFTY futures history (gives years of basis data if it does)."""
    from mmm.broker.auth import get_client
    from mmm.data.futures_series import probe_continuous
    from mmm.data.instruments import build_universe, load_instruments

    uni = build_universe(load_instruments(), None)
    if uni.futures.empty:
        raise typer.BadParameter("No NIFTY futures in the instrument snapshot; run `mmm data instruments` first")
    tok = int(uni.futures.iloc[0]["instrument_token"])
    res = probe_continuous(get_client(), tok)
    typer.echo(f"continuous history for {uni.futures.iloc[0]['tradingsymbol']} ~1 year back: {res}")
    if isinstance(res.get("minute"), int) and res["minute"] > 0:
        typer.echo("1-minute continuous data IS available. Run `mmm data backfill-futures-continuous --years 3` to store it.")
    else:
        typer.echo("1-minute continuous data is NOT available; basis history grows from the archived contracts only.")


@data_app.command("backfill-futures-continuous")
def backfill_futures_continuous(years: float = typer.Option(3.0, help="Years of continuous 1-minute futures history")) -> None:
    """Store Kite continuous 1-minute NIFTY futures (OI included) for basis research, where Kite provides it."""
    from mmm.broker.auth import get_client
    from mmm.data.futures_series import backfill_continuous
    from mmm.data.instruments import build_universe, load_instruments

    uni = build_universe(load_instruments(), None)
    if uni.futures.empty:
        raise typer.BadParameter("No NIFTY futures in the instrument snapshot; run `mmm data instruments` first")
    n = backfill_continuous(get_client(), int(uni.futures.iloc[0]["instrument_token"]), years,
                            progress=lambda a, b, k: typer.echo(f"  {a}..{b}: {k} rows"))
    typer.echo(f"stored {n:,} continuous futures candles")


@data_app.command("inventory")
def inventory(detail: bool = typer.Option(False, help="List every instrument per interval instead of a summary")) -> None:
    """Print what is actually in the archive: snapshots, candle coverage per interval/instrument, tick/depth/chain partitions."""
    import glob

    import duckdb
    import pandas as pd

    from mmm.data import paths
    from mmm.data.instruments import load_instruments

    root = paths.data_dir()
    inst = load_instruments()
    names = dict(zip(inst["instrument_token"].astype(int), inst["tradingsymbol"])) if not inst.empty else {}
    con = duckdb.connect()
    con.execute("SET TimeZone='Asia/Kolkata'")

    typer.echo(f"Archive: {root}\n")
    snaps = sorted((root / "instruments").glob("date=*")) if (root / "instruments").exists() else []
    typer.echo(f"== Instrument snapshots: {len(snaps)}  " + (f"({snaps[0].name[5:]} .. {snaps[-1].name[5:]})" if snaps else "(none)"))

    typer.echo("\n== Candles")
    cdir = root / "candles"
    for ivdir in sorted(cdir.glob("interval=*")) if cdir.exists() else []:
        iv = ivdir.name.split("=", 1)[1]
        toks = sorted(ivdir.glob("token=*"))
        pattern = str(ivdir / "token=*" / "*.parquet")
        if not glob.glob(pattern):
            continue
        tot = con.execute(f"SELECT count(*), min(ts), max(ts) FROM read_parquet('{pattern}')").fetchone()
        typer.echo(f"  {iv:<9} instruments={len(toks):<4} rows={tot[0]:>10,}  {pd.Timestamp(tot[1]).date()} .. {pd.Timestamp(tot[2]).date()}")
        if detail:
            rows = con.execute(f"SELECT filename, count(*) n, min(ts) f, max(ts) l FROM read_parquet('{pattern}', filename=true) GROUP BY 1 ORDER BY 1").fetchall()
            per_tok: dict[int, list] = {}
            for fn, n, f, l in rows:
                tok = int(fn.replace("\\", "/").split("token=")[1].split("/")[0])
                p = per_tok.setdefault(tok, [0, f, l])
                p[0] += n; p[1] = min(p[1], f); p[2] = max(p[2], l)
            for tok, (n, f, l) in sorted(per_tok.items(), key=lambda kv: -kv[1][0]):
                typer.echo(f"      {names.get(tok, tok):<28} {n:>9,}  {pd.Timestamp(f).date()} .. {pd.Timestamp(l).date()}")

    for kind in ("ticks", "depth", "option_chain"):
        base = root / kind
        parts = sorted(base.glob("date=*")) if base.exists() else []
        typer.echo(f"\n== {kind}: {len(parts)} partition(s)")
        for p in parts[-10:]:
            pattern = str(p / "*.parquet")
            if not glob.glob(pattern):
                continue
            col = "tradingsymbol" if kind == "option_chain" else "instrument_token"
            n, k = con.execute(f"SELECT count(*), count(DISTINCT {col}) FROM read_parquet('{pattern}', union_by_name=true)").fetchone()
            size = sum(f.stat().st_size for f in p.glob("*.parquet")) / 1e6
            typer.echo(f"  {p.name[5:]}  rows={n:>10,}  instruments={k:<5} files={len(list(p.glob('*.parquet'))):<4} {size:6.1f} MB")
        if len(parts) > 10:
            typer.echo(f"  ... {len(parts) - 10} older partition(s) not shown")
    spool = list(paths.spool_dir().glob("*.parquet"))
    if spool:
        typer.echo(f"\n!! {len(spool)} spool file(s) waiting for replay")
    total = sum(f.stat().st_size for f in root.rglob("*.parquet")) / 1e9
    typer.echo(f"\nTotal Parquet on disk: {total:.2f} GB")


@data_app.command("export-seed")
def export_seed() -> None:
    """Copy the archive (instruments, candles, option_chain snapshots) into ./seed so it can be committed once."""
    import shutil

    from mmm.data import paths

    src, dst = paths.data_dir(), paths.seed_dir()
    for kind in ("instruments", "candles", "option_chain"):
        s = src / kind
        if s.exists():
            shutil.copytree(s, dst / kind, dirs_exist_ok=True)
            typer.echo(f"{kind}: {sum(1 for _ in (dst / kind).rglob('*.parquet'))} files")
    total = sum(p.stat().st_size for p in dst.rglob("*.parquet")) / 1e6
    typer.echo(f"seed size {total:.1f} MB")


@data_app.command("import-seed")
def import_seed() -> None:
    """Copy ./seed into the data dir (fresh machine bootstrap). Existing files are kept unless the seed is newer."""
    import shutil

    from mmm.data import paths

    src, dst = paths.seed_dir(), paths.data_dir()
    n = 0
    for p in src.rglob("*.parquet"):
        target = dst / p.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() or p.stat().st_mtime > target.stat().st_mtime:
            shutil.copy2(p, target)
            n += 1
    typer.echo(f"imported {n} files into {dst}")


research_app = typer.Typer(help="Walk-forward research, calibration and strategy status")
app.add_typer(research_app, name="research")


@research_app.command("run")
def research_run(train_days: int = 120, test_days: int = 30, holdout_days: int = 60,
                 days: int = typer.Option(0, help="Only use the last N calendar days of history (0 = all)"),
                 workers: int = typer.Option(0, help="Parallel processes (0 = CPU count - 1, max 8)"),
                 features: bool = typer.Option(True, help="Also run the Release-1 feature study afterwards")) -> None:
    """One research-mode pass over archived NIFTY minutes: per-strategy OOS stats, calibration, statuses, report.

    Progress prints as chunks finish. Rough speed: ~0.5 s/session per core, so 3 years on 4 cores ~ 5 minutes.
    """
    from mmm.backtest.engine import default_workers
    from mmm.research.report import run

    w = workers or default_workers()
    typer.echo(f"workers: {w}")

    def _progress(done: int, total: int, trades: int) -> None:
        typer.echo(f"  sessions ~{done}/{total} · trades so far {trades}")

    r = run(train_days=train_days, test_days=test_days, holdout_days=holdout_days, days=days or None, progress=_progress, workers=w)
    for sid, e in r["strategies"].items():
        o = e.get("oos") or {}
        typer.echo(f"{sid}: n={o.get('n', 0)} win_rate={o.get('win_rate')} LB={o.get('win_rate_ci_low')} verdict={o.get('verdict')} status={e['status']}")
    if "calibration" in r:
        typer.echo(f"calibration: {r['calibration']['method']} n={r['calibration']['n']} usable={r['calibration']['usable']}")
    typer.echo("report: " + ", ".join(r["paths"]))
    if features:
        typer.echo("\nfeature study:")
        research_features(train_days=train_days, holdout_days=holdout_days, days=days, min_events=100, workers=w)


@research_app.command("sweep")
def research_sweep(timeframes: str = typer.Option("3minute,5minute,15minute", help="Setup timeframes, comma-separated"),
                   max_combo: int = typer.Option(4, help="Largest combination size to try"),
                   dev_share: float = typer.Option(0.7, help="Share of sessions used for ranking; the rest is the untouched test"),
                   confirm_top: int = typer.Option(3, help="Best combinations re-run through the full engine (0 = skip)"),
                   levels: str = typer.Option("", help="Level profile: focus, core or full (default: settings.strategies.level_profile)"),
                   days: int = typer.Option(0, help="Only use the last N calendar days of history (0 = all)"),
                   workers: int = typer.Option(0, help="Parallel processes (0 = CPU count - 1, max 8)")) -> None:
    """Every PA strategy alone and in combinations (up to --max-combo), at 3/5/15-minute setups.

    Ranks on the first 70% of history, then checks the choices on the last 30% that played no part in choosing.
    Takes roughly 15-30 minutes for 5 years on 8 cores. Writes reports/sweep_*.md and .json."""
    from mmm.backtest.engine import default_workers
    from mmm.research import sweep
    from mmm.research.report import load_index_minutes

    w = workers or default_workers()
    cfg = sweep.SweepConfig(timeframes=tuple(x.strip() for x in timeframes.split(",") if x.strip()), max_combo=max_combo,
                            dev_share=dev_share, confirm_top=confirm_top, level_profile=levels or None)
    if levels and levels not in ("focus", "core", "full"):
        raise typer.BadParameter("--levels must be focus, core or full")
    bars = load_index_minutes(days or None)

    def _progress(done: int, total: int, trades: int) -> None:
        typer.echo(f"  sessions ~{done}/{total} · trades {trades}")

    r = sweep.run(bars, cfg, workers=w, progress=_progress, echo=typer.echo)
    typer.echo(f"\nLevels: {r['level_profile']}")
    typer.echo(f"Development {r['dev'][0]}..{r['dev'][1]} ({r['dev'][2]} sessions) | test {r['test'][0]}..{r['test'][1]} ({r['test'][2]} sessions)")
    typer.echo(f"{r['tried']} configurations tried; development t must exceed {r['bonferroni_t']:.2f} to beat luck\n")
    typer.echo("EACH STRATEGY ALONE (Rs/trade = average net per trade, one lot)")
    typer.echo(f"  {'TF':4s} {'strategy':9s} {'dev n':>6s} {'win':>6s} {'Rs/tr':>7s} {'PF':>5s} | {'test n':>6s} {'win':>6s} {'Rs/tr':>7s} {'PF':>5s}  verdict")

    def _line(x: dict, label_w: int = 9) -> str:
        d, t = x["dev"], x["test"]
        f = sweep._f
        return (f"  {x['timeframe'].replace('minute', 'm'):4s} {x['label']:{label_w}s} {d['n']:>6d} {f(d['win_rate'], 'pct'):>6s} {f(d['expectancy'], 'rs'):>7s} "
                f"{f(d['pf'], 'x'):>5s} | {t['n']:>6d} {f(t['win_rate'], 'pct'):>6s} {f(t['expectancy'], 'rs'):>7s} {f(t['pf'], 'x'):>5s}  {x['verdict']}")

    for x in r["singles"]:
        typer.echo(_line(x))
    typer.echo("\nBEST COMBINATIONS (ranked on development only; one position at a time)")
    for tf, rows in r["combos"].items():
        if not rows:
            typer.echo(f"  {tf.replace('minute', 'm'):4s} none profitable in development with enough trades")
        for x in rows[:5]:
            typer.echo(_line(x, 20))
    if r.get("picks"):
        typer.echo("\nTHE TWO PICKS (chosen on development only, full-engine figures; the test columns are the verdict)")
        for x in r["picks"]:
            typer.echo(_line(x, 20) + f"   <- {x['pick']}")
    if r.get("data_notes") or r.get("thin"):
        typer.echo("\nNOT ENOUGH DATA")
        for n in r.get("data_notes", []):
            typer.echo(f"  {n}")
        for tf in cfg.timeframes:
            thin = [x for x in r.get("thin", []) if x["timeframe"] == tf]
            if thin:
                typer.echo(f"  {tf.replace('minute', 'm'):4s} too few trades (dev/test): "
                           + ", ".join(f"{x['label']} {x['dev_n']}/{x['test_n']}" for x in thin))
    typer.echo("\nRECOMMENDATION:")
    for part in r["recommendation"].split(" | "):
        typer.echo(f"  {part}")
    typer.echo("report: " + ", ".join(r["paths"]))


@research_app.command("confluence")
def research_confluence(timeframes: str = typer.Option("5minute,15minute", help="Setup timeframes, comma-separated"),
                        near: float = typer.Option(10.0, help="A level counts as 'near' within this many index points of the entry"),
                        workers: int = typer.Option(0, help="Parallel processes (0 = CPU count - 1, max 8)")) -> None:
    """With the option OI walls mandatory: which other levels near the entry confirm a trade best.

    Runs only on the sessions that have option-chain OI (since capture started). Writes reports/confluence_*.md."""
    from mmm.backtest.engine import default_workers
    from mmm.research import confluence
    from mmm.research.sweep import _f

    def _progress(done: int, total: int, trades: int) -> None:
        typer.echo(f"  sessions ~{done}/{total} · trades {trades}")

    r = confluence.run(timeframes=tuple(x.strip() for x in timeframes.split(",") if x.strip()), near_points=near,
                       workers=workers or default_workers(), progress=_progress, echo=typer.echo)
    typer.echo(f"\nSessions with OI data: {r['sessions'][0]}..{r['sessions'][1]} ({r['sessions'][2]}); near = within {near:g} points")
    for tf, block in r["timeframes"].items():
        typer.echo(f"\n{tf.upper()}  {'levels near entry':34s} {'n':>5s} {'win':>6s} {'Rs/tr':>7s} {'PF':>5s} {'1st half':>9s} {'2nd half':>9s}  verdict")
        for x in block["rows"]:
            if x["n"] == 0:
                continue
            typer.echo(f"  {'':8s}{x['label']:34s} {x['n']:>5d} {_f(x['win_rate'], 'pct'):>6s} {_f(x['expectancy'], 'rs'):>7s} "
                       f"{_f(x['pf'], 'x'):>5s} {_f(x['h1'], 'rs'):>9s} {_f(x['h2'], 'rs'):>9s}  {x['verdict']}")
        if block["by_strategy"]:
            typer.echo("  by strategy, OI wall on the trade's side: " + ", ".join(
                f"{x['label']} n={x['n']} Rs{_f(x['expectancy'], 'rs')}" for x in block["by_strategy"]))
    typer.echo("\nLIMITS")
    for n in r["notes"]:
        typer.echo(f"  {n}")
    typer.echo(f"\nRECOMMENDATION: {r['recommendation']}\nreport: " + ", ".join(r["paths"]))


@research_app.command("features")
def research_features(train_days: int = 120, holdout_days: int = 60,
                      days: int = typer.Option(0, help="Only use the last N calendar days of history (0 = all)"),
                      min_events: int = typer.Option(100, help="OOS events a feature needs before it can PASS"),
                      workers: int = typer.Option(0, help="Parallel processes (0 = CPU count - 1, max 8)")) -> None:
    """Phase-4 feature study: each Release-1 feature's out-of-sample hit rate after costs; PASS features feed the score.

    Includes the 15 candlestick-pattern features while `patterns.enabled` is true in config/settings.yaml.
    """
    from mmm.backtest.engine import default_workers
    from mmm.research.features import run_study
    from mmm.research.report import load_index_minutes
    from mmm.signals.auxdata import AuxData

    bars = load_index_minutes(days or None)
    if bars.empty:
        raise typer.BadParameter("no archived NIFTY minute candles; run `mmm data backfill` first")
    aux = AuxData.from_archive(bars)
    typer.echo(f"sessions: {bars['ts'].dt.date.nunique()} · aux: {aux.coverage() if aux else 'none (no futures/option history)'}")
    r = run_study(bars, aux, train_days=train_days, holdout_days=holdout_days, min_events=min_events,
                  progress=lambda k, n: typer.echo(f"  sessions ~{k}/{n}"), workers=workers or default_workers())
    for k, v in r["features"].items():
        o = v["oos"]
        typer.echo(f"{k:<28} {v['status']:<12} OOS n={o['n']:<5} hit={o['hit_rate'] if o['hit_rate'] is None else round(o['hit_rate'], 3)} "
                   f"LB={o['lb'] if o['lb'] is None else round(o['lb'], 3)} mean={o['mean_net_pts'] if o['mean_net_pts'] is None else round(o['mean_net_pts'], 1)}")
    typer.echo("report: " + ", ".join(r["paths"]))


@research_app.command("status")
def research_status() -> None:
    from mmm.research.registry import statuses

    for sid, s in sorted(statuses().items()):
        typer.echo(f"{sid}: {s['status']} - {s['reason']} ({s['updated_at']})")


paper_app = typer.Typer(help="Automatic paper trading (simulated; never sends orders)")
app.add_typer(paper_app, name="paper")


@paper_app.command("status")
def paper_status() -> None:
    """Equity, open position and the last log lines of the automatic paper trader."""
    from mmm.paper.auto import PaperTrader

    tr = PaperTrader()
    t = tr.trades()
    closed = t[t["exit_price"].notna()] if not t.empty else t
    typer.echo(f"capital Rs {tr.cfg.capital:,.0f} · equity Rs {tr.equity():,.0f} · closed trades {len(closed)}"
               + (f" · win rate {(closed['pnl_net'] > 0).mean():.0%}" if len(closed) else "") + (" · PAUSED" if tr.paused() else ""))
    pos = tr.position()
    typer.echo(f"open: {pos.lots} lot(s) {pos.tradingsymbol} @ {pos.entry_price:.2f} since {pos.entry_ts[11:16]}" if pos else "open: none")
    for e in reversed(tr.state.paper_logs(15)):
        typer.echo(f"  {e['ts'][:19]}  {e['event']:<6} {e['message']}")


@paper_app.command("pause")
def paper_pause() -> None:
    from mmm.paper.auto import PaperTrader

    PaperTrader().set_paused(True)
    typer.echo("paper trading paused (open positions are still managed when resumed)")


@paper_app.command("resume")
def paper_resume() -> None:
    from mmm.paper.auto import PaperTrader

    PaperTrader().set_paused(False)
    typer.echo("paper trading resumed")


@paper_app.command("backtest")
def paper_backtest(days: int = typer.Option(0, help="Only the last N calendar days (0 = all history)"),
                   workers: int = typer.Option(0, help="Parallel processes (0 = CPU count - 1, max 8)")) -> None:
    """Backtest the paper-trading rules: direction confidence on all index history, option confidence where option
    candles are archived. The result also appears on the Paper Trading page."""
    import json

    from mmm.backtest.engine import default_workers
    from mmm.data.state_db import StateDB
    from mmm.paper.auto import backtest_paper
    from mmm.research.report import load_index_minutes
    from mmm.signals.auxdata import AuxData

    bars = load_index_minutes(days or None)
    if bars.empty:
        raise typer.BadParameter("no archived NIFTY minute candles; run `mmm data backfill` first")
    aux = AuxData.from_archive(bars)
    r = backtest_paper(bars, aux, workers=workers or default_workers(), progress=lambda d, n, k: typer.echo(f"  sessions ~{d}/{n} · trades {k}"))
    StateDB().set_kv("paper_backtest", json.loads(json.dumps(r, default=str)))
    d, o = r["direction"], r["option"]
    if d:
        typer.echo(f"direction (index, {r['range'][0]}..{r['range'][1]}): n={d['n']} win rate {d['win_rate']:.1%} "
                   f"95% lower bound {d['win_rate_ci_low']:.1%} expectancy Rs {d['expectancy']:,.0f}/trade verdict {d['verdict']}")
    s = o["stats"]
    if s:
        typer.echo(f"option (Rs {10000:,} budget, archived contracts): n={s['n']} win rate {s['win_rate']:.1%} "
                   f"95% lower bound {s['win_rate_ci_low']:.1%} net Rs {s['net_pnl']:,.0f} expectancy Rs {s['expectancy']:,.0f} verdict {s['verdict']}")
    typer.echo(f"option trades not evaluated: {o['not_evaluated']} {o['reasons']}")


@app.command()
def reconcile() -> None:
    """Match MANUAL journal entries with today's broker fills (read-only)."""
    from mmm.broker.auth import get_client
    from mmm.paper.reconcile import reconcile as _rec

    res = _rec(get_client())
    for k, df in res.items():
        typer.echo(f"\n== {k} ({len(df)})")
        if not df.empty:
            typer.echo(df.to_string())


@app.command()
def collect(spot: float | None = typer.Option(None, help="Spot hint for ATM selection before the first tick")) -> None:
    """Run the live WebSocket collector (FULL mode) until stopped."""
    from mmm.data.collector import run_collector

    run_collector(spot)


@app.command()
def schedule() -> None:
    """Run the in-process scheduler (instrument snapshot, chain snapshots, EOD update, health checks)."""
    from mmm.scheduler import run_scheduler

    run_scheduler()


@app.command()
def dashboard(port: int = typer.Option(8501, help="HTTP port"), host: str = typer.Option("127.0.0.1", help="Bind address (keep 127.0.0.1 unless you need LAN access)")) -> None:
    """Launch the web UI (FastAPI + WebSocket + Lightweight Charts + AG Grid) at http://localhost:PORT."""
    import uvicorn

    typer.echo(f"MoneyMakingMachine UI on http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}  (Ctrl+C to stop)")
    uvicorn.run("mmm.web.app:app", host=host, port=port, log_level="warning", ws="websockets-sansio")


@app.command()
def web(port: int = 8501, host: str = "127.0.0.1") -> None:
    """Alias of `mmm dashboard` (used by the ShareMarket-Web Windows service)."""
    dashboard(port=port, host=host)


@app.command()
def backtest(days: int = 60, strategies: str = "PA01,PA02,PA03,PA04,PA05") -> None:
    """Run a backtest on archived NIFTY minute bars and print the statistics."""
    from mmm.backtest.engine import BacktestConfig, run_backtest
    from mmm.backtest.metrics import compute_stats
    from mmm.data import parquet_store
    from mmm.data.instruments import load_instruments
    from mmm.settings import get_config

    cfg = get_config().universe
    inst = load_instruments()
    idx = inst[(inst["exchange"] == cfg.index_exchange) & (inst["tradingsymbol"] == cfg.index_symbol)]
    if idx.empty:
        raise typer.BadParameter("No NIFTY index in instrument snapshot")
    bars = parquet_store.read_candles("minute", int(idx.iloc[0]["instrument_token"]), start=date.today() - timedelta(days=days))
    res = run_backtest(bars, BacktestConfig(strategies=strategies.split(",")))
    s = compute_stats(res.trades)
    typer.echo(f"sessions={res.sessions} candidates={res.candidates} trades={s.n} verdict={s.verdict}")
    for k, v in s.as_dict().items():
        typer.echo(f"  {k}: {v}")


if __name__ == "__main__":
    app()
