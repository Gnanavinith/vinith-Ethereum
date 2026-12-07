"""
Central configuration for ETH-focused Signal-Only SMC Trading System on Delta Exchange India.
Phase 1: Signal-Only Mode (EXECUTION_ENABLED=false by default).
All values are overridable via environment variables.
"""
import os
from dataclasses import dataclass, field
from pathlib import Path

# auto-load .env next to Server/ or parent
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    load_dotenv(Path(__file__).resolve().parent.parent.parent / ".env")
except Exception:
    pass


def _f(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


def _i(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def _b(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).lower() in ("1", "true", "yes")


def _env_first(*names: str, default: str = "") -> str:
    for n in names:
        v = os.getenv(n)
        if v not in (None, ""):
            return v
    return default


@dataclass
class DeltaConfig:
    env: str = os.getenv("DELTA_ENV", "production").lower()  # "testnet" or "production"
    api_key: str = _env_first("DELTA_API_KEY", "API_KEY", default="")
    api_secret: str = _env_first("DELTA_API_SECRET", "API_SECRET", default="")
    live_trading: bool = _b("LIVE_TRADING", False)

    # Base URLs per Delta Exchange India rules
    # Production: https://api.india.delta.exchange
    # Testnet: https://cdn-ind.testnet.deltaex.org
    base_url: str = field(init=False)

    def __post_init__(self):
        env_lower = self.env.strip().lower()
        if env_lower == "production":
            self.base_url = os.getenv("DELTA_BASE_URL", "https://api.india.delta.exchange")
        else:
            self.base_url = os.getenv("DELTA_BASE_URL", "https://cdn-ind.testnet.deltaex.org")


@dataclass
class RiskConfig:
    risk_per_trade_pct: float = _f("RISK_PER_TRADE_PCT", 0.5) / 100  # 0.5% equity risk per signal
    max_leverage: int = _i("MAX_LEVERAGE", 10)
    daily_loss_cap_pct: float = _f("DAILY_LOSS_CAP_PCT", 3.0) / 100
    max_drawdown_pct: float = _f("MAX_DRAWDOWN_PCT", 10.0) / 100
    cooldown_bars: int = _i("COOLDOWN_BARS", 4)
    max_slippage_pct: float = _f("MAX_SLIPPAGE_PCT", 0.2) / 100
    min_rr_ratio: float = _f("MIN_RR_RATIO", 2.0)  # Minimum 1:2 risk-reward
    preferred_rr_ratio: float = _f("PREFERRED_RR_RATIO", 3.0)  # Preferred 1:3 risk-reward
    tp1_fraction: float = _f("TP1_FRACTION", 0.5)  # Fraction closed at TP1 (0.5 = 50% partial; 0.0 = move SL to BE only)
    # Verified from Delta Exchange India public API (/v2/products ETHUSD):
    # maker_commission_rate=0.0002 (0.02%/side), taker_commission_rate=0.0005 (0.05%/side),
    # tick_size=0.05 USD, contract_value=0.01 ETH/contract.
    # Note: Delta India levies 18% GST on trading fees; VIP tier discounts cannot be verified without auth keys.
    taker_fee_pct: float = _f("TAKER_FEE_PCT", 0.0005)
    maker_fee_pct: float = _f("MAKER_FEE_PCT", 0.0002)
    slippage_pct: float = _f("SLIPPAGE_PCT", 0.0002)
    contract_value: float = _f("CONTRACT_VALUE", 0.01)  # ETHUSD contract size verified from Delta India /v2/products
    max_cost_r: float = _f("MAX_COST_R", 0.0)  # 0.0 = disabled; e.g. 0.15 caps round-trip cost <= 15% of 1R
    min_stop_pct: float = _f("MIN_STOP_PCT", 0.0)  # 0.0 = disabled
    min_stop_atr: float = _f("MIN_STOP_ATR", 0.0)  # 0.0 = disabled


@dataclass
class StrategyConfig:
    timeframe: str = os.getenv("SIGNAL_TIMEFRAME", "15m")
    symbol: str = os.getenv("TRADING_SYMBOL", "ETHUSD")
    smc_swing_left: int = _i("SMC_SWING_LEFT", 2)
    smc_swing_right: int = _i("SMC_SWING_RIGHT", 2)
    smc_sweep_lookback: int = _i("SMC_SWEEP_LOOKBACK", 12)
    smc_equal_tol_pct: float = _f("SMC_EQUAL_TOL_PCT", 0.15) / 100
    smc_stop_buffer_atr: float = _f("SMC_STOP_BUFFER_ATR", 0.15)
    entry_order_type: str = os.getenv("ENTRY_ORDER_TYPE", "market").strip().lower()  # "market" or "limit"
    tick_size: float = _f("TICK_SIZE", 0.05)  # ETHUSD tick size verified from Delta India /v2/products
    limit_fill_ticks: int = _i("LIMIT_FILL_TICKS", 1)  # Require price to trade through limit by >= N ticks to fill
    smc_ema_filter: bool = _b("SMC_EMA_FILTER", True)
    smc_session_filter: bool = _b("SMC_SESSION_FILTER", True)
    london_start_utc: str = os.getenv("LONDON_SESSION_START_UTC", "07:00")
    london_end_utc: str = os.getenv("LONDON_SESSION_END_UTC", "10:00")
    ny_start_utc: str = os.getenv("NY_SESSION_START_UTC", "12:30")
    ny_end_utc: str = os.getenv("NY_SESSION_END_UTC", "16:00")
    smc_news_filter: bool = _b("SMC_NEWS_FILTER", True)
    news_blackout_windows: str = os.getenv("NEWS_BLACKOUT_WINDOWS", "")
    news_blackout_minutes: int = _i("NEWS_BLACKOUT_MINUTES", 45)
    smc_allowed_setups: str = os.getenv("SMC_ALLOWED_SETUPS", "")
    smc_allowed_sessions: str = os.getenv("SMC_ALLOWED_SESSIONS", "")
    smc_allowed_regimes: str = os.getenv("SMC_ALLOWED_REGIMES", "")
    smc_blocked_hours_utc: str = os.getenv("SMC_BLOCKED_HOURS_UTC", "")
    signal_cooldown_bars: int = _i("SIGNAL_COOLDOWN_BARS", 4)  # 4 x 15m = 1 hour cooldown after closed signal
    signal_expiry_bars: int = _i("SIGNAL_EXPIRY_BARS", 48)  # 48 x 15m = 12 hours max pending entry age


@dataclass
class TelegramConfig:
    bot_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id: str = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    subscribers_file: str = os.getenv(
        "TELEGRAM_SUBSCRIBERS_FILE",
        str(Path(__file__).resolve().parent.parent / "data" / "telegram_subscribers.json"),
    )


@dataclass
class StatsConfig:
    beta_prior_alpha: float = _f("STATS_BETA_PRIOR_ALPHA", 2.0)
    beta_prior_beta: float = _f("STATS_BETA_PRIOR_BETA", 3.0)
    shrinkage_strength: float = _f("STATS_SHRINKAGE_STRENGTH", 10.0)
    payoff_shrinkage_strength: float = _f("STATS_PAYOFF_SHRINKAGE_STRENGTH", 5.0)
    min_bucket_n: int = _i("STATS_MIN_BUCKET_N", 30)
    be_tolerance_r: float = _f("STATS_BE_TOLERANCE_R", 0.02)
    bucket_stats_file: str = os.getenv(
        "BUCKET_STATS_FILE",
        str(Path(__file__).resolve().parent.parent / "data" / "bucket_stats.json"),
    )


@dataclass
class AppConfig:
    delta: DeltaConfig = field(default_factory=DeltaConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    stats: StatsConfig = field(default_factory=StatsConfig)
    api_port: int = int(_env_first("PYTHON_ENGINE_PORT", "PORT", default="8000"))
    execution_enabled: bool = _b("EXECUTION_ENABLED", False)  # Hard-block all orders in Phase 1
    show_delta_balance: bool = _b("SHOW_DELTA_BALANCE", False)  # Set true only on Indian IP
    manual_amount: float = _f("MANUAL_AMOUNT", _f("REFERENCE_BALANCE_INR", 1000.0))
    manual_amount_currency: str = os.getenv("MANUAL_AMOUNT_CURRENCY", "INR").strip().upper()
    reference_balance_usd: float = _f("REFERENCE_BALANCE_USD", 0.0)
    reference_balance_inr: float = _f("REFERENCE_BALANCE_INR", 0.0)
    paper_mode: bool = _b("PAPER_MODE", True)
    mongodb_uri: str = os.getenv("MONGODB_URI", "mongodb://localhost:27017")
    mongodb_db_name: str = os.getenv("MONGODB_DB_NAME", "complete_trade_auto")
    mongodb_signals_collection: str = os.getenv("MONGODB_SIGNALS_COLLECTION", "eth_signals")
    mongodb_trades_collection: str = os.getenv("MONGODB_TRADES_COLLECTION", "eth_trades")
    mongodb_equity_collection: str = os.getenv("MONGODB_EQUITY_COLLECTION", "eth_equity_logs")
    mongodb_subscribers_collection: str = os.getenv("MONGODB_SUBSCRIBERS_COLLECTION", "eth_telegram_subscribers")
    signals_log_file: str = os.getenv(
        "SIGNALS_LOG_FILE",
        str(Path(__file__).resolve().parent.parent / "data" / "signals.json"),
    )


config = AppConfig()
