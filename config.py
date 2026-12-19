import os
from dotenv import load_dotenv

load_dotenv()


def _parse_ids(raw: str) -> list:
    return [x.strip() for x in (raw or "").split(",") if x.strip()]


# =====================================================================
# TRADESWIM v6.3 — C2 INSTITUTIONAL MULTI-STRATEGY BTC ENGINE (PAPER)
# =====================================================================
BOT_VERSION = "v6.3-c2-institutional-paper"
PAPER_TRADING_ONLY = True       # HARD LOCK: Never execute live exchange orders
LIVE_TRADING_ENABLED = False    # Requires explicit separate authorization & audit

WATCHLIST = ["BTC", "ETH"]
PRIMARY_COIN = "BTC"
ETH_DEFAULT_ENABLED = False     # BTC/USDT primary focus; ETH stays in Sleep Mode

# Multi-Timeframe Hierarchy
TREND_TF = "4h"
PRIMARY_TF = "1h"
LTF_TF = "15m"
M5_TF = "5m"
M1_TF = "1m"

# Closed-candle history depths (strictly zero unfinished higher-TF candles)
TREND_CANDLE_LIMIT = 350        # 4H (EMA 102 + macro OBs)
PRIMARY_CANDLE_LIMIT = 900      # 1H (EMA 419 + 1H OBs + 1H Major Swings/Impulses)
LTF_CANDLE_LIMIT = 200          # 15m (CHoCH, Trap Reclaim, AMD, Fib OTE)
M5_CANDLE_LIMIT = 240           # 5m (Micro-structure & refinement)
M1_CANDLE_LIMIT = 120           # 1m (Queue/partial-fill execution monitoring)

# Proven Dual EMA Configuration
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
# COMMON TREND, REGIME, VOLATILITY, SPREAD & SPIKE FILTERS (C2 PROVEN)
# =====================================================================
COMMON_FILTER_CONFIG = {
    "ema42_slope_bars": 3,             # Computed for AI Council & Radar telemetry
    "min_ema42_slope_pct": 0.00015,
    "min_ema_separation_pct": 0.0015,
    "require_price_vs_ema42": False,   # C2 proven: advisory only so valid TRAP/FIB pullbacks pass
    "require_ema42_slope": False,      # C2 proven: advisory only (Dual 1H+4H EMA is hard gate)
    "require_no_squeeze": False,       # Tracked in market_regime for AI Council audit
    "min_atr1h_pct": 0.0020,           # 0.20% min 1H ATR (blocks dead flat chop)
    "max_atr1h_pct": 0.0450,           # 4.50% max 1H ATR (blocks extreme crash chaos)
    "max_spread_bps": 8.0,             # Reject entries if bid-ask spread > 8 bps
    "spike_15m_atr_mult": 1.65,        # Opposing 15m candle body >= 1.65x ATR(15m) blocks entry
    "spike_1h_atr_mult": 1.75,         # Opposing 1H candle body >= 1.75x ATR(1H) blocks entry
    "max_data_stale_sec": 180,         # Max acceptable feed lag beyond candle close
    "min_adx_trend": 14.0,
}

MOMENTUM_15M_SPIKE_ATR = COMMON_FILTER_CONFIG["spike_15m_atr_mult"]
MOMENTUM_1H_SURGE_ATR = COMMON_FILTER_CONFIG["spike_1h_atr_mult"]

# =====================================================================
# FOUR STRATEGY ENGINE PARAMETERS (v6.3 C2 INSTITUTIONAL CALIBRATION)
# =====================================================================
SMC_CONFIG = {
    "min_score": 2,
    "max_score": 5,
    "swing_k": 3,
    "ob_lookback_bars": 8,
    "disp_atr_mult": 1.3,
    "max_ob_atr_mult": 3.5,
    "invalidation_close_pct": 0.004,
    "post_tap_expiry_4h": 2,           # 4H OB expires 2 closed 4H candles after tap
    "post_tap_expiry_1h": 6,           # 1H OB expires 6 closed 1H candles after tap
    "max_age_4h": 80,
    "max_age_1h": 140,
    "sl_atr_mult": 0.6,
    "limit_expiry_hours": 4.0,
    "runaway_cancel_r": 2.5,
}

# Engine 2: HTF 1H Major Swing Liquidity Trap + 15m Reclaim + 15m CHoCH
TRAP_CONFIG = {
    "min_score": 3,
    "max_score": 5,
    "swing_k_1h": 4,                   # Confirmed 1H major swing liquidity (zero 15m noise)
    "swing_k_15m": 2,                  # 15m CHoCH confirmation swings
    "min_sweep_pct": 0.0008,           # Min 0.08% sweep beyond 1H major swing
    "min_wick_ratio": 0.30,            # Rejection wick >= 30% of candle range
    "disp_atr_mult": 0.90,             # Directional displacement confirmation
    "choch_wait_bars_15m": 16,         # Max 16x15m (4h) to confirm 15m CHoCH after reclaim
    "sl_atr_mult": 0.6,
    "limit_expiry_hours": 4.0,
    "runaway_cancel_r": 2.5,
}

# Engine 3: AMD Sub-Engine (Confluence Booster by default; never fires standalone unless toggled)
AMD_CONFLUENCE_ONLY = True
AMD_CONFIG = {
    "confluence_only": AMD_CONFLUENCE_ONLY,
    "min_score": 4,                    # Strict 4/5 minimum
    "max_score": 5,
    "box_lengths": (10, 14, 18),       # Flexible 10-18 bar frozen accumulation range
    "max_range_atr_mult": 3.0,
    "min_boundary_touches": 2,
    "min_sweep_pct": 0.0006,
    "disp_atr_mult": 0.85,
    "dist_wait_bars": 12,
    "sl_atr_mult": 0.6,
    "limit_expiry_hours": 3.0,
    "runaway_cancel_r": 2.5,
}

# Engine 4: HTF 1H Major Impulse -> 0.618-0.786 OTE Retracement + 15m CHoCH
FIB_CONFIG = {
    "min_score": 3,                    # Fib level alone NEVER triggers
    "max_score": 5,
    "levels": (0.382, 0.500, 0.618, 0.705, 0.786),
    "entry_zone_low": 0.618,           # Proven OTE golden pocket (0.618 - 0.786)
    "entry_zone_high": 0.786,
    "swing_k_1h": 4,                   # Confirmed 1H major impulse swings
    "swing_k_15m": 2,                  # 15m CHoCH confirmation after OTE touch
    "min_impulse_atr_mult": 2.8,       # Major 1H impulse >= 2.8x ATR(1H)
    "max_impulse_age_1h": 30,          # Impulse end within last 30 closed 1H bars
    "max_leg_bars_1h": 36,             # Impulse origin within 36 1H bars of end
    "choch_wait_bars_15m": 16,
    "sl_atr_mult": 0.6,
    "ext_tp1": 1.272,
    "ext_tp2": 1.618,
    "limit_expiry_hours": 4.0,
    "runaway_cancel_r": 2.5,
}

# Backwards-compatible alias for chart/UI references
COIN_SMC_CONFIG = {
    "BTC": {
        "entry_mode": "C2_MULTI_STRATEGY_LIMIT",
        "exit_mode": "EXIT_B_2R_RUNNER",
        "min_poi": SMC_CONFIG["min_score"],
        "sl_atr_mult": SMC_CONFIG["sl_atr_mult"],
        "min_sl_pct": 0.005,
        "max_sl_pct": 0.035,
        "tp1_r": 2.0,
        "tp1_close_pct": 0.30,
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
STANDARD_RISK_PCT = 0.0050      # 0.50% of equity per trade (proven C2 paper config)
STRONG_RISK_PCT = 0.0050        # Retained at 0.50% until live paper sample validates scaling
A_PLUS_RISK_PCT = 0.0050
BASE_RISK_PCT = STANDARD_RISK_PCT
HIGH_CONV_RISK_PCT = A_PLUS_RISK_PCT

DAILY_MAX_PLANNED_RISK_PCT = 0.03   # Hard 3.0% aggregate planned daily risk cap (00:00 UTC reset)
DAILY_MAX_DRAWDOWN_PCT = 0.03       # Stop new entries at -3% realized daily loss
ENABLE_DAILY_PROFIT_LOCK = False
DAILY_PROFIT_LOCK_PCT = 0.03

MAX_OPEN_BTC_POSITIONS = 1          # Strictly max 1 open BTC/USDT position at a time
MAX_OPEN_TRADES = 1
MAX_PENDING_ORDERS = 1

# Structural Stop-Loss & 15x Leverage Safety
MIN_SL_DIST_PCT = 0.005             # 0.50% minimum permitted structural SL distance
MAX_SL_DIST_PCT = 0.035             # 3.50% maximum permitted structural SL distance
TRADE_LEVERAGE = 15.0
MAX_LEVERAGE = 15.0
MAINTENANCE_MARGIN_RATE = 0.004     # 0.40% exchange maintenance margin tier
MIN_LIQ_SAFETY_MULT = 1.35          # Liquidation distance >= 1.35x (SL dist + est costs)
MAX_MARGIN_UTILIZATION_PCT = 0.60

# Exit B (Proven C2 Winner): 30% @ +2.0R + Cost-Adj BE + 70% Confirmed 1H-Close 2.5x ATR Trail
TP1_R_MULTIPLE = 2.0
TP1_CLOSE_PCT = 0.30
RUNNER_TRAIL_ATR_MULT = 2.5
MIN_RR_TO_TARGET = 3.5              # Optional structural TP2 only approved cleanly above 2.0R lock

# Realistic Paper Execution Costs & Fill Simulation
MAKER_FEE_RATE = 0.0002             # 0.02% maker fee
TAKER_FEE_RATE = 0.0005             # 0.05% taker fee
SLIPPAGE_RATE = 0.0004              # 0.04% market/stop slippage
LIMIT_QUEUE_PENETRATION_PCT = 0.0003  # 0.03% penetration for full fill
PARTIAL_FILL_RATIO = 0.50           # Touch-only simulates 50% partial fill
FUNDING_INTERVAL_HOURS = 8.0        # Perpetual funding settled every 8h UTC
DEFAULT_FUNDING_8H_RATE = 0.0001

# AI Council Thresholds
AI_MIN_APPROVAL_SCORE = 76
ENABLE_LOSS_LOCKS = True
MAX_CONSECUTIVE_LOSSES = 6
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
