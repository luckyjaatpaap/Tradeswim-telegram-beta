import os
from dotenv import load_dotenv

load_dotenv()

# --- 5-COIN SNIPER ROSTER ---
WATCHLIST = ["BTC", "ETH", "SOL", "BNB", "XRP"]
PRIMARY_TF = "15m"
TREND_TF = "1h"

# --- $1,000 PAPER TRADING ENGINE SETTINGS ---
STARTING_CAPITAL = 1000.0
BASE_RISK_PCT = 0.01            # 1% risk ($10) for 75-84 AI score
HIGH_CONV_RISK_PCT = 0.02       # 2% risk ($20) for 85+ A+ AI score
MAX_OPEN_TRADES = 2             # Max 2 active sniper trades
MAX_LEVERAGE = 5.0              # Hard leverage cap

# --- PROTECTION & KILL-SWITCH ---
DAILY_MAX_DRAWDOWN_PCT = 0.03   # -3% daily loss par auto-freeze
MAX_CONSECUTIVE_LOSSES = 3      # 3 lagatar SL par auto-freeze
COOLDOWN_HOURS = 12             # Freeze duration

# --- REALISTIC EXECUTION COSTS ---
TAKER_FEE_RATE = 0.0005         # 0.05% per side
SLIPPAGE_RATE = 0.0004          # 0.04% simulated slippage

# --- HIGH-IMPACT SESSION SHIELD (UTC Hours) ---
DANGER_UTC_WINDOWS = [
    (12, 25, 13, 45),           # US CPI/FOMC & NY Open spike window
]

# --- API ENDPOINTS ---
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
TV_SCAN_URL = "https://scanner.tradingview.com/crypto/scan"

# --- ENV KEYS ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# Optional: Alag-alag phone ringtone ke liye 3 separate private channels
PROFIT_CHAT_ID = os.getenv("PROFIT_CHAT_ID", "") or TELEGRAM_CHAT_ID
LOSS_CHAT_ID = os.getenv("LOSS_CHAT_ID", "") or TELEGRAM_CHAT_ID
ERROR_CHAT_ID = os.getenv("ERROR_CHAT_ID", "") or TELEGRAM_CHAT_ID

# Free AI Keys (Gemini Primary + Groq Optional Fallback)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")

# Free Cloud Memory (Supabase Optional - bina iske local file fallback chalega)
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")

PORT = int(os.getenv("PORT", "10000"))
