"""Strategy sweep: live-style combination of trade lists, honest dev/test split, luck threshold, end-to-end smoke."""

from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from mmm.research import sweep
from mmm.timeutil import IST


def _t(sid, day, hh, mm, hold, pnl, score=50.0):
    sig = datetime(day.year, day.month, day.day, hh, mm, tzinfo=IST)
    return {"strategy_id": sid, "signal_ts": sig, "entry_ts": sig + timedelta(minutes=1), "exit_ts": sig + timedelta(minutes=1 + hold),
            "pnl_net": pnl, "pa_score": score, "session": day}


def test_one_at_a_time_mimics_live_selection():
    d = date(2026, 1, 5)
    t = pd.DataFrame([
        _t("A", d, 10, 0, 30, 100, score=60),   # taken
        _t("B", d, 10, 0, 10, -50, score=70),   # same bar, higher score: taken instead of A
        _t("A", d, 10, 5, 10, 10),              # B still open (exit 10:11): skipped
        _t("C", d, 10, 15, 5, 20),              # free again: taken
    ])
    got = sweep.one_at_a_time(t)
    assert list(got["strategy_id"]) == ["B", "C"]


def test_quick_stats_and_luck_bar():
    d = date(2026, 1, 5)
    t = pd.DataFrame([_t("A", d + timedelta(days=i), 10, 0, 5, p) for i, p in enumerate([100, -50, 100, -50])])
    s = sweep.quick_stats(t)
    assert s["n"] == 4 and s["win_rate"] == 0.5 and s["expectancy"] == 25 and s["pf"] == 2 and s["max_dd"] == 50
    assert sweep.bonferroni_t(1) == pytest.approx(1.645, abs=1e-3) and sweep.bonferroni_t(4000) > 3.5


def _history(n_days=200):
    days = [date(2025, 1, 1) + timedelta(days=i) for i in range(n_days)]
    rows = []
    for i, d in enumerate(days):
        rows.append(_t("GOOD", d, 10, 0, 20, 300 if i % 3 else -200, score=55))       # wins 2/3, positive everywhere
        rows.append(_t("BAD", d, 11, 0, 20, -100 if i % 2 else 50, score=60))         # loses
        rows.append(_t("LUCKY", d, 12, 0, 20, 400 if i < 120 else -400, score=50))    # great in dev, fails on test
    return days, pd.DataFrame(rows)


def test_evaluate_ranks_on_dev_and_test_exposes_luck():
    days, trades = _history()
    dev, test = days[:140], days[140:]
    cfg = sweep.SweepConfig(max_combo=2, min_dev_trades_combo=50, min_test_trades=20)
    singles, combos, tried = sweep.evaluate_timeframe(trades, "5minute", dev, test, cfg)
    assert tried == 3 + 3 and {s["label"] for s in singles} == {"GOOD", "BAD", "LUCKY"}
    bar = sweep.bonferroni_t(tried)
    by = {c["label"]: c for c in combos}
    assert "BAD" not in by                                       # unprofitable in development: never ranked
    assert sweep.verdict(by["LUCKY"], bar, cfg) == "FAILED ON TEST"
    assert sweep.verdict(by["GOOD"], bar, cfg).startswith(("STRONG", "PROMISING"))


def test_run_writes_report_and_recommends(tmp_path, monkeypatch):
    days, trades = _history()
    bars = pd.DataFrame({"ts": [pd.Timestamp(datetime(d.year, d.month, d.day, 9, 15), tz=IST) for d in days]})
    monkeypatch.setattr(sweep, "run_backtest", lambda *a, **k: type("R", (), {"trades": trades})())
    cfg = sweep.SweepConfig(timeframes=("5minute",), max_combo=2, min_dev_trades_combo=50, min_test_trades=20, confirm_top=1)
    r = sweep.run(bars, cfg, use_aux=False, echo=lambda *_: None, out_dir=tmp_path)
    names = {p["pick"]: p["label"] for p in r["picks"]}
    # LUCKY is the best development result on its own and in combination, but fails on test: no runner-up is promoted
    assert names == {"best single strategy": "LUCKY", "best combination": "GOOD+LUCKY"}
    assert "no edge found" in r["recommendation"] and "GOOD @" not in r["recommendation"]
    assert r["confirmed"] and (tmp_path / r["paths"][1].split("/")[-1].split("\\")[-1]).exists()
    md = (tmp_path / r["paths"][1].replace("\\", "/").split("/")[-1]).read_text()
    assert "Each strategy alone" in md and "Best combinations" in md


def test_sweep_runs_on_the_real_engine():
    from mmm.demo import demo_minute_bars

    bars = demo_minute_bars(days=45)
    cfg = sweep.SweepConfig(timeframes=("15minute",), max_combo=2, min_dev_trades_single=1, min_dev_trades_combo=1,
                            min_test_trades=1, confirm_top=1)
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        r = sweep.run(bars, cfg, use_aux=False, echo=lambda *_: None, out_dir=Path(d))
    assert r["tried"] >= 0 and "recommendation" in r and r["dev"][2] > r["test"][2]


def test_recommends_a_pick_that_holds_up(tmp_path, monkeypatch):
    days, trades = _history()
    trades = trades[trades["strategy_id"] != "LUCKY"]
    bars = pd.DataFrame({"ts": [pd.Timestamp(datetime(d.year, d.month, d.day, 9, 15), tz=IST) for d in days]})
    monkeypatch.setattr(sweep, "run_backtest", lambda *a, **k: type("R", (), {"trades": trades})())
    cfg = sweep.SweepConfig(timeframes=("5minute",), max_combo=2, min_dev_trades_combo=50, min_test_trades=20, confirm_top=2)
    r = sweep.run(bars, cfg, use_aux=False, echo=lambda *_: None, out_dir=tmp_path)
    assert r["picks"][0]["label"] == "GOOD" and "best single strategy: GOOD @ 5minute" in r["recommendation"]
    assert "forward paper trading" in r["recommendation"]


def test_verdict_needs_development_profit_and_a_real_test_margin():
    cfg = sweep.SweepConfig(min_test_trades=20)
    good_test = {"n": 50, "expectancy": 262.0, "pf": 1.24, "t": 1.0}
    assert sweep.verdict({"dev": {"n": 91, "expectancy": -814.0, "pf": 0.43, "t": -3.0}, "test": good_test}, 4.0, cfg) == "LOST IN DEVELOPMENT"
    assert sweep.verdict({"dev": {"n": 0, "expectancy": None, "pf": None, "t": None}, "test": good_test}, 4.0, cfg) == "NO DEVELOPMENT DATA"
    flat = {"n": 100, "expectancy": 1.0, "pf": 1.0, "t": 0.01}
    assert sweep.verdict({"dev": {"n": 300, "expectancy": 50.0, "pf": 1.1, "t": 1.5}, "test": flat}, 4.0, cfg) == "FAILED ON TEST"


def test_not_enough_data_is_called_out():
    from types import SimpleNamespace

    dev = [date(2025, 1, 1) + timedelta(days=i) for i in range(100)]
    test = [date(2025, 6, 1) + timedelta(days=i) for i in range(40)]
    aux = SimpleNamespace(sessions_with=lambda: {"vwap": set(test[-20:]), "chain": set(dev) | set(test)})
    notes = sweep.coverage_notes(aux, dev, test)
    assert len(notes) == 1 and "VWAP" in notes[0] and "0 of 100 development" in notes[0] and "cannot influence" in notes[0]
    assert "absent" in sweep.coverage_notes(None, dev, test)[0]
    thin_pick = {"pick": "best single strategy", "label": "PA04", "timeframe": "15minute", "verdict": "TOO FEW TEST TRADES",
                 "test": {"n": 12, "win_rate": 0.5, "expectancy": 10.0, "pf": 1.1}}
    assert "NOT ENOUGH DATA to judge PA04 @ 15minute" in sweep.recommend({"picks": [thin_pick]})
