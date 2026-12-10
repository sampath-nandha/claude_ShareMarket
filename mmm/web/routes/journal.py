"""Trade Journal page: every paper and manual trade with the full record - contract, timing, prices, levels and
confluence, confidence and lots, strike choice, result - plus breakdowns, forward-test evidence, notes and export."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta
from typing import Any

import pandas as pd
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from mmm.paper.journal import Journal
from mmm.settings import get_config
from mmm.signals.confluence_rule import combo_name
from mmm.timeutil import IST, now_ist
from mmm.web.data import clean, state_db

router = APIRouter(prefix="/api/journal")

COLUMNS = ["trade_id", "mode", "result", "session", "underlying", "instrument", "option_type", "strike", "expiry", "strategy",
           "direction", "trigger", "timeframe", "regime", "combos", "groups", "levels", "confidence", "score", "suggested_lots",
           "lots", "lot_size", "qty", "capital_used", "entry_ts", "entry_price", "spot_entry", "exit_ts", "exit_price",
           "spot_exit", "exit_reason", "hold_minutes", "stop", "target1", "target2", "premium_stop", "pnl_gross", "costs",
           "pnl_net", "return_pct", "mfe", "mae", "followed_plan", "tags", "note", "signal_id"]


def _ist(x: Any) -> pd.Timestamp | None:
    if x is None or x == "" or (isinstance(x, float) and pd.isna(x)):
        return None
    t = pd.Timestamp(x)
    return t.tz_localize(IST) if t.tzinfo is None else t.tz_convert(IST)


def flatten(t: dict[str, Any], quotes: dict[int, dict] | None = None) -> dict[str, Any]:
    """One journal row from a stored trade (payload fields lifted to columns)."""
    p = t.get("payload") or {}
    if not p and t.get("payload_json"):
        p = json.loads(t["payload_json"])
    c = p.get("contract") or {}
    sz = p.get("sizing") or {}
    qty = int(t.get("qty") or 0)
    entry = t.get("entry_price")
    lot = c.get("lot_size") or p.get("lot_size")
    closed = t.get("exit_price") is not None
    pnl = t.get("pnl_net")
    capital = (entry or 0) * qty if entry is not None else None
    et, xt = _ist(t.get("entry_ts")), _ist(t.get("exit_ts"))
    row = {
        "trade_id": t["trade_id"], "mode": t.get("mode"),
        "result": "OPEN" if not closed else ("WIN" if (pnl or 0) > 0 else "LOSS" if (pnl or 0) < 0 else "FLAT"),
        "session": str(et.date()) if et is not None else None,
        "underlying": p.get("underlying") or get_config().universe.fno_name, "instrument": t.get("instrument"),
        "option_type": c.get("option_type") or p.get("option_type"), "strike": c.get("strike") or p.get("strike"),
        "expiry": c.get("expiry") or p.get("expiry"), "strategy": p.get("strategy") or (t.get("notes") or "").replace("auto ", ""),
        "direction": p.get("direction") or t.get("direction"), "trigger": p.get("trigger") or (p.get("signal") or {}).get("trigger"),
        "timeframe": p.get("timeframe"), "regime": p.get("regime"),
        "combos": " | ".join(p.get("combos") or []), "groups": ", ".join(p.get("groups") or []),
        "levels": ", ".join(f"{'/'.join(r.get('members') or [r.get('kind')])} {r.get('price'):,.0f}" for r in (p.get("levels_near") or [])),
        "confidence": p.get("confidence"), "score": p.get("score") if p.get("score") is not None else (p.get("signal") or {}).get("score"),
        "suggested_lots": sz.get("suggested"), "lots": c.get("lots") or p.get("lots") or (qty // lot if lot else None),
        "lot_size": lot, "qty": qty, "capital_used": capital,
        "entry_ts": et.isoformat() if et is not None else None, "entry_price": entry, "spot_entry": p.get("spot_entry"),
        "exit_ts": xt.isoformat() if xt is not None else None, "exit_price": t.get("exit_price"), "spot_exit": p.get("spot_exit"),
        "exit_reason": t.get("exit_reason"),
        "hold_minutes": p.get("hold_minutes") if p.get("hold_minutes") is not None else (
            round((xt - et).total_seconds() / 60, 1) if et is not None and xt is not None else None),
        "stop": t.get("stop"), "target1": t.get("target1"), "target2": t.get("target2"), "premium_stop": p.get("premium_stop"),
        "pnl_gross": t.get("pnl_gross"), "costs": t.get("costs"), "pnl_net": pnl,
        "return_pct": (pnl / capital * 100) if closed and pnl is not None and capital else None,
        "mfe": t.get("mfe"), "mae": t.get("mae"), "followed_plan": p.get("followed_plan"), "tags": ", ".join(p.get("tags") or []),
        "note": p.get("note") or "", "signal_id": t.get("signal_id"), "token": c.get("token"),
    }
    if not closed and quotes is not None and c.get("token") in quotes:
        q = quotes[c["token"]]
        mark = q.get("bid") or q.get("last_price")
        row.update(mark=mark, unrealised=(mark - entry) * qty if mark and entry is not None else None)
    return row


def _stats(df: pd.DataFrame) -> dict[str, Any]:
    closed = df[df["result"] != "OPEN"]
    n = len(closed)
    wins = closed[closed["pnl_net"] > 0]["pnl_net"]
    losses = closed[closed["pnl_net"] < 0]["pnl_net"]
    gross_loss = -float(losses.sum())
    return {"trades": len(df), "closed": n, "open": int(len(df) - n), "wins": len(wins), "losses": len(losses),
            "win_rate": float(len(wins) / n) if n else None, "net": float(closed["pnl_net"].sum()) if n else 0.0,
            "avg": float(closed["pnl_net"].mean()) if n else None, "avg_win": float(wins.mean()) if len(wins) else None,
            "avg_loss": float(losses.mean()) if len(losses) else None,
            "profit_factor": (float(wins.sum()) / gross_loss) if gross_loss > 0 else None,
            "best": float(closed["pnl_net"].max()) if n else None, "worst": float(closed["pnl_net"].min()) if n else None,
            "costs": float(closed["costs"].fillna(0).sum()) if n else 0.0,
            "avg_hold": float(closed["hold_minutes"].dropna().mean()) if n and closed["hold_minutes"].notna().any() else None}


def _breakdown(df: pd.DataFrame, key: str, explode_sep: str | None = None) -> list[dict[str, Any]]:
    if df.empty:
        return []
    d = df.copy()
    if explode_sep:
        d[key] = d[key].fillna("").apply(lambda s: [x.strip() for x in s.split(explode_sep) if x.strip()] or ["(none)"])
        d = d.explode(key)
    d[key] = d[key].fillna("(none)").replace("", "(none)")
    out = [{"group": str(k), **_stats(g)} for k, g in d.groupby(key)]
    return sorted(out, key=lambda r: (r["group"] == "(none)", -r["trades"]))


def _rows(mode: str, days: int | None) -> list[dict[str, Any]]:
    db = state_db()
    trades = [Journal._clean(t) for t in db.trades(None if mode == "ALL" else mode)]
    tokens = [int((t.get("payload") or {}).get("contract", {}).get("token")) for t in trades
              if t.get("exit_price") is None and (t.get("payload") or {}).get("contract", {}).get("token")]
    quotes = {int(q["instrument_token"]): q for q in db.quotes(tokens)} if tokens else {}
    rows = [flatten(t, quotes) for t in trades]
    if days:
        since = (now_ist() - timedelta(days=days)).date().isoformat()
        rows = [r for r in rows if (r["session"] or "") >= since]
    return sorted(rows, key=lambda r: r["entry_ts"] or "", reverse=True)


@router.get("")
def journal(mode: str = "ALL", days: int = 0):
    from mmm.paper.auto import PaperTrader, forward_test_status

    rows = _rows(mode, days or None)
    df = pd.DataFrame(rows, columns=[*COLUMNS, "mark", "unrealised"]) if rows else pd.DataFrame(columns=[*COLUMNS, "mark", "unrealised"])
    pc = get_config().paper
    ev = forward_test_status(PaperTrader(state=state_db()).trades(), pc)
    eq = []
    closed = df[df["result"] != "OPEN"].sort_values("exit_ts") if not df.empty else df
    if not closed.empty:
        cum = 0.0
        eq.append({"time": int(pd.Timestamp(closed["entry_ts"].min()).timestamp()) + 19800, "value": 0.0})   # start at Rs 0
        for ts, v in zip(closed["exit_ts"], closed["pnl_net"].fillna(0)):
            cum += float(v)
            t = int(pd.Timestamp(ts).timestamp()) + 19800
            if eq and t <= eq[-1]["time"]:
                t = eq[-1]["time"] + 1
            eq.append({"time": t, "value": round(cum, 2)})
    return clean({
        "rows": rows, "summary": _stats(df) if not df.empty else _stats(pd.DataFrame(columns=COLUMNS)),
        "by": {"combo": _breakdown(df, "combos", " | "), "confidence": _breakdown(df, "confidence"),
               "strategy": _breakdown(df, "strategy"), "exit_reason": _breakdown(df[df["result"] != "OPEN"], "exit_reason"),
               "entry_hour": _breakdown(df.assign(entry_hour=df["entry_ts"].fillna("").str[11:13] + ":00"), "entry_hour")},
        "equity": eq, "evidence": ev,
        "rules": {"timeframe": pc.setup_timeframe, "level_profile": pc.level_profile or get_config().strategies.level_profile,
                  "near_points": pc.near_points, "confluence": [combo_name(c) for c in pc.confluence], "sizing": pc.sizing,
                  "lots_by_confidence": pc.lots_by_confidence, "capital": pc.capital, "max_lots": pc.max_lots,
                  "premium_stop_pct": pc.premium_stop_pct, "max_hold_minutes": pc.max_hold_minutes, "force_exit": pc.force_exit,
                  "entry_window": pc.entry_window, "max_trades_per_day": pc.max_trades_per_day, "max_daily_loss": pc.max_daily_loss},
        "note": "Simulated (PAPER) and self-recorded (MANUAL) trades only - this system never sends orders.",
    })


@router.get("/export.csv")
def export(mode: str = "ALL", days: int = 0):
    rows = _rows(mode, days or None)
    buf = io.StringIO()
    pd.DataFrame(rows, columns=COLUMNS).to_csv(buf, index=False)
    name = f"trade_journal_{now_ist():%Y%m%d}.csv"
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/trade/{trade_id}")
def trade(trade_id: str):
    db = state_db()
    t = Journal(db).get(trade_id)
    if t is None:
        raise HTTPException(404, f"no trade {trade_id}")
    row = flatten(t)
    p = t.get("payload") or {}
    logs = []
    if t.get("mode") == "PAPER" and row["entry_ts"]:
        start = (pd.Timestamp(row["entry_ts"]) - pd.Timedelta(minutes=1)).isoformat()
        end = (pd.Timestamp(row["exit_ts"]) + pd.Timedelta(minutes=1)).isoformat() if row["exit_ts"] else now_ist().isoformat()
        logs = [r for r in db.paper_logs_between(start, end) if r["event"] in ("ENTRY", "MARK", "EXIT", "WARN")]
    return clean({"row": row, "strikes": p.get("strikes") or [], "levels_near": p.get("levels_near") or [],
                  "confidence_why": p.get("confidence_why") or [], "sizing": p.get("sizing") or {},
                  "evidence": p.get("evidence") or (p.get("signal") or {}).get("evidence") or [],
                  "contradictions": (p.get("signal") or {}).get("contradictions") or [], "logs": logs})


class NoteReq(BaseModel):
    note: str = ""
    tags: list[str] = []
    followed_plan: bool | None = None


@router.post("/trade/{trade_id}/note")
def save_note(trade_id: str, req: NoteReq):
    try:
        Journal(state_db()).update_payload(trade_id, note=req.note.strip(), tags=[x.strip() for x in req.tags if x.strip()],
                                           followed_plan=req.followed_plan)
    except KeyError as exc:
        raise HTTPException(404, f"no trade {trade_id}") from exc
    return {"saved": True}


class ManualReq(BaseModel):
    instrument: str                       # e.g. NIFTY24D1924500CE
    option_type: str | None = None        # CE / PE
    strike: float | None = None
    expiry: str | None = None
    direction: str = "BUY"
    lots: int = 1
    lot_size: int | None = None
    entry_price: float
    entry_ts: str | None = None           # ISO or "HH:MM" today; default now
    spot_entry: float | None = None
    stop: float | None = None
    target1: float | None = None
    target2: float | None = None
    strategy: str = ""
    confidence: str | None = None
    note: str = ""


@router.post("/manual")
def manual(req: ManualReq):
    """Record a trade you took yourself (MANUAL). Close it later with the journal's close form."""
    if req.direction not in ("BUY", "SELL"):
        raise HTTPException(400, "direction must be BUY or SELL")
    lot = int(req.lot_size or get_config().risk.nifty_lot_size)
    ts: datetime | None = None
    if req.entry_ts:
        try:
            if len(req.entry_ts) <= 5:
                hh, mm = (int(x) for x in req.entry_ts.split(":"))
                ts = now_ist().replace(hour=hh, minute=mm, second=0, microsecond=0)
            else:
                ts = _ist(req.entry_ts).to_pydatetime()
        except Exception as exc:
            raise HTTPException(400, f"entry time not understood: {req.entry_ts}") from exc
    tid = Journal(state_db()).open_trade(
        "MANUAL", req.instrument.strip().upper(), req.direction, req.lots * lot, float(req.entry_price), stop=req.stop,
        target1=req.target1, target2=req.target2, entry_ts=ts, notes=req.strategy,
        payload={"contract": {"option_type": req.option_type, "strike": req.strike, "expiry": req.expiry, "lots": req.lots, "lot_size": lot},
                 "strategy": req.strategy, "spot_entry": req.spot_entry, "confidence": req.confidence, "note": req.note})
    return {"trade_id": tid}


class CloseReq(BaseModel):
    price: float
    reason: str = "MANUAL"
    exit_ts: str | None = None
    spot_exit: float | None = None


@router.post("/trade/{trade_id}/close")
def close(trade_id: str, req: CloseReq):
    """Close a MANUAL trade (paper trades are closed by the paper trader)."""
    j = Journal(state_db())
    t = j.get(trade_id)
    if t is None:
        raise HTTPException(404, f"no trade {trade_id}")
    if t.get("mode") != "MANUAL":
        raise HTTPException(400, "paper trades are closed by the paper trader")
    ts = None
    if req.exit_ts:
        hh, mm = (int(x) for x in req.exit_ts.split(":")[:2])
        ts = now_ist().replace(hour=hh, minute=mm, second=0, microsecond=0)
    et = _ist(t.get("entry_ts"))
    xt = pd.Timestamp(ts or now_ist())
    hold = round((xt - et).total_seconds() / 60, 1) if et is not None else None
    try:
        out = j.close_trade(trade_id, float(req.price), req.reason, exit_ts=ts,
                            payload_update={"spot_exit": req.spot_exit, "hold_minutes": hold})
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return clean({"pnl_net": out["pnl_net"], "costs": out["costs"]})
