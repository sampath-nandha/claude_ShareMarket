"""A data file briefly locked by antivirus or a reader must not abort a backfill (Windows WinError 5)."""

import os
from datetime import timedelta

import pandas as pd
import pytest

from mmm.data import parquet_store


def _locked_n_times(monkeypatch, n):
    real, calls = os.replace, {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] <= n:
            raise PermissionError(5, "Access is denied")
        return real(src, dst)

    monkeypatch.setattr(parquet_store.os, "replace", flaky)
    monkeypatch.setattr(parquet_store.time, "sleep", lambda s: None)
    return calls


def test_replace_waits_out_a_brief_lock(tmp_path, monkeypatch):
    tmp, dst = tmp_path / "a.tmp.parquet", tmp_path / "a.parquet"
    tmp.write_text("new")
    dst.write_text("old")
    calls = _locked_n_times(monkeypatch, 3)
    parquet_store.replace_with_retry(tmp, dst)
    assert dst.read_text() == "new" and not tmp.exists() and calls["n"] == 4


def test_replace_gives_up_and_cleans_temp(tmp_path, monkeypatch):
    tmp, dst = tmp_path / "a.tmp.parquet", tmp_path / "a.parquet"
    tmp.write_text("new")
    dst.write_text("old")
    _locked_n_times(monkeypatch, 99)
    with pytest.raises(PermissionError):
        parquet_store.replace_with_retry(tmp, dst, waits=(0.0, 0.0))
    assert dst.read_text() == "old" and not tmp.exists()


def test_option_backfill_skips_a_failed_contract_and_continues(tmp_path, monkeypatch):
    monkeypatch.setenv("MMM_DATA_DIR", str(tmp_path))
    from mmm.data import historical
    from mmm.timeutil import IST, now_ist

    monkeypatch.setattr(historical.time, "sleep", lambda s: None)
    day = pd.Timestamp(now_ist().date() - timedelta(days=3)).tz_localize(IST) + pd.Timedelta(hours=10)

    class Kite:
        def historical(self, token, start, end, interval, oi=True):
            if token == 2:
                raise PermissionError(5, "Access is denied")
            return [{"date": day + pd.Timedelta(minutes=i), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1, "oi": 5}
                    for i in range(3)]

    rows = pd.DataFrame({"instrument_token": [1, 2, 3], "tradingsymbol": ["A", "B", "C"]})
    monkeypatch.setattr(historical, "backfill", _raising_backfill(historical.backfill))
    failed: list = []
    got = historical.backfill_options(Kite(), rows, "minute", 10, failures=failed)
    assert set(got) == {"A", "C"} and got["A"] == 3 and [s for s, _ in failed] == ["B"]
    # re-run: finished contracts are only topped up, not downloaded again from scratch
    again = historical.backfill_options(Kite(), rows, "minute", 10, failures=[])
    assert again["A"] == 3          # the same 3 candles re-merged by the top-up window, nothing older fetched


def _raising_backfill(real):
    """Like a locked file on write: the failure escapes `backfill` (chunk fetch errors are swallowed there)."""
    def wrapped(client, token, *a, **k):
        if token == 2:
            raise PermissionError(5, "Access is denied")
        return real(client, token, *a, **k)
    return wrapped
