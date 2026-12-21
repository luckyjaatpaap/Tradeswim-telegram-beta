"""
Tradeswim v7 — Isolated BTC/USDT Quick Scalping Package (Paper Trading First).
Completely independent from root Tradeswim v6.3 C2 files.
"""
from v7_scalper.config_v7 import V7_VERSION, PAPER_TRADING_ONLY, LIVE_TRADING_ENABLED

if (not PAPER_TRADING_ONLY) or LIVE_TRADING_ENABLED:
    raise RuntimeError("SAFETY VIOLATION: v7_scalper must start in PAPER_TRADING_ONLY mode.")

V7_ISOLATED_PACKAGE = True
