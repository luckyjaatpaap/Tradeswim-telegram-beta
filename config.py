import os
from dotenv import load_dotenv

load_dotenv()


def _parse_ids(raw: str) -> list:
    return [x.strip() for x in (raw or "").split(",") if x.strip()]


# =====================================================================
# TRADESWIM v6.2 — MULTI-STRATEGY BTC/USDT SCALPING ENGINE (PAPER ONLY)
# =====================================================================
BOT_VERSION = "v6.2-multi-strategy-paper"
PAPER_TRADING_ONLY = True       # HARD LOCK: Never execute live exchange orders
LIVE_TRADING_ENABLED = False    # Requires explicit separate authorization & code audit

WATCHLIST = ["BTC", "ETH"]
PRIMARY_COIN = "BTC"
ETH_DEFAULT_ENABLED = False     # BTC/USDT primary focus; ETH stays in Sleep Mode

# Multi-Timeframe Hierarchy
TREND_TF = "4h"
PRIMARY_TF = "1h"
LTF_TF = "15m"
M5_TF = "5m"
M1_TF = "1m"

# Closed-candle history depths (no unfinished higher-TF candles used)
TREND_CANDLE_LIMIT = 350        # 4H (covers EMA 102 + macro OBs)
PRIMARY_CANDLE_LIMIT = 900      # 1H (covers EMA 419 + 1H OBs)
LTF_CANDLE_LIMIT = 200          # 15m (CHoCH, Trap, AMD, Fib)
M5_CANDLE_LIMIT = 240           # 5m (20 hours of Trap/AMD/Fib refinement)
M1_CANDLE_LIMIT = 120           # 1m (2 hours of execution & fill simulation)

# Preserved Proven EMA Configuration
COIN_EMA_CONFIG = {
    "BTC": {
        "1h": (42, 419),
        "4h": (11, 102),
        "1d": (2, 50),
    },
    "ETH": {
        "1h": (37, 482),
        "4h": (2, 169),
        "1d": (7, 114),
    },
}

EMA_FAST = 42
EMA_SLOW = 419

# =====================================================================
# COMMON TREND, REGIME, VOLATILITY, SPREAD & SPIKE FILTERS
# =====================================================================
COMMON_FILTER_CONFIG = {
    "ema42_slope_bars": 3,             # EMA 42 slope checked over 3 closed 1H candles
    "min_ema42_slope_pct": 0.00015,    # Minimum directional slope (0.015% over 3h)
    "min_ema_separation_pct": 0.0015,  # 0.15% min separation between EMA42 & EMA419 (squeeze filter)
    "min_atr1h_pct": 0.0020,           # 0.20% min 1H ATR (blocks dead flat chop)
    "max_atr1h_pct": 0.0450,           # 4.50% max 1H ATR (blocks chaotic crash spikes)
    "max_spread_bps": 8.0,             # Reject entries if bid-ask spread > 8 bps (0.08%)
    "spike_15m_atr_mult": 1.65,        # Opposing 15m candle body >= 1.65x ATR(15m) blocks entry
    "spike_1h_atr_mult": 1.75,         # Opposing 1H candle body >= 1.75x ATR(1H) blocks entry
    "max_data_stale_sec": 180,         # Max acceptable feed lag beyond candle close
    "min_adx_trend": 14.0,             # Minimum ADX for healthy trend participation
}

# Backwards-compatible constants
MOMENTUM_15M_SPIKE_ATR = COMMON_FILTER_CONFIG["spike_15m_atr_mult"]
MOMENTUM_1H_SURGE_ATR = COMMON_FILTER_CONFIG["spike_1h_atr_mult"]

# =====================================================================
# FOUR INDEPENDENT STRATEGY ENGINE PARAMETERS
# =====================================================================
SMC_CONFIG = {
    "min_score": 2,                    # Valid candidate min POI 2 (3+ strong candidate)
    "max_score": 5,
    "swing_k": 3,
    "ob_lookback_bars": 8,             # Last opposite-colour candle within previous 8 candles
    "disp_atr_mult": 1.3,              # Strong displacement > 1.3x ATR with FVG
    "max_ob_atr_mult": 3.5,            # Reject abnormal OB candles > 3.5x ATR
    "invalidation_close_pct": 0.004,   # 0.4% close beyond OB boundary invalidates structurally
    "post_tap_expiry_4h": 2,           # 4H OB expires 2 closed 4H candles after tap
    "post_tap_expiry_1h": 6,           # 1H OB expires 6 closed 1H candles after tap
    "max_age_4h": 80,
    "max_age_1h": 140,
    "sl_atr_mult": 0.6,
    "limit_expiry_hours": 4.0,
    "runaway_cancel_r": 2.2,
}

TRAP_CONFIG = {
    "min_score": 3,                    # Minimum 3/5 required
    "max_score": 5,
    "swing_k_15m": 3,
    "swing_k_5m": 2,
    "min_sweep_pct": 0.0005,           # Min 0.05% penetration beyond swing level
    "min_wick_ratio": 0.35,            # Strong rejection wick >= 35% of candle range
    "disp_atr_mult": 1.1,              # Directional displacement confirmation
    "retest_tolerance_pct": 0.0025,    # Valid reclaimed level retest zone
    "sl_atr_mult": 0.6,
    "limit_expiry_hours": 3.0,
    "runaway_cancel_r": 2.2,
}

AMD_CONFIG = {
    "min_score": 4,                    # Strict 4/5 minimum (never loosened)
    "max_score": 5,
    "min_accum_bars": 8,               # At least 8 closed 5m/15m bars in consolidation
    "max_accum_bars": 28,
    "max_range_atr_mult": 2.4,         # Compressed range height <= 2.4x ATR
    "min_boundary_touches": 2,         # Multiple reactions near range boundaries
    "min_sweep_pct": 0.0006,           # Sweep outside frozen range boundary
    "disp_atr_mult": 1.15,             # Strong opposite displacement after manipulation
    "sl_atr_mult": 0.6,
    "limit_expiry_hours": 3.0,
    "runaway_cancel_r": 2.2,
}

FIB_CONFIG = {
    "min_score": 3,                    # Minimum 3/5 required (Fib level alone NEVER triggers)
    "max_score": 5,
    "levels": (0.382, 0.500, 0.618, 0.705, 0.786),
    "entry_zone_low": 0.500,
    "entry_zone_high": 0.786,
    "min_impulse_atr_mult": 2.2,       # Confirmed impulse leg >= 2.2x ATR(15m/1H)
    "swing_k_15m": 4,
    "sl_atr_mult": 0.6,
    "ext_tp1": 1.272,
    "ext_tp2": 1.618,
    "limit_expiry_hours": 4.0,
    "runaway_cancel_r": 2.2,
}

# Backwards-compatible alias for chart/UI references
COIN_SMC_CONFIG = {
    "BTC": {
        "entry_mode": "MULTI_STRATEGY_LIMIT",
        "exit_mode": "FAST_LOCK_RUNNER",
        "min_poi": SMC_CONFIG["min_score"],
        "sl_atr_mult": SMC_CONFIG["sl_atr_mult"],
        "min_sl_pct": 0.005,
        "max_sl_pct": 0.035,
        "tp1_r": 1.5,
        "tp1_close_pct": 0.40,
        "trail_atr_mult": 2.5,
        "limit_expiry_hours": 4.0,
        "max_ob_dist_pct": 5.0,
    },
    "ETH": {
        "entry_mode": "DIRECT_OB_LIMIT",
        "exit_mode": "NO_BE_WIDE_TRAIL",
        "min_poi": 3,
        "sl_atr_mult": 0.6,
        "min_sl_pct": 0.005,
        "max_sl_pct": 0.035,
        "tp1_r": 2.0,
        "tp1_close_pct": 0.0,
        "trail_atr_mult": 3.0,
        "limit_expiry_hours": 8.0,
        "max_ob_dist_pct": 4.5,
    },
}

# =====================================================================
# RISK MANAGEMENT & PAPER EXECUTION ENGINE (STRICT CAPITAL PROTECTION)
# =====================================================================
STARTING_CAPITAL = 1000.0
STANDARD_RISK_PCT = 0.0050      # 0.50% of equity per trade (initial paper config)
STRONG_RISK_PCT = 0.0050        # Retained at 0.50% until statistically validated
A_PLUS_RISK_PCT = 0.0050        # Retained at 0.50% until statistically validated
BASE_RISK_PCT = STANDARD_RISK_PCT
HIGH_CONV_RISK_PCT = A_PLUS_RISK_PCT

DAILY_MAX_PLANNED_RISK_PCT = 0.03   # Hard 3.0% aggregate planned daily risk cap (00:00 UTC reset)
DAILY_MAX_DRAWDOWN_PCT = 0.03       # Stop new entries at -3% realized daily loss
ENABLE_DAILY_PROFIT_LOCK = False    # Optional +3% daily profit lock (disabled until validated)
DAILY_PROFIT_LOCK_PCT = 0.03

MAX_OPEN_BTC_POSITIONS = 1          # Strictly max 1 open BTC/USDT position at a time
MAX_OPEN_TRADES = 1
MAX_PENDING_ORDERS = 1              # Prevents duplicate/correlated pending orders on same event

# Structural Stop-Loss & 15x Leverage Safety
MIN_SL_DIST_PCT = 0.005             # 0.50% minimum permitted structural SL distance
MAX_SL_DIST_PCT = 0.035             # 3.50% maximum permitted structural SL distance (never forced)
TRADE_LEVERAGE = 15.0
MAX_LEVERAGE = 15.0
MAINTENANCE_MARGIN_RATE = 0.004     # 0.40% exchange maintenance margin tier for BTCUSDT perp
MIN_LIQ_SAFETY_MULT = 1.35          # Liquidation distance must be >= 1.35x (SL dist + est costs)
MAX_MARGIN_UTILIZATION_PCT = 0.60   # Never commit > 60% of equity as initial margin on 1 trade

# Exit Management (Preserved + Confirmed 1H Close Trailing)
TP1_R_MULTIPLE = 1.5                # Close 40% at +1.5R + cost-adjusted breakeven
TP1_CLOSE_PCT = 0.40
RUNNER_TRAIL_ATR_MULT = 2.5         # 2.5x ATR(1H) updated ONLY after confirmed 1H candle close
MIN_RR_TO_TARGET = 1.5              # Strategy structural target must offer >= 1.5R

# Realistic Paper Execution Costs & Fill Simulation
MAKER_FEE_RATE = 0.0002             # 0.02% maker fee
TAKER_FEE_RATE = 0.0005             # 0.05% taker fee
SLIPPAGE_RATE = 0.0004              # 0.04% market/stop slippage
LIMIT_QUEUE_PENETRATION_PCT = 0.0003  # Require 0.03% price penetration through limit for full fill
PARTIAL_FILL_RATIO = 0.50           # Touch-only (without penetration) simulates 50% partial fill
FUNDING_INTERVAL_HOURS = 8.0        # Perpetual funding settled every 8h (00:00, 08:00, 16:00 UTC)
DEFAULT_FUNDING_8H_RATE = 0.0001    # 0.01% fallback 8h rate if live funding unavailable

# AI Council Thresholds
AI_MIN_APPROVAL_SCORE = 76
ENABLE_LOSS_LOCKS = True            # Daily 3% risk cap enforced; no revenge risk escalation
MAX_CONSECUTIVE_LOSSES = 6          # Tracked in stats; daily 3% risk cap is primary brake
COOLDOWN_HOURS = 12

# High-Impact Session Shield (UTC Hours)
DANGER_UTC_WINDOWS = [
    (12, 25, 13, 45),
]

# API Endpoints
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
TV_SCAN_URL = "https://scanner.tradingview.com/crypto/scan"

# Multi-User Telegram Chat IDs
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_CHAT_IDS = _parse_ids(os.getenv("TELEGRAM_CHAT_ID", ""))
PRIMARY_CHAT_ID = ALLOWED_CHAT_IDS[0] if ALLOWED_CHAT_IDS else ""

PROFIT_CHAT_IDS = _parse_ids(os.getenv("PROFIT_CHAT_ID", "")) or ALLOWED_CHAT_IDS
LOSS_CHAT_IDS = _parse_ids(os.getenv("LOSS_CHAT_ID", "")) or ALLOWED_CHAT_IDS
ERROR_CHAT_IDS = _parse_ids(os.getenv("ERROR_CHAT_ID", "")) or (
    [PRIMARY_CHAT_ID] if PRIMARY_CHAT_ID else []
)

# Free AI Keys (never logged or exposed)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()

# Free Cloud Memory (Supabase)
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()

PORT = int(os.getenv("PORT", "10000"))
