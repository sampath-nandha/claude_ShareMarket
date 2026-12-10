"""`mmm research confluence`: which levels, together with the option OI walls, confirm a trade best.

Option-chain OI exists only since capture started, so this study runs on those sessions alone:

1. One research-mode simulation per timeframe with the "focus" levels (all strategies, each independent).
2. Every trade records the level kinds within `near_points` of its fill (a merged level counts as its members).
3. Groups: OI walls (mandatory) + any combination of VWAP, OR, DAY_HL, PIVOT, CPR. A trade is "confirmed by"
   OI + {groups} when an OI wall AND a level of every listed group were within `near_points` of the entry.
4. For each combination: trades, win rate, net Rs/trade, profit factor, and whether the result has the same sign
   in both halves of the period (a weak but honest consistency check - there is no older data to test on).

The pool counts trades of independently simulated strategies, so overlapping exposure is not netted.
"""

from __future__ import annotations

import itertools
import json
import time
from pathlib import Path
from typing import Any

import pandas as pd
import structlog

from mmm.backtest.engine import BacktestConfig, run_backtest
from mmm.data import paths
from mmm.research.sweep import _f, quick_stats
from mmm.settings import get_config
from mmm.timeutil import now_ist

log = structlog.get_logger(__name__)

GROUPS: dict[str, tuple[str, ...]] = {
    "VWAP": ("PDVWAP",),
    "OR": ("ORH", "ORL"),
    "DAY_HL": ("SH", "SL"),
    "PIVOT": ("PIV_P", "PIV_R1", "PIV_S1"),
    "CPR": ("CPR_TC", "CPR_BC"),
}
OI = ("OI_R", "OI_S")
MIN_TRADES = 30


def tag_groups(trades: pd.DataFrame) -> pd.DataFrame:
    """Add a boolean column per group, `OI`, and `wall_with` (the wall is on the trade's side: a put wall under a long,
    a call wall over a short)."""
    t = trades.copy()
    near = t["levels_near"].fillna("").str.split(",").apply(set)
    t["OI"] = near.apply(lambda s: bool(s & set(OI)))
    for g, kinds in GROUPS.items():
        t[g] = near.apply(lambda s, k=kinds: bool(s & set(k)))
    bull = t["direction"] == "BULLISH"
    t["wall_with"] = (bull & near.apply(lambda s: "OI_S" in s)) | (~bull & near.apply(lambda s: "OI_R" in s))
    return t


def _stats_row(label: str, t: pd.DataFrame, halves: tuple[list, list]) -> dict[str, Any]:
    s = quick_stats(t)
    h1 = quick_stats(t[t["session"].isin(halves[0])])
    h2 = quick_stats(t[t["session"].isin(halves[1])])
    both = h1["n"] > 0 and h2["n"] > 0 and (h1["expectancy"] or 0) > 0 and (h2["expectancy"] or 0) > 0
    s.update({"label": label, "h1": h1["expectancy"], "h2": h2["expectancy"], "both_halves_positive": both,
              "enough": s["n"] >= MIN_TRADES})
    return s


def combinations(t: pd.DataFrame, halves: tuple[list, list]) -> list[dict[str, Any]]:
    """Baselines plus every OI + {groups} combination, best Rs/trade first among those with enough trades."""
    rows = [_stats_row("ALL TRADES (no level filter)", t, halves),
            _stats_row("OI wall near entry", t[t["OI"]], halves),
            _stats_row("OI wall on the trade's side", t[t["wall_with"]], halves),
            _stats_row("no OI wall near entry", t[~t["OI"]], halves)]
    combos = []
    names = list(GROUPS)
    for k in range(1, len(names) + 1):
        for members in itertools.combinations(names, k):
            mask = t["OI"].copy()
            for m in members:
                mask &= t[m]
            combos.append(_stats_row("OI + " + " + ".join(members), t[mask], halves))
    combos.sort(key=lambda r: (r["enough"], r["expectancy"] if r["expectancy"] is not None else -1e9), reverse=True)
    return rows + combos


def verdict(r: dict[str, Any]) -> str:
    if r["n"] == 0:
        return "no trades"
    if not r["enough"]:
        return f"NOT ENOUGH DATA (<{MIN_TRADES} trades)"
    if (r["expectancy"] or 0) > 0 and (r["pf"] or 0) > 1.05 and r["both_halves_positive"]:
        return "positive in both halves - watch"
    if (r["expectancy"] or 0) > 0:
        return "positive overall, not consistent"
    return "loses"


def run(bars: pd.DataFrame | None = None, timeframes: tuple[str, ...] = ("5minute", "15minute"), near_points: float = 10.0,
        workers: int = 1, aux=None, progress=None, echo=print, out_dir: Path | None = None) -> dict[str, Any]:
    from mmm.research.report import load_index_minutes
    from mmm.signals.auxdata import AuxData

    t0 = time.monotonic()
    bars = load_index_minutes() if bars is None else bars
    if bars.empty:
        raise RuntimeError("no archived NIFTY minute candles")
    aux = aux if aux is not None else AuxData.from_archive(bars)
    chain_days = sorted(aux.sessions_with()["chain"]) if aux is not None else []
    bar_days = set(bars["ts"].dt.date.unique())
    days = [d for d in chain_days if d in bar_days]
    if len(days) < 10:
        raise RuntimeError(f"option-chain OI exists on only {len(days)} sessions - not enough to study OI walls yet")
    halves = (days[: len(days) // 2], days[len(days) // 2:])
    report: dict[str, Any] = {"generated_at": now_ist().isoformat(), "sessions": [str(days[0]), str(days[-1]), len(days)],
                              "near_points": near_points, "timeframes": {}, "notes": [
                                  (f"Option OI walls exist on {len(days)} sessions ({days[0]} to {days[-1]}), so the study covers only "
                                   "these. There is no older data to confirm anything on: treat results as leads to watch, not proof."),
                                  "Trades of independently simulated strategies are pooled; overlapping exposure is not netted.",
                                  f"Combinations with fewer than {MIN_TRADES} trades are marked NOT ENOUGH DATA."]}
    for tf in timeframes:
        echo(f"\n[{tf}] simulating {len(get_config().strategies.enabled)} strategies on the {len(days)} sessions with OI data ...")
        res = run_backtest(bars, BacktestConfig(setup_tf=tf, start=days[0], end=days[-1], level_profile="focus",
                                                near_points=near_points, strategies=get_config().strategies.enabled),
                           research_mode=True, workers=workers, aux=aux, progress=progress)
        t = res.trades
        t = t[t["session"].isin(days)] if not t.empty else t
        if t.empty:
            report["timeframes"][tf] = {"rows": [], "by_strategy": []}
            continue
        t = tag_groups(t)
        rows = combinations(t, halves)
        for r in rows:
            r["verdict"] = verdict(r)
        by_strat = [_stats_row(sid, g, halves) | {"timeframe": tf} for sid, g in t[t["wall_with"]].groupby("strategy_id")]
        for r in by_strat:
            r["verdict"] = verdict(r)
        report["timeframes"][tf] = {"rows": rows, "by_strategy": sorted(by_strat, key=lambda r: -(r["expectancy"] or -1e9))}
        echo(f"[{tf}] {len(t):,} trades; {int(t['OI'].sum())} with an OI wall within {near_points:g} points of entry")
    report["recommendation"] = recommend(report)
    report["elapsed_s"] = round(time.monotonic() - t0)
    return _save(report, out_dir)


def recommend(report: dict[str, Any]) -> str:
    best = None
    for tf, block in report["timeframes"].items():
        for r in block["rows"]:
            if r["label"].startswith("OI") and r["verdict"].startswith("positive in both") and (
                    best is None or (r["expectancy"] or 0) > (best[1]["expectancy"] or 0)):
                best = (tf, r)
    n_days = report["sessions"][2]
    if best is None:
        return (f"No OI-wall combination made money consistently with at least {MIN_TRADES} trades on the {n_days} sessions "
                "that have OI data. Not enough evidence for any level confirmation yet.")
    tf, r = best
    return (f"Best lead: {r['label']} @ {tf} - n={r['n']}, win {r['win_rate']:.1%}, Rs {r['expectancy']:,.0f}/trade, "
            f"PF {_f(r['pf'], 'x')}, positive in both halves. Based on only {n_days} sessions: a lead to watch in paper "
            "trading, not a proven confirmation.")


def table_lines(rows: list[dict[str, Any]]) -> list[str]:
    out = ["| Levels near entry | n | win | Rs/trade | PF | 1st half Rs/trade | 2nd half Rs/trade | verdict |", "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        out.append(f"| {r['label']} | {r['n']} | {_f(r['win_rate'], 'pct')} | {_f(r['expectancy'], 'rs')} | {_f(r['pf'], 'x')} | "
                   f"{_f(r['h1'], 'rs')} | {_f(r['h2'], 'rs')} | {r['verdict']} |")
    return out


def markdown(r: dict[str, Any]) -> str:
    lines = [f"# OI wall confluence study {r['generated_at']}", "",
             (f"Sessions with OI data: {r['sessions'][0]} -> {r['sessions'][1]} ({r['sessions'][2]}). "
              f"'Near' = within {r['near_points']:g} index points of the entry. Focus levels, merged within 10 points."), "",
             f"**Recommendation:** {r['recommendation']}", "", "## Limits", "", *[f"- {n}" for n in r["notes"]], ""]
    for tf, block in r["timeframes"].items():
        lines += [f"## {tf}", "", *table_lines(block["rows"]), "", f"### {tf}: by strategy, OI wall on the trade's side", "",
                  *table_lines(block["by_strategy"]), ""]
    return "\n".join(lines)


def _save(report: dict[str, Any], out_dir: Path | None) -> dict[str, Any]:
    out_dir = out_dir or (paths.data_dir() / "reports")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = now_ist().strftime("%Y%m%d_%H%M")
    j, m = out_dir / f"confluence_{stamp}.json", out_dir / f"confluence_{stamp}.md"
    j.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    m.write_text(markdown(report), encoding="utf-8")
    report["paths"] = [str(j), str(m)]
    log.info("confluence_done", elapsed_s=report["elapsed_s"], paths=report["paths"])
    return report
