"""
Tradeswim v7 — Independent Configuration (BTC/USDT Quick Scalping Bot)
Does NOT import or modify any Tradeswim v6.3 configuration.
All parameters are editable here for paper trading and sensitivity testing.
"""
import os
from dotenv import load_dotenv

load_dotenv()

# =====================================================================
# 1. VERSION & HARD PAPER-TRADING SAFETY LOCK
# =====================================================================
V7_VERSION = "v7.0-quick-scalper-paper"
PAPER_TRADING_ONLY = True       # HARD LOCK: Never send live exchange orders
LIVE_TRADING_ENABLED = False    # Never automatically switched to live

# =====================================================================
# 2. INSTRUMENT, CONTRACT SPECIFICATIONS & TIMEFRAMES
# =====================================================================
SYMBOL = "BTCUSDT"
COIN = "BTC"
MARKET_TYPE = "PERPETUAL_FUTURES"
ALLOWED_DIRECTIONS = ("LONG", "SHORT")

# Binance USDT-M BTCUSDT Perpetual contract precision specs
CONTRACT_SPECS = {
    "tick_size": 0.1,             # Price increment ($0.10)
    "qty_step": 0.001,            # Quantity increment (0.001 BTC)
    "min_qty": 0.001,             # Minimum order size in BTC
    "min_notional_usd": 5.0,      # Minimum notional value in USDT
    "max_leverage": 15.0,         # Hard leverage cap (never determines risk $)
    "maintenance_margin_rate": 0.004,  # 0.40% tier-1 MMR
}

# Timeframe Hierarchy (Strictly Closed Candles Only)
EXEC_TF = "1m"       # Primary execution & entry timing
SETUP_TF = "5m"      # Setups, sweeps, OBs, impulses, traps
TREND_TF = "15m"     # Trend alignment & key structural levels
CONTEXT_TF = "1h"    # Broader HTF trend & liquidity context

CANDLE_LIMITS = {
    "1m": 180,       # 3 hours of 1m bars
    "5m": 240,       # 20 hours of 5m bars
    "15m": 200,      # 50 hours of 15m bars
    "1h": 200,       # ~8 days of 1h bars
}

# Local reporting timezone (UTC 00:00 strictly governs daily risk reset)
LOCAL_TIMEZONE_LABEL = os.getenv("V7_LOCAL_TZ_LABEL", "IST")
LOCAL_TIMEZONE_OFFSET_HOURS = float(os.getenv("V7_LOCAL_TZ_OFFSET", "5.5"))

# =====================================================================
# 3. RISK MANAGEMENT, SIZING & DAILY CONTROLS
# =====================================================================
STARTING_CAPITAL = float(os.getenv("V7_STARTING_CAPITAL", "1000.0"))
RISK_PER_TRADE_PCT = 0.01          # 1.0% of current equity per trade
INITIAL_RR_RATIO = 1.2             # Fixed 1:1.2 initial Risk-to-Reward (TP = SL * 1.2)
MAX_LEVERAGE = 15.0

MAX_DAILY_TRADES = 6               # Hard daily cap (desired: 3-6 on quality days)
DESIRED_DAILY_TRADES_MIN = 3
DESIRED_DAILY_TRADES_MAX = 6
MAX_SIMULTANEOUS_POSITIONS = 1     # Strictly 1 open BTC position at a time
MAX_PENDING_ORDERS = 1

MAX_DAILY_LOSS_PCT = 0.03          # -3.0% of starting UTC daily equity -> stop entries
MAX_CONSECUTIVE_LOSSES = 3         # 3 consecutive losses -> stop for rest of UTC day
DAILY_PROFIT_LOCK_PCT = 0.03       # +3.0% daily gain -> lock profits for rest of UTC day

# Reporting KPI only (NEVER used as individual trade TP or to force entries)
DAILY_MOVEMENT_OBJECTIVE_USDT = (500.0, 1000.0)

# Structural SL guardrails (never use arbitrary fixed stops)
MIN_SL_DIST_PCT = 0.0022           # 0.22% min SL so fees/slippage don't destroy 1:1.2 RR
MAX_SL_DIST_PCT = 0.0120           # 1.20% max structural SL for quick scalping
MIN_LIQ_SAFETY_MULT = 1.50         # Liquidation distance >= 1.50x effective stop distance
MAX_MARGIN_UTILIZATION_PCT = 0.70  # Max 70% of available equity committed as margin
MAX_COST_TO_REWARD_RATIO = 0.28    # Reject if estimated fees+slippage > 28% of gross TP

# =====================================================================
# 4. REALISTIC EXECUTION ASSUMPTIONS (PAPER & BACKTEST PARITY)
# =====================================================================
MAKER_FEE_RATE = 0.0002            # 0.02% maker fee
TAKER_FEE_RATE = 0.0005            # 0.05% taker fee
SLIPPAGE_RATE = 0.0003             # 0.03% realistic slippage on market/stop fills
MAX_ENTRY_SLIPPAGE_PCT = 0.0010    # 0.10% max adverse entry drift before rejecting fill
LIMIT_QUEUE_PENETRATION_PCT = 0.0002  # 0.02% penetration through limit for full fill
PARTIAL_FILL_RATIO = 0.50          # Touch-only fills 50%
LIMIT_ORDER_EXPIRY_MINUTES = 15    # Unfilled scalp limit expires after 15 mins
FUNDING_INTERVAL_HOURS = 8.0       # UTC 00:00, 08:00, 16:00
DEFAULT_FUNDING_8H_RATE = 0.0001   # 0.01% fallback when live rate unavailable

# =====================================================================
# 5. WEIGHTED SIGNAL SCORING (MAX 100 POINTS)
# =====================================================================
SCORING_WEIGHTS = {
    "trend_15m": 15,         # 15m trend alignment
    "liquidity_sweep": 20,   # Confirmed liquidity sweep
    "bos_choch": 15,         # Confirmed BOS or CHoCH
    "confirm_1m": 20,        # 1m confirmation & rejection
    "relative_volume": 10,   # Relative volume expansion
    "fib_confluence": 10,    # 0.500-0.618 / valid Fib confluence
    "amd_confluence": 10,    # AMD accumulation->manipulation->distribution booster
}
MIN_QUALIFIED_SCORE = 70     # < 70: Reject | 70-79: Qualified | 80-100: Strong
MIN_STRONG_SCORE = 80

# =====================================================================
# 6. FOUR STRATEGY ENGINE PARAMETERS
# =====================================================================
SMC_SCALP_CFG = {
    "swing_k_5m": 2,
    "swing_k_15m": 2,
    "eq_tolerance_pct": 0.0008,      # 0.08% tolerance for Equal Highs / Equal Lows
    "disp_atr_mult": 1.15,           # Displacement candle body >= 1.15x ATR(5m)
    "ob_lookback_bars": 6,
    "max_ob_atr_mult": 3.0,
    "ob_max_age_5m": 36,             # 3 hours max OB age on 5m
    "sl_atr_buffer_5m": 0.25,        # Tight structural buffer beyond invalidation
}

TRAP_SCALP_CFG = {
    "swing_k_5m": 3,
    "swing_k_15m": 2,
    "eq_tolerance_pct": 0.0008,
    "min_sweep_pct": 0.0004,         # Min 0.04% wick beyond key level
    "min_wick_ratio": 0.35,          # Rejection wick >= 35% of candle range
    "min_rvol_sweep": 1.20,          # Relative volume expansion on sweep/reversal
    "sl_atr_buffer_5m": 0.25,
}

FIB_SCALP_CFG = {
    "swing_k_5m": 3,
    "min_impulse_atr_mult": 2.4,     # Strong 5m impulse >= 2.4x ATR(5m)
    "max_impulse_age_5m": 24,        # Impulse ended within last 2 hours
    "levels": (0.382, 0.500, 0.618, 0.705),
    "priority_zone": (0.500, 0.618),
    "allowed_zone": (0.382, 0.705),
    "sl_atr_buffer_5m": 0.25,
}

AMD_FILTER_CFG = {
    "confluence_only": True,         # HARD RULE: AMD NEVER independently opens positions
    "box_lengths_5m": (8, 12, 16),   # 40m-80m consolidation box on 5m
    "max_box_atr_mult": 2.6,
    "min_touches": 2,
    "min_sweep_pct": 0.0004,
    "disp_atr_mult": 0.90,
    "dist_wait_bars_5m": 8,
}

# =====================================================================
# 7. DYNAMIC MARKET QUALITY & WEEKEND FILTERS
# =====================================================================
MARKET_QUALITY_CFG = {
    "min_atr_5m_pct": 0.0009,        # 0.09% min 5m ATR (blocks dead flat tape)
    "max_atr_5m_pct": 0.0150,        # 1.50% max 5m ATR (blocks extreme flash chaos)
    "min_adx_15m": 15.0,             # Below 15 = weak/trendless chop
    "strong_adx_15m": 24.0,
    "max_choppiness_15m": 61.8,      # Standard Choppiness Index sideways cutoff
    "min_rvol_5m": 0.65,             # Below 0.65x 20-bar avg volume = low volume restrict
    "strong_rvol_5m": 1.15,          # Relative volume bonus threshold
    "max_spread_bps": 4.0,           # Tight scalp spread limit (reject > 4 bps)
    "max_data_stale_sec": 90,        # Strict 1m scalp freshness limit
    # Weekend dynamic rules (never auto-disabled; enabled when conditions are healthy)
    "weekend_min_rvol_5m": 0.85,
    "weekend_max_spread_bps": 3.0,
    "weekend_min_atr_5m_pct": 0.0011,
    "weekend_max_choppiness_15m": 58.0,
}

# =====================================================================
# 8. INDEPENDENT PERSISTENCE & DASHBOARD SETTINGS
# =====================================================================
V7_DATA_DIR = os.getenv("V7_DATA_DIR", "v7_data")
V7_STATE_FILE = os.path.join(V7_DATA_DIR, "v7_wallet_state.json")
V7_JOURNAL_CSV = os.path.join(V7_DATA_DIR, "v7_trade_journal.csv")
V7_EXECUTION_LOG = os.path.join(V7_DATA_DIR, "v7_execution.log")

# Optional dedicated Telegram alerts for v7 (leave unset to run CLI/HTTP dashboard only)
V7_TELEGRAM_BOT_TOKEN = os.getenv("V7_TELEGRAM_BOT_TOKEN", "").strip()
V7_TELEGRAM_CHAT_ID = os.getenv("V7_TELEGRAM_CHAT_ID", "").strip()
V7_DASHBOARD_PORT = int(os.getenv("V7_PORT", "10007"))
