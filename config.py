import os
from dotenv import load_dotenv

load_dotenv()


def _parse_ids(raw: str) -> list:
    return [x.strip() for x in (raw or "").split(",") if x.strip()]


# --- TRADESWIM v4.5: BTC 100% SNIPER + ETH SLEEP MODE ---
WATCHLIST = ["BTC", "ETH"]
PRIMARY_COIN = "BTC"
ETH_DEFAULT_ENABLED = False     # Default Sleep Mode (Bot ke Controls se kabhi bhi ON kar sakte ho)

PRIMARY_TF = "1h"
TREND_TF = "4h"
LTF_TF = "15m"

# Deep history limits for exact EMA 419/482 + 4H/1H OB + 15m CHoCH
PRIMARY_CANDLE_LIMIT = 1000
TREND_CANDLE_LIMIT = 400
LTF_CANDLE_LIMIT = 160

# 9.3-Year Exhaustive Backtest Proven EMA Pairs (79,401 combinations tested)
COIN_EMA_CONFIG = {
    "BTC": {
        "1h": (42, 419),   # +95.4% OOS ROI | 5/5 WF Folds | 99% Top-100 Survival
        "4h": (11, 102),   # +82.9% OOS ROI | 5/5 WF Folds | 100% Top-100 Survival
        "1d": (2, 50),
    },
    "ETH": {
        "1h": (37, 482),   # +192.2% OOS ROI | 5/5 WF Folds (Ready whenever woken up)
        "4h": (2, 169),    # +272.3% OOS ROI | 5/5 WF Folds
        "1d": (7, 114),
    },
}

# 9.3-Year Proven SMC Swing v2 Per-Coin Optimization
COIN_SMC_CONFIG = {
    "BTC": {
        "entry_mode": "CHOCH_LIMIT",       # V2-3/V2-4: 4H->1H OB + 15m CHoCH + 50% OTE Limit
        "exit_mode": "RUNNER_BE",          # 30%@2R + BE + 2.5x ATR(1H) Trail + 1H EMA Flip
        "min_poi": 2,                      # POI 2+ base (1% risk), POI 3+ or SL Hunt = A+ (1.5% risk)
        "sl_atr_mult": 0.6,                # 0.6x ATR(1H) structural SL buffer
        "trail_atr_mult": 2.5,             # Wide runner trail after 2R
        "limit_expiry_hours": 4.0,         # 16 x 15m bars
        "max_ob_dist_pct": 5.0,
    },
    "ETH": {
        "entry_mode": "DIRECT_OB_LIMIT",   # V2-8: High POI 3+ 4H->1H OB Edge Limit (Sleep until enabled)
        "exit_mode": "NO_BE_WIDE_TRAIL",   # No early BE! Arm 3.0x ATR(1H) wide trail at 2R
        "min_poi": 3,
        "sl_atr_mult": 0.6,
        "trail_atr_mult": 3.0,
        "limit_expiry_hours": 8.0,
        "max_ob_dist_pct": 4.5,
    },
}

# Momentum Spike / Exhaustion Guard (Stops entering against violent pumps/dumps)
MOMENTUM_15M_SPIKE_ATR = 1.45   # Opposing 15m candle body >= 1.45x ATR(15m) -> block
MOMENTUM_1H_SURGE_ATR = 1.55    # Opposing 1H marubozu body >= 1.55x ATR(1H) -> block & cancel pending

# Default fallback pair
EMA_FAST = 42
EMA_SLOW = 419

# --- $1,000 PAPER TRADING ENGINE SETTINGS ---
STARTING_CAPITAL = 1000.0
BASE_RISK_PCT = 0.01            # 1.0% risk ($10) for Base Valid Setup
HIGH_CONV_RISK_PCT = 0.015      # 1.5% risk ($15) for A+ Sniper (Smooth Equity Cap)
MAX_OPEN_TRADES = 2             # Max 2 active/armed positions (Correlation Lock enforced)
MAX_LEVERAGE = 4.0              # Conservative trend-following leverage cap

# --- PROTECTION & KILL-SWITCH ---
DAILY_MAX_DRAWDOWN_PCT = 0.03   # -3% daily loss par auto-freeze
MAX_CONSECUTIVE_LOSSES = 3      # 3 lagatar SL par auto-freeze
COOLDOWN_HOURS = 12             # Freeze duration

# --- REALISTIC EXECUTION COSTS ---
MAKER_FEE_RATE = 0.0002         # 0.02% Maker fee on SMC Limit fills & limit TP1
TAKER_FEE_RATE = 0.0005         # 0.05% Taker fee on SL / EMA-flip market exits
SLIPPAGE_RATE = 0.0004          # 0.04% slippage on stop/market exits (0% on limit fills)

# --- HIGH-IMPACT SESSION SHIELD (UTC Hours) ---
DANGER_UTC_WINDOWS = [
    (12, 25, 13, 45),
]

# --- API ENDPOINTS ---
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
TV_SCAN_URL = "https://scanner.tradingview.com/crypto/scan"

# --- MULTI-USER TELEGRAM CHAT IDS ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ALLOWED_CHAT_IDS = _parse_ids(os.getenv("TELEGRAM_CHAT_ID", ""))
PRIMARY_CHAT_ID = ALLOWED_CHAT_IDS[0] if ALLOWED_CHAT_IDS else ""

PROFIT_CHAT_IDS = _parse_ids(os.getenv("PROFIT_CHAT_ID", "")) or ALLOWED_CHAT_IDS
LOSS_CHAT_IDS = _parse_ids(os.getenv("LOSS_CHAT_ID", "")) or ALLOWED_CHAT_IDS
ERROR_CHAT_IDS = _parse_ids(os.getenv("ERROR_CHAT_ID", "")) or (
    [PRIMARY_CHAT_ID] if PRIMARY_CHAT_ID else []
)

# Free AI Keys
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()

# Free Cloud Memory (Supabase)
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()

PORT = int(os.getenv("PORT", "10000"))
