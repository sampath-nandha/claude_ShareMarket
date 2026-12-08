"""Capture beyond NIFTY: BANKNIFTY (monthly only), F&O stocks, cash-only index members, depth sampling, gap check."""

from datetime import date

import pandas as pd
import pytest

from mmm.data import instruments as I

TODAY = date(2026, 12, 8)
TOK = iter(range(10_000, 99_999))


def _row(exchange, symbol, name="", itype="EQ", expiry=None, strike=0.0, last_price=0.0, lot=1):
    return {"instrument_token": next(TOK), "exchange_token": 0, "tradingsymbol": symbol, "name": name, "last_price": last_price,
            "expiry": pd.Timestamp(expiry) if expiry else pd.NaT, "strike": strike, "tick_size": 0.05, "lot_size": lot,
            "instrument_type": itype, "segment": "", "exchange": exchange}


def _chain(name, expiries, strikes, lot):
    rows = []
    for e in expiries:
        rows.append(_row("NFO", f"{name}{e:%y%b}FUT".upper(), name, "FUT", e, lot=lot))
        for k in strikes:
            for t in ("CE", "PE"):
                rows.append(_row("NFO", f"{name}{e:%y%m%d}{int(k)}{t}", name, t, e, k, lot=lot))
    return rows


@pytest.fixture()
def master():
    rows = [_row("NSE", "NIFTY 50", itype="EQ", last_price=26000), _row("NSE", "INDIA VIX"), _row("NSE", "NIFTY BANK", last_price=59000),
            _row("NSE", "RELIANCE", last_price=1512), _row("NSE", "PNB", last_price=110), _row("NSE", "HDFCBANK", last_price=1000)]
    rows += _chain("NIFTY", [date(2026, 12, 15), date(2026, 12, 29)], range(25000, 27001, 50), 65)
    # BANKNIFTY: a stray weekly listing plus the monthly expiries; strikes every 100
    rows += _chain("BANKNIFTY", [date(2026, 12, 15), date(2026, 12, 29), date(2027, 1, 26)], range(55000, 63001, 100), 30)
    rows += _chain("RELIANCE", [date(2026, 12, 29), date(2027, 1, 26)], [1400 + 20 * k for k in range(15)], 500)
    return pd.DataFrame(rows)


@pytest.fixture()
def cfg(monkeypatch):
    from mmm.settings import UnderlyingCfg, get_config

    c = get_config()
    monkeypatch.setattr(c.capture, "underlyings", [UnderlyingCfg(name="BANKNIFTY", spot_symbol="NIFTY BANK", strikes_each_side=[15, 15], monthly_only=True)])
    monkeypatch.setattr(c.capture, "stocks", ["RELIANCE"])
    monkeypatch.setattr(c.capture, "stock_strikes_each_side", [8, 4])
    monkeypatch.setattr(c.capture, "nse_index_members", ["NIFTY BANK"])
    monkeypatch.setattr(c.capture, "extra_cash", [])
    return c


def test_strikes_near_counts_listed_strikes():
    opts = pd.DataFrame({"strike": [100.0, 102.5, 105.0, 107.5, 110.0, 115.0, 120.0], "x": range(7)})
    got = sorted(I.strikes_near(opts, 106, 2)["strike"])
    assert got == [102.5, 105.0, 107.5, 110.0, 115.0][:5] or got == [100.0, 102.5, 105.0, 107.5, 110.0]
    assert len(I.strikes_near(opts, 106, 2)) == 5
    assert len(I.strikes_near(opts, 1000, 2)) == 3            # far above: only what exists below


def test_extra_universe_banknifty_stocks_and_cash(master, cfg):
    uni = I.build_universe(master, 26000, TODAY, with_extra=True, spots={"BANKNIFTY": 59040, "RELIANCE": 1511},
                           index_members={"NIFTY BANK": ["HDFCBANK", "PNB", "AUBANK"]})
    ex = uni.extra
    bn = ex.by_name("BANKNIFTY")
    assert bn.expiries == [date(2026, 12, 29), date(2027, 1, 26)]                       # weekly dropped: monthly only
    per = bn.options.groupby(["expiry", "instrument_type"]).size()
    assert (per == 31).all()                                                               # ATM +/- 15 listed strikes
    assert bn.options["strike"].min() == 57500 and bn.options["strike"].max() == 60500
    assert len(bn.futures) == 2 and bn.spot["tradingsymbol"] == "NIFTY BANK"
    rel = ex.by_name("RELIANCE")
    near = rel.options[rel.options["expiry"].dt.date == date(2026, 12, 29)]
    nxt = rel.options[rel.options["expiry"].dt.date == date(2027, 1, 26)]
    assert near["strike"].nunique() == 15 and nxt["strike"].nunique() == 9               # 8 and 4 each side of 1520
    assert list(ex.cash["tradingsymbol"]) == ["PNB"]           # HDFCBANK is a NIFTY constituent already; AUBANK not in master
    toks = uni.all_tokens()
    assert len(toks) == len(set(toks))
    assert set(ex.all_tokens()) <= set(toks)
    assert not (uni.core_tokens() & set(bn.options["instrument_token"]))
    meta = uni.token_map()
    assert meta[int(bn.options.iloc[0]["instrument_token"])]["underlying"] == "BANKNIFTY"


def test_extra_universe_without_price_skips_options(master, cfg):
    m = master.copy()
    m.loc[m["tradingsymbol"] == "RELIANCE", "last_price"] = 0
    ex = I.build_extra_universe(m, {"BANKNIFTY": 59000}, TODAY)
    assert ex.by_name("RELIANCE").options.empty and len(ex.by_name("RELIANCE").futures) == 2
    assert not ex.by_name("BANKNIFTY").options.empty


def test_core_universe_unchanged_without_extra(master, cfg):
    a = I.build_universe(master, 26000, TODAY)
    b = I.build_universe(master, 26000, TODAY, with_extra=True, spots={"BANKNIFTY": 59000})
    assert a.extra is None and a.options.equals(b.options) and a.core_tokens() == b.core_tokens()


def test_depth_is_sampled_for_added_instruments_only(master, cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("MMM_DATA_DIR", str(tmp_path))
    from mmm.data.collector import Collector
    from mmm.data.state_db import StateDB

    monkeypatch.setattr(cfg.capture, "depth_every_s", 10)
    uni = I.build_universe(master, 26000, TODAY, with_extra=True, spots={"BANKNIFTY": 59000, "RELIANCE": 1500})
    col = Collector(uni, StateDB(tmp_path / "s.sqlite"))
    core = next(iter(uni.core_tokens()))
    extra = int(uni.extra.by_name("BANKNIFTY").options.iloc[0]["instrument_token"])
    assert all(col._want_depth(core, now=t) for t in (0, 1, 2))
    assert [col._want_depth(extra, now=t) for t in (100, 105, 110.5, 111)] == [True, False, True, False]


def test_eod_tokens_cover_extra_spots_and_futures(master, cfg):
    from mmm.scheduler import eod_tokens

    uni = I.build_universe(master, 26000, TODAY, with_extra=True, spots={"BANKNIFTY": 59000})
    toks = eod_tokens(uni)
    assert int(uni.extra.by_name("BANKNIFTY").spot["instrument_token"]) in toks
    assert set(uni.extra.by_name("RELIANCE").futures["instrument_token"].astype(int)) <= set(toks)
    assert len(toks) == len(set(toks))


def test_run_verify_includes_extra_instruments(master, cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("MMM_DATA_DIR", str(tmp_path))
    from mmm import settings
    from mmm.data import paths
    from mmm.data.state_db import StateDB
    from mmm.data.verify import run_verify

    settings.get_secrets.cache_clear()
    snap = master.assign(snapshot_date=pd.Timestamp(TODAY), permanent_id="x")
    snap.to_parquet(paths.instruments_dir(TODAY) / "instruments.parquet", index=False)
    out: list[str] = []
    st = StateDB(tmp_path / "s.sqlite")
    st.set_kv("spots", {"BANKNIFTY": 59000, "RELIANCE": 1500})
    core = run_verify(include_extra=False, include_options=False, echo=out.append, state=st)
    full = run_verify(include_extra=True, include_options=True, echo=out.append, state=st)
    assert full["checked"] > core["checked"] + 100 and full["empty"] == full["checked"]          # nothing stored yet
    assert any("Options" in line for line in out)
    settings.get_secrets.cache_clear()


def test_nifty_members_prefer_nse_list(master, cfg, monkeypatch):
    monkeypatch.setattr(cfg.universe, "constituents", ["RELIANCE", "HDFCBANK", "OLDNAME"])
    # no NSE file yet: the configured list, with the stale symbol reported as missing
    a = I.build_universe(master, 26000, TODAY, index_members={})
    assert a.constituents_source == "config" and a.missing_constituents == ["OLDNAME"] and a.constituent_target == 3
    # NSE's list (50 names) wins: PNB is now a member, OLDNAME is gone
    nse50 = ["RELIANCE", "HDFCBANK", "PNB"] + [f"X{i}" for i in range(47)]
    b = I.build_universe(master, 26000, TODAY, with_extra=True, spots={"BANKNIFTY": 59000},
                         index_members={"NIFTY 50": nse50, "NIFTY BANK": ["HDFCBANK", "PNB"]})
    assert b.constituents_source == "nse" and b.constituent_target == 50
    assert set(b.constituents["tradingsymbol"]) == {"RELIANCE", "HDFCBANK", "PNB"}
    assert "PNB" not in set(b.extra.cash["tradingsymbol"])          # already in the core, not captured twice
    # a truncated download is ignored
    c = I.build_universe(master, 26000, TODAY, index_members={"NIFTY 50": ["RELIANCE"]})
    assert c.constituents_source == "config"
