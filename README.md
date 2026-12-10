# MoneyMakingMachine — NIFTY 50 Price-Action & Options Intelligence

Zerodha-only, Windows-native (no containers), read-only decision-support system for discretionary NIFTY option
trading. It captures the maximum useful Kite Connect data, analyses price action across timeframes, reconstructs
the option chain with derived IV/Greeks, generates two-stage signals with explicit *do-not-execute* reasons, and
validates every strategy with honest statistics before anything is called actionable.

**It never places, modifies or cancels orders.** The Kite client is an allowlist proxy (`mmm/broker/readonly.py`)
and `tests/test_readonly.py` statically scans the code base for any write endpoint.

## Quick start (Windows 11)

```powershell
git clone https://github.com/sampath-nandha/claude_ShareMarket
cd claude_ShareMarket
.\deploy\windows\install.ps1                            # elevated PowerShell; data goes to C:\ShareMarketData by default
.\.venv\Scripts\mmm auth set-keys                            # API key/secret -> Windows Credential Manager
.\.venv\Scripts\mmm auth login                               # every trading morning (Kite redirect is captured locally)
.\.venv\Scripts\mmm data instruments                         # instrument master snapshot + universe
.\.venv\Scripts\mmm data backfill --years 3                  # NIFTY / VIX / futures candles -> Parquet
.\.venv\Scripts\mmm dashboard                                # http://localhost:8501 (also runs as the ShareMarket-Web service)
```

The dashboard works before any data exists: it falls back to **clearly labelled synthetic demo data** so you can
explore the UI. Demo data is never written to the archive and never used for validation claims.

Any OS for development: `uv venv --python 3.12 && uv pip install -e ".[dev]" && pytest`.

## Architecture (local, native)

```
Kite REST + WebSocket ──► ShareMarket-Collector (WinSW service)  ──► Parquet (ticks, depth, 1m candles)
                          │                                      ──► SQLite state (quotes, chain, signals, journal, health)
                          └─ ZeroMQ tick bus (127.0.0.1:5557) ──► ShareMarket-Web (FastAPI, WebSocket push to the browser)
                          ShareMarket-Scheduler (WinSW service)  ──► Parquet option_chain snapshots, EOD update (16:00)
Browser (Lightweight Charts + AG Grid) ◄── REST (DuckDB over Parquet + SQLite) + one WebSocket for live ticks
```

Live path: each tick is published by the collector the moment it is normalised and pushed to every open browser
tab; the forming candle, option-chain cells and header update in place (typically 10-50 ms tick-to-screen on the
same PC). Analytics (structure, levels, signals) refresh at each minute close. If the tick bus is unavailable the
web service falls back to polling the state DB every 500 ms.

| Layer | Module |
|---|---|
| Read-only broker, auth, API registry | `mmm/broker/` |
| Instruments, backfill, ticks, collector, DQ | `mmm/data/` |
| Candles, volatility, swings/structure, levels, regime, futures, breadth | `mmm/analytics/` |
| Options: BS pricing/IV/Greeks, chain analytics, selector, payoff | `mmm/analytics/options/` |
| Strategies PA01–PA14 (deterministic, versioned) | `mmm/strategies/` |
| Two-stage signal engine + scoring | `mmm/signals/` |
| Costs (Zerodha NFO) + risk limits | `mmm/risk/` |
| Event-driven backtest, Wilson/bootstrap stats, walk-forward | `mmm/backtest/` |
| Paper / manual journal | `mmm/paper/` |
| Web UI (FastAPI + WebSocket, 12 pages) | `mmm/web/` |
| Windows services & install | `deploy/windows/` |

## Web UI pages (http://localhost:8501)
Market Overview · **Market Condition** (bullish / bearish / sideways gauges: intraday, 60-minute, daily) · **Pre-Market & Opening** (pivots, CPR, confluence clusters, gap, opening type, initial balance,
pre-open auction) · Price Action · **Futures & Basis** (premium vs fair value, z-score, divergence) · **Options
Intelligence** (live chain, OI structure, **OI flow**: wall migration, defended/unwinding walls, near-ATM PCR trend,
OI-change heatmaps; IV smile/term structure, Greeks, ranked contracts, payoff builder, theta planner) · Breadth ·
Live Signals · Risk & Journal · Backtesting · **Research & Validation** · Market Replay · System Health.

## Release 1 (implemented)
See `docs/Release1_Plan.md`. Phase 1 levels & opening (PA11 opening drive, PA12 opening trap), Phase 2 spot-futures
parity (PA13 basis divergence; `mmm data probe-continuous` / `backfill-futures-continuous`), Phase 3 option OI flow
(PA14 OI wall; walls are levels for PA03/PA05), Phase 4 feature study (`mmm research features`, also run by
`mmm research run`): only features that PASS out-of-sample change a signal's score.

## Honesty rules baked in
* Every signal carries `do_not_execute_reasons`; strategies start as `EXPERIMENTAL` and are labelled research-only.
* Acceptance = ≥200 out-of-sample trades, 95% lower bound of win rate > 51% (Wilson and session-block bootstrap),
  positive expectancy after costs, profit factor > 1 — then forward paper trading before `FORWARD_VALIDATED`.
* Backtest fills: next-bar open ± slippage; stop assumed first when stop and target touch in the same bar.
* IV/Greeks/PCR/max-pain/basis/breadth are DERIVED and labelled so; index packets never get fabricated volume/OI.
* Break-even trades stay in the win-rate denominator. Nothing is removed by hand.

## Automatic paper trading (simulated - no orders)
The scheduler service runs `mmm/paper/auto.py` every minute in market hours. At each 5-minute bar close (09:30-14:45)
it takes the best Stage-1 setup from strategies research has not REJECTED, skips it if the risk gate says NO TRADE,
and "buys" the nearest-expiry NIFTY CE/PE closest to the money that fits `paper.capital` (Rs 10,000), at the live
ask. Exits at the bid: underlying stop (checked first) or target 1, a 50% premium stop, 120-minute time stop, or 15:15.
Limits: 3 trades and Rs 3,000 loss per day. Everything is on the **Paper Trading** page with a full decision log.
`mmm paper backtest` (or the page's button) backtests the same rules: direction confidence on all index history,
option confidence where option candles are archived. `mmm paper status | pause | resume`.

**Confluence forward test (from 2026-12-10).** The paper settings in `config/settings.yaml` now trade on 15-minute bar
closes with the `focus` levels, and only when an option OI wall and every other group of at least one combination
sit within 10 points of the entry: OI + OR + CPR, OI + PIVOT, OI + DAY_HL + PIVOT, OI + OR + DAY_HL
(`paper.confluence`; groups in `mmm/signals/confluence_rule.py`). These came from `mmm research confluence`, where
each had only 1-2 trades, so this is a test to collect evidence, not a proven edge. Size follows a confidence tier
(one point per level group beyond two, one for a signal score >= 60: LOW 1, MEDIUM 2, HIGH 3 lots, within the
capital), but stays at 1 lot until 30 closed confluence trades are net positive with a win rate of at least 45%.
`paper.sizing: "fit"`, `paper.confluence: []` and `paper.setup_timeframe: "5minute"` restore the earlier rules.

**Trade Journal page.** Every paper and manual trade with the underlying, contract (CE/PE, strike, expiry), strategy,
timeframe, the levels and combinations near the entry, confidence and its reasons, suggested and taken lots, capital
used, entry/exit time, premium and NIFTY level, stop/targets, exit reason, hold time, gross, costs, net, return and
best/worst move. Each trade also keeps the strike comparison at entry (premium, spread, delta, IV, OI, cost per lot
and why each strike was or was not chosen) and its log timeline. You can add notes, tags and "followed the plan",
record and close trades you placed yourself, filter, see results by combination, confidence, strategy, exit reason and
entry hour, and export CSV.

## Candlestick pattern trial (from 2026-11-23)
15 patterns (`mmm/analytics/patterns.py`): momentum/continuation (marubozu, three soldiers/crows, inside-bar breakout,
NR7 breakout, three methods), reversal (engulfing, hammer/shooting star, morning/evening star, tweezer, piercing/dark
cloud) and indecision (doji, spinning top, inside bar, harami, high-wave), adapted to gap-free intraday bars. Each
family is tested by `mmm research features` only in its pre-declared context (momentum with the context trend,
reversal at a strong level, indecision after a 1-ATR run) with a Bonferroni-corrected gate; only a PASS changes a
signal's score. The Research page shows a live watch of every in-context event since `patterns.observe_from`.
**Rollback:** set `patterns.enabled: false` in `config/settings.yaml` and restart the ShareMarket-Web service.

## Capture beyond NIFTY: BANKNIFTY, F&O stocks, NSE daily files
`capture:` in `config/settings.yaml` adds instruments to the live capture (ticks in FULL mode, 1-minute candles,
option chain snapshots every minute into the `option_chain_x` partition, 16:00 candle top-up, gap repair):

- **BANKNIFTY**: spot, near and next futures, near and next *monthly* expiries at ATM ± 15 listed strikes.
- **15 F&O stocks** (AUBANK, AXISBANK, BANKBARODA, BHARTIARTL, FEDERALBNK, HDFCBANK, ICICIBANK, IDFCFIRSTB,
  INDUSINDBK, INFY, KOTAKBANK, LT, M&M, RELIANCE, SBIN): cash, near and next futures, current month ATM ± 8 and next
  month ATM ± 4 strikes.
- **Cash-only names**: every current NIFTY BANK member (from NSE's list) not already captured, for bank breadth.
- 5-level depth on every tick for the NIFTY core; every 10 s for the added instruments (each tick still carries best
  bid/ask with quantities).

Analytics and signals still run on NIFTY only; BANKNIFTY analytics and shadow signals follow once about a month of
option data exists.

**Strategy sweep** (`mmm/research/sweep.py`): every PA strategy alone and in combinations of up to 4, at 3, 5 and
15-minute setups. The first 70% of history ranks them; the best single strategy and the best combination are fixed
from that alone, re-run through the full engine, and judged on the last 30%, which played no part in choosing.

```powershell
.\mmm.cmd research sweep                         # ~15-30 min for 5 years on 8 cores; writes reports\sweep_*.md
.\mmm.cmd research sweep --timeframes 5minute --max-combo 3
```

`strategies.level_profile` in `settings.yaml` picks the support/resistance levels everything uses (live signals,
paper trading, backtests): `core` (default) keeps PDH/PDL/PDC, yesterday's closing VWAP, PWH/PWL, the 15-minute
opening range, the day's high/low, pivot + CPR + R1/S1 and the OI walls; `full` adds 100-point round numbers, swing
zones, R2/R3/S2/S3, the session open and confluence clusters. The NIFTY index has no volume, so yesterday's VWAP is
computed from near-month futures minutes and shifted by the closing futures premium; it exists only for days with
futures history (`mmm data probe-continuous` / `backfill-futures-continuous` can add years of it).
`focus` is a shorter list: yesterday's closing VWAP, the opening range, the day's high/low, pivot P/R1/S1, CPR and
the OI walls, with levels closer than `strategies.level_merge_points` (10) merged into one; under `focus` every
level-based strategy may use any of those levels. Try it with `research sweep --levels focus --timeframes
5minute,15minute --max-combo 2`. Compare both with `research sweep --levels core` and `--levels full`.

**NSE daily files** (`mmm/data/nse.py`): delivery %, participant-wise F&O OI, F&O ban list, FII/DII cash flows,
index members. They download at 18:30, again whenever the scheduler starts (a PC switched on late catches up the
last 10 trading days), and by hand:

```powershell
.\mmm.cmd data nse-daily                  # catch up every missing recent day
.\mmm.cmd data nse-daily --date 2026-12-05
.\mmm.cmd data nse-daily --status         # what is downloaded / missing
```

or the **Download NSE data now** button on the Health page. NSE serves FII/DII for the latest day only.
The NIFTY 50 member list from these files also sets which constituents the collector captures and breadth counts, so
index changes and renames are picked up the next morning; until the first download the list in `settings.yaml` is used.

**Reliability jobs**: 16:00 candle top-up is followed by an automatic gap check and repair of everything captured;
09:05 alert when there is no Kite login; collector, disk, repair and NSE alerts are de-duplicated and listed on the
Health page. Full history in one resumable command: `.\mmm.cmd data backfill-universe` (5 years index and stocks).

## Configuration
`config/settings.yaml` (universe, session, risk, costs, scoring weights, validation gates),
`config/market_holidays.yaml`. Secrets: Credential Manager or `.env` (git-ignored).

## Status
Implemented and tested (`pytest`): R01–R03 data foundation, all ten price-action strategies PA01–PA10 with
same-bar de-duplication, futures/options/breadth analytics, two-stage signal engine, risk and cost models, event-driven
backtester, walk-forward with untouched holdout, out-of-sample probability calibration (gated; `None` until usable),
option-leg P&L evaluation from archived option candles, strategy status registry (H10), broker fill reconciliation,
research report runner (`mmm research run`), 10-page dashboard, Windows services.

Not yet: ML layer (R10), formal documentation set. **No strategy has been validated** — the registry keeps every
strategy EXPERIMENTAL/INSUFFICIENT_EVIDENCE until real archived history produces ≥200 out-of-sample trades that pass
the gates, and only forward paper trading can mark one FORWARD_VALIDATED.

## Bootstrapping data
`mmm data instruments` → `mmm data backfill-universe` (everything captured, resumable; or `mmm data backfill
--years 3` for NIFTY only) → `mmm data backfill-options --underlying ALL` (active contracts only; expired
strikes are not retrievable) → `mmm data options-snapshot` (latest closing chain incl. OI) → `mmm research run`.
`mmm data export-seed` copies the archive into `./seed` for a one-time commit; `mmm data import-seed` restores it.
