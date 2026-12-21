"""
Tradeswim v7 — Modules 8, 9 & 12:
  - Daily Risk Controller (UTC 00:00 reset + separate local-time reporting)
  - Risk Manager & Position Sizing Engine (1% equity, 15x max lev, precision, margin & liq checks)

Hard Capital-Protection Guarantees:
  - PAPER TRADING ONLY (live trading lock enforced).
  - Risk amount = current_equity * risk_pct (leverage NEVER determines risk $).
  - Max 1 simultaneous position, max 6 daily trades, max 3 consecutive losses,
    max -3% daily loss from UTC starting equity, +3% daily profit lock.
  - Zero martingale, zero grid recovery, zero averaging down, zero revenge trading.
"""
import math
import time
from datetime import datetime, timezone, timedelta
from v7_scalper.config_v7 import (
    PAPER_TRADING_ONLY,
    LIVE_TRADING_ENABLED,
    CONTRACT_SPECS,
    LOCAL_TIMEZONE_LABEL,
    LOCAL_TIMEZONE_OFFSET_HOURS,
    STARTING_CAPITAL,
    RISK_PER_TRADE_PCT,
    INITIAL_RR_RATIO,
    MAX_LEVERAGE,
    MAX_DAILY_TRADES,
    MAX_SIMULTANEOUS_POSITIONS,
    MAX_PENDING_ORDERS,
    MAX_DAILY_LOSS_PCT,
    MAX_CONSECUTIVE_LOSSES,
    DAILY_PROFIT_LOCK_PCT,
    DAILY_MOVEMENT_OBJECTIVE_USDT,
    MIN_SL_DIST_PCT,
    MAX_SL_DIST_PCT,
    MIN_LIQ_SAFETY_MULT,
    MAX_MARGIN_UTILIZATION_PCT,
    MAX_COST_TO_REWARD_RATIO,
    MAKER_FEE_RATE,
    TAKER_FEE_RATE,
    SLIPPAGE_RATE,
    DEFAULT_FUNDING_8H_RATE,
)


def utc_day_str(ts_sec: float = None) -> str:
    dt = datetime.fromtimestamp(ts_sec if ts_sec is not None else time.time(), tz=timezone.utc)
    return dt.strftime("%Y-%m-%d")


def local_day_str(ts_sec: float = None) -> str:
    offset = timezone(timedelta(hours=float(LOCAL_TIMEZONE_OFFSET_HOURS)))
    dt = datetime.fromtimestamp(ts_sec if ts_sec is not None else time.time(), tz=offset)
    return dt.strftime("%Y-%m-%d")


def round_price_tick(price: float) -> float:
    tick = float(CONTRACT_SPECS["tick_size"])
    return round(round(float(price) / tick) * tick, 2)


def floor_qty_step(qty: float) -> float:
    """Strictly floors BTC quantity to exchange qty_step so risk never exceeds 1%."""
    step = float(CONTRACT_SPECS["qty_step"])
    if qty <= 0.0:
        return 0.0
    steps = math.floor((float(qty) + 1e-12) / step)
    return round(steps * step, 6)


# =====================================================================
# MODULE 12: DAILY RISK CONTROLLER (UTC RESET + LOCAL REPORTING)
# =====================================================================

class DailyRiskController:
    """
    Governs strict daily limits reset at 00:00 UTC exchange boundary,
    while maintaining separate local-time (e.g., IST) daily performance reporting.
    """

    def __init__(self, initial_equity: float = STARTING_CAPITAL):
        now = time.time()
        self.state = {
            "utc_day": utc_day_str(now),
            "daily_start_equity": round(float(initial_equity), 4),
            "daily_trades": 0,
            "daily_wins": 0,
            "daily_losses": 0,
            "daily_consecutive_losses": 0,
            "daily_realized_pnl_usd": 0.0,
            "daily_fees_usd": 0.0,
            "daily_funding_usd": 0.0,
            "daily_slippage_usd": 0.0,
            "daily_gross_favorable_move_usdt": 0.0,
            "daily_net_move_usdt": 0.0,
            "emergency_halt": False,
            "emergency_reason": "",
            "local_reports": {},  # Separate local-timezone daily KPI buckets
        }

    def load_state(self, saved: dict):
        if saved and isinstance(saved, dict):
            self.state.update(saved)
            self.state.setdefault("local_reports", {})
            self.state.setdefault("emergency_halt", False)
            self.state.setdefault("emergency_reason", "")

    def to_dict(self) -> dict:
        return dict(self.state)

    def roll_utc_day_if_needed(self, current_equity: float, now_ts: float = None) -> bool:
        """Resets daily risk counters strictly at the 00:00 UTC trading-day boundary."""
        day_now = utc_day_str(now_ts)
        if self.state["utc_day"] != day_now:
            self.state["utc_day"] = day_now
            self.state["daily_start_equity"] = round(float(current_equity), 4)
            self.state["daily_trades"] = 0
            self.state["daily_wins"] = 0
            self.state["daily_losses"] = 0
            self.state["daily_consecutive_losses"] = 0
            self.state["daily_realized_pnl_usd"] = 0.0
            self.state["daily_fees_usd"] = 0.0
            self.state["daily_funding_usd"] = 0.0
            self.state["daily_slippage_usd"] = 0.0
            self.state["daily_gross_favorable_move_usdt"] = 0.0
            self.state["daily_net_move_usdt"] = 0.0
            return True
        return False

    def trigger_emergency_halt(self, reason: str):
        self.state["emergency_halt"] = True
        self.state["emergency_reason"] = str(reason)

    def clear_emergency_halt(self):
        self.state["emergency_halt"] = False
        self.state["emergency_reason"] = ""

    def can_open_new_trade(
        self,
        current_equity: float,
        open_positions_count: int,
        pending_orders_count: int,
        now_ts: float = None,
    ) -> tuple:
        """Evaluates all hard daily risk locks BEFORE sizing or order submission."""
        self.roll_utc_day_if_needed(current_equity, now_ts)

        if self.state.get("emergency_halt"):
            return False, f"EMERGENCY_HALT_ACTIVE ({self.state.get('emergency_reason', 'Check logs')})"

        if open_positions_count >= MAX_SIMULTANEOUS_POSITIONS:
            return False, f"MAX_SIMULTANEOUS_POSITIONS_REACHED ({MAX_SIMULTANEOUS_POSITIONS})"

        if pending_orders_count >= MAX_PENDING_ORDERS:
            return False, f"MAX_PENDING_ORDERS_REACHED ({MAX_PENDING_ORDERS})"

        if int(self.state["daily_trades"]) >= MAX_DAILY_TRADES:
            return False, f"MAX_DAILY_TRADES_REACHED ({self.state['daily_trades']}/{MAX_DAILY_TRADES})"

        if int(self.state["daily_consecutive_losses"]) >= MAX_CONSECUTIVE_LOSSES:
            return False, f"MAX_CONSECUTIVE_LOSSES_REACHED ({self.state['daily_consecutive_losses']}/{MAX_CONSECUTIVE_LOSSES})"

        start_eq = max(float(self.state["daily_start_equity"]), 1e-6)
        daily_dd_pct = (start_eq - float(current_equity)) / start_eq
        if daily_dd_pct >= MAX_DAILY_LOSS_PCT - 1e-9:
            return False, f"DAILY_LOSS_LIMIT_REACHED (-{daily_dd_pct*100:.2f}% >= -{MAX_DAILY_LOSS_PCT*100:.1f}%)"

        daily_gain_pct = (float(current_equity) - start_eq) / start_eq
        if daily_gain_pct >= DAILY_PROFIT_LOCK_PCT - 1e-9:
            return False, f"DAILY_PROFIT_LOCK_REACHED (+{daily_gain_pct*100:.2f}% >= +{DAILY_PROFIT_LOCK_PCT*100:.1f}%)"

        return True, "OK"

    def record_closed_trade(self, trade: dict, current_equity: float, now_ts: float = None):
        """Updates UTC risk ledger AND separate local-timezone daily reporting bucket."""
        ts = now_ts if now_ts is not None else time.time()
        self.roll_utc_day_if_needed(current_equity, ts)

        net_pnl = float(trade.get("net_pnl_usd", 0.0))
        fees = float(trade.get("fees_usd", 0.0))
        funding = float(trade.get("funding_usd", 0.0))
        slip = float(trade.get("slippage_usd", 0.0))
        gross_mv = float(trade.get("gross_move_usdt", 0.0))
        net_mv = float(trade.get("net_move_usdt", 0.0))
        is_win = net_pnl > 0.0

        # 1. Exchange-aligned UTC trading-day counters
        self.state["daily_trades"] = int(self.state["daily_trades"]) + 1
        self.state["daily_realized_pnl_usd"] = round(float(self.state["daily_realized_pnl_usd"]) + net_pnl, 4)
        self.state["daily_fees_usd"] = round(float(self.state["daily_fees_usd"]) + fees, 4)
        self.state["daily_funding_usd"] = round(float(self.state["daily_funding_usd"]) + funding, 4)
        self.state["daily_slippage_usd"] = round(float(self.state["daily_slippage_usd"]) + slip, 4)
        self.state["daily_gross_favorable_move_usdt"] = round(
            float(self.state["daily_gross_favorable_move_usdt"]) + gross_mv, 2
        )
        self.state["daily_net_move_usdt"] = round(float(self.state["daily_net_move_usdt"]) + net_mv, 2)

        if is_win:
            self.state["daily_wins"] = int(self.state["daily_wins"]) + 1
            self.state["daily_consecutive_losses"] = 0
        else:
            self.state["daily_losses"] = int(self.state["daily_losses"]) + 1
            self.state["daily_consecutive_losses"] = int(self.state["daily_consecutive_losses"]) + 1

        # 2. Separate Local-Time Reporting Bucket (e.g., IST)
        l_day = local_day_str(ts)
        reports = self.state.setdefault("local_reports", {})
        bucket = reports.setdefault(
            l_day,
            {
                "local_day": l_day,
                "timezone": LOCAL_TIMEZONE_LABEL,
                "total_trades": 0,
                "winning_trades": 0,
                "losing_trades": 0,
                "daily_realized_pnl_usd": 0.0,
                "fees_usd": 0.0,
                "funding_usd": 0.0,
                "slippage_usd": 0.0,
                "gross_favorable_move_usdt": 0.0,
                "net_move_usdt": 0.0,
            },
        )
        bucket["total_trades"] += 1
        if is_win:
            bucket["winning_trades"] += 1
        else:
            bucket["losing_trades"] += 1
        bucket["daily_realized_pnl_usd"] = round(bucket["daily_realized_pnl_usd"] + net_pnl, 4)
        bucket["fees_usd"] = round(bucket["fees_usd"] + fees, 4)
        bucket["funding_usd"] = round(bucket["funding_usd"] + funding, 4)
        bucket["slippage_usd"] = round(bucket["slippage_usd"] + slip, 4)
        bucket["gross_favorable_move_usdt"] = round(bucket["gross_favorable_move_usdt"] + gross_mv, 2)
        bucket["net_move_usdt"] = round(bucket["net_move_usdt"] + net_mv, 2)

        # Retain last 45 local-day summaries
        if len(reports) > 45:
            for old_k in sorted(reports.keys())[:-45]:
                reports.pop(old_k, None)

    def get_daily_summary(self, current_equity: float, now_ts: float = None) -> dict:
        self.roll_utc_day_if_needed(current_equity, now_ts)
        start_eq = max(float(self.state["daily_start_equity"]), 1e-6)
        dd_pct = max(0.0, (start_eq - float(current_equity)) / start_eq) * 100.0
        gain_pct = ((float(current_equity) - start_eq) / start_eq) * 100.0
        l_day = local_day_str(now_ts)
        local_today = self.state.get("local_reports", {}).get(
            l_day,
            {
                "local_day": l_day,
                "timezone": LOCAL_TIMEZONE_LABEL,
                "total_trades": 0,
                "winning_trades": 0,
                "losing_trades": 0,
                "daily_realized_pnl_usd": 0.0,
                "fees_usd": 0.0,
                "funding_usd": 0.0,
                "slippage_usd": 0.0,
                "gross_favorable_move_usdt": 0.0,
                "net_move_usdt": 0.0,
            },
        )
        return {
            "utc_day": self.state["utc_day"],
            "daily_start_equity": round(start_eq, 2),
            "daily_trades": int(self.state["daily_trades"]),
            "max_daily_trades": MAX_DAILY_TRADES,
            "daily_wins": int(self.state["daily_wins"]),
            "daily_losses": int(self.state["daily_losses"]),
            "daily_consecutive_losses": int(self.state["daily_consecutive_losses"]),
            "max_consecutive_losses": MAX_CONSECUTIVE_LOSSES,
            "daily_realized_pnl_usd": round(float(self.state["daily_realized_pnl_usd"]), 2),
            "daily_drawdown_pct": round(dd_pct, 2),
            "daily_gain_pct": round(gain_pct, 2),
            "max_daily_loss_pct": round(MAX_DAILY_LOSS_PCT * 100.0, 2),
            "daily_profit_lock_pct": round(DAILY_PROFIT_LOCK_PCT * 100.0, 2),
            "gross_favorable_move_usdt": round(float(self.state["daily_gross_favorable_move_usdt"]), 2),
            "net_move_usdt": round(float(self.state["daily_net_move_usdt"]), 2),
            "movement_objective_usdt": DAILY_MOVEMENT_OBJECTIVE_USDT,
            "fees_usd": round(float(self.state["daily_fees_usd"]), 2),
            "funding_usd": round(float(self.state["daily_funding_usd"]), 2),
            "slippage_usd": round(float(self.state["daily_slippage_usd"]), 2),
            "emergency_halt": bool(self.state.get("emergency_halt", False)),
            "emergency_reason": self.state.get("emergency_reason", ""),
            "local_today": local_today,
        }


# =====================================================================
# MODULES 8 & 9: RISK MANAGER & POSITION SIZING ENGINE
# =====================================================================

class V7RiskAndSizingEngine:
    """
    Computes exact BTC contract quantity strictly from 1% equity risk budget:
      Risk amount = current_equity * risk_pct
      Position qty = floor_step(Risk amount / Effective SL distance per BTC)
    Verifies fees, slippage, funding, contract specs, margin, and 15x liquidation safety.
    """

    def __init__(self, risk_pct: float = RISK_PER_TRADE_PCT):
        if (not PAPER_TRADING_ONLY) or LIVE_TRADING_ENABLED:
            raise RuntimeError("SAFETY LOCK: v7 Risk Manager requires PAPER_TRADING_ONLY=True.")
        self.risk_pct = float(risk_pct)

    def evaluate_and_size(
        self,
        signal: dict,
        current_equity: float,
        spread_info: dict = None,
        funding_8h_rate: float = DEFAULT_FUNDING_8H_RATE,
        risk_pct_override: float = None,
    ) -> dict:
        if current_equity <= 0.0:
            return {"approved": False, "reason": "ZERO_OR_NEGATIVE_EQUITY"}

        direction = signal.get("direction")
        if direction not in ("LONG", "SHORT"):
            return {"approved": False, "reason": "INVALID_DIRECTION"}

        entry = round_price_tick(float(signal["entry_price"]))
        sl = round_price_tick(float(signal["stop_loss"]))
        tp = round_price_tick(float(signal["take_profit"]))

        sl_dist = (entry - sl) if direction == "LONG" else (sl - entry)
        tp_dist = (tp - entry) if direction == "LONG" else (entry - tp)

        if entry <= 0.0 or sl_dist <= 0.0 or tp_dist <= 0.0:
            return {"approved": False, "reason": "INVALID_SL_OR_TP_GEOMETRY"}

        # Enforce exact 1:1.2 initial RR ratio
        actual_rr = tp_dist / sl_dist
        if abs(actual_rr - INITIAL_RR_RATIO) > 0.05:
            return {"approved": False, "reason": f"RR_MISMATCH ({actual_rr:.2f} != {INITIAL_RR_RATIO:.2f})"}

        # Reject overly narrow or excessively wide structural stops
        sl_dist_pct = sl_dist / entry
        if sl_dist_pct < MIN_SL_DIST_PCT or sl_dist_pct > MAX_SL_DIST_PCT:
            return {
                "approved": False,
                "reason": f"STRUCTURAL_SL_OUT_OF_BAND ({sl_dist_pct*100:.3f}% not in {MIN_SL_DIST_PCT*100:.2f}%-{MAX_SL_DIST_PCT*100:.2f}%)",
            }

        # Cost estimation per BTC (maker entry + taker protective stop + slippage + half spread + 1 funding buffer)
        spread_frac = (
            float(spread_info.get("spread_bps", 1.5)) / 10_000.0
            if (spread_info and spread_info.get("is_valid"))
            else 0.00015
        )
        # Funding buffer only counted adversely if direction pays current rate
        adv_funding_frac = (
            max(0.0, float(funding_8h_rate))
            if direction == "LONG"
            else max(0.0, -float(funding_8h_rate))
        )
        est_cost_pct_stop = MAKER_FEE_RATE + TAKER_FEE_RATE + SLIPPAGE_RATE + (0.5 * spread_frac) + adv_funding_frac
        est_cost_pct_tp = MAKER_FEE_RATE + MAKER_FEE_RATE + (0.5 * spread_frac) + adv_funding_frac

        # Reject if estimated fees & slippage make the 1:1.2 trade unattractive
        gross_tp_pct = tp_dist / entry
        if (est_cost_pct_stop / max(gross_tp_pct, 1e-9)) > MAX_COST_TO_REWARD_RATIO:
            return {
                "approved": False,
                "reason": f"COSTS_TOO_HIGH_FOR_TP ({est_cost_pct_stop*100:.3f}% vs TP {gross_tp_pct*100:.3f}%)",
            }

        effective_sl_pct = sl_dist_pct + est_cost_pct_stop
        effective_sl_per_btc = entry * effective_sl_pct

        # Liquidation-distance safety check at max leverage (15x)
        mmr = float(CONTRACT_SPECS["maintenance_margin_rate"])
        max_lev = min(float(MAX_LEVERAGE), float(CONTRACT_SPECS["max_leverage"]))
        liq_dist_pct = (1.0 / max_lev) - mmr
        if liq_dist_pct < MIN_LIQ_SAFETY_MULT * effective_sl_pct:
            return {
                "approved": False,
                "reason": f"LIQUIDATION_SAFETY_FAIL (Liq {liq_dist_pct*100:.2f}% < {MIN_LIQ_SAFETY_MULT}x EffSL {effective_sl_pct*100:.2f}%)",
            }

        # Exact Risk-Based Position Sizing (Leverage NEVER increases risk $)
        r_pct = float(risk_pct_override if risk_pct_override is not None else self.risk_pct)
        risk_budget_usd = float(current_equity) * r_pct

        raw_qty = risk_budget_usd / max(effective_sl_per_btc, 1e-9)
        qty = floor_qty_step(raw_qty)

        # Available margin cap: reduce qty if margin exceeds MAX_MARGIN_UTILIZATION_PCT
        max_margin_usd = float(current_equity) * MAX_MARGIN_UTILIZATION_PCT
        max_notional_by_margin = max_margin_usd * max_lev
        if qty * entry > max_notional_by_margin:
            qty = floor_qty_step(max_notional_by_margin / entry)

        # Step down if estimated total stop-out loss exceeds risk budget
        step = float(CONTRACT_SPECS["qty_step"])
        while qty >= float(CONTRACT_SPECS["min_qty"]) and (qty * effective_sl_per_btc) > (risk_budget_usd * 1.0005):
            qty = round(qty - step, 6)

        min_qty = float(CONTRACT_SPECS["min_qty"])
        min_notional = float(CONTRACT_SPECS["min_notional_usd"])
        notional = round(qty * entry, 2)

        if qty < min_qty:
            return {
                "approved": False,
                "reason": f"QTY_BELOW_MIN_ORDER_SIZE ({qty:.4f} < {min_qty:.4f} BTC)",
            }
        if notional < min_notional:
            return {
                "approved": False,
                "reason": f"NOTIONAL_BELOW_MIN (${notional:.2f} < ${min_notional:.2f})",
            }

        # Effective leverage actually used (<= 15x)
        eff_leverage = min(max_lev, max(1.0, notional / max(float(current_equity), 1e-6)))
        required_margin = round(notional / max_lev, 2)
        est_max_loss_usd = round(qty * effective_sl_per_btc, 4)
        est_net_tp_usd = round(qty * (tp_dist - entry * est_cost_pct_tp), 4)
        est_entry_fee = round(notional * MAKER_FEE_RATE, 4)
        est_stop_fee = round(notional * TAKER_FEE_RATE, 4)
        est_slippage_usd = round(notional * SLIPPAGE_RATE, 4)

        if est_max_loss_usd > risk_budget_usd * 1.005:
            return {
                "approved": False,
                "reason": f"EST_LOSS_EXCEEDS_RISK_BUDGET (${est_max_loss_usd:.2f} > ${risk_budget_usd:.2f})",
            }

        plan = {
            "approved": True,
            "reason": "OK",
            "entry_price": entry,
            "stop_loss": sl,
            "take_profit": tp,
            "sl_dist": round(sl_dist, 2),
            "tp_dist": round(tp_dist, 2),
            "sl_dist_pct": round(sl_dist_pct * 100.0, 4),
            "effective_sl_pct": round(effective_sl_pct * 100.0, 4),
            "effective_sl_per_btc": round(effective_sl_per_btc, 2),
            "rr_ratio": round(actual_rr, 3),
            "risk_pct": r_pct,
            "risk_budget_usd": round(risk_budget_usd, 4),
            "est_max_loss_usd": est_max_loss_usd,
            "est_net_tp_usd": est_net_tp_usd,
            "qty_btc": qty,
            "notional_usd": notional,
            "required_margin_usd": required_margin,
            "max_leverage": max_lev,
            "effective_leverage": round(eff_leverage, 2),
            "liq_dist_pct": round(liq_dist_pct * 100.0, 2),
            "est_entry_fee_usd": est_entry_fee,
            "est_stop_fee_usd": est_stop_fee,
            "est_slippage_usd": est_slippage_usd,
        }
        return plan
