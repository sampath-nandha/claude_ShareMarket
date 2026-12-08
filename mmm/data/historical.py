"""Historical candle backfill via Kite's historical API, with window chunking, rate limiting and raw archiving."""

from __future__ import annotations

import gzip
import json
import time
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
import structlog

from mmm.data import parquet_store, paths
from mmm.data.quality import candle_quality
from mmm.settings import get_config
from mmm.timeutil import IST, now_ist

log = structlog.get_logger(__name__)

INTERVAL_MINUTES = {
    "minute": 1, "3minute": 3, "5minute": 5, "10minute": 10, "15minute": 15, "30minute": 30, "60minute": 60,
    "day": None,
}


def _archive_raw(token: int, interval: str, start: date, end: date, rows: list[dict[str, Any]]) -> None:
    out = paths.raw_api_dir("historical") / f"{token}_{interval}_{start}_{end}.json.gz"
    with gzip.open(out, "wt", encoding="utf-8") as fh:
        json.dump(rows, fh, default=str)


def backfill(
    client,
    token: int,
    interval: str,
    start: date,
    end: date | None = None,
    oi: bool = True,
    archive_raw: bool = True,
    errors: list[tuple[date, date, str]] | None = None,
) -> int:
    """Download [start, end] in documented-size windows, archive raw JSON, merge into Parquet. Returns rows.

    Failed windows are logged and skipped; when `errors` is given, each one is appended as (start, end, message).
    """
    cfg = get_config().historical
    end = end or now_ist().date()
    max_days = cfg.max_days_per_request.get(interval, 60)
    pause = 1.0 / max(cfg.requests_per_second, 0.5)
    total = 0
    cur = start
    while cur <= end:
        chunk_end = min(cur + timedelta(days=max_days - 1), end)
        try:
            rows = client.historical(token, cur, chunk_end, interval, oi=oi)
        except Exception as exc:  # network / 4xx; log and continue with next window
            log.warning("historical_chunk_failed", token=token, interval=interval, start=str(cur), end=str(chunk_end), error=str(exc))
            if errors is not None:
                errors.append((cur, chunk_end, str(exc)))
            rows = []
        if rows:
            if archive_raw:
                _archive_raw(token, interval, cur, chunk_end, rows)
            df = pd.DataFrame(rows).rename(columns={"date": "ts"})
            status, problems = candle_quality(df.assign(ts=pd.to_datetime(df["ts"])), INTERVAL_MINUTES.get(interval))
            if problems:
                log.info("historical_quality", token=token, interval=interval, status=status.name, problems=problems)
            total += parquet_store.write_candles(df, interval, token)
        cur = chunk_end + timedelta(days=1)
        time.sleep(pause)
    log.info("backfill_done", token=token, interval=interval, rows=total)
    return total


def incremental_update(client, token: int, interval: str, lookback_days_if_empty: int = 365) -> int:
    """Fetch from the last stored candle (minus one day for safety) to now."""
    _first, last, _n = parquet_store.candle_coverage(interval, token)
    start = (last.date() - timedelta(days=1)) if last else now_ist().date() - timedelta(days=lookback_days_if_empty)
    return backfill(client, token, interval, start)


def ensure_history(client, token: int, interval: str, start: date, archive_raw: bool = False) -> int:
    """Make the archive reach back to `start` and forward to now, fetching only what is missing.

    Safe to re-run and to interrupt: an empty archive is filled from `start`; an archive that starts later than
    `start` gets the older part; the newest part is topped up from the last stored candle."""
    first, last, n = parquet_store.candle_coverage(interval, token)
    if not n or first is None or last is None:
        return backfill(client, token, interval, start, archive_raw=archive_raw)
    total = 0
    if first.date() > start + timedelta(days=7):
        total += backfill(client, token, interval, start, first.date(), archive_raw=archive_raw)
    total += backfill(client, token, interval, last.date() - timedelta(days=1), archive_raw=archive_raw)
    return total


def backfill_options(client, option_rows, interval: str = "minute", days: int = 60, progress=None,
                     failures: list[tuple[str, str]] | None = None) -> dict[str, int]:
    """Backfill candles (with OI) for currently active option contracts.

    Kite serves history only for contracts that still exist in the instrument master, so this must run while
    the contracts are alive; expired strikes are gone for good. `option_rows` is the Universe.options frame.
    Resumable: contracts already stored are only topped up. A contract that fails (e.g. its file stays locked)
    is logged, appended to `failures` as (symbol, error) and skipped, so one bad file never stops the run.
    """
    start = now_ist().date() - timedelta(days=days)
    out: dict[str, int] = {}
    for r in option_rows.itertuples():
        try:
            n = ensure_history(client, int(r.instrument_token), interval, start)
        except Exception as exc:  # noqa: BLE001 - keep going; the next run retries this contract
            log.warning("option_backfill_failed", symbol=r.tradingsymbol, token=int(r.instrument_token), error=str(exc))
            if failures is not None:
                failures.append((r.tradingsymbol, str(exc)))
            if progress:
                progress(r.tradingsymbol, f"FAILED ({exc.__class__.__name__}); re-run to retry")
            continue
        out[r.tradingsymbol] = n
        if progress:
            progress(r.tradingsymbol, n)
    return out


def missing_sessions(interval: str, token: int, sessions: list[date]) -> list[date]:
    """Trading days with no candles stored for the given interval."""
    if not sessions:
        return []
    df = parquet_store.read_candles(interval, token, start=sessions[0], end=datetime.combine(sessions[-1], datetime.max.time(), tzinfo=IST))
    have = set(df["ts"].dt.date.unique()) if not df.empty else set()
    return [d for d in sessions if d not in have]
