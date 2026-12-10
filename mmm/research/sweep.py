"""`mmm research sweep`: every PA strategy alone and in combination, at several setup timeframes.

Method (chosen so the winner is not just the luckiest of thousands of tries):

1. Time split. The first `dev_share` of sessions is the DEVELOPMENT period, used for ranking and choosing.
   The rest is the TEST period: never used for any choice, only to check the choice afterwards.
2. One research-mode simulation per timeframe (every strategy independent, its own open trade) gives each
   strategy's full trade list.
3. Combinations of up to `max_combo` strategies are formed from those lists the way the live system trades:
   one position at a time; when several strategies fire on the same bar the highest PA score wins; signals that
   arrive while a position is open are skipped. (Approximation: a strategy whose own research trade was still
   open could not signal again - `confirm_top` re-runs the best combinations through the real engine.)
4. Ranking uses development results only: the t-statistic of net P&L per trade (expectancy relative to its
   noise, so a large sample with a small edge and a small sample with a big edge are compared fairly), with
   minimum trade counts and profit factor > 1.
5. With N configurations tried, the best development t-stat is inflated by luck. The report states the
   Bonferroni bar (one-sided 5% / N) a development result must clear before it counts as more than luck, and
   then shows how each choice did on the untouched TEST period - that column is the honest answer.

P&L is the index-point proxy used throughout research (point value x points - costs - slippage), not option P&L.
"""

from __future__ import annotations

import itertools
import json
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import structlog
from scipy.stats import norm

from mmm.backtest.engine import BacktestConfig, run_backtest
from mmm.backtest.metrics import wilson_lower_one_sided
from mmm.data import paths
from mmm.settings import get_config
from mmm.timeutil import now_ist

log = structlog.get_logger(__name__)

TIMEFRAMES = ["3minute", "5minute", "15minute"]
MIN_TEST_PF = 1.05                       # a test profit factor of 1.00 is break-even, not "held up"


# --- metrics (fast; called thousands of times) ---------------------------------------------------------------------
def quick_stats(t: pd.DataFrame) -> dict[str, Any]:
    """n, win rate (+ one-sided 95% Wilson LB), expectancy, profit factor, total, max drawdown, t-stat, monthly hit."""
    n = len(t)
    if n == 0:
        return {"n": 0, "win_rate": None, "win_lb": None, "expectancy": None, "pf": None, "total": 0.0, "max_dd": 0.0,
                "t": None, "months": 0, "months_pos": None, "trades_per_month": 0.0}
    pnl = t["pnl_net"].to_numpy(dtype=float)
    wins = int((pnl > 0).sum())
    gain, loss = pnl[pnl > 0].sum(), -pnl[pnl < 0].sum()
    eq = np.cumsum(pnl)
    dd = float((np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:] - eq).max())
    sd = pnl.std(ddof=1) if n > 1 else 0.0
    month = pd.to_datetime(t["session"]).dt.to_period("M")
    by_m = pd.Series(pnl, index=month.to_numpy()).groupby(level=0).sum()
    return {"n": n, "win_rate": wins / n, "win_lb": wilson_lower_one_sided(wins, n), "expectancy": float(pnl.mean()),
            "pf": float(gain / loss) if loss > 0 else (float("inf") if gain > 0 else None), "total": float(pnl.sum()),
            "max_dd": dd, "t": float(pnl.mean() / sd * np.sqrt(n)) if sd > 0 else None, "months": len(by_m),
            "months_pos": float((by_m > 0).mean()) if len(by_m) else None, "trades_per_month": n / max(len(by_m), 1)}


def one_at_a_time(trades: pd.DataFrame) -> pd.DataFrame:
    """Live-style selection from independent trade lists: one open position; same-bar ties go to the highest score."""
    if trades.empty:
        return trades
    t = trades.sort_values(["signal_ts", "pa_score"], ascending=[True, False])
    sig, ent, ext = t["signal_ts"].to_numpy(), t["entry_ts"].to_numpy(), t["exit_ts"].to_numpy()
    keep = np.zeros(len(t), dtype=bool)
    busy_until = None
    last_sig = None
    for i in range(len(t)):
        if last_sig is not None and sig[i] == last_sig:
            continue                                  # another strategy already took this bar
        if busy_until is not None and ent[i] < busy_until:
            continue
        keep[i] = True
        busy_until, last_sig = ext[i], sig[i]
    return t[keep]


def bonferroni_t(n_configs: int, alpha: float = 0.05) -> float:
    """The development t-stat a result needs before it beats `n_configs` tries of pure luck (one-sided)."""
    return float(norm.ppf(1 - alpha / max(n_configs, 1)))


# --- the sweep ---------------------------------------------------------------------------------------------------
@dataclass
class SweepConfig:
    timeframes: tuple[str, ...] = tuple(TIMEFRAMES)
    dev_share: float = 0.7
    max_combo: int = 4
    min_dev_trades_single: int = 30      # a strategy needs this many development trades to join combinations
    min_dev_trades_combo: int = 100
    min_test_trades: int = 40
    top_n: int = 10
    confirm_top: int = 3                 # best combinations re-run through the real engine (0 = skip)
    level_profile: str | None = None     # "core" / "full"; None = settings.strategies.level_profile


def split_sessions(bars: pd.DataFrame, dev_share: float) -> tuple[list[date], list[date]]:
    sessions = sorted(bars["ts"].dt.date.unique())
    cut = int(len(sessions) * dev_share)
    return sessions[:cut], sessions[cut:]


def _period(t: pd.DataFrame, days: list[date]) -> pd.DataFrame:
    if t.empty or not days:
        return t.iloc[0:0]
    return t[(t["session"] >= days[0]) & (t["session"] <= days[-1])]


def _row(label: str, tf: str, members: tuple[str, ...], dev: pd.DataFrame, test: pd.DataFrame) -> dict[str, Any]:
    return {"label": label, "timeframe": tf, "members": list(members), "dev": quick_stats(dev), "test": quick_stats(test)}


def evaluate_timeframe(trades: pd.DataFrame, tf: str, dev_days: list[date], test_days: list[date], cfg: SweepConfig,
                       ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Per-strategy rows, ranked combination rows, and how many configurations were tried."""
    singles: list[dict[str, Any]] = []
    by_sid = {sid: g for sid, g in trades.groupby("strategy_id")} if not trades.empty else {}
    for sid in sorted(by_sid):
        g = by_sid[sid]
        singles.append(_row(sid, tf, (sid,), _period(g, dev_days), _period(g, test_days)))
    eligible = [r["members"][0] for r in singles if r["dev"]["n"] >= cfg.min_dev_trades_single]
    combos: list[dict[str, Any]] = []
    tried = 0
    for k in range(1, cfg.max_combo + 1):
        for members in itertools.combinations(eligible, k):
            tried += 1
            sel = one_at_a_time(pd.concat([by_sid[m] for m in members], ignore_index=True)) if k > 1 else by_sid[members[0]]
            dev, test = _period(sel, dev_days), _period(sel, test_days)
            ds = quick_stats(dev)
            if ds["n"] < cfg.min_dev_trades_combo or ds["t"] is None or not ds["pf"] or ds["pf"] <= 1:
                continue
            combos.append({"label": "+".join(members), "timeframe": tf, "members": list(members), "dev": ds, "test": quick_stats(test)})
    combos.sort(key=lambda r: r["dev"]["t"], reverse=True)
    return singles, combos, tried


def verdict(row: dict[str, Any], bar_t: float, cfg: SweepConfig) -> str:
    d, t = row["dev"], row["test"]
    if d["n"] == 0:
        return "NO DEVELOPMENT DATA"
    if (d["expectancy"] or 0) <= 0 or (d["pf"] or 0) <= 1:
        return "LOST IN DEVELOPMENT"           # a later good patch is not a reason to trust it
    if t["n"] < cfg.min_test_trades:
        return "TOO FEW TEST TRADES"
    test_ok = (t["expectancy"] or 0) > 0 and (t["pf"] or 0) > MIN_TEST_PF
    if not test_ok:
        return "FAILED ON TEST"
    if (d["t"] or 0) >= bar_t and (t["t"] or 0) >= 2:
        return "STRONG: worth paper trading"
    return "PROMISING: held up on test, but could still be luck"


def confirm(bars: pd.DataFrame, row: dict[str, Any], dev_days: list[date], test_days: list[date], aux, workers: int,
            profile: str | None = None) -> dict[str, Any]:
    """Re-run a combination through the real engine (production mode: de-duplicated, one open trade)."""
    c = BacktestConfig(setup_tf=row["timeframe"], strategies=row["members"], start=dev_days[0], end=test_days[-1],
                       level_profile=profile)
    res = run_backtest(bars, c, research_mode=False, workers=workers, aux=aux)
    return {"dev": quick_stats(_period(res.trades, dev_days)), "test": quick_stats(_period(res.trades, test_days))}


def run(bars: pd.DataFrame | None = None, cfg: SweepConfig | None = None, workers: int = 1, aux=None, use_aux: bool = True,
        progress=None, echo=print, out_dir: Path | None = None) -> dict[str, Any]:
    from mmm.research.report import load_index_minutes

    cfg = cfg or SweepConfig()
    t0 = time.monotonic()
    bars = load_index_minutes() if bars is None else bars
    if bars.empty:
        raise RuntimeError("no archived NIFTY minute candles; run `mmm data backfill-universe` first")
    if aux is None and use_aux:
        try:
            from mmm.signals.auxdata import AuxData

            aux = AuxData.from_archive(bars)
        except Exception as exc:  # noqa: BLE001 - price-action strategies still run
            log.warning("sweep_aux_unavailable", error=str(exc))
    if aux is not None:
        cov = aux.coverage()
        echo(f"yesterday's VWAP available for {cov.get('vwap_days', 0)} sessions (needs futures minute history); "
             f"option OI for {cov.get('chain_days', 0)}")
    else:
        echo("no futures / option-chain history: yesterday's VWAP and OI walls are absent from this run")
    dev_days, test_days = split_sessions(bars, cfg.dev_share)
    if len(dev_days) < 20 or len(test_days) < 10:
        raise RuntimeError(f"not enough sessions ({len(dev_days)} development / {len(test_days)} test)")
    data_notes = coverage_notes(aux, dev_days, test_days)
    strategies = get_config().strategies.enabled
    profile = cfg.level_profile or get_config().strategies.level_profile
    report: dict[str, Any] = {"generated_at": now_ist().isoformat(), "level_profile": profile, "dev": [str(dev_days[0]), str(dev_days[-1]), len(dev_days)],
                              "test": [str(test_days[0]), str(test_days[-1]), len(test_days)], "config": cfg.__dict__ | {"timeframes": list(cfg.timeframes)},
                              "singles": [], "combos": {}, "tried": 0, "confirmed": []}
    all_combos: list[dict[str, Any]] = []
    for tf in cfg.timeframes:
        echo(f"\n[{tf}, {profile} levels] simulating {len(strategies)} strategies independently over {len(dev_days) + len(test_days)} sessions ...")
        res = run_backtest(bars, BacktestConfig(setup_tf=tf, strategies=strategies, start=dev_days[0], end=test_days[-1], level_profile=profile),
                           research_mode=True, workers=workers, aux=aux, progress=progress)
        singles, combos, tried = evaluate_timeframe(res.trades, tf, dev_days, test_days, cfg)
        report["singles"] += singles
        report["combos"][tf] = combos[: cfg.top_n]
        report["tried"] += tried
        all_combos += combos
        echo(f"[{tf}] {len(res.trades):,} trades; {tried} configurations tried, {len(combos)} profitable in development")
    bar_t = bonferroni_t(report["tried"])
    report["bonferroni_t"] = bar_t
    all_combos.sort(key=lambda r: r["dev"]["t"], reverse=True)
    for r in itertools.chain(report["singles"], *report["combos"].values()):
        r["verdict"] = verdict(r, bar_t, cfg)
    # The two picks are fixed from development results alone, before their test figures are looked at.
    best_single = next((r for r in all_combos if len(r["members"]) == 1), None)
    best_combo = next((r for r in all_combos if len(r["members"]) > 1), None)
    queue = [r for r in (best_single, best_combo) if r is not None]
    queue += [r for r in all_combos if r not in queue][: max(0, cfg.confirm_top - len(queue))]
    confirmed: dict[tuple[str, str], dict[str, Any]] = {}
    if cfg.confirm_top:
        for r in queue:
            echo(f"confirming {r['label']} @ {r['timeframe']} with the full engine ...")
            r2 = dict(r) | confirm(bars, r, dev_days, test_days, aux, workers, profile)
            r2["verdict"] = verdict(r2, bar_t, cfg)
            confirmed[(r["label"], r["timeframe"])] = r2
            report["confirmed"].append(r2)
    report["picks"] = [dict(confirmed.get((r["label"], r["timeframe"]), r), pick=name)
                       for name, r in (("best single strategy", best_single), ("best combination", best_combo)) if r is not None]
    report["data_notes"] = data_notes
    report["thin"] = [{"timeframe": r["timeframe"], "label": r["label"], "dev_n": r["dev"]["n"], "test_n": r["test"]["n"]}
                      for r in report["singles"] if r["dev"]["n"] < cfg.min_dev_trades_single or r["test"]["n"] < cfg.min_test_trades]
    report["recommendation"] = recommend(report)
    report["elapsed_s"] = round(time.monotonic() - t0)
    return _save(report, out_dir)


def coverage_notes(aux, dev_days: list[date], test_days: list[date]) -> list[str]:
    """Which data-dependent levels exist in each period: a level missing from development cannot shape the ranking."""
    if aux is None:
        return ["No futures or option-chain history: yesterday's VWAP and the OI walls are absent from the whole run."]
    out = []
    sw = aux.sessions_with()
    for key, label in (("vwap", "yesterday's VWAP"), ("chain", "option OI walls")):
        dv, tv = sum(d in sw[key] for d in dev_days), sum(d in sw[key] for d in test_days)
        if dv < len(dev_days) * 0.9 or tv < len(test_days) * 0.9:
            out.append(f"{label}: data on {dv} of {len(dev_days)} development and {tv} of {len(test_days)} test sessions - "
                       "on other days strategies trade without it" + (", so it cannot influence the ranking" if dv == 0 else ""))
    return out


def recommend(report: dict[str, Any]) -> str:
    """Judge only the two picks chosen on development data. Choosing among many by their TEST results would turn
    the test period into one more round of selection, so a pick that fails is not replaced by a runner-up."""
    picks = report.get("picks") or []
    if not picks:
        return "No strategy or combination was profitable even in the development period. Nothing to paper-trade."
    parts, good = [], []
    for p in picks:
        t = p["test"]
        perf = (f"test n={t['n']}, win {sweep_pct(t['win_rate'])}, Rs {t['expectancy']:,.0f}/trade, PF {_f(t['pf'], 'x')}"
                if t["n"] else "no test trades")
        parts.append(f"{p['pick']}: {p['label']} @ {p['timeframe']} ({perf}) -> {p['verdict']}")
        if p["verdict"].startswith(("STRONG", "PROMISING")):
            good.append(p)
    thin = [p for p in picks if p["verdict"] in ("TOO FEW TEST TRADES", "NO DEVELOPMENT DATA")]
    if good:
        tail = "Next step: forward paper trading of that configuration only - never real money from a backtest alone."
    elif thin:
        tail = ("NOT ENOUGH DATA to judge " + ", ".join(f"{p['label']} @ {p['timeframe']}" for p in thin) +
                ": collect more trades (forward paper trading or more history) before deciding. Nothing proven yet.")
    else:
        tail = "Neither pick held up on data it had not seen: no edge found. Nothing to paper-trade."
    return " | ".join(parts) + ". " + tail


def sweep_pct(v: float | None) -> str:
    return "-" if v is None else f"{v:.1%}"


# --- output ------------------------------------------------------------------------------------------------------
def _f(v: Any, kind: str = "") -> str:
    if v is None:
        return "-"
    if kind == "pct":
        return f"{v:.1%}"
    if kind == "rs":
        return f"{v:,.0f}"
    if kind == "x":
        return "inf" if v == float("inf") else f"{v:.2f}"
    return str(v)


def table_lines(rows: list[dict[str, Any]], with_tf: bool = False) -> list[str]:
    head = ("| " + ("TF | " if with_tf else "") + "Strategy | dev n | dev win | dev Rs/trade | dev PF | dev t | "
            "test n | test win | test Rs/trade | test PF | test max DD | test months + | verdict |")
    out = [head, "|" + "---|" * (head.count("|") - 1)]
    for r in rows:
        d, t = r["dev"], r["test"]
        out.append("| " + (f"{r['timeframe'].replace('minute', 'm')} | " if with_tf else "") +
                   f"{r['label']} | {d['n']} | {_f(d['win_rate'], 'pct')} | {_f(d['expectancy'], 'rs')} | {_f(d['pf'], 'x')} | {_f(d['t'], 'x')} | "
                   f"{t['n']} | {_f(t['win_rate'], 'pct')} | {_f(t['expectancy'], 'rs')} | {_f(t['pf'], 'x')} | {_f(t['max_dd'], 'rs')} | "
                   f"{_f(t['months_pos'], 'pct')} | {r.get('verdict', '')} |")
    return out


def markdown(r: dict[str, Any]) -> str:
    lines = [f"# Strategy sweep {r['generated_at']} ({r.get('level_profile', 'full')} levels)", "",
             (f"Development {r['dev'][0]} -> {r['dev'][1]} ({r['dev'][2]} sessions): used for ranking. "
              f"Test {r['test'][0]} -> {r['test'][1]} ({r['test'][2]} sessions): untouched until the end."), "",
             (f"{r['tried']} configurations tried; a development t-stat must exceed **{r['bonferroni_t']:.2f}** to beat luck "
              "(Bonferroni, one-sided 5%). P&L: index-point proxy after costs and slippage, one lot."), "",
             f"**Recommendation:** {r['recommendation']}", ""]
    if r.get("data_notes") or r.get("thin"):
        lines += ["## Not enough data", "", *[f"- {n}" for n in r.get("data_notes", [])],
                  *[f"- {x['label']} @ {x['timeframe']}: {x['dev_n']} development / {x['test_n']} test trades" for x in r.get("thin", [])], ""]
    lines += ["## Each strategy alone", ""]
    for tf in r["config"]["timeframes"]:
        rows = [x for x in r["singles"] if x["timeframe"] == tf]
        lines += [f"### {tf}", "", *table_lines(rows), ""]
    lines += ["## Best combinations (ranked on development only)", ""]
    for tf, rows in r["combos"].items():
        lines += [f"### {tf}", "", *(table_lines(rows) if rows else ["No combination was profitable in development."]), ""]
    if r.get("picks"):
        lines += ["## The two picks (chosen on development only, judged on test)", "", *table_lines(r["picks"], with_tf=True), ""]
    if r["confirmed"]:
        lines += ["## Re-run through the full engine", "", *table_lines(r["confirmed"], with_tf=True), ""]
    lines += [("Columns: win = trades with net profit; Rs/trade = average net per trade; PF = profit factor; t = expectancy / its "
               "standard error; months + = share of months with net profit."), ""]
    return "\n".join(lines)


def _save(report: dict[str, Any], out_dir: Path | None) -> dict[str, Any]:
    out_dir = out_dir or (paths.data_dir() / "reports")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = now_ist().strftime("%Y%m%d_%H%M") + f"_{report.get('level_profile', 'full')}"
    j, m = out_dir / f"sweep_{stamp}.json", out_dir / f"sweep_{stamp}.md"
    j.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    m.write_text(markdown(report), encoding="utf-8")
    report["paths"] = [str(j), str(m)]
    log.info("sweep_done", elapsed_s=report["elapsed_s"], paths=report["paths"])
    return report
