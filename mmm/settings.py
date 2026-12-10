"""Application settings: secrets from env / Credential Manager, everything else from config/settings.yaml."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"


class Secrets(BaseSettings):
    """Secrets come from environment variables / .env (prefix MMM_) or Credential Manager (see broker.auth)."""

    model_config = SettingsConfigDict(env_prefix="MMM_", env_file=PROJECT_ROOT / ".env", extra="ignore")

    kite_api_key: str = ""
    kite_api_secret: str = ""
    kite_redirect_url: str = "http://127.0.0.1:5010/callback"
    data_dir: Path = PROJECT_ROOT / "data"
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # Vendor credentials (env/.env fallback; Credential Manager + session file preferred, see providers.credentials)
    truedata_user: str = ""
    truedata_password: str = ""
    accelpix_api_key: str = ""
    accelpix_host: str = ""


class UniverseCfg(BaseModel):
    index_symbol: str = "NIFTY 50"
    index_exchange: str = "NSE"
    vix_symbol: str = "INDIA VIX"
    fno_exchange: str = "NFO"
    fno_name: str = "NIFTY"
    futures_contracts: int = 2
    option_expiries: int = 2
    option_strikes_each_side: int = 12
    strike_step: int = 50
    constituents: list[str] = Field(default_factory=list)


class UnderlyingCfg(BaseModel):
    """An extra F&O underlying captured beside NIFTY (an index such as BANKNIFTY, or a stock)."""

    name: str                                   # `name` of its contracts in the NFO instrument master, e.g. BANKNIFTY
    spot_symbol: str = ""                       # NSE tradingsymbol of the index/stock; defaults to `name`
    kind: str = "index"                         # index | stock
    futures_contracts: int = 2
    strikes_each_side: list[int] = Field(default_factory=lambda: [12, 12])   # listed strikes each side of ATM, per expiry
    monthly_only: bool = False                  # keep only the last expiry of each month

    @property
    def spot(self) -> str:
        return self.spot_symbol or self.name


class CaptureCfg(BaseModel):
    """Instruments captured in addition to the NIFTY core (see `universe`)."""

    underlyings: list[UnderlyingCfg] = Field(default_factory=list)
    stocks: list[str] = Field(default_factory=list)                         # F&O stocks: cash + futures + options
    stock_futures_contracts: int = 2
    stock_strikes_each_side: list[int] = Field(default_factory=lambda: [8, 4])   # current month, next month
    extra_cash: list[str] = Field(default_factory=list)                     # cash-market only (breadth)
    nse_index_members: list[str] = Field(default_factory=list)              # add every member of these NSE indices (cash)
    depth_every_s: float = 10.0                 # 5-level depth sampling for added instruments; NIFTY core keeps every tick

    def all_underlyings(self) -> list[UnderlyingCfg]:
        out = list(self.underlyings)
        out += [UnderlyingCfg(name=s, kind="stock", futures_contracts=self.stock_futures_contracts,
                              strikes_each_side=list(self.stock_strikes_each_side), monthly_only=True) for s in self.stocks]
        return out


class NseCfg(BaseModel):
    """Free daily NSE files (not available from Kite). Never blocks trading; failures only raise an alert."""

    enabled: bool = True
    run_at: str = "18:30"
    catch_up_days: int = 10                     # trading days looked back for missed downloads
    datasets: list[str] = Field(default_factory=lambda: ["delivery", "participant_oi", "fo_ban", "fii_dii", "index_members"])
    indices: list[str] = Field(default_factory=lambda: ["NIFTY 50", "NIFTY BANK"])
    timeout_s: float = 30.0


class SessionCfg(BaseModel):
    timezone: str = "Asia/Kolkata"
    open: str = "09:15"
    close: str = "15:30"
    collector_start: str = "09:00"
    collector_stop: str = "15:40"
    opening_range_minutes: list[int] = Field(default_factory=lambda: [5, 15, 30])


class HistoricalCfg(BaseModel):
    intervals: list[str] = Field(default_factory=lambda: ["minute", "5minute", "15minute", "60minute", "day"])
    max_days_per_request: dict[str, int] = Field(default_factory=dict)
    requests_per_second: float = 3
    backfill_years_index: int = 5
    backfill_years_stocks: int = 5


class PricingCfg(BaseModel):
    risk_free_rate: float = 0.065
    dividend_yield: float = 0.0
    expiry_time: str = "15:30"
    iv_min: float = 0.01
    iv_max: float = 3.0


class RiskCfg(BaseModel):
    account_capital: float = 500_000
    max_risk_per_trade_pct: float = 1.0
    max_daily_loss_pct: float = 3.0
    max_consecutive_losses: int = 3
    max_daily_recommendations: int = 6
    max_concurrent_positions: int = 2
    min_reward_risk: float = 1.5
    max_option_spread_pct: float = 1.5
    min_option_oi: int = 50_000
    min_option_volume: int = 10_000
    max_signal_age_minutes: int = 10
    min_data_quality: str = "PARTIAL"
    nifty_lot_size: int = 75


class CostCfg(BaseModel):
    brokerage_per_order: float = 20.0
    stt_sell_pct: float = 0.1
    exchange_txn_pct: float = 0.03503
    sebi_pct: float = 0.0001
    stamp_buy_pct: float = 0.003
    gst_pct: float = 18.0
    slippage_ticks: int = 2
    tick_size: float = 0.05


class ScoringThresholds(BaseModel):
    watch: float = 40
    valid: float = 55
    strong: float = 70
    high_conviction: float = 82


class ScoringCfg(BaseModel):
    price_action: float = 35
    mtf_alignment: float = 15
    futures: float = 15
    options: float = 15
    breadth: float = 10
    liquidity: float = 10
    thresholds: ScoringThresholds = Field(default_factory=ScoringThresholds)


class ValidationCfg(BaseModel):
    min_trades_per_strategy: int = 200
    confidence_level: float = 0.95
    target_win_rate: float = 0.51
    bootstrap_iterations: int = 2000


class StrategiesCfg(BaseModel):
    enabled: list[str] = Field(default_factory=lambda: ["PA01", "PA02", "PA03", "PA04", "PA05"])
    setup_timeframe: str = "5minute"
    context_timeframe: str = "15minute"
    trend_timeframe: str = "60minute"
    entry_timeframe: str = "minute"
    level_profile: str = "full"          # "focus" / "core" / "full" - see mmm.analytics.levels
    level_merge_points: float = 10.0     # focus profile: levels closer than this (index points) merge into one


class RateLimitCfg(BaseModel):
    per_second: float = 10
    per_minute: float = 600
    per_hour: float = 18000


class TrueDataCfg(BaseModel):
    live_host: str = "push.truedata.in"
    live_port: int = 8084                       # 8086 = sandbox
    history_url: str = "https://history.truedata.in"
    auth_url: str = "https://auth.truedata.in/token"
    api_url: str = "https://api.truedata.in"
    bar_limits: RateLimitCfg = Field(default_factory=lambda: RateLimitCfg(per_second=10, per_minute=600, per_hour=18000))
    tick_limits: RateLimitCfg = Field(default_factory=lambda: RateLimitCfg(per_second=5, per_minute=300, per_hour=18000))
    max_days_per_request: dict[str, int] = Field(default_factory=lambda: {"minute": 30, "day": 1500})
    symbol_overrides: dict[str, str] = Field(default_factory=dict)   # canonical tradingsymbol -> TrueData symbol


class AccelpixCfg(BaseModel):
    host: str = "apidata.accelpix.in"
    hub_path: str = "/api/fda/apidata/stream"
    master_path: str = "/api/hsd/Masters/2"
    requests_per_second: float = 2
    max_days_per_request: dict[str, int] = Field(default_factory=lambda: {"minute": 30, "day": 1500})
    symbol_overrides: dict[str, str] = Field(default_factory=dict)


class ExpiryRuleCfg(BaseModel):
    from_date: str = "2000-01-01"
    weekday: int = 3                            # 0=Mon ... 3=Thu


class DataSourcesCfg(BaseModel):
    """Which vendor feeds what. Zerodha stays the broker (read-only) and the instrument master of record."""

    live: str = "zerodha"                                    # zerodha | truedata | accelpix
    history: list[str] = Field(default_factory=lambda: ["zerodha"])
    instruments: str = "zerodha"                             # zerodha | truedata | accelpix
    truedata: TrueDataCfg = Field(default_factory=TrueDataCfg)
    accelpix: AccelpixCfg = Field(default_factory=AccelpixCfg)
    weekly_expiry_rules: list[ExpiryRuleCfg] = Field(default_factory=lambda: [ExpiryRuleCfg()])
    expired_option_strikes_each_side: int = 12


class PatternsCfg(BaseModel):
    """Candlestick pattern features (trial). `enabled: false` removes them from the study, scoring and the UI."""

    enabled: bool = True
    observe_from: str = "2026-11-23"        # start of the live pattern watch shown on the Research page
    max_events_per_day: int = 4
    spacing_minutes: int = 30


class PaperCfg(BaseModel):
    """Automatic paper trading (no real orders, ever): one option position at a time within `capital`."""

    enabled: bool = True
    capital: float = 10_000                 # maximum money committed to a position (premium x qty + costs)
    max_lots: int = 10
    entry_window: list[str] = Field(default_factory=lambda: ["09:30", "14:45"])
    force_exit: str = "15:15"
    max_hold_minutes: int = 120
    premium_stop_pct: float = 50.0          # exit if the option bid falls this far below the entry price
    max_trades_per_day: int = 3
    max_daily_loss: float = 3_000
    max_quote_age_s: int = 60
    delta_band: list[float] = Field(default_factory=lambda: [0.2, 0.65])
    exclude_rejected: bool = True           # skip strategies the research registry marked REJECTED
    strategies: list[str] = Field(default_factory=list)   # empty = strategies.enabled
    setup_timeframe: str = "5minute"        # bar the trader decides on: "5minute" or "15minute"
    level_profile: str | None = None        # None = strategies.level_profile
    # Level confluence gate: trade only when every group of at least one combination has a level within near_points
    # of the entry. Groups: OI, VWAP, OR, DAY_HL, PIVOT, CPR (mmm.signals.confluence_rule). Empty = no gate.
    confluence: list[list[str]] = Field(default_factory=list)
    near_points: float = 10.0
    # Position size: "fit" = as many lots as the capital allows (up to max_lots); "confidence" = lots by confidence
    # tier (LOW/MEDIUM/HIGH), held at 1 lot until the forward test has evidence (scale_after_trades closed trades,
    # net positive, win rate >= scale_min_win_rate).
    sizing: str = "fit"
    lots_by_confidence: dict[str, int] = Field(default_factory=lambda: {"LOW": 1, "MEDIUM": 2, "HIGH": 3})
    high_score: float = 60.0
    scale_after_trades: int = 30
    scale_min_win_rate: float = 0.45

    @model_validator(mode="after")
    def _check(self) -> PaperCfg:
        from mmm.signals.confluence_rule import validate_combos

        validate_combos(self.confluence)
        if self.setup_timeframe not in ("5minute", "15minute"):
            raise ValueError("paper.setup_timeframe must be 5minute or 15minute")
        if self.sizing not in ("fit", "confidence"):
            raise ValueError("paper.sizing must be fit or confidence")
        return self


class AppConfig(BaseModel):
    universe: UniverseCfg = Field(default_factory=UniverseCfg)
    capture: CaptureCfg = Field(default_factory=CaptureCfg)
    nse: NseCfg = Field(default_factory=NseCfg)
    paper: PaperCfg = Field(default_factory=PaperCfg)
    patterns: PatternsCfg = Field(default_factory=PatternsCfg)
    data_sources: DataSourcesCfg = Field(default_factory=DataSourcesCfg)
    session: SessionCfg = Field(default_factory=SessionCfg)
    historical: HistoricalCfg = Field(default_factory=HistoricalCfg)
    pricing: PricingCfg = Field(default_factory=PricingCfg)
    risk: RiskCfg = Field(default_factory=RiskCfg)
    costs: CostCfg = Field(default_factory=CostCfg)
    scoring: ScoringCfg = Field(default_factory=ScoringCfg)
    validation: ValidationCfg = Field(default_factory=ValidationCfg)
    strategies: StrategiesCfg = Field(default_factory=StrategiesCfg)


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


@lru_cache(maxsize=1)
def get_config(path: Path | None = None) -> AppConfig:
    return AppConfig.model_validate(_load_yaml(path or CONFIG_DIR / "settings.yaml"))


@lru_cache(maxsize=1)
def get_secrets() -> Secrets:
    return Secrets()


@lru_cache(maxsize=1)
def get_holidays() -> set[str]:
    raw = _load_yaml(CONFIG_DIR / "market_holidays.yaml").get("holidays", {})
    out: set[str] = set()
    for _year, days in raw.items():
        for d in days or []:
            out.add(str(d))
    return out
