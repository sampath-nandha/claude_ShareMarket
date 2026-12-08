"""Free daily NSE files that Kite does not provide.

| dataset         | what                                                        | NSE file (per trading day)                  |
|-----------------|-------------------------------------------------------------|---------------------------------------------|
| delivery        | full cash bhavcopy with delivery quantity and delivery %    | sec_bhavdata_full_DDMMYYYY.csv              |
| participant_oi  | F&O open interest by client / DII / FII / Pro               | fao_participant_oi_DDMMYYYY.csv             |
| fo_ban          | stocks in the F&O ban period for a trade date               | fo_secban_DDMMYYYY.csv (published the evening before) |
| fii_dii         | FII/FPI and DII cash-market buy / sell / net (Rs crore)     | NSE website API - latest day only           |
| index_members   | current members of NIFTY 50, NIFTY BANK, ...                | ind_<index>list.csv                         |

Runs at `nse.run_at` (18:30) on trading days, again whenever the scheduler starts (so a PC switched on late catches
up), and by hand with `mmm data nse-daily` or the button on the Health page. Each (dataset, date) is recorded in a
ledger; a day is fetched again until it is OK, for `nse.catch_up_days` trading days. NSE serves FII/DII for the latest
day only, so a day missed for more than a day stays UNAVAILABLE. A failure never touches capture or trading; it is
logged, shown on the Health page and raises one alert.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import pandas as pd
import structlog

from mmm.data import paths
from mmm.settings import get_config
from mmm.timeutil import is_trading_day, now_ist

log = structlog.get_logger(__name__)

ARCHIVES = "https://nsearchives.nseindia.com"
HOME = "https://www.nseindia.com"
URLS = {
    "delivery": ARCHIVES + "/products/content/sec_bhavdata_full_{d}.csv",
    "participant_oi": ARCHIVES + "/content/nsccl/fao_participant_oi_{d}.csv",
    "fo_ban": ARCHIVES + "/archives/fo/sec_ban/fo_secban_{d}.csv",
}
FII_DII_URL = HOME + "/api/fiidiiTradeReact"
INDEX_FILES = {
    "NIFTY 50": "ind_nifty50list.csv",
    "NIFTY BANK": "ind_niftybanklist.csv",
    "NIFTY FINANCIAL SERVICES": "ind_niftyfinancelist.csv",
    "NIFTY NEXT 50": "ind_niftynext50list.csv",
    "NIFTY IT": "ind_niftyitlist.csv",
}
LEDGER_KEY = "nse_daily"
DATED = ("delivery", "participant_oi", "fo_ban")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "text/html,application/json,text/csv,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": HOME + "/",
}


class FormatError(ValueError):
    """The file arrived but does not look like the format this parser knows (NSE changed it?)."""


# --- parsers -----------------------------------------------------------------------------------------------------
def _clean_cols(df: pd.DataFrame) -> pd.DataFrame:
    df.columns = [str(c).strip().lower().replace(" ", "_").replace("/", "_").replace(".", "") for c in df.columns]
    for c in df.columns:
        if df[c].dtype == object:
            df[c] = df[c].astype(str).str.strip()
    return df


def _num(df: pd.DataFrame, cols: list[str]) -> pd.DataFrame:
    for c in cols:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c].astype(str).str.replace(",", "").str.strip().replace({"-": None, "": None}), errors="coerce")
    return df


def parse_delivery(text: str) -> pd.DataFrame:
    df = _clean_cols(pd.read_csv(io.StringIO(text), skipinitialspace=True, dtype=str))
    need = {"symbol", "series", "close_price", "ttl_trd_qnty", "deliv_qty", "deliv_per"}
    if not need <= set(df.columns):
        raise FormatError(f"delivery: expected columns {sorted(need)}, got {list(df.columns)[:16]}")
    df = df.rename(columns={"date1": "trade_date", "prev_close": "prev_close", "open_price": "open", "high_price": "high",
                            "low_price": "low", "last_price": "last", "close_price": "close", "avg_price": "avg_price",
                            "ttl_trd_qnty": "volume", "turnover_lacs": "turnover_lacs", "no_of_trades": "trades",
                            "deliv_qty": "deliv_qty", "deliv_per": "deliv_pct"})
    return _num(df, ["prev_close", "open", "high", "low", "last", "close", "avg_price", "volume", "turnover_lacs", "trades",
                     "deliv_qty", "deliv_pct"])


def parse_participant_oi(text: str) -> pd.DataFrame:
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if "client type" in ln.lower()), None)
    if start is None:
        raise FormatError("participant_oi: no 'Client Type' header row")
    df = _clean_cols(pd.read_csv(io.StringIO("\n".join(lines[start:])), skipinitialspace=True, dtype=str))
    df = df.dropna(how="all")
    df = df[df["client_type"].str.len() > 0]
    if not {"future_index_long", "future_index_short"} <= set(df.columns):
        raise FormatError(f"participant_oi: unexpected columns {list(df.columns)[:8]}")
    df["client_type"] = df["client_type"].str.upper()
    return _num(df, [c for c in df.columns if c != "client_type"])


def parse_fo_ban(text: str) -> pd.DataFrame:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise FormatError("fo_ban: empty file")
    if "ban" not in lines[0].lower() and "," not in lines[0]:
        raise FormatError(f"fo_ban: unexpected first line {lines[0][:60]!r}")
    syms: list[str] = []
    for ln in lines:
        if "ban" in ln.lower() and ":" in ln:
            continue                                     # "Securities in Ban For Trade Date 08-DEC-2026:"
        parts = [p.strip() for p in ln.split(",") if p.strip()]
        if parts and parts[-1].upper() not in ("NIL", "NONE"):
            syms.append(parts[-1].upper())
    return pd.DataFrame({"symbol": syms})


def parse_fii_dii(payload: Any) -> pd.DataFrame:
    rows = payload if isinstance(payload, list) else (payload or {}).get("data", [])
    if not rows or not all(isinstance(r, dict) and "category" in r for r in rows):
        raise FormatError("fii_dii: expected a list of {category, date, buyValue, sellValue, netValue}")
    df = pd.DataFrame([{"category": str(r["category"]).replace("*", "").strip(), "date": r.get("date"), "buy_cr": r.get("buyValue"),
                        "sell_cr": r.get("sellValue"), "net_cr": r.get("netValue")} for r in rows])
    df["date"] = pd.to_datetime(df["date"], format="%d-%b-%Y", errors="coerce").dt.date
    return _num(df, ["buy_cr", "sell_cr", "net_cr"])


def parse_index_members(text: str) -> pd.DataFrame:
    df = _clean_cols(pd.read_csv(io.StringIO(text), dtype=str))
    if "symbol" not in df.columns:
        raise FormatError(f"index_members: no Symbol column in {list(df.columns)}")
    keep = [c for c in ("symbol", "company_name", "industry", "series", "isin_code") if c in df.columns]
    return df[keep]


# --- storage -----------------------------------------------------------------------------------------------------
def _file(dataset: str, d: date) -> Path:
    return paths.partition_dir(f"nse_{dataset}", d) / "data.parquet"


def save(dataset: str, d: date, df: pd.DataFrame) -> Path:
    out = _file(dataset, d)
    df.assign(as_of=pd.Timestamp(d)).to_parquet(out, index=False)
    return out


def load(dataset: str, d: date | None = None) -> pd.DataFrame:
    """One day's file, or every stored day when `d` is None."""
    if d is not None:
        f = _file(dataset, d)
        return pd.read_parquet(f) if f.exists() else pd.DataFrame()
    base = paths.data_dir() / f"nse_{dataset}"
    files = sorted(base.glob("date=*/data.parquet")) if base.exists() else []
    return pd.concat([pd.read_parquet(f) for f in files], ignore_index=True) if files else pd.DataFrame()


def _members_file(index: str, create: bool = True) -> Path:
    d = paths.data_dir() / "nse_index_members"
    if create:
        d.mkdir(parents=True, exist_ok=True)
    return d / f"{index.replace(' ', '_')}.parquet"


def load_index_members() -> dict[str, list[str]]:
    """Latest stored member list per NSE index (empty until the first download)."""
    out: dict[str, list[str]] = {}
    for idx in set(get_config().nse.indices) | set(get_config().capture.nse_index_members):
        f = _members_file(idx, create=False)
        if f.exists():
            out[idx] = pd.read_parquet(f)["symbol"].astype(str).tolist()
    return out


# --- fetching ----------------------------------------------------------------------------------------------------
class Fetcher(Protocol):
    def text(self, url: str) -> tuple[int, str]: ...
    def json(self, url: str) -> tuple[int, Any]: ...


class HttpFetcher:
    """requests session with browser headers; the website API needs the cookies set by the home page."""

    def __init__(self, timeout: float | None = None):
        import requests

        self.s = requests.Session()
        self.s.headers.update(HEADERS)
        self.timeout = timeout or get_config().nse.timeout_s
        self._warmed = False

    def text(self, url: str) -> tuple[int, str]:
        r = self.s.get(url, timeout=self.timeout)
        return r.status_code, r.text

    def json(self, url: str) -> tuple[int, Any]:
        if not self._warmed:
            self.s.get(HOME, timeout=self.timeout)
            self._warmed = True
        r = self.s.get(url, timeout=self.timeout, headers={"Accept": "application/json"})
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, None


@dataclass
class Result:
    dataset: str
    day: date | None
    status: str          # OK | NOT_PUBLISHED | UNAVAILABLE | ERROR | SKIPPED
    rows: int = 0
    note: str = ""


def _ledger(state) -> dict[str, dict[str, dict[str, Any]]]:
    return state.get_kv(LEDGER_KEY, {}) or {}


def _record(state, r: Result) -> None:
    led = _ledger(state)
    ds = led.setdefault(r.dataset, {})
    key = r.day.isoformat() if r.day else "latest"
    ds[key] = {"status": r.status, "rows": r.rows, "note": r.note[:300], "at": now_ist().isoformat()}
    if len(ds) > 120:                                           # keep the ledger small
        for k in sorted(ds)[: len(ds) - 120]:
            ds.pop(k, None)
    state.set_kv(LEDGER_KEY, led)


def trading_days_back(n: int, end: date) -> list[date]:
    out: list[date] = []
    d = end
    while len(out) < n and (end - d).days < n * 3 + 10:
        if is_trading_day(d):
            out.append(d)
        d -= timedelta(days=1)
    return sorted(out)


def next_trading_day(d: date) -> date:
    n = d + timedelta(days=1)
    while not is_trading_day(n):
        n += timedelta(days=1)
    return n


def _fetch_dated(fetch: Fetcher, dataset: str, d: date) -> Result:
    url = URLS[dataset].format(d=d.strftime("%d%m%Y"))
    status, body = fetch.text(url)
    if status == 404 or (status == 200 and not body.strip()):
        return Result(dataset, d, "NOT_PUBLISHED", note=f"HTTP {status}")
    if status != 200:
        return Result(dataset, d, "ERROR", note=f"HTTP {status} from {url}")
    if body.lstrip().lower().startswith(("<!doctype", "<html")):
        return Result(dataset, d, "NOT_PUBLISHED", note="NSE returned a web page instead of the file")
    parser = {"delivery": parse_delivery, "participant_oi": parse_participant_oi, "fo_ban": parse_fo_ban}[dataset]
    df = parser(body)
    save(dataset, d, df)
    return Result(dataset, d, "OK", rows=len(df))


def _fetch_fii_dii(fetch: Fetcher) -> Result:
    status, payload = fetch.json(FII_DII_URL)
    if status != 200 or payload is None:
        return Result("fii_dii", None, "ERROR", note=f"HTTP {status}; NSE website API (needs its cookies)")
    df = parse_fii_dii(payload)
    d = df["date"].dropna().max() if not df.empty else None
    if d is None:
        raise FormatError("fii_dii: no date in the response")
    save("fii_dii", d, df)
    return Result("fii_dii", d, "OK", rows=len(df))


def _fetch_members(fetch: Fetcher, index: str) -> Result:
    fname = INDEX_FILES.get(index.upper())
    if not fname:
        return Result("index_members", None, "SKIPPED", note=f"no known NSE list file for {index}")
    status, body = fetch.text(f"{ARCHIVES}/content/indices/{fname}")
    if status != 200:
        return Result("index_members", None, "ERROR", note=f"{index}: HTTP {status}")
    df = parse_index_members(body)
    df.to_parquet(_members_file(index), index=False)
    return Result("index_members", now_ist().date(), "OK", rows=len(df), note=index)


def _attempt(dataset: str, day: date | None, fn, *args) -> Result:
    try:
        return fn(*args)
    except FormatError as exc:
        return Result(dataset, day, "ERROR", note=f"format changed? {exc}")
    except Exception as exc:  # noqa: BLE001 - network errors are recorded, never raised
        return Result(dataset, day, "ERROR", note=f"{type(exc).__name__}: {exc}")


def run(days: list[date] | None = None, datasets: list[str] | None = None, force: bool = False, fetch: Fetcher | None = None,
        state=None, now: datetime | None = None) -> list[Result]:
    """Download what is missing. `days` defaults to the last `nse.catch_up_days` trading days (today included);
    the F&O ban list is also tried for the next trading day. Already-OK days are skipped unless `force`."""
    from mmm.data.state_db import StateDB

    cfg = get_config().nse
    state = state or StateDB()
    now = now or now_ist()
    datasets = datasets or list(cfg.datasets)
    fetch = fetch or HttpFetcher()
    days = sorted(days) if days else trading_days_back(cfg.catch_up_days, now.date())
    led = _ledger(state)
    results: list[Result] = []

    def done(ds: str, d: date) -> bool:
        return not force and led.get(ds, {}).get(d.isoformat(), {}).get("status") == "OK"

    for ds in [x for x in datasets if x in DATED]:
        targets = list(days)
        if ds == "fo_ban" and days and days[-1] >= now.date():
            targets.append(next_trading_day(days[-1]))       # tomorrow's ban list is published this evening
        for d in targets:
            if done(ds, d):
                continue
            if d > now.date() and ds != "fo_ban":
                continue
            r = _attempt(ds, d, _fetch_dated, fetch, ds, d)
            results.append(r)
            _record(state, r)
    if "fii_dii" in datasets:
        r = _attempt("fii_dii", None, _fetch_fii_dii, fetch)
        results.append(r)
        if r.day is not None or r.status != "OK":
            _record(state, r)
        got = r.day if r.status == "OK" else None
        led = _ledger(state)
        for d in days:
            if d != got and d < now.date() and led.get("fii_dii", {}).get(d.isoformat(), {}).get("status") not in ("OK", "UNAVAILABLE"):
                u = Result("fii_dii", d, "UNAVAILABLE", note="NSE serves FII/DII for the latest day only")
                _record(state, u)
                results.append(u)
    if "index_members" in datasets:
        last = led.get("index_members", {}).get(now.date().isoformat(), {}).get("status")
        if force or last != "OK":
            for idx in sorted(set(cfg.indices) | set(get_config().capture.nse_index_members)):
                r = _attempt("index_members", None, _fetch_members, fetch, idx)
                if r.status == "ERROR":
                    r.note = f"{idx}: {r.note}"
                results.append(r)
                if r.status != "SKIPPED":
                    _record(state, Result("index_members", now.date(), r.status, r.rows, r.note))
    log.info("nse_daily", ok=sum(r.status == "OK" for r in results), errors=sum(r.status == "ERROR" for r in results),
             pending=sum(r.status == "NOT_PUBLISHED" for r in results))
    return results


def status(state=None, days: int | None = None) -> dict[str, Any]:
    """Per dataset: last OK day and the recent days that are not OK (for the Health page and the CLI)."""
    from mmm.data.state_db import StateDB

    state = state or StateDB()
    led = _ledger(state)
    n = days or get_config().nse.catch_up_days
    window = trading_days_back(n, now_ist().date())
    out: dict[str, Any] = {}
    for ds in get_config().nse.datasets:
        rows = led.get(ds, {})
        ok = sorted(k for k, v in rows.items() if v.get("status") == "OK")
        recent = {d.isoformat(): rows.get(d.isoformat(), {}).get("status", "MISSING") for d in window}
        if ds == "index_members":
            recent = {k: v for k, v in recent.items() if k == window[-1]} if window else {}
        out[ds] = {"last_ok": ok[-1] if ok else None,
                   "not_ok": {k: v for k, v in recent.items() if v not in ("OK", "UNAVAILABLE")},
                   "unavailable": sum(v == "UNAVAILABLE" for v in recent.values()),
                   "last_error": next((v["note"] for k, v in sorted(rows.items(), reverse=True) if v.get("status") == "ERROR"), None)}
    return out


def status_lines(st: dict[str, Any]) -> list[str]:
    """One readable line per dataset from `status()`."""
    out = []
    for ds, x in st.items():
        gaps = x["not_ok"]
        line = f"{ds:15s} last OK {x['last_ok'] or 'never':10s}  "
        line += ("recent days complete" if not gaps else "missing: " + ", ".join(f"{d} ({v})" for d, v in sorted(gaps.items())))
        if x.get("unavailable"):
            line += f"  [{x['unavailable']} older day(s) not offered by NSE]"
        if x["last_error"] and gaps:
            line += f"  last error: {x['last_error']}"
        out.append(line)
    return out


def summary_lines(results: list[Result]) -> list[str]:
    return [f"{r.dataset:15s} {r.day.isoformat() if r.day else '-':10s} {r.status:13s} {r.rows:>6d}  {r.note}" for r in results]


def to_json(results: list[Result]) -> list[dict[str, Any]]:
    return json.loads(json.dumps([r.__dict__ for r in results], default=str))
