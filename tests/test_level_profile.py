"""Level profiles: "core" keeps only the commonly watched levels; "full" is the original set."""

from mmm.analytics.levels import CORE_KINDS, CORE_TARGET_KINDS
from mmm.demo import demo_minute_bars
from mmm.signals.engine import build_context


def _ctx(profile):
    bars = demo_minute_bars(days=30)
    as_of = bars["ts"].iloc[-120].to_pydatetime()
    return build_context(bars, as_of, level_profile=profile)


def test_core_profile_keeps_only_core_levels():
    ctx = _ctx("core")
    kinds = {lv.kind for lv in ctx.levels}
    assert kinds <= CORE_KINDS
    assert {"PDH", "PDL", "PIV_P", "CPR_TC", "ROUND"} <= kinds
    assert not any(k.startswith(("ZONE", "CONF")) or k in ("PIV_R2", "PIV_S3", "OPEN") for k in kinds)
    assert ctx.target_kinds == CORE_TARGET_KINDS and ctx.extras.get("clusters") == []


def test_full_profile_is_the_original_set():
    ctx = _ctx("full")
    kinds = {lv.kind for lv in ctx.levels}
    assert any(k.startswith("ZONE") for k in kinds) and "PIV_R2" in kinds and "OPEN" in kinds
    assert len(ctx.levels) > len(_ctx("core").levels)


def test_targets_come_from_the_profile_levels():
    from mmm.strategies.base import Strategy

    ctx = _ctx("core")
    entry = ctx.close
    t1, t2 = Strategy.targets_from_levels(ctx, 1, entry, 5.0)
    usable = sorted(lv.price for lv in ctx.levels if lv.kind in CORE_TARGET_KINDS and lv.price >= entry + 5.0)
    assert t1 == (usable[0] if usable else entry + 7.5) and t2 > t1
