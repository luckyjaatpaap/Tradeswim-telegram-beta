import os
from dotenv import load_dotenv

load_dotenv()


def _parse_ids(raw: str) -> list:
    return [x.strip() for x in (raw or "").split(",") if x.strip()]


# --- TRADESWIM v3: RESEARCH-PROVEN BTC & ETH ENGINE ---
WATCHLIST = ["BTC", "ETH"]
PRIMARY_TF = "1h"
TREND_TF = "4h"

# Deep history limits taaki EMA 419 & EMA 482 100% accurately converge hon
PRIMARY_CANDLE_LIMIT = 1000
TREND_CANDLE_LIMIT = 400

# 9.3-Year Exhaustive Backtest Proven EMA Pairs (79,401 combinations tested)
COIN_EMA_CONFIG = {
    "BTC": {
        "1h": (42, 419),   # +95.4% OOS ROI | 5/5 WF Folds | 99% Top-100 Survival
        "4h": (11, 102),   # +82.9% OOS ROI | 5/5 WF Folds | 100% Top-100 Survival
        "1d": (2, 50),
    },
    "ETH": {
        "1h": (37, 482),   # +192.2% OOS ROI | 5/5 WF Folds
        "4h": (2, 169),    # +272.3% OOS ROI | 5/5 WF Folds
        "1d": (7, 114),
    },
}

# Default fallback pair
EMA_FAST = 42
EMA_SLOW = 419

# --- $1,000 PAPER TRADING ENGINE SETTINGS ---
STARTING_CAPITAL = 1000.0
BASE_RISK_PCT = 0.01            # 1% risk for 75-84 AI score
HIGH_CONV_RISK_PCT = 0.02       # 2% risk for 85+ A+ AI score
MAX_OPEN_TRADES = 2             # Max 2 active positions (opposite sides via Correlation Lock)
MAX_LEVERAGE = 4.0              # Conservative trend-following leverage cap

# --- PROTECTION & KILL-SWITCH ---
DAILY_MAX_DRAWDOWN_PCT = 0.03   # -3% daily loss par auto-freeze
MAX_CONSECUTIVE_LOSSES = 3      # 3 lagatar SL par auto-freeze
COOLDOWN_HOURS = 12             # Freeze duration

# --- REALISTIC EXECUTION COSTS ---
TAKER_FEE_RATE = 0.0005         # 0.05% per side
SLIPPAGE_RATE = 0.0004          # 0.04% simulated slippage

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
