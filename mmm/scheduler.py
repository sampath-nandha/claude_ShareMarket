"""In-process scheduler (APScheduler) that replaces Windows Task Scheduler entries.

Jobs (IST, trading days only):
  07:30, 08:45  login reminder (Windows toast / Telegram)   08:00  instrument snapshot
  09:05  missed-login alert (no capture today without it)
  09:15-15:30 every minute  option-chain REST snapshots: NIFTY, BANKNIFTY and the F&O stocks
  16:00  candle top-up (index, VIX, futures, stocks), then gap check + repair of everything captured
  18:30  NSE daily files (delivery %, participant OI, F&O ban, FII/DII, index members) - also run once at start-up
         to catch up days the PC was off, and by hand with `mmm data nse-daily`
  every 2 min  health check -> alerts               09:15-15:59 every minute at :15 s  paper trading step (no orders)
"""

from __future__ import annotations

import contextlib
import time

import pandas as pd
import structlog
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from mmm.data import parquet_store, paths
from mmm.data.instruments import build_universe, load_instruments, quote_key
from mmm.data.quality import quote_quality
from mmm.data.state_db import StateDB
from mmm.settings import get_config, get_secrets
from mmm.timeutil import IST, is_market_open, is_trading_day, now_ist, to_ist

log = structlog.get_logger(__name__)


def notify(text: str, key: str | None = None, every_minutes: int = 30) -> None:
    """Telegram (if configured) + Windows toast (if available) + log + the Health page's alert list.

    With `key`, the same alert is sent at most once per `every_minutes` (the health check runs every 2 minutes)."""
    try:
        state = StateDB()
        if key:
            last = (state.get_kv("alert_last", {}) or {}).get(key)
            if last and (now_ist() - pd.Timestamp(last).tz_convert(IST)).total_seconds() < every_minutes * 60:
                return
            state.set_kv("alert_last", {**(state.get_kv("alert_last", {}) or {}), key: now_ist().isoformat()})
        alerts = (state.get_kv("alerts", []) or [])[-49:]
        state.set_kv("alerts", [*alerts, {"at": now_ist().isoformat(), "text": text, "key": key}])
    except Exception as exc:  # noqa: BLE001 - alerting must never raise
        log.warning("alert_store_failed", error=str(exc))
    log.info("notify", text=text)
    sec = get_secrets()
    if sec.telegram_bot_token and sec.telegram_chat_id:
        try:
            import httpx

            httpx.post(f"https://api.telegram.org/bot{sec.telegram_bot_token}/sendMessage", data={"chat_id": sec.telegram_chat_id, "text": text}, timeout=10)
        except Exception as exc:
            log.warning("telegram_failed", error=str(exc))
    try:  # optional Windows toast
        from win10toast import ToastNotifier  # type: ignore

        ToastNotifier().show_toast("MoneyMakingMachine", text, duration=10, threaded=True)
    except Exception:
        pass


def job_login_reminder() -> None:
    from mmm.broker.auth import auth_status

    if is_trading_day() and not auth_status()["token_valid_today"]:
        notify("Kite login needed: run `mmm.cmd auth login` before 09:00.")


def job_login_missed() -> None:
    """09:05: without today's login nothing is captured and no paper trade can happen."""
    from mmm.broker.auth import auth_status

    if is_trading_day() and not auth_status()["token_valid_today"]:
        notify("NO KITE LOGIN TODAY: live capture and paper trading are stopped until you run `mmm.cmd auth login`.",
               key="login_missed", every_minutes=60)


def job_instruments() -> None:
    from mmm.broker.auth import get_client
    from mmm.data.instruments import snapshot_instruments

    try:
        snapshot_instruments(get_client())
        StateDB().heartbeat("scheduler", "UP", last_job="instruments")
    except Exception as exc:
        notify(f"Instrument snapshot failed: {exc}")


def snapshot_option_chain() -> int:
    """REST quote() snapshot of the configured chain -> state DB (latest) + Parquet partition (history)."""
    from mmm.broker.auth import get_client

    client = get_client()
    inst = load_instruments()
    if inst.empty:
        raise RuntimeError("no instrument snapshot")
    cfg = get_config().universe
    spot_q = client.ltp([f"{cfg.index_exchange}:{cfg.index_symbol}"])
    spot = list(spot_q.values())[0]["last_price"]
    uni = build_universe(inst, spot)
    if uni.options.empty:
        return 0
    keys = [quote_key(r) for _, r in uni.options.iterrows()]
    quotes = client.quotes(keys)
    state = StateDB()
    prev = {r["tradingsymbol"]: r for r in state.chain()}
    now = now_ist()
    rows = []
    for _, r in uni.options.iterrows():
        q = quotes.get(quote_key(r))
        if not q:
            continue
        depth = q.get("depth") or {}
        bid = (depth.get("buy") or [{}])[0].get("price")
        ask = (depth.get("sell") or [{}])[0].get("price")
        ts = q.get("timestamp")
        ex_ts = to_ist(ts) if ts else None
        p = prev.get(r["tradingsymbol"])
        rows.append({
            "tradingsymbol": r["tradingsymbol"], "instrument_token": int(r["instrument_token"]), "expiry": pd.Timestamp(r["expiry"]).date().isoformat(),
            "strike": float(r["strike"]), "option_type": r["instrument_type"], "last_price": q.get("last_price"), "bid": bid, "ask": ask,
            "volume": q.get("volume"), "oi": q.get("oi"), "prev_oi": (p or {}).get("oi") if p else q.get("oi"), "prev_close": (q.get("ohlc") or {}).get("close"),
            "exchange_ts": ex_ts, "received_ts": now, "quality": quote_quality(ex_ts, now).name,
        })
    state.upsert_chain(rows)
    df = pd.DataFrame(rows)
    df["spot"] = spot
    parquet_store.append_partition("option_chain", now.date(), df)
    state.set_kv("spot", spot)
    state.heartbeat("chain_snapshot", "UP", contracts=len(rows), spot=spot)
    return len(rows)


def job_chain_snapshot() -> None:
    if not is_market_open():
        return
    try:
        snapshot_option_chain()
    except Exception as exc:
        log.warning("chain_snapshot_failed", error=str(exc))
        StateDB().heartbeat("chain_snapshot", "ERROR", error=str(exc))
    try:
        snapshot_extra_chains()
    except Exception as exc:  # noqa: BLE001 - the NIFTY snapshot above is independent
        log.warning("extra_chain_snapshot_failed", error=str(exc))
        StateDB().heartbeat("chain_snapshot_extra", "ERROR", error=str(exc))


def snapshot_extra_chains(client=None, now=None) -> int:
    """One REST quote snapshot of the BANKNIFTY and stock option strikes the collector captures, plus each spot.

    Stored in the `option_chain_x` partition with an `underlying` column; spots go to the state key `spots`."""
    from mmm.data.instruments import build_universe, spot_quote_keys
    from mmm.data.nse import load_index_members

    if client is None:
        from mmm.broker.auth import get_client

        client = get_client()
    state = StateDB()
    inst = load_instruments()
    if inst.empty:
        return 0
    keys = spot_quote_keys()
    spot_q = _quotes_batched(client, list(keys.values()))
    spots = dict(state.get_kv("spots") or {})
    spots.update({n: float(spot_q[k]["last_price"]) for n, k in keys.items() if k in spot_q and spot_q[k].get("last_price")})
    state.set_kv("spots", spots)
    uni = build_universe(inst, None, with_extra=True, spots=spots, index_members=load_index_members())
    opts = uni.extra.option_rows() if uni.extra is not None else pd.DataFrame()
    if opts.empty:
        return 0
    quotes = _quotes_batched(client, [quote_key(r) for _, r in opts.iterrows()])
    now = now or now_ist()
    rows = []
    for _, r in opts.iterrows():
        q = quotes.get(quote_key(r))
        if not q:
            continue
        depth = q.get("depth") or {}
        ts = q.get("timestamp")
        ex_ts = to_ist(ts) if ts else None
        rows.append({
            "underlying": r["underlying"], "tradingsymbol": r["tradingsymbol"], "instrument_token": int(r["instrument_token"]),
            "expiry": pd.Timestamp(r["expiry"]).date().isoformat(), "strike": float(r["strike"]), "option_type": r["instrument_type"],
            "last_price": q.get("last_price"), "bid": (depth.get("buy") or [{}])[0].get("price"),
            "ask": (depth.get("sell") or [{}])[0].get("price"), "bid_qty": (depth.get("buy") or [{}])[0].get("quantity"),
            "ask_qty": (depth.get("sell") or [{}])[0].get("quantity"), "volume": q.get("volume"), "oi": q.get("oi"),
            "oi_day_high": q.get("oi_day_high"), "oi_day_low": q.get("oi_day_low"), "prev_close": (q.get("ohlc") or {}).get("close"),
            "exchange_ts": ex_ts, "received_ts": now, "quality": quote_quality(ex_ts, now).name, "spot": spots.get(r["underlying"]),
        })
    if rows:
        parquet_store.append_partition("option_chain_x", now.date(), pd.DataFrame(rows))
    state.heartbeat("chain_snapshot_extra", "UP", contracts=len(rows), underlyings=int(opts["underlying"].nunique()))
    return len(rows)


def _quotes_batched(client, keys: list[str], batch: int = 500) -> dict:
    """Kite quote() takes up to 500 instruments per call and about 1 call per second."""
    out: dict = {}
    for i in range(0, len(keys), batch):
        if i:
            time.sleep(1.05)
        out.update(client.quote(keys[i:i + batch]) or {})
    return out


def eod_tokens(uni) -> list[int]:
    """Instruments whose candles are topped up at 16:00 on every interval: index, VIX, futures, BANKNIFTY, stocks."""
    toks = ([int(uni.index["instrument_token"])] if uni.index is not None else []) + uni.futures["instrument_token"].astype(int).tolist()
    if uni.vix is not None:
        toks.append(int(uni.vix["instrument_token"]))
    if uni.extra is not None:
        toks += uni.extra.spot_and_futures_tokens()
    return list(dict.fromkeys(toks))


def job_eod_update() -> None:
    """16:00: top up candles, then check and repair every captured instrument (options and cash names included)."""
    from mmm.broker.auth import get_client
    from mmm.data.historical import incremental_update
    from mmm.data.nse import load_index_members
    from mmm.data.verify import run_verify

    state = StateDB()
    try:
        client = get_client()
        uni = build_universe(load_instruments(), None, with_extra=True, spots=state.get_kv("spots") or {},
                             index_members=load_index_members())
        for tok in eod_tokens(uni):
            for iv in get_config().historical.intervals:
                try:
                    incremental_update(client, tok, iv)
                except Exception as exc:  # noqa: BLE001 - one instrument must not stop the rest
                    log.warning("eod_topup_failed", token=tok, interval=iv, error=str(exc))
        if uni.extra is not None and not uni.extra.cash.empty:
            for tok in uni.extra.cash_tokens():
                for iv in ("minute", "day"):
                    try:
                        incremental_update(client, tok, iv)
                    except Exception as exc:  # noqa: BLE001
                        log.warning("eod_topup_failed", token=tok, interval=iv, error=str(exc))
        replay_spool()
        state.heartbeat("scheduler", "UP", last_job="eod_update")
    except Exception as exc:
        notify(f"EOD update failed: {exc}", key="eod_failed")
        return
    try:
        res = run_verify(repair=True, years=get_config().historical.backfill_years_index, echo=lambda m: log.info("eod_verify", msg=m[:500]),
                         state=state, client=client)
        state.set_kv("last_repair", {"at": now_ist().isoformat(), **res})
        state.heartbeat("repair", "UP", **res)
    except Exception as exc:  # noqa: BLE001
        notify(f"Automatic gap repair failed: {exc}. Run `mmm.cmd data verify --repair` by hand.", key="repair_failed")


def job_nse() -> None:
    """NSE daily files; never raises. Alerts once if a dataset fails with an error (not merely 'not published yet')."""
    from mmm.data import nse

    if not get_config().nse.enabled:
        return
    try:
        res = nse.run()
        errs = [r for r in res if r.status == "ERROR"]
        StateDB().heartbeat("nse_daily", "ERROR" if errs else "UP", ok=sum(r.status == "OK" for r in res), errors=len(errs))
        if errs:
            notify(f"NSE daily download: {len(errs)} error(s), e.g. {errs[0].dataset} {errs[0].day}: {errs[0].note[:150]}. "
                   "Retry with `mmm.cmd data nse-daily`.", key="nse_failed", every_minutes=180)
    except Exception as exc:  # noqa: BLE001
        log.error("nse_daily_failed", error=str(exc))
        notify(f"NSE daily download failed: {exc}", key="nse_failed", every_minutes=180)


def replay_spool() -> None:
    for f in sorted(paths.spool_dir().glob("*.parquet")):
        kind = "ticks" if f.name.startswith("ticks") else "depth"
        df = pd.read_parquet(f)
        d = pd.Timestamp(df["received_ts"].iloc[0]).date() if not df.empty else now_ist().date()
        parquet_store.append_partition(kind, d, df)
        f.unlink()
        log.info("spool_replayed", file=f.name)


def job_health() -> None:
    state = StateDB()
    if not is_market_open():
        return
    hb = {h["component"]: h for h in state.heartbeats()}
    col = hb.get("collector")
    if col is None:
        notify("Collector has never reported during market hours.", key="collector", every_minutes=15)
        return
    age = (now_ist() - pd.Timestamp(col["ts"]).tz_convert(IST)).total_seconds()
    last_tick = col["detail"].get("last_tick_at")
    tick_age = (now_ist() - pd.Timestamp(last_tick).tz_convert(IST)).total_seconds() if last_tick else None
    if col["status"] != "UP" or age > 60 or (tick_age is not None and tick_age > 60):
        notify(f"Collector unhealthy: status={col['status']} heartbeat_age={age:.0f}s tick_age={tick_age}", key="collector", every_minutes=15)
    import shutil

    free = shutil.disk_usage(paths.data_dir()).free / 1e9
    if free < 20:
        notify(f"Low disk: {free:.0f} GB free on data drive", key="disk", every_minutes=240)


def job_paper() -> None:
    """Automatic paper trading (simulated, never sends orders): one step per minute at :15 s."""
    from mmm.paper.auto import PaperTrader

    try:
        PaperTrader().step()
    except Exception as exc:  # noqa: BLE001 - a paper-trading error must never stop the scheduler
        log.error("paper_step_failed", error=str(exc))
        with contextlib.suppress(Exception):
            StateDB().paper_log("ERROR", f"paper step failed: {exc}")


def run_scheduler() -> None:
    sched = BackgroundScheduler(timezone=IST)
    trading = {"day_of_week": "mon-fri"}
    sched.add_job(job_login_reminder, CronTrigger(hour=7, minute=30, **trading))
    sched.add_job(job_login_reminder, CronTrigger(hour=8, minute=45, **trading))
    sched.add_job(job_login_missed, CronTrigger(hour=9, minute=5, **trading))
    sched.add_job(job_instruments, CronTrigger(hour=8, minute=0, **trading))
    sched.add_job(job_chain_snapshot, CronTrigger(hour="9-15", minute="*", **trading))
    sched.add_job(job_eod_update, CronTrigger(hour=16, minute=0, **trading))
    sched.add_job(job_health, CronTrigger(minute="*/2"))
    nh, nm = (int(x) for x in get_config().nse.run_at.split(":"))
    sched.add_job(job_nse, CronTrigger(hour=nh, minute=nm, **trading))
    sched.add_job(job_nse, "date", run_date=now_ist() + pd.Timedelta(seconds=90))       # catch up days the PC was off
    sched.add_job(job_paper, CronTrigger(hour="9-15", minute="*", second=15, **trading), max_instances=1, coalesce=True)
    sched.start()
    StateDB().heartbeat("scheduler", "UP", started=now_ist())
    log.info("scheduler_started", jobs=[j.name for j in sched.get_jobs()])
    try:
        while True:
            time.sleep(5)
            if not is_trading_day():
                time.sleep(55)
    except (KeyboardInterrupt, SystemExit):
        sched.shutdown()
        StateDB().heartbeat("scheduler", "STOPPED")
