"""Instrument master snapshots and NIFTY universe selection.

Instrument tokens can be recycled by the exchange, so the permanent internal id is
`exchange:tradingsymbol:expiry:strike:type` (see `permanent_id`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

import pandas as pd
import structlog

from mmm.data import paths
from mmm.settings import get_config
from mmm.timeutil import now_ist

log = structlog.get_logger(__name__)

INSTRUMENT_COLS = [
    "instrument_token", "exchange_token", "tradingsymbol", "name", "last_price", "expiry", "strike",
    "tick_size", "lot_size", "instrument_type", "segment", "exchange",
]


def permanent_id(row: pd.Series | dict[str, Any]) -> str:
    exp = row.get("expiry")
    exp_s = "" if exp in (None, "", pd.NaT) or pd.isna(exp) else pd.Timestamp(exp).date().isoformat()
    strike = row.get("strike") or 0
    return f"{row['exchange']}:{row['tradingsymbol']}:{exp_s}:{float(strike):g}:{row.get('instrument_type', '')}"


def snapshot_instruments(client, d: date | None = None) -> pd.DataFrame:
    """Download the full instrument master and archive it as today's snapshot."""
    d = d or now_ist().date()
    rows = client.instruments()
    df = pd.DataFrame(rows)
    for c in INSTRUMENT_COLS:
        if c not in df.columns:
            df[c] = None
    df = df[INSTRUMENT_COLS].copy()
    df["expiry"] = pd.to_datetime(df["expiry"], errors="coerce")
    df["permanent_id"] = df.apply(permanent_id, axis=1)
    df["snapshot_date"] = pd.Timestamp(d)
    out = paths.instruments_dir(d) / "instruments.parquet"
    df.to_parquet(out, index=False, compression="zstd")
    log.info("instruments_snapshot", rows=len(df), path=str(out))
    return df


def load_instruments(d: date | None = None) -> pd.DataFrame:
    """Load the latest snapshot on/before d. Empty frame if none exists."""
    base = paths.data_dir() / "instruments"
    if not base.exists():
        return pd.DataFrame(columns=INSTRUMENT_COLS)
    cands = sorted(base.glob("date=*/instruments.parquet"))
    if d is not None:
        cands = [p for p in cands if p.parent.name <= f"date={d.isoformat()}"]
    if not cands:
        return pd.DataFrame(columns=INSTRUMENT_COLS)
    df = pd.read_parquet(cands[-1])
    df["expiry"] = pd.to_datetime(df["expiry"], errors="coerce")
    return df


@dataclass
class UnderlyingSet:
    """One extra underlying (BANKNIFTY or an F&O stock): its spot instrument, futures and the captured option strikes."""

    name: str
    kind: str
    spot: pd.Series | None
    futures: pd.DataFrame
    options: pd.DataFrame
    expiries: list[date]
    ref_price: float | None

    def tokens(self) -> list[int]:
        out = [int(self.spot["instrument_token"])] if self.spot is not None else []
        out += self.futures["instrument_token"].astype(int).tolist()
        return out + self.options["instrument_token"].astype(int).tolist()


@dataclass
class ExtraUniverse:
    """Everything captured beside the NIFTY core. Analytics still read the NIFTY core only."""

    sets: list[UnderlyingSet] = field(default_factory=list)
    cash: pd.DataFrame = field(default_factory=pd.DataFrame)     # cash-only equities (breadth), not already a set's spot

    def by_name(self, name: str) -> UnderlyingSet | None:
        return next((u for u in self.sets if u.name == name), None)

    def spot_and_futures_tokens(self) -> list[int]:
        out: list[int] = []
        for u in self.sets:
            if u.spot is not None:
                out.append(int(u.spot["instrument_token"]))
            out += u.futures["instrument_token"].astype(int).tolist()
        return out

    def cash_tokens(self) -> list[int]:
        return self.cash["instrument_token"].astype(int).tolist() if not self.cash.empty else []

    def option_rows(self) -> pd.DataFrame:
        frames = [u.options.assign(underlying=u.name) for u in self.sets if not u.options.empty]
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def all_tokens(self) -> list[int]:
        return self.spot_and_futures_tokens() + self.cash_tokens() + [t for u in self.sets for t in u.options["instrument_token"].astype(int)]

    def rows(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for u in self.sets:
            if u.spot is not None:
                out.append(dict(u.spot) | {"underlying": u.name})
            for f in (u.futures, u.options):
                if not f.empty:
                    out += [r | {"underlying": u.name} for r in f.to_dict("records")]
        if not self.cash.empty:
            out += self.cash.to_dict("records")
        return out


@dataclass
class Universe:
    index: pd.Series | None
    vix: pd.Series | None
    futures: pd.DataFrame
    options: pd.DataFrame
    constituents: pd.DataFrame
    expiries: list[date]
    atm_strike: float | None
    extra: ExtraUniverse | None = None
    constituent_symbols: list[str] = field(default_factory=list)   # the target NIFTY 50 list (NSE file, else config)
    constituents_source: str = "config"                            # "nse" when taken from NSE's published member list
    missing_constituents: list[str] = field(default_factory=list)  # target symbols not in Kite's instrument master

    @property
    def constituent_target(self) -> int:
        """How many NIFTY 50 members breadth should expect (the list size, not just what Kite matched)."""
        return len(self.constituent_symbols) or len(self.constituents)

    def tokens_by_priority(self) -> list[tuple[int, list[int]]]:
        """[(priority, tokens)] - P1 index/fut, P2 near-ATM options, P3 constituents, P4 wide chain."""
        step = get_config().universe.strike_step
        out: list[tuple[int, list[int]]] = []
        p1 = [int(self.index["instrument_token"])] if self.index is not None else []
        if self.vix is not None:
            p1.append(int(self.vix["instrument_token"]))
        p1 += self.futures["instrument_token"].astype(int).tolist()
        out.append((1, p1))
        if not self.options.empty and self.atm_strike is not None:
            near = self.options[(self.options["strike"] - self.atm_strike).abs() <= 4 * step]
            far = self.options[(self.options["strike"] - self.atm_strike).abs() > 4 * step]
            out.append((2, near["instrument_token"].astype(int).tolist()))
            out.append((3, self.constituents["instrument_token"].astype(int).tolist()))
            out.append((4, far["instrument_token"].astype(int).tolist()))
        else:
            out.append((3, self.constituents["instrument_token"].astype(int).tolist()))
        if self.extra is not None:
            out.append((5, self.extra.spot_and_futures_tokens() + self.extra.cash_tokens()))
            out.append((6, [t for u in self.extra.sets for t in u.options["instrument_token"].astype(int)]))
        return out

    def core_tokens(self) -> set[int]:
        """The NIFTY core (index, VIX, futures, options, constituents): full depth on every tick."""
        out: set[int] = set()
        for p, toks in self.tokens_by_priority():
            if p <= 4:
                out.update(toks)
        return out

    def all_tokens(self) -> list[int]:
        seen: list[int] = []
        for _p, toks in self.tokens_by_priority():
            seen.extend(t for t in toks if t not in seen)
        return seen

    def token_map(self) -> dict[int, dict[str, Any]]:
        frames = [self.futures, self.options, self.constituents]
        rows: list[dict[str, Any]] = []
        for f in frames:
            if not f.empty:
                rows += f.to_dict("records")
        for s in (self.index, self.vix):
            if s is not None:
                rows.append(dict(s))
        extra = self.extra.rows() if self.extra is not None else []
        out = {int(r["instrument_token"]): r for r in extra}
        out.update({int(r["instrument_token"]): r for r in rows})        # the NIFTY core wins on any overlap
        return out


def nifty_members(index_members: dict[str, list[str]] | None) -> tuple[list[str], str]:
    """NIFTY 50 member symbols and where they came from.

    NSE's published list (downloaded with the daily NSE files) follows index changes, renames and demergers; the
    configured list is the fallback until that file exists. A list shorter than 40 names is treated as a bad download.
    """
    published = [s.strip() for s in (index_members or {}).get("NIFTY 50", []) if str(s).strip()]
    if len(set(published)) >= 40:
        return sorted(set(published)), "nse"
    return list(get_config().universe.constituents), "config"


def _stored_members() -> dict[str, list[str]]:
    try:
        from mmm.data.nse import load_index_members
        return load_index_members()
    except Exception as exc:  # noqa: BLE001 - never let a damaged file stop the universe from being built
        log.warning("index_members_unreadable", error=str(exc))
        return {}


def current_nifty_members() -> list[str]:
    """The NIFTY 50 list in force now: the latest NSE file, else the configured list."""
    return nifty_members(_stored_members())[0]


def round_to_step(x: float, step: int) -> float:
    return round(x / step) * step


def build_universe(inst: pd.DataFrame, spot: float | None, today: date | None = None, *, with_extra: bool = False,
                   spots: dict[str, float] | None = None, index_members: dict[str, list[str]] | None = None) -> Universe:
    """Select NIFTY index, VIX, near futures, option strikes around ATM and the constituent basket.

    `with_extra` adds the `capture` section (BANKNIFTY, F&O stocks, extra cash names); `spots` maps an underlying's
    name to its current price for choosing strikes, and `index_members` maps an NSE index to its member symbols.
    """
    cfg = get_config().universe
    today = today or now_ist().date()
    nse = inst[inst["exchange"] == cfg.index_exchange]
    idx = nse[nse["tradingsymbol"] == cfg.index_symbol]
    vix = nse[nse["tradingsymbol"] == cfg.vix_symbol]
    index_row = idx.iloc[0] if not idx.empty else None
    vix_row = vix.iloc[0] if not vix.empty else None

    nfo = inst[(inst["exchange"] == cfg.fno_exchange) & (inst["name"] == cfg.fno_name)].copy()
    nfo = nfo[nfo["expiry"].notna()]
    nfo = nfo[nfo["expiry"].dt.date >= today]

    futs = nfo[nfo["instrument_type"] == "FUT"].sort_values("expiry").head(cfg.futures_contracts)

    opts = nfo[nfo["instrument_type"].isin(["CE", "PE"])].copy()
    expiries = sorted(opts["expiry"].dt.date.unique().tolist())[: cfg.option_expiries]
    opts = opts[opts["expiry"].dt.date.isin(expiries)]

    ref = spot
    if ref is None and index_row is not None and index_row.get("last_price"):
        ref = float(index_row["last_price"])
    atm = round_to_step(ref, cfg.strike_step) if ref else None
    if atm is not None:
        width = cfg.option_strikes_each_side * cfg.strike_step
        opts = opts[(opts["strike"] >= atm - width) & (opts["strike"] <= atm + width)]
    opts = opts.sort_values(["expiry", "strike", "instrument_type"])

    if index_members is None:
        index_members = _stored_members()
    members, source = nifty_members(index_members)
    cons = nse[(nse["tradingsymbol"].isin(members)) & (nse["instrument_type"] == "EQ")]
    missing = sorted(set(members) - set(cons["tradingsymbol"]))
    if missing:
        log.warning("constituents_missing_from_master", symbols=missing, source=source)

    extra = (build_extra_universe(inst, spots or {}, today, index_members=index_members, exclude=set(members))
             if with_extra else None)
    return Universe(
        index=index_row, vix=vix_row, futures=futs, options=opts, constituents=cons, expiries=expiries, atm_strike=atm,
        extra=extra, constituent_symbols=members, constituents_source=source, missing_constituents=missing,
    )


def strikes_near(opts: pd.DataFrame, ref: float, n_each_side: int) -> pd.DataFrame:
    """The listed strikes nearest `ref`: the ATM strike plus `n_each_side` listed strikes above and below.

    Counting listed strikes (not points) works for any strike step - 50/100 for indices, 2.5..100 for stocks."""
    if opts.empty:
        return opts
    strikes = sorted(opts["strike"].astype(float).unique())
    i = min(range(len(strikes)), key=lambda k: abs(strikes[k] - ref))
    keep = set(strikes[max(0, i - n_each_side): i + n_each_side + 1])
    return opts[opts["strike"].astype(float).isin(keep)]


def _monthly(expiries: list[date]) -> list[date]:
    last: dict[tuple[int, int], date] = {}
    for e in expiries:
        k = (e.year, e.month)
        last[k] = max(last.get(k, e), e)
    return sorted(last.values())


def build_extra_universe(inst: pd.DataFrame, spots: dict[str, float], today: date | None = None, *,
                         index_members: dict[str, list[str]] | None = None,
                         exclude: set[str] | None = None) -> ExtraUniverse:
    """Spot, futures and option strikes for every `capture` underlying, plus the cash-only names.

    `exclude` is the NIFTY constituent list already captured in the core (defaults to the configured list).
    """
    gcfg = get_config()
    cfg = gcfg.capture
    today = today or now_ist().date()
    nse = inst[inst["exchange"] == gcfg.universe.index_exchange]
    nfo_all = inst[(inst["exchange"] == gcfg.universe.fno_exchange) & inst["expiry"].notna()]
    nfo_all = nfo_all[nfo_all["expiry"].dt.date >= today]
    sets: list[UnderlyingSet] = []
    for u in cfg.all_underlyings():
        sp = nse[nse["tradingsymbol"] == u.spot]
        if u.kind == "stock":
            sp = sp[sp["instrument_type"] == "EQ"]
        spot_row = sp.iloc[0] if not sp.empty else None
        nfo = nfo_all[nfo_all["name"] == u.name]
        futs = nfo[nfo["instrument_type"] == "FUT"].sort_values("expiry").head(u.futures_contracts)
        opts = nfo[nfo["instrument_type"].isin(["CE", "PE"])]
        exps = sorted(opts["expiry"].dt.date.unique().tolist())
        if u.monthly_only:
            exps = _monthly(exps)
        exps = exps[: len(u.strikes_each_side)]
        ref = spots.get(u.name)
        if ref is None and spot_row is not None and spot_row.get("last_price"):
            ref = float(spot_row["last_price"]) or None
        picked = []
        if ref:
            for e, n in zip(exps, u.strikes_each_side, strict=False):
                picked.append(strikes_near(opts[opts["expiry"].dt.date == e], ref, n))
        elif not opts.empty:
            log.warning("extra_underlying_no_price", underlying=u.name, note="options skipped until a price is known")
        sel = pd.concat(picked, ignore_index=True).sort_values(["expiry", "strike", "instrument_type"]) if picked else opts.iloc[0:0]
        if spot_row is None and futs.empty:
            log.warning("extra_underlying_missing_from_master", underlying=u.name, spot_symbol=u.spot)
            continue
        sets.append(UnderlyingSet(u.name, u.kind, spot_row, futs, sel, exps if ref else [], ref))
    names = set(cfg.extra_cash)
    for idx in cfg.nse_index_members:
        names.update((index_members or {}).get(idx, []))
    names -= {u.spot for u in cfg.all_underlyings()}
    names -= exclude if exclude is not None else set(gcfg.universe.constituents)
    cash = nse[nse["tradingsymbol"].isin(names) & (nse["instrument_type"] == "EQ")]
    return ExtraUniverse(sets, cash.reset_index(drop=True))


def spot_quote_keys() -> dict[str, str]:
    """Underlying name -> Kite quote key of its spot instrument, e.g. BANKNIFTY -> 'NSE:NIFTY BANK'."""
    cfg = get_config()
    return {u.name: f"{cfg.universe.index_exchange}:{u.spot}" for u in cfg.capture.all_underlyings()}


def fetch_spots(client) -> dict[str, float]:
    """Current price of every capture underlying via one Kite LTP call (empty on failure)."""
    keys = spot_quote_keys()
    if not keys:
        return {}
    try:
        res = client.ltp(list(keys.values()))
    except Exception as exc:  # noqa: BLE001 - strikes fall back to the stored prices
        log.warning("spot_ltp_failed", error=str(exc))
        return {}
    return {name: float(res[k]["last_price"]) for name, k in keys.items() if k in res and res[k].get("last_price")}


def quote_key(row: pd.Series | dict[str, Any]) -> str:
    return f"{row['exchange']}:{row['tradingsymbol']}"
