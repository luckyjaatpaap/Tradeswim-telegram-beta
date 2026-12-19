import os
from dotenv import load_dotenv

load_dotenv()


def _parse_ids(raw: str) -> list:
    return [x.strip() for x in (raw or "").split(",") if x.strip()]


# --- TRADESWIM v6: 15x FAST-LOCK + UNCAPPED RUNNER (ZERO LOCKS PAPER MODE) ---
WATCHLIST = ["BTC", "ETH"]
PRIMARY_COIN = "BTC"
ETH_DEFAULT_ENABLED = False     # Default Sleep Mode (Controls se kabhi bhi wake kar sakte ho)

PRIMARY_TF = "1h"
TREND_TF = "4h"
LTF_TF = "15m"

# Deep history limits for exact EMA 419/482 + 4H/1H OB + 15m CHoCH
PRIMARY_CANDLE_LIMIT = 1000
TREND_CANDLE_LIMIT = 400
LTF_CANDLE_LIMIT = 160

# 9.3-Year Exhaustive Backtest Proven EMA Pairs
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

# Tradeswim v6 Proven Hybrid (H4 + H6): 40% Fast Book @ 1.5R + BE + 60% Uncapped Runner
COIN_SMC_CONFIG = {
    "BTC": {
        "entry_mode": "CHOCH_LIMIT",       # 4H->1H Virgin OB + 15m CHoCH + 50% OTE Limit
        "exit_mode": "FAST_LOCK_RUNNER",   # 40%@1.5R + BE + 60% 2.5x ATR(1H) Uncapped Runner
        "min_poi": 2,                      # POI 2+ base, POI 3+ or SL Hunt = A+
        "sl_atr_mult": 0.6,                # 0.6x ATR(1H) structural SL buffer
        "min_sl_pct": 0.005,               # Min 0.5% SL
        "max_sl_pct": 0.035,               # Max 3.5% SL -> safe distance from 15x liquidation (~6.2%)
        "tp1_r": 1.5,                      # Fast 1.5R profit lock & breakeven
        "tp1_close_pct": 0.40,             # Book 40% at 1.5R, ride 60% uncapped
        "trail_atr_mult": 2.5,             # Wide runner trail after 1.5R
        "limit_expiry_hours": 4.0,         # 16 x 15m bars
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

# Momentum Spike Guard (Only blocks extreme vertical spikes against entry)
MOMENTUM_15M_SPIKE_ATR = 1.65
MOMENTUM_1H_SURGE_ATR = 1.75

# Default fallback pair
EMA_FAST = 42
EMA_SLOW = 419

# --- $1,000 PAPER TRADING ENGINE SETTINGS (15x LEVERAGE) ---
STARTING_CAPITAL = 1000.0
BASE_RISK_PCT = 0.0125          # 1.25% wallet risk (~$12.50) for Base Valid Setup
HIGH_CONV_RISK_PCT = 0.0175     # 1.75% wallet risk (~$17.50) for A+ Sniper Setup
MAX_OPEN_TRADES = 2
TRADE_LEVERAGE = 15.0           # Fixed 15x leverage on margin (high ROI efficiency, SL capped <= 3.5%)
MAX_LEVERAGE = 15.0

# --- FAST PAPER-TESTING MODE (LOCKS DISABLED SO BOT NEVER FREEZES) ---
ENABLE_LOSS_LOCKS = False       # False = Zero 24h side-locks / zero 3-SL freeze during paper testing
DAILY_MAX_DRAWDOWN_PCT = 0.03
MAX_CONSECUTIVE_LOSSES = 3
COOLDOWN_HOURS = 12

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
