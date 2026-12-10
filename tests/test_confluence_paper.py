"""Confluence forward test: the level rule, confidence tiers, the 15-minute paper trader gate, sizing and journal payload."""

from datetime import datetime, timedelta

import pytest
from test_paper_auto import EXP, Fake, _bundle, _cand, _patch_stage1, _quotes

from mmm.analytics.levels import Level
from mmm.data.state_db import StateDB
from mmm.paper import auto as A
from mmm.signals import confluence_rule as R
from mmm.timeutil import IST

COMBOS = [["OI", "OR", "CPR"], ["OI", "PIVOT"], ["OI", "DAY_HL", "PIVOT"], ["OI", "OR", "DAY_HL"]]


def test_rule_matches_merged_members_and_needs_every_group():
    lv = [Level(25003, "MERGED", "merge", 70, tags=["OI_S", "PIV_P"]), Level(25030, "ORH", "OR15", 60), Level(24990, "SL", "session", 50)]
    near = R.near_levels(lv, 25000, 10)
    assert [r["kind"] for r in near] == ["MERGED", "SL"] and near[0]["members"] == ["OI_S", "PIV_P"]
    kinds = R.kinds_of(near)
    assert R.groups_present(kinds) == ["OI", "DAY_HL", "PIVOT"]
    assert R.matching_combos(kinds, COMBOS) == ["OI + PIVOT", "OI + DAY_HL + PIVOT"]
    assert R.matching_combos({"PIV_P", "SL"}, COMBOS) == []                    # OI is mandatory in every combination
    with pytest.raises(ValueError):
        R.validate_combos([["OI", "VWAPP"]])


def test_confidence_tiers():
    assert R.confidence(["OI", "PIVOT"], 50)[0] == "LOW"
    assert R.confidence(["OI", "PIVOT"], 70)[0] == "MEDIUM"
    assert R.confidence(["OI", "DAY_HL", "PIVOT"], 50)[0] == "MEDIUM"
    tier, why = R.confidence(["OI", "OR", "DAY_HL", "PIVOT"], 65)
    assert tier == "HIGH" and len(why) == 2


@pytest.fixture()
def conf_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MMM_DATA_DIR", str(tmp_path))
    from mmm import settings

    settings.get_secrets.cache_clear()
    pc = settings.get_config().paper
    for k, v in {"setup_timeframe": "15minute", "confluence": COMBOS, "sizing": "confidence", "level_profile": None,
                 "near_points": 10.0, "capital": 100_000, "lots_by_confidence": {"LOW": 1, "MEDIUM": 2, "HIGH": 3}}.items():
        monkeypatch.setattr(pc, k, v)
    yield tmp_path
    settings.get_secrets.cache_clear()


def _patch_levels(monkeypatch, extra):
    """Wrap build_context so the test decides which levels sit near the entry."""
    from mmm.signals import engine

    real = engine.build_context

    def fake(*a, **k):
        ctx = real(*a, **k)
        if ctx is not None:
            ctx.levels = [*extra(ctx), *[lv for lv in ctx.levels if lv.kind not in R.GROUPS["OI"]]]
        return ctx

    monkeypatch.setattr(engine, "build_context", fake)


def test_trader_waits_for_the_15_minute_close_and_skips_without_confluence(conf_env, monkeypatch):
    b = _bundle(minutes=120)
    st = StateDB(conf_env / "s.sqlite")
    fake = Fake(b, _quotes(b), datetime(2026, 11, 13, 11, 10, 15, tzinfo=IST))
    _patch_stage1(monkeypatch, _cand(spot=b.spot, t1_off=500))
    _patch_levels(monkeypatch, lambda ctx: [Level(b.spot + 400, "OI_R", "oi", 70)])           # wall far away
    tr = A.PaperTrader(fake, st)
    tr.step()
    assert st.paper_logs() == []                                                               # 11:10 is not a 15-minute close
    fake.t = datetime(2026, 11, 13, 11, 15, 15, tzinfo=IST)
    tr.step()
    log = st.paper_logs()[0]
    assert tr.position() is None and log["event"] == "SKIP" and "no level confluence" in log["message"]


def test_trader_enters_on_confluence_with_full_journal_record(conf_env, monkeypatch):
    b = _bundle(minutes=120)
    st = StateDB(conf_env / "s.sqlite")
    fake = Fake(b, _quotes(b), datetime(2026, 11, 13, 11, 15, 15, tzinfo=IST))
    _patch_stage1(monkeypatch, _cand(spot=b.spot, t1_off=500))
    _patch_levels(monkeypatch, lambda ctx: [Level(b.spot - 4, "OI_S", "oi", 70), Level(b.spot + 6, "PIV_P", "pivot", 60),
                                            Level(b.spot - 8, "SL", "session", 50)])
    tr = A.PaperTrader(fake, st)
    tr.step()
    pos = tr.position()
    assert pos is not None
    t = tr.journal.get(pos.trade_id)
    p = t["payload"]
    assert p["combos"] == ["OI + PIVOT", "OI + DAY_HL + PIVOT"] and p["groups"] == ["OI", "DAY_HL", "PIVOT"]
    assert p["timeframe"] == "15minute" and p["spot_entry"] == pytest.approx(b.spot) and p["confidence"] in ("MEDIUM", "HIGH")
    sz = p["sizing"]                       # MEDIUM/HIGH suggests 2-3 lots, but the forward test has no evidence yet -> 1 lot
    assert sz["suggested"] >= 2 and sz["lots"] == 1 and pos.lots == 1 and "held at 1 lot" in sz["note"]
    chosen = [s for s in p["strikes"] if s["why"].startswith("CHOSEN")]
    assert len(chosen) == 1 and chosen[0]["tradingsymbol"] == pos.tradingsymbol and str(EXP) == pos.expiry
    assert st.paper_logs()[0]["event"] == "ENTRY" and "confluence OI + PIVOT" in st.paper_logs()[0]["message"]
    # exit records spot and hold time
    fake.t = datetime(2026, 11, 13, 11, 15, 15, tzinfo=IST) + timedelta(minutes=121)
    tr.step()
    t = tr.journal.get(pos.trade_id)
    assert t["exit_reason"] == "TIME" and t["payload"]["hold_minutes"] == pytest.approx(121, abs=1) and "spot_exit" in t["payload"]


def test_scaling_unlocks_only_after_passing_forward_test(conf_env, monkeypatch):
    b = _bundle(minutes=120)
    st = StateDB(conf_env / "s.sqlite")
    tr = A.PaperTrader(Fake(b, _quotes(b), datetime(2026, 11, 13, 11, 15, 15, tzinfo=IST)), st)
    pick = {"lot_size": 75, "lots": 1}
    assert tr._size(pick, 100.0, 100_000, "HIGH")["lots"] == 1
    for k in range(30):                    # 30 closed confluence trades, 60% winners, net positive
        tid = tr.journal.open_trade("PAPER", f"X{k}", "BUY", 75, 100.0, payload={"auto": True, "combos": ["OI + PIVOT"]})
        tr.journal.close_trade(tid, 110.0 if k % 5 < 3 else 95.0, "TIME")
    ev = A.forward_test_status(tr.trades(), tr.cfg)
    assert ev["status"] == "PASSING" and ev["trades"] == 30
    assert tr._size(pick, 100.0, 100_000, "HIGH")["lots"] == 3
    assert tr._size(pick, 100.0, 16_000, "HIGH")["lots"] == 2                                # never beyond the capital


def test_backtest_gate_blocks_trades_without_oi_levels():
    from mmm import demo
    from mmm.backtest.engine import BacktestConfig, run_backtest

    bars = demo.demo_minute_bars(days=25, seed=5)
    plain = run_backtest(bars, BacktestConfig(setup_tf="15minute", level_profile="focus"))
    gated = run_backtest(bars, BacktestConfig(setup_tf="15minute", level_profile="focus", confluence=COMBOS))
    assert gated.trades.empty and (plain.trades.empty or len(plain.trades) > 0)               # demo data has no OI walls
