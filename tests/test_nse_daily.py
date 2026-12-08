"""NSE daily files: parsers, catch-up ledger, not-yet-published vs error, FII/DII latest-day rule, index members."""

from datetime import date, datetime

import pytest

from mmm.data import nse
from mmm.data.state_db import StateDB
from mmm.timeutil import IST

DELIVERY = """SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER
RELIANCE, EQ, 07-Dec-2026, 1500.00, 1505.00, 1520.00, 1498.00, 1510.00, 1512.30, 1509.12, 1234567, 18634.50, 98765, 654321, 53.00
GOLDBEES, ETF, 07-Dec-2026, 60.00, 60.10, 60.50, 59.90, 60.20, 60.25, 60.21, 1000, 0.60, 50, -, -
"""
PARTICIPANT = """"Participant wise Open Interest (no. of contracts) in Equity Derivatives as on Dec 07, 2026",,,,,
Client Type,Future Index Long,Future Index Short,Future Stock Long,Future Stock Short\t,Option Index Call Long,Total Long Contracts,Total Short Contracts
Client,"1,23,456",98765,2000,3000,4000,10000,11000
DII,1000,2000,3000,4000,5000,6000,7000
FII,50000,60000,70000,80000,90000,100000,110000
Pro,1,2,3,4,5,6,7
TOTAL,9,9,9,9,9,9,9
"""
BAN = "Securities in Ban For Trade Date 08-DEC-2026:\n1,IDEA\n2,RBLBANK\n"
BAN_NIL = "Securities in Ban For Trade Date 09-DEC-2026: NIL\n"
FII = [{"category": "DII **", "date": "07-Dec-2026", "buyValue": "12,345.67", "sellValue": "10,000.00", "netValue": "2,345.67"},
       {"category": "FII/FPI **", "date": "07-Dec-2026", "buyValue": "9,000.00", "sellValue": "11,000.50", "netValue": "-2,000.50"}]
MEMBERS = "Company Name,Industry,Symbol,Series,ISIN Code\nPunjab National Bank,Financial Services,PNB,EQ,INE160A01022\nHDFC Bank Ltd.,Financial Services,HDFCBANK,EQ,INE040A01034\n"


class FakeNSE:
    def __init__(self, files: dict[str, tuple[int, str]], fii=(200, FII)):
        self.files, self.fii, self.calls = files, fii, []

    def text(self, url):
        self.calls.append(url)
        for frag, resp in self.files.items():
            if frag in url:
                return resp
        return 404, ""

    def json(self, url):
        self.calls.append(url)
        return self.fii


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MMM_DATA_DIR", str(tmp_path))
    from mmm import settings

    settings.get_secrets.cache_clear()
    yield StateDB(tmp_path / "s.sqlite")
    settings.get_secrets.cache_clear()


def test_parsers():
    d = nse.parse_delivery(DELIVERY)
    r = d[d["symbol"] == "RELIANCE"].iloc[0]
    assert r["deliv_pct"] == 53.0 and r["volume"] == 1234567 and r["close"] == 1512.3
    assert d[d["symbol"] == "GOLDBEES"]["deliv_pct"].isna().all()
    p = nse.parse_participant_oi(PARTICIPANT)
    assert list(p["client_type"]) == ["CLIENT", "DII", "FII", "PRO", "TOTAL"]
    assert p.loc[p["client_type"] == "CLIENT", "future_index_long"].iloc[0] == 123456 and "future_stock_short" in p.columns
    assert list(nse.parse_fo_ban(BAN)["symbol"]) == ["IDEA", "RBLBANK"] and nse.parse_fo_ban(BAN_NIL).empty
    f = nse.parse_fii_dii(FII)
    assert set(f["category"]) == {"DII", "FII/FPI"} and f["net_cr"].sum() == pytest.approx(345.17) and f["date"].iloc[0] == date(2026, 12, 7)
    assert list(nse.parse_index_members(MEMBERS)["symbol"]) == ["PNB", "HDFCBANK"]
    with pytest.raises(nse.FormatError):
        nse.parse_delivery("A,B\n1,2\n")
    with pytest.raises(nse.FormatError):
        nse.parse_participant_oi("nothing here\n")


def test_run_catch_up_ledger_and_rerun(env):
    now = datetime(2026, 12, 8, 19, 0, tzinfo=IST)
    fake = FakeNSE({"sec_bhavdata_full_07122026": (200, DELIVERY), "fao_participant_oi_07122026": (200, PARTICIPANT),
                    "fo_secban_08122026": (200, BAN), "fo_secban_09122026": (200, BAN_NIL),
                    "sec_bhavdata_full_08122026": (500, "server error"), "fao_participant_oi_08122026": (200, "<!DOCTYPE html><html>"),
                    "ind_niftybanklist": (200, MEMBERS), "ind_nifty50list": (200, MEMBERS)})
    days = [date(2026, 12, 7), date(2026, 12, 8)]
    res = nse.run(days=days, fetch=fake, state=env, now=now)
    by = {(r.dataset, r.day): r for r in res}
    assert by[("delivery", date(2026, 12, 7))].status == "OK" and by[("delivery", date(2026, 12, 7))].rows == 2
    assert by[("delivery", date(2026, 12, 8))].status == "ERROR"
    assert by[("participant_oi", date(2026, 12, 8))].status == "NOT_PUBLISHED"       # NSE served a web page
    assert by[("fo_ban", date(2026, 12, 9))].status == "OK"                           # tomorrow's list, published tonight
    assert by[("fo_ban", date(2026, 12, 7))].status == "NOT_PUBLISHED"
    assert by[("fii_dii", date(2026, 12, 7))].status == "OK"
    assert ("fii_dii", date(2026, 12, 8)) not in by                                   # today's figures can still come later
    assert nse.load("delivery", date(2026, 12, 7))["deliv_pct"].max() == 53.0
    assert nse.load_index_members()["NIFTY BANK"] == ["PNB", "HDFCBANK"]
    # second run: OK days are not fetched again; failed / unpublished ones are retried
    fake.calls.clear()
    nse.run(days=days, fetch=fake, state=env, now=now)
    assert not any("sec_bhavdata_full_07122026" in c for c in fake.calls)
    assert any("sec_bhavdata_full_08122026" in c for c in fake.calls)
    assert not any("ind_nifty" in c for c in fake.calls)                              # members already fetched today
    st = nse.status(env)
    assert st["delivery"]["last_ok"] == "2026-12-07" and "format" not in (st["delivery"]["last_error"] or "")


def test_fii_dii_past_days_marked_unavailable(env):
    now = datetime(2026, 12, 8, 19, 0, tzinfo=IST)
    nse.run(days=[date(2026, 12, 4), date(2026, 12, 7)], datasets=["fii_dii"], fetch=FakeNSE({}), state=env, now=now)
    led = env.get_kv(nse.LEDGER_KEY)["fii_dii"]
    assert led["2026-12-07"]["status"] == "OK" and led["2026-12-04"]["status"] == "UNAVAILABLE"


def test_network_failure_is_recorded_not_raised(env):
    class Boom:
        def text(self, url):
            raise ConnectionError("blocked")

        def json(self, url):
            raise ConnectionError("blocked")

    res = nse.run(days=[date(2026, 12, 7)], fetch=Boom(), state=env, now=datetime(2026, 12, 8, 19, 0, tzinfo=IST))
    assert res and all(r.status in ("ERROR", "UNAVAILABLE") for r in res)
    assert any("blocked" in r.note for r in res)


def test_trading_days_back_skips_weekends():
    got = nse.trading_days_back(3, date(2026, 12, 8))
    assert got == [date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)]
    assert nse.next_trading_day(date(2026, 12, 4)) == date(2026, 12, 7)


def test_fii_dii_unavailable_days_not_repeated_and_status_lines(env):
    now = datetime(2026, 12, 8, 19, 0, tzinfo=IST)
    days = [date(2026, 12, 4), date(2026, 12, 7)]
    first = nse.run(days=days, datasets=["fii_dii"], fetch=FakeNSE({}), state=env, now=now)
    again = nse.run(days=days, datasets=["fii_dii"], fetch=FakeNSE({}), state=env, now=now)
    assert any(r.status == "UNAVAILABLE" for r in first)
    assert not any(r.status == "UNAVAILABLE" for r in again)
    st = nse.status(state=env)
    assert all(v != "UNAVAILABLE" for v in st["fii_dii"]["not_ok"].values())
    line = next(x for x in nse.status_lines(st) if x.startswith("fii_dii"))
    assert "last OK" in line
