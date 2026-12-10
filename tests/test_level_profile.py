"""Level profiles: "core" keeps only the commonly watched levels; "full" is the original set."""

import itertools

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
    assert {"PDH", "PDL", "PIV_P", "CPR_TC"} <= kinds
    assert not any(k.startswith(("ZONE", "CONF")) or k in ("PIV_R2", "PIV_S3", "OPEN", "ROUND") for k in kinds)
    assert ctx.target_kinds == CORE_TARGET_KINDS and ctx.extras.get("clusters") == []


def test_full_profile_is_the_original_set():
    ctx = _ctx("full")
    kinds = {lv.kind for lv in ctx.levels}
    assert any(k.startswith("ZONE") for k in kinds) and {"PIV_R2", "OPEN", "ROUND"} <= kinds
    assert len(ctx.levels) > len(_ctx("core").levels)


def test_targets_come_from_the_profile_levels():
    from mmm.strategies.base import Strategy

    ctx = _ctx("core")
    entry = ctx.close
    t1, t2 = Strategy.targets_from_levels(ctx, 1, entry, 5.0)
    usable = sorted(lv.price for lv in ctx.levels if lv.kind in CORE_TARGET_KINDS and lv.price >= entry + 5.0)
    assert t1 == (usable[0] if usable else entry + 7.5) and t2 > t1


def _fut_and_spot():
    import pandas as pd

    from mmm.timeutil import IST

    rows_f, rows_s = [], []
    for day, prem in ((pd.Timestamp("2026-12-08", tz=IST), 100.0), (pd.Timestamp("2026-12-09", tz=IST), 80.0)):
        for i, (px, vol) in enumerate([(26000.0, 100), (26100.0, 300)]):
            ts = day + pd.Timedelta(hours=9, minutes=15 + i)
            rows_f.append({"ts": ts, "open": px + prem, "high": px + prem, "low": px + prem, "close": px + prem, "volume": vol, "oi": 1,
                           "expiry": pd.Timestamp("2026-12-29").date()})
            rows_s.append({"ts": ts, "open": px, "high": px, "low": px, "close": px, "volume": 0})
    return pd.DataFrame(rows_f), pd.DataFrame(rows_s)


def test_daily_vwap_is_volume_weighted_and_in_index_points():
    from datetime import date

    from mmm.analytics.levels import daily_vwap_table

    fut, spot = _fut_and_spot()
    t = daily_vwap_table(fut, spot).set_index("session")
    # futures VWAP = (26100*100 + 26200*300) / 400 = 26175; minus the closing premium 100 -> 26075 on the index
    assert t.loc[date(2026, 12, 8), "vwap_fut"] == 26175 and t.loc[date(2026, 12, 8), "vwap"] == 26075
    assert t.loc[date(2026, 12, 9), "vwap"] == 26075


def test_yesterdays_vwap_joins_the_levels_from_the_previous_session_only():
    from datetime import date
    from types import SimpleNamespace

    import pandas as pd

    from mmm.signals.auxdata import AuxData
    from mmm.timeutil import IST

    vw = pd.DataFrame({"session": [date(2026, 12, 8)], "vwap_fut": [26175.0], "premium_close": [100.0], "vwap": [26075.0]})
    aux = AuxData(None, None, vw)
    ctx = SimpleNamespace(as_of=pd.Timestamp("2026-12-09 10:00", tz=IST).to_pydatetime(), close=26050.0, levels=[], extras={},
                          daily=pd.DataFrame({"ts": [pd.Timestamp("2026-12-08", tz=IST)]}))
    aux.enrich(ctx)
    assert [(lv.kind, lv.price) for lv in ctx.levels] == [("PDVWAP", 26075.0)]
    later = SimpleNamespace(**{**ctx.__dict__, "levels": [], "daily": pd.DataFrame({"ts": [pd.Timestamp("2026-12-09", tz=IST)]})})
    aux.enrich(later)
    assert later.levels == []                       # no VWAP for 9 Dec in the table: nothing is guessed
    assert aux.slice(date(2026, 12, 9), date(2026, 12, 9)).coverage()["vwap_days"] == 1


def test_merge_levels_within_ten_points():
    from mmm.analytics.levels import Level, merge_levels

    lv = [Level(26000, "PIV_P", "day", 55), Level(26006, "CPR_TC", "day", 50), Level(26009, "ORH", "OR15", 60),
          Level(26030, "PDVWAP", "day", 65), Level(26100, "OI_R", "options", 70)]
    out = merge_levels(lv, 10)
    assert [(round(x.price, 1), x.kind) for x in out] == [(26005.0, "MERGED"), (26030.0, "PDVWAP"), (26100.0, "OI_R")]
    assert out[0].tags == ["CPR_TC", "ORH", "PIV_P"] and out[0].strength == 80


def test_focus_profile_levels_and_strategy_access():
    from mmm.analytics.levels import FOCUS_ALL_KINDS, Level

    ctx = _ctx("focus")
    kinds = {lv.kind for lv in ctx.levels}
    assert kinds <= FOCUS_ALL_KINDS and not kinds & {"PDH", "PDL", "PDC", "PWH", "PWL", "ROUND", "PIV_R2"}
    prices = sorted(lv.price for lv in ctx.levels)
    assert all(b - a > 0 for a, b in itertools.pairwise(prices))
    # under focus a strategy asking for e.g. previous-day levels gets every focus level instead
    assert ctx.accepts(Level(1, "PIV_R1"), ("PDH", "PDL")) and ctx.accepts(Level(1, "MERGED"), ("ORH",))
    assert not _ctx("core").accepts(Level(1, "PIV_R1"), ("PDH", "PDL"))
