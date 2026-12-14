import os
from dotenv import load_dotenv

load_dotenv()

# --- 5-COIN SNIPER ROSTER ---
WATCHLIST = ["BTC", "ETH", "SOL", "BNB", "XRP"]
PRIMARY_TF = "15m"
TREND_TF = "1h"

# --- $1,000 PAPER TRADING ENGINE SETTINGS ---
STARTING_CAPITAL = 1000.0
BASE_RISK_PCT = 0.01        # 1% risk ($10) for 75-84 AI score
HIGH_CONV_RISK_PCT = 0.02   # 2% risk ($20) for 85+ A+ AI score
MAX_OPEN_TRADES = 2         # Ek waqt par max 2 sniper positions
MAX_LEVERAGE = 5.0          # Hard safety cap

# --- PROTECTION & KILL-SWITCH ---
DAILY_MAX_DRAWDOWN_PCT = 0.03   # -3% daily loss par freeze
MAX_CONSECUTIVE_LOSSES = 3      # 3 lagatar SL par freeze
COOLDOWN_HOURS = 12             # Freeze duration

# --- REALISTIC EXECUTION COSTS (Feature #10) ---
TAKER_FEE_RATE = 0.0005         # 0.05% per side (entry + exit)
SLIPPAGE_RATE = 0.0004          # 0.04% simulated market slippage

# --- HIGH-IMPACT SESSION SHIELD (UTC Hours) ---
# US CPI/FOMC & NY Open volatile spikes (12:25-13:45 UTC)
DANGER_UTC_WINDOWS = [
    (12, 25, 13, 45),
]

# --- API ENDPOINTS ---
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"

# --- ENV KEYS (Phase 2 mein Telegram + Gemini/Groq + Supabase add honge) ---
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")
PORT = int(os.getenv("PORT", "10000"))
