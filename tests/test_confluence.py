"""OI wall confluence study: level tags on trades, group combinations, consistency halves, not-enough-data flags."""

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pandas as pd

from mmm.analytics.levels import Level
from mmm.backtest.engine import levels_near
from mmm.research import confluence as C
from mmm.timeutil import IST


def test_levels_near_expands_merged_levels():
    lv = [Level(26000, "MERGED", tags=["CPR_TC", "OI_R"]), Level(26008, "PDVWAP"), Level(26050, "SH")]
    assert levels_near(lv, 26003, 10) == "CPR_TC,OI_R,PDVWAP"
    assert levels_near(lv, 26100, 10) == ""


def _trades(days):
    rows = []
    for i, d in enumerate(days):
        ts = datetime(d.year, d.month, d.day, 10, 0, tzinfo=IST)
        # long at a put wall + CPR: wins; short with the put wall below (wall against): loses; no wall: flat-ish
        rows.append({"strategy_id": "PA06", "direction": "BULLISH", "signal_ts": ts, "entry_ts": ts, "exit_ts": ts,
                     "pnl_net": 500.0 if i % 4 else -300.0, "pa_score": 50, "session": d, "levels_near": "CPR_BC,OI_S"})
        rows.append({"strategy_id": "PA03", "direction": "BEARISH", "signal_ts": ts, "entry_ts": ts, "exit_ts": ts,
                     "pnl_net": -400.0, "pa_score": 50, "session": d, "levels_near": "OI_S,ORL"})
        rows.append({"strategy_id": "PA02", "direction": "BULLISH", "signal_ts": ts, "entry_ts": ts, "exit_ts": ts,
                     "pnl_net": 10.0 if i % 2 else -20.0, "pa_score": 50, "session": d, "levels_near": "PIV_P"})
    return pd.DataFrame(rows)


def test_combinations_rank_and_flag():
    days = [date(2026, 8, 1) + timedelta(days=i) for i in range(60)]
    t = C.tag_groups(_trades(days))
    assert t["wall_with"].sum() == 60 and t["OI"].sum() == 120
    rows = {r["label"]: r for r in C.combinations(t, (days[:30], days[30:]))}
    for r in rows.values():
        r["verdict"] = C.verdict(r)
    assert rows["OI + CPR"]["n"] == 60 and rows["OI + CPR"]["verdict"].startswith("positive in both")
    assert rows["OI + OR"]["verdict"] == "loses"
    assert rows["OI + VWAP"]["n"] == 0 and rows["OI + VWAP"]["verdict"] == "no trades"
    assert rows["OI wall on the trade's side"]["expectancy"] > rows["OI wall near entry"]["expectancy"]


def test_run_reports_and_flags_short_history(tmp_path, monkeypatch):
    days = [date(2026, 8, 1) + timedelta(days=i) for i in range(20)]
    trades = _trades(days)
    bars = pd.DataFrame({"ts": [pd.Timestamp(datetime(d.year, d.month, d.day, 9, 15), tz=IST) for d in days]})
    monkeypatch.setattr(C, "run_backtest", lambda *a, **k: SimpleNamespace(trades=trades))
    aux = SimpleNamespace(sessions_with=lambda: {"chain": set(days), "vwap": set()})
    r = C.run(bars, timeframes=("15minute",), aux=aux, echo=lambda *_: None, out_dir=tmp_path)
    rows = {x["label"]: x for x in r["timeframes"]["15minute"]["rows"]}
    assert rows["OI + CPR"]["verdict"].startswith("NOT ENOUGH DATA")          # 20 trades < 30
    assert "No OI-wall combination" in r["recommendation"] and "20 sessions" in r["notes"][0]
    assert (tmp_path / r["paths"][1].replace("\\", "/").split("/")[-1]).exists()


def test_engine_records_levels_near_on_trades():
    from mmm.backtest.engine import BacktestConfig, run_backtest
    from mmm.demo import demo_minute_bars

    res = run_backtest(demo_minute_bars(days=25), BacktestConfig(setup_tf="15minute", level_profile="focus"), research_mode=True)
    assert "levels_near" in res.trades.columns
