"""Scheduler reliability: de-duplicated alerts, missed-login alert, NSE job, extra chain snapshots, 16:00 repair."""

from datetime import date, datetime

import pandas as pd
import pytest

from mmm import scheduler as S
from mmm.data.state_db import StateDB
from mmm.timeutil import IST


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MMM_DATA_DIR", str(tmp_path))
    from mmm import settings

    settings.get_secrets.cache_clear()
    yield tmp_path
    settings.get_secrets.cache_clear()


def test_notify_dedupes_by_key_and_keeps_history(env):
    S.notify("collector down", key="collector", every_minutes=15)
    S.notify("collector down", key="collector", every_minutes=15)
    S.notify("something else")
    alerts = StateDB().get_kv("alerts")
    assert [a["text"] for a in alerts] == ["collector down", "something else"]


def test_login_missed_alert(env, monkeypatch):
    from mmm.broker import auth

    monkeypatch.setattr(auth, "auth_status", lambda: {"token_valid_today": False})
    monkeypatch.setattr(S, "is_trading_day", lambda d=None: True)
    S.job_login_missed()
    assert "NO KITE LOGIN" in StateDB().get_kv("alerts")[-1]["text"]
    monkeypatch.setattr(auth, "auth_status", lambda: {"token_valid_today": True})
    StateDB().set_kv("alerts", [])
    StateDB().set_kv("alert_last", {})
    S.job_login_missed()
    assert StateDB().get_kv("alerts") == []


def test_job_nse_alerts_only_on_errors(env, monkeypatch):
    from mmm.data import nse

    monkeypatch.setattr(nse, "run", lambda **k: [nse.Result("delivery", date(2026, 12, 8), "NOT_PUBLISHED")])
    S.job_nse()
    assert not StateDB().get_kv("alerts", [])
    monkeypatch.setattr(nse, "run", lambda **k: [nse.Result("participant_oi", date(2026, 12, 8), "ERROR", note="format changed? x")])
    S.job_nse()
    assert "participant_oi" in StateDB().get_kv("alerts")[-1]["text"]


class FakeKite:
    def __init__(self):
        self.quote_calls = []

    def quote(self, keys):
        self.quote_calls.append(len(keys))
        out = {}
        for k in keys:
            if k.endswith("NIFTY BANK"):
                out[k] = {"last_price": 59040.0}
            elif k.endswith(("CE", "PE")):
                out[k] = {"last_price": 100.0, "volume": 10, "oi": 500, "timestamp": datetime(2026, 12, 8, 10, 0),
                          "depth": {"buy": [{"price": 99.5, "quantity": 30}], "sell": [{"price": 100.5, "quantity": 60}]},
                          "ohlc": {"close": 95.0}}
            else:
                out[k] = {"last_price": 1500.0}
        return out


def test_snapshot_extra_chains_writes_partition_and_spots(env, monkeypatch):
    from mmm.data import parquet_store, paths
    from mmm.settings import UnderlyingCfg, get_config
    from tests.test_capture_universe import TODAY, _chain, _row

    c = get_config()
    monkeypatch.setattr(c.capture, "underlyings", [UnderlyingCfg(name="BANKNIFTY", spot_symbol="NIFTY BANK", strikes_each_side=[15, 15], monthly_only=True)])
    monkeypatch.setattr(c.capture, "stocks", [])
    rows = [_row("NSE", "NIFTY BANK")] + _chain("BANKNIFTY", [date(2026, 12, 29), date(2027, 1, 26)], range(55000, 63001, 100), 30)
    pd.DataFrame(rows).assign(snapshot_date=pd.Timestamp(TODAY), permanent_id="x").to_parquet(paths.instruments_dir(TODAY) / "instruments.parquet")
    monkeypatch.setattr(S.time, "sleep", lambda s: None)
    fake = FakeKite()
    n = S.snapshot_extra_chains(client=fake, now=datetime(2026, 12, 8, 10, 0, 5, tzinfo=IST))
    assert n == 124                                         # 2 expiries x 31 strikes x CE/PE
    assert StateDB().get_kv("spots")["BANKNIFTY"] == 59040.0
    df = parquet_store.read_partition("option_chain_x", date(2026, 12, 8))
    assert len(df) == 124 and set(df["underlying"]) == {"BANKNIFTY"} and (df["ask"] > df["bid"]).all()
    assert max(fake.quote_calls) <= 500


def test_eod_runs_repair_after_topup(env, monkeypatch):
    import mmm.data.historical as H
    import mmm.data.verify as V
    from mmm.broker import auth

    calls = []
    monkeypatch.setattr(auth, "get_client", lambda: object())
    monkeypatch.setattr(S, "load_instruments", lambda: pd.DataFrame())
    monkeypatch.setattr(S, "build_universe", lambda *a, **k: type("U", (), {"index": None, "vix": None, "futures": pd.DataFrame({"instrument_token": [7]}),
                                                                           "extra": None})())
    monkeypatch.setattr(H, "incremental_update", lambda client, tok, iv: calls.append(("topup", tok, iv)) or 0)
    monkeypatch.setattr(V, "run_verify", lambda **k: calls.append(("verify", k["repair"])) or {"checked": 3, "ok": 3, "gaps": 0, "empty": 0, "repaired_rows": 0})
    S.job_eod_update()
    assert calls[-1] == ("verify", True) and any(c[0] == "topup" for c in calls)
    assert StateDB().get_kv("last_repair")["checked"] == 3
