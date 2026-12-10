"""Context builder and two-stage signal engine.

Stage 1: strategies' deterministic price-action checks (SetupCandidate or None).
Stage 2: confirmation (MTF alignment, futures, options, breadth, liquidity) -> score -> classification,
         risk checks, option selection. Stage 2 can only downgrade/annotate; it never creates a trade
         when Stage 1 found nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pandas as pd

import numpy as np

from mmm.analytics.candles import MINUTES, completed_only, resample, session_slice
from mmm.timeutil import IST, session_close
from mmm.analytics.levels import (
    CORE_KINDS,
    CORE_TARGET_KINDS,
    FOCUS_ALL_KINDS,
    FOCUS_KINDS,
    FOCUS_TARGET_KINDS,
    FULL_TARGET_KINDS,
    Level,
    merge_levels,
    reference_levels,
    round_levels,
    swing_zones,
)
from mmm.analytics.opening import gap_with_fill, initial_balance, opening_type
from mmm.analytics.pivots import cluster_levels, confluence, cpr, pivot_levels
from mmm.analytics.regime import classify_regime
from mmm.analytics.structure import candle_anatomy, classify_structure, pivot_swings, trend_direction
from mmm.analytics.volatility import atr
from mmm.data.quality import DQ
from mmm.risk.limits import RiskState, check as risk_check
from mmm.settings import get_config
from mmm.signals.model import SetupCandidate, Signal
from mmm.signals.scoring import Components, classify, score
from mmm.strategies import Strategy, StrategyContext, load_strategies


def _ns(ts: datetime | pd.Timestamp) -> np.datetime64:
    """tz-aware timestamp -> naive UTC datetime64[ns] (what pandas stores for tz-aware columns)."""
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize(IST)
    return np.datetime64(t.tz_convert("UTC").tz_localize(None), "ns")


class FrameCache:
    """Resample the whole minute series once; slice completed bars per `as_of` with searchsorted.

    Resampling is anchored at 09:15 and a bar's values depend only on the minutes inside it, so slicing a
    full-series resample at `ts + width <= as_of` is identical to resampling only the past - but ~100x faster
    in a backtest that asks for thousands of decision points.
    """

    def __init__(self, minute_bars: pd.DataFrame, setup_tf: str, context_tf: str, trend_tf: str):
        bars = minute_bars.sort_values("ts").reset_index(drop=True)
        self.minute = bars
        self.minute_ts = bars["ts"].dt.tz_convert(None).to_numpy()
        self.frames: dict[str, pd.DataFrame] = {}
        self.frame_ts: dict[str, np.ndarray] = {}
        for tf in {setup_tf, context_tf, trend_tf}:
            f = resample(bars, tf).reset_index(drop=True)
            self.frames[tf] = f
            self.frame_ts[tf] = f["ts"].dt.tz_convert(None).to_numpy()
        self.daily = resample(bars, "day").reset_index(drop=True)
        self.daily_dates = self.daily["ts"].dt.date.to_numpy()

    def n_minutes_before(self, as_of: datetime) -> int:
        return int(np.searchsorted(self.minute_ts, _ns(as_of), side="left"))

    def completed(self, tf: str, as_of: datetime) -> pd.DataFrame:
        cutoff = _ns(pd.Timestamp(as_of) - pd.Timedelta(minutes=MINUTES[tf]))
        idx = int(np.searchsorted(self.frame_ts[tf], cutoff, side="right"))
        return self.frames[tf].iloc[:idx]

    def daily_before(self, as_of: datetime) -> pd.DataFrame:
        d = as_of.date()
        if as_of < session_close(d):
            return self.daily[self.daily_dates < d]
        return self.daily[self.daily_dates <= d]

    def intraday_today(self, as_of: datetime) -> pd.DataFrame:
        d = as_of.date()
        start = int(np.searchsorted(self.minute_ts, _ns(datetime(d.year, d.month, d.day, tzinfo=IST)), side="left"))
        end = self.n_minutes_before(as_of)
        return self.minute.iloc[start:end]


class LazyExtras(dict):
    """dict whose values are computed on first access (most strategies never look at most extras)."""

    def __init__(self, factories: dict[str, Any]):
        super().__init__()
        self._factories = dict(factories)

    def add(self, key: str, factory: Any) -> None:
        self._factories[key] = factory
        super().pop(key, None)

    def __missing__(self, key: str) -> Any:
        if key not in self._factories:
            raise KeyError(key)
        val = self._factories[key]()
        self[key] = val
        return val

    def get(self, key: str, default: Any = None) -> Any:  # dict.get bypasses __missing__
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key: object) -> bool:
        return super().__contains__(key) or key in self._factories

    def materialize(self) -> dict[str, Any]:
        return {k: self[k] for k in self._factories}


def build_context(minute_bars: pd.DataFrame | None, as_of: datetime, setup_tf: str | None = None,
                  context_tf: str | None = None, trend_tf: str | None = None, cache: FrameCache | None = None,
                  aux: Any = None, level_profile: str | None = None) -> StrategyContext | None:
    """Build a StrategyContext strictly from 1-minute bars with ts < as_of (no look-ahead).

    Pass a FrameCache (built once over the full series) for backtests; `minute_bars` may then be None.
    `aux` (mmm.signals.auxdata.AuxData) adds futures-basis and option-OI state to `ctx.extras` when that data exists.
    `level_profile` ("core" / "full", default from settings) chooses which support/resistance levels exist.
    """
    cfg = get_config().strategies
    setup_tf = setup_tf or cfg.setup_timeframe
    context_tf = context_tf or cfg.context_timeframe
    trend_tf = trend_tf or cfg.trend_timeframe
    if cache is not None:
        if cache.n_minutes_before(as_of) < 400:
            return None
        setup = cache.completed(setup_tf, as_of)
        context = cache.completed(context_tf, as_of)
        trend = cache.completed(trend_tf, as_of)
        daily = cache.daily_before(as_of)
        intraday_today = cache.intraday_today(as_of)
    else:
        assert minute_bars is not None
        past = minute_bars[minute_bars["ts"] < as_of]
        if len(past) < 400:
            return None
        setup = completed_only(resample(past, setup_tf), setup_tf, as_of).reset_index(drop=True)
        context = completed_only(resample(past, context_tf), context_tf, as_of).reset_index(drop=True)
        trend = completed_only(resample(past, trend_tf), trend_tf, as_of).reset_index(drop=True)
        daily = completed_only(resample(past, "day"), "day", as_of)
        intraday_today = session_slice(past, as_of.date())
    if len(setup) < 40 or len(context) < 20:
        return None
    setup = setup.tail(400).reset_index(drop=True)
    context = context.tail(200).reset_index(drop=True)
    trend = trend.tail(120).reset_index(drop=True)
    a_series = atr(setup, 14).dropna()
    a = float(a_series.iloc[-1]) if len(a_series) else float((setup["high"] - setup["low"]).mean())
    c_atr_s = atr(context, 14).dropna()
    c_atr = float(c_atr_s.iloc[-1]) if len(c_atr_s) else float((context["high"] - context["low"]).mean())
    t_atr_s = atr(trend, 14).dropna()
    t_atr = float(t_atr_s.iloc[-1]) if len(t_atr_s) else float((trend["high"] - trend["low"]).mean())
    s_sw = pivot_swings(setup, 3, 3)
    c_sw = pivot_swings(context, 3, 3)
    t_sw = pivot_swings(trend, 2, 2)
    s_struct = classify_structure(setup, s_sw, atr_value=a)
    c_struct = classify_structure(context, c_sw, atr_value=c_atr)
    t_struct = classify_structure(trend, t_sw, atr_value=t_atr) if len(trend) > 10 else c_struct
    regime = classify_regime(context, c_struct)
    today = as_of.date()
    profile = level_profile or cfg.level_profile
    levels: list[Level] = reference_levels(daily, intraday_today, today)
    if profile == "focus":
        levels += pivot_levels(daily)
        levels = [lv for lv in levels if lv.kind in FOCUS_KINDS]
        clusters: list = []
        target_kinds = FOCUS_TARGET_KINDS
    elif profile == "core":
        levels += pivot_levels(daily)
        levels = [lv for lv in levels if lv.kind in CORE_KINDS]
        clusters = []
        target_kinds = CORE_TARGET_KINDS
    else:
        levels += swing_zones(setup, s_sw, len(setup) - 1, tf=setup_tf, atr_value=a)
        levels += swing_zones(context, c_sw, len(context) - 1, tf=context_tf, atr_value=c_atr)
        levels += round_levels(float(setup["close"].iloc[-1]))
        levels += pivot_levels(daily)
        clusters = confluence(levels, a)
        levels += cluster_levels(clusters, float(setup["close"].iloc[-1]))
        target_kinds = FULL_TARGET_KINDS
    extras = LazyExtras({
        "cpr": lambda: cpr(daily), "clusters": lambda: clusters, "gap": lambda: gap_with_fill(intraday_today, daily),
        "open15": lambda: opening_type(intraday_today, 15, as_of), "open30": lambda: opening_type(intraday_today, 30, as_of),
        "ib30": lambda: initial_balance(intraday_today, 30, as_of), "ib60": lambda: initial_balance(intraday_today, 60, as_of),
    })
    ctx = StrategyContext(
        as_of=as_of, today=today, setup=setup, setup_tf=setup_tf, setup_swings=s_sw, setup_structure=s_struct,
        context=context, context_structure=c_struct, trend=trend, trend_structure=t_struct, regime=regime, atr=a,
        levels=levels, daily=daily, intraday_today=intraday_today, anatomy=candle_anatomy(setup.iloc[-80:]), extras=extras,
        target_kinds=target_kinds,
    )
    if aux is not None:
        aux.enrich(ctx)                       # adds yesterday's VWAP and the OI walls where that data exists
    if profile == "focus":
        ctx.levels = merge_levels([lv for lv in ctx.levels if lv.kind in FOCUS_KINDS], cfg.level_merge_points)
        ctx.level_kinds = FOCUS_ALL_KINDS
    return ctx


def stage1(ctx: StrategyContext, strategies: list[Strategy] | None = None, dedupe_candidates: bool = True) -> list[tuple[Strategy, SetupCandidate]]:
    """Run every strategy's Stage-1 check. `dedupe_candidates=False` keeps all (research mode: per-strategy stats)."""
    strategies = strategies or load_strategies(get_config().strategies.enabled)
    out = []
    for s in strategies:
        try:
            cand = s.evaluate(ctx)
        except Exception as exc:  # a broken strategy must never take the engine down
            import structlog

            structlog.get_logger(__name__).error("strategy_error", strategy=s.id, error=str(exc))
            cand = None
        if cand is not None:
            out.append((s, cand))
    return dedupe(out) if dedupe_candidates else out


def dedupe(cands: list[tuple[Strategy, SetupCandidate]]) -> list[tuple[Strategy, SetupCandidate]]:
    """One candidate per direction per decision bar: keep the highest PA score, record the others as evidence.

    Several strategies can describe the same bar (e.g. PA03 sweep and PA05 rejection at the same zone). Emitting
    both would double-count exposure and inflate trade counts, so the winner carries the coincident ids.
    """
    best: dict[str, tuple[Strategy, SetupCandidate]] = {}
    for s, c in cands:
        cur = best.get(c.direction)
        if cur is None or c.pa_score > cur[1].pa_score:
            best[c.direction] = (s, c)
    out = []
    for direction, (s, c) in best.items():
        others = [f"{s2.id} ({c2.trigger_event})" for s2, c2 in cands if c2.direction == direction and s2.id != s.id]
        if others:
            c = c.model_copy(update={"evidence": c.evidence + ["coincident: " + ", ".join(others)]})
        out.append((s, c))
    # opposite-direction candidates on the same bar are a contradiction, not two trades
    if len(out) == 2:
        (s_a, c_a), (s_b, c_b) = out
        note_a = f"opposing setup from {s_b.id} ({c_b.trigger_event}) on the same bar"
        note_b = f"opposing setup from {s_a.id} ({c_a.trigger_event}) on the same bar"
        out = [(s_a, c_a.model_copy(update={"contradictions": c_a.contradictions + [note_a]})),
               (s_b, c_b.model_copy(update={"contradictions": c_b.contradictions + [note_b]}))]
    return out


@dataclass
class Confirmations:
    futures: dict[str, Any] | None = None       # expects 'confirmation_score' in -1..1
    options: dict[str, Any] | None = None       # expects 'confirmation_score' in -1..1
    breadth: dict[str, Any] | None = None       # expects 'score' in -1..1 and 'authoritative'
    liquidity: dict[str, Any] | None = None     # expects 'score' 0..1 and optional 'spread_pct'
    recommended_option: dict[str, Any] | None = None
    option_alternatives: list[dict[str, Any]] | None = None
    data_quality: DQ = DQ.PARTIAL
    premium_risk_per_unit: float | None = None


def mtf_alignment(ctx: StrategyContext, direction: int) -> float:
    votes = [trend_direction(ctx.setup_structure.trend), trend_direction(ctx.context_structure.trend), trend_direction(ctx.trend_structure.trend)]
    weights = [0.25, 0.4, 0.35]
    return float(sum(w * v * direction for w, v in zip(weights, votes)))


def stage2(ctx: StrategyContext, strategy: Strategy, cand: SetupCandidate, conf: Confirmations,
           risk_state: RiskState | None = None, now: datetime | None = None,
           feature_registry: dict[str, Any] | None = None) -> Signal:
    """Confirm, score and risk-check a Stage-1 candidate.

    Release-1 features (gap/opening/CPR/IB, basis, option OI) adjust the score only when the Phase-4 feature study
    marked them PASS (`feature_registry`, default: the state DB). Unvalidated features are listed, never scored.
    """
    d = 1 if cand.direction == "BULLISH" else -1
    now = now or ctx.as_of
    fut = (conf.futures or {}).get("confirmation_score", 0.0) or 0.0
    opt = (conf.options or {}).get("confirmation_score", 0.0) or 0.0
    br = conf.breadth or {}
    breadth_score = (br.get("score", 0.0) or 0.0) * d if br.get("authoritative", False) else 0.0
    liq = (conf.liquidity or {}).get("score", 0.5)
    from mmm.research.features import adjustments as feature_adjustments

    adj = feature_adjustments(ctx, d, feature_registry)
    pa = float(np.clip(cand.pa_score + adj["pa_delta"], 0, 100))
    fut = float(np.clip(fut + adj["futures"], -1, 1))
    opt = float(np.clip(opt + adj["options"], -1, 1))
    comps = Components(pa, mtf_alignment(ctx, d), fut, opt, breadth_score, liq)
    total, parts = score(comps)
    contradictions = list(cand.contradictions) + adj["contradictions"]
    evidence = list(cand.evidence) + adj["evidence"]
    if adj["ignored"]:
        evidence.append("unvalidated features (not scored): " + "; ".join(adj["ignored"]))
    if comps.mtf_alignment < 0:
        contradictions.append("higher timeframes oppose the setup")
    if fut < -0.2:
        contradictions.append("futures volume/OI do not confirm")
    if opt < -0.2:
        contradictions.append("options activity does not confirm")
    if br and not br.get("authoritative", False):
        contradictions.append(f"breadth coverage {br.get('coverage_pct', 0):.0f}% - not authoritative, ignored")
    rc = risk_check(risk_state or RiskState(), d, cand.reward_risk, conf.premium_risk_per_unit,
                    (conf.liquidity or {}).get("spread_pct"), cand.bar_ts, now, conf.data_quality)
    do_not = list(rc.reasons)
    if strategy.status not in ("ACCEPTED_FOR_PAPER_TRADING", "FORWARD_VALIDATED"):
        do_not.append(f"strategy {strategy.id} status {strategy.status}: research-only, not an actionable recommendation")
    if conf.recommended_option is None and conf.options is not None:
        do_not.append("NO SUITABLE OPTION (liquidity/delta/spread filters)")
    status = classify(total, True, rc.ok)
    wp, wp_note = _calibrated_probability(cand.pa_score)
    return Signal(
        created_at=now, direction=cand.direction, strategy_id=strategy.id, regime=ctx.regime.code, timeframe=cand.timeframe,
        trigger_event=cand.trigger_event, entry=cand.entry, entry_zone=cand.entry_zone, stop=cand.stop, target1=cand.target1,
        target2=cand.target2, reward_risk=round(cand.reward_risk, 2), invalidation=cand.invalidation, score=total, status=status,
        win_probability=wp, win_probability_note=wp_note,
        evidence=evidence, contradictions=contradictions, futures_confirmation=conf.futures, options_confirmation=conf.options,
        breadth_confirmation=br or None, liquidity=conf.liquidity, data_quality=conf.data_quality.name,
        recommended_option=conf.recommended_option, option_alternatives=conf.option_alternatives or [],
        expected_spread_pct=(conf.liquidity or {}).get("spread_pct"), suggested_max_risk_rupees=rc.rupee_risk or None,
        suggested_lots=rc.max_lots or None, expiry_conditions=f"{cand.expires_after_bars} x {cand.timeframe} bars or invalidation",
        do_not_execute_reasons=do_not, strategy_status=strategy.status, component_scores=parts,
    )


def _calibrated_probability(pa_score: float) -> tuple[float | None, str]:
    """Out-of-sample calibrated win probability for the price-action score, or None with the reason."""
    try:
        from mmm.backtest import calibration

        cal = calibration.load("pooled")
    except Exception:
        cal = None
    if cal is None:
        return None, "no calibration fitted yet (run `mmm research run` on real archived history)"
    p, note = cal.predict(pa_score)
    return (round(p, 3) if p is not None else None), note


def run_engine(minute_bars: pd.DataFrame, as_of: datetime, conf_builder=None, risk_state: RiskState | None = None,
               strategies: list[Strategy] | None = None) -> tuple[StrategyContext | None, list[Signal]]:
    """Convenience: build context, run both stages. `conf_builder(ctx, cand) -> Confirmations`."""
    ctx = build_context(minute_bars, as_of)
    if ctx is None:
        return None, []
    signals = []
    for strat, cand in stage1(ctx, strategies):
        conf = conf_builder(ctx, cand) if conf_builder else Confirmations()
        signals.append(stage2(ctx, strat, cand, conf, risk_state))
    return ctx, signals
