"""
Tradeswim v7 — Modules 10 & 11: Order Execution Engine & Trade Manager (Paper Only)
Implements full protective lifecycle:
  1. Pre-submission drift & invalidation checks (rejects drifted/invalid setups).
  2. Realistic 1m paper limit fills (0.02% penetration full fill, touch-only 50% partial fill).
  3. Immediate protective SL + 1.2R TP placement and verification after every fill/partial fill.
  4. Emergency Risk-Management Procedure if protective orders cannot be verified,
     on unexpected position drift, or on exchange feed disconnection while exposed.
  5. Strict prohibition against widening stop-loss after entry.
  6. 8-hour perpetual funding accrual, MFE/MAE tracking, and gross/net BTC price movement KPI.
"""
import time
from datetime import datetime, timezone
from v7_scalper.config_v7 import (
    PAPER_TRADING_ONLY,
    LIVE_TRADING_ENABLED,
    INITIAL_RR_RATIO,
    MAKER_FEE_RATE,
    TAKER_FEE_RATE,
    SLIPPAGE_RATE,
    MAX_ENTRY_SLIPPAGE_PCT,
    LIMIT_QUEUE_PENETRATION_PCT,
    PARTIAL_FILL_RATIO,
    LIMIT_ORDER_EXPIRY_MINUTES,
    FUNDING_INTERVAL_HOURS,
    DEFAULT_FUNDING_8H_RATE,
)
from v7_scalper.risk_and_sizing import (
    DailyRiskController,
    round_price_tick,
    floor_qty_step,
    utc_day_str,
    local_day_str,
)


def _iso_utc(ts_sec: float = None) -> str:
    return datetime.fromtimestamp(ts_sec if ts_sec is not None else time.time(), tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _funding_slot(ts_sec: float) -> int:
    return int(ts_sec // (FUNDING_INTERVAL_HOURS * 3600.0))


class V7ExecutionAndTradeManager:
    def __init__(self, daily_risk: DailyRiskController, starting_capital: float = 1000.0):
        if (not PAPER_TRADING_ONLY) or LIVE_TRADING_ENABLED:
            raise RuntimeError("SAFETY VIOLATION: v7 Execution Engine must remain PAPER ONLY.")
        self.daily_risk = daily_risk
        self.balance = float(starting_capital)
        self.peak_balance = float(starting_capital)
        self.pending_orders = []
        self.open_positions = []
        self.seen_signal_ids = []
        self.stats_exec = {
            "orders_submitted": 0,
            "orders_rejected": 0,
            "orders_expired": 0,
            "orders_invalidated": 0,
            "partial_fill_events": 0,
            "full_fill_events": 0,
            "emergency_closes": 0,
            "total_fees_usd": 0.0,
            "total_slippage_usd": 0.0,
            "total_funding_usd": 0.0,
        }

    def export_state(self) -> dict:
        return {
            "paper_mode": True,
            "balance": round(self.balance, 4),
            "peak_balance": round(self.peak_balance, 4),
            "pending_orders": self.pending_orders,
            "open_positions": self.open_positions,
            "seen_signal_ids": self.seen_signal_ids[-250:],
            "stats_exec": self.stats_exec,
            "daily_risk": self.daily_risk.to_dict(),
        }

    def load_state(self, saved: dict):
        if not saved:
            return
        self.balance = float(saved.get("balance", self.balance))
        self.peak_balance = float(saved.get("peak_balance", self.peak_balance))
        self.pending_orders = list(saved.get("pending_orders", []))
        self.open_positions = list(saved.get("open_positions", []))
        self.seen_signal_ids = list(saved.get("seen_signal_ids", []))
        if isinstance(saved.get("stats_exec"), dict):
            self.stats_exec.update(saved["stats_exec"])
        if isinstance(saved.get("daily_risk"), dict):
            self.daily_risk.load_state(saved["daily_risk"])

    def has_seen_signal(self, signal_id: str) -> bool:
        return signal_id in self.seen_signal_ids

    def _mark_seen(self, signal_id: str):
        if signal_id and signal_id not in self.seen_signal_ids:
            self.seen_signal_ids.append(signal_id)
            self.seen_signal_ids = self.seen_signal_ids[-250:]

    # =====================================================================
    # 1. ORDER SUBMISSION (WITH DRIFT & INVALIDATION GUARD)
    # =====================================================================

    def submit_limit_order(
        self,
        signal: dict,
        sizing: dict,
        mtf_ctx: dict,
        live_price: float,
        now_ts: float = None,
    ) -> dict:
        """Submits a simulated maker limit order after checking price drift and daily locks."""
        ts = now_ts if now_ts is not None else time.time()

        allowed, reason = self.daily_risk.can_open_new_trade(
            self.balance, len(self.open_positions), len(self.pending_orders), ts
        )
        if not allowed:
            self.stats_exec["orders_rejected"] += 1
            return {"status": "REJECTED", "reason": reason, "order": None}

        if not sizing.get("approved"):
            self.stats_exec["orders_rejected"] += 1
            return {"status": "REJECTED", "reason": sizing.get("reason", "SIZING_REJECTED"), "order": None}

        if self.has_seen_signal(signal["signal_id"]):
            return {"status": "REJECTED", "reason": "DUPLICATE_SIGNAL_ID", "order": None}

        direction = signal["direction"]
        limit_px = float(sizing["entry_price"])
        sl_px = float(sizing["stop_loss"])
        tp_px = float(sizing["take_profit"])

        # Pre-execution invalidation check
        if (direction == "LONG" and live_price <= sl_px) or (direction == "SHORT" and live_price >= sl_px):
            self.stats_exec["orders_rejected"] += 1
            self._mark_seen(signal["signal_id"])
            return {"status": "REJECTED", "reason": "INVALIDATED_BEFORE_EXECUTION", "order": None}

        # Permitted slippage / drift guard
        drift_pct = abs(live_price - limit_px) / max(limit_px, 1e-9)
        if drift_pct > MAX_ENTRY_SLIPPAGE_PCT * 4.0:
            self.stats_exec["orders_rejected"] += 1
            self._mark_seen(signal["signal_id"])
            return {
                "status": "REJECTED",
                "reason": f"ENTRY_DRIFT_TOO_FAR ({drift_pct*100:.3f}%)",
                "order": None,
            }

        # Clamp resting maker limit to passive side if market already moved slightly beyond limit within tolerance
        if direction == "LONG" and limit_px > live_price:
            if (limit_px - live_price) / live_price <= MAX_ENTRY_SLIPPAGE_PCT:
                limit_px = round_price_tick(live_price)
            else:
                self.stats_exec["orders_rejected"] += 1
                self._mark_seen(signal["signal_id"])
                return {"status": "REJECTED", "reason": "EXCEEDED_PERMITTED_SLIPPAGE", "order": None}
        elif direction == "SHORT" and limit_px < live_price:
            if (live_price - limit_px) / live_price <= MAX_ENTRY_SLIPPAGE_PCT:
                limit_px = round_price_tick(live_price)
            else:
                self.stats_exec["orders_rejected"] += 1
                self._mark_seen(signal["signal_id"])
                return {"status": "REJECTED", "reason": "EXCEEDED_PERMITTED_SLIPPAGE", "order": None}

        order = {
            "order_id": f"V7ORD_{int(ts * 1000)}",
            "signal_id": signal["signal_id"],
            "strategy": signal["strategy"],
            "merged_strategies": list(signal.get("merged_strategies", [signal["strategy"]])),
            "direction": direction,
            "score": int(signal["score"]),
            "tier": signal["tier"],
            "score_breakdown": dict(signal.get("score_breakdown", {})),
            "evidence": list(signal.get("evidence", [])),
            "market_regime": mtf_ctx.get("market_regime", "UNKNOWN"),
            "is_weekend": bool(mtf_ctx.get("is_weekend", False)),
            "limit_price": limit_px,
            "stop_loss": sl_px,
            "take_profit": tp_px,
            "planned_qty": float(sizing["qty_btc"]),
            "filled_qty": 0.0,
            "planned_notional": float(sizing["notional_usd"]),
            "risk_budget_usd": float(sizing["risk_budget_usd"]),
            "max_leverage": float(sizing["max_leverage"]),
            "created_ts": ts,
            "created_utc": _iso_utc(ts),
            "expires_ts": ts + float(LIMIT_ORDER_EXPIRY_MINUTES) * 60.0,
            "status": "OPEN_LIMIT",
        }

        self.pending_orders.append(order)
        self._mark_seen(signal["signal_id"])
        self.stats_exec["orders_submitted"] += 1
        return {"status": "SUBMITTED", "reason": "OK", "order": order}

    # =====================================================================
    # 2. PROTECTIVE ORDER PLACEMENT, VERIFICATION & EMERGENCY PROCEDURE
    # =====================================================================

    def _place_and_verify_protective_orders(self, pos: dict, now_ts: float) -> tuple:
        """
        Immediately places and verifies both protective SL and 1.2R TP orders matching filled_qty.
        Returns (verified: bool, error_reason: str).
        """
        direction = pos["direction"]
        entry = float(pos["entry_price"])
        sl = float(pos["stop_loss"])
        tp = float(pos["take_profit"])
        qty = float(pos["filled_qty"])

        if qty <= 0.0:
            pos["protective_verified"] = False
            return False, "ZERO_POSITION_QTY"

        # Validate SL & TP protective geometry
        if direction == "LONG":
            if not (sl < entry < tp):
                pos["protective_verified"] = False
                return False, f"INVALID_LONG_PROTECTIVE_LEVELS (SL {sl}, Ent {entry}, TP {tp})"
        else:
            if not (tp < entry < sl):
                pos["protective_verified"] = False
                return False, f"INVALID_SHORT_PROTECTIVE_LEVELS (TP {tp}, Ent {entry}, SL {sl})"

        # Check SL was never widened beyond initial_sl
        init_sl = float(pos["initial_sl"])
        if (direction == "LONG" and sl < init_sl - 1e-6) or (direction == "SHORT" and sl > init_sl + 1e-6):
            pos["protective_verified"] = False
            return False, "FORBIDDEN_STOP_WIDENING_DETECTED"

        # Place / sync paper protective orders
        pos["sl_order"] = {
            "order_id": f"V7SL_{pos['trade_id']}",
            "type": "STOP_MARKET",
            "trigger_price": sl,
            "qty": qty,
            "status": "ACTIVE",
            "verified_ts": now_ts,
        }
        pos["tp_order"] = {
            "order_id": f"V7TP_{pos['trade_id']}",
            "type": "TAKE_PROFIT_LIMIT",
            "trigger_price": tp,
            "qty": qty,
            "status": "ACTIVE",
            "verified_ts": now_ts,
        }

        # Verify both orders exist, are active, and cover 100% of filled_qty
        sl_ok = (
            pos["sl_order"].get("status") == "ACTIVE"
            and abs(float(pos["sl_order"].get("qty", 0.0)) - qty) < 1e-6
        )
        tp_ok = (
            pos["tp_order"].get("status") == "ACTIVE"
            and abs(float(pos["tp_order"].get("qty", 0.0)) - qty) < 1e-6
        )
        pos["protective_verified"] = bool(sl_ok and tp_ok)
        if not pos["protective_verified"]:
            return False, "PROTECTIVE_ORDER_SYNC_MISMATCH"
        return True, "OK"

    def update_stop_loss(self, pos: dict, new_sl: float, now_ts: float = None) -> tuple:
        """Strictly enforces NEVER widening stop-loss after entry."""
        new_sl = round_price_tick(new_sl)
        cur_sl = float(pos["stop_loss"])
        if pos["direction"] == "LONG" and new_sl < cur_sl:
            return False, "CANNOT_WIDEN_LONG_STOP"
        if pos["direction"] == "SHORT" and new_sl > cur_sl:
            return False, "CANNOT_WIDEN_SHORT_STOP"
        pos["stop_loss"] = new_sl
        return self._place_and_verify_protective_orders(pos, now_ts or time.time())

    def _close_position(
        self,
        pos: dict,
        raw_exit_price: float,
        exit_reason: str,
        is_maker_exit: bool,
        now_ts: float,
    ) -> dict:
        """Finalizes position close, costs, funding, MFE/MAE, gross/net price move, and daily risk ledger."""
        direction = pos["direction"]
        entry = float(pos["entry_price"])
        qty = float(pos["filled_qty"])
        notional_exit = qty * float(raw_exit_price)

        if is_maker_exit:
            fill_exit = round_price_tick(raw_exit_price)
            exit_fee = round(notional_exit * MAKER_FEE_RATE, 4)
            slip_usd = 0.0
        else:
            fill_exit = round_price_tick(
                raw_exit_price * (1.0 - SLIPPAGE_RATE) if direction == "LONG" else raw_exit_price * (1.0 + SLIPPAGE_RATE)
            )
            exit_fee = round((qty * fill_exit) * TAKER_FEE_RATE, 4)
            slip_usd = round(abs(raw_exit_price - fill_exit) * qty, 4)

        # Gross favorable price movement in USDT per 1 BTC (Section 11)
        gross_move_usdt = round((raw_exit_price - entry) if direction == "LONG" else (entry - raw_exit_price), 2)
        # Net price movement in USDT per 1 BTC after slippage & fee drag
        total_fees = round(float(pos["fees_paid"]) + exit_fee, 4)
        total_slip = round(float(pos["slippage_paid"]) + slip_usd, 4)
        total_funding = round(float(pos["funding_paid"]), 4)

        gross_pnl = (fill_exit - entry) * qty if direction == "LONG" else (entry - fill_exit) * qty
        net_pnl = round(gross_pnl - float(pos["fees_paid"]) - exit_fee + total_funding, 4)
        net_move_usdt = round(net_pnl / max(qty, 1e-9), 2)

        # Update wallet balance (entry fee & funding were already applied on fill/funding events; apply gross_pnl - exit_fee now)
        realized_delta = round(gross_pnl - exit_fee, 4)
        self.balance = round(self.balance + realized_delta, 4)
        if self.balance > self.peak_balance:
            self.peak_balance = self.balance

        self.stats_exec["total_fees_usd"] = round(self.stats_exec["total_fees_usd"] + exit_fee, 4)
        self.stats_exec["total_slippage_usd"] = round(self.stats_exec["total_slippage_usd"] + slip_usd, 4)

        risk_usd = max(float(pos.get("risk_budget_usd", 1.0)), 0.01)
        holding_min = round(max(0.0, (now_ts - float(pos["opened_ts"])) / 60.0), 2)

        closed_record = {
            "trade_id": pos["trade_id"],
            "signal_id": pos["signal_id"],
            "strategy": pos["strategy"],
            "merged_strategies": list(pos.get("merged_strategies", [pos["strategy"]])),
            "direction": direction,
            "score": int(pos["score"]),
            "tier": pos["tier"],
            "market_regime": pos.get("market_regime", "UNKNOWN"),
            "is_weekend": bool(pos.get("is_weekend", False)),
            "utc_day": utc_day_str(now_ts),
            "local_day": local_day_str(now_ts),
            "opened_ts": float(pos["opened_ts"]),
            "closed_ts": float(now_ts),
            "opened_utc": pos["opened_utc"],
            "closed_utc": _iso_utc(now_ts),
            "holding_min": holding_min,
            "entry_price": entry,
            "exit_price": fill_exit,
            "stop_loss": float(pos["stop_loss"]),
            "take_profit": float(pos["take_profit"]),
            "filled_qty": qty,
            "notional_usd": round(entry * qty, 2),
            "risk_usd": round(risk_usd, 2),
            "gross_pnl_usd": round(gross_pnl, 4),
            "fees_usd": total_fees,
            "slippage_usd": total_slip,
            "funding_usd": total_funding,
            "net_pnl_usd": net_pnl,
            "net_r": round(net_pnl / risk_usd, 3),
            "gross_move_usdt": gross_move_usdt,
            "net_move_usdt": net_move_usdt,
            "mfe_r": round(float(pos.get("mfe_r", 0.0)), 3),
            "mae_r": round(float(pos.get("mae_r", 0.0)), 3),
            "partial_fills": list(pos.get("partial_fills", [])),
            "evidence": list(pos.get("evidence", [])),
            "exit_reason": exit_reason,
            "balance_after": round(self.balance, 2),
            "segment": pos.get("segment", "PAPER_LIVE"),
        }

        # Cancel any lingering unfilled partial remainder for the same signal
        self.pending_orders = [o for o in self.pending_orders if o["signal_id"] != pos["signal_id"]]

        # Update UTC & local-time daily risk controller
        self.daily_risk.record_closed_trade(closed_record, self.balance, now_ts)
        return closed_record

    def _trigger_emergency_procedure(self, pos: dict, live_price: float, reason: str, now_ts: float) -> dict:
        """
        Emergency Risk-Management Procedure:
        Triggered if protective SL/TP cannot be verified, unexpected position mismatch occurs,
        or exchange disconnects while holding an unverified position.
        Immediately flattens position and halts new entries until operator clears.
        """
        self.stats_exec["emergency_closes"] += 1
        self.daily_risk.trigger_emergency_halt(reason)
        closed = self._close_position(
            pos,
            raw_exit_price=live_price,
            exit_reason=f"EMERGENCY_FLATTEN:{reason}",
            is_maker_exit=False,
            now_ts=now_ts,
        )
        return {"type": "EMERGENCY_CLOSED", "trade": closed, "reason": reason}

    # =====================================================================
    # 3. FILL SIMULATION & POSITION MONITORING
    # =====================================================================

    def _apply_fill(self, order: dict, fill_qty: float, fill_price: float, fill_tag: str, now_ts: float) -> tuple:
        """Creates or tops up position and IMMEDIATELY places & verifies SL + 1.2R TP."""
        fill_qty = floor_qty_step(fill_qty)
        if fill_qty <= 0.0:
            return None, False, "ZERO_FILL_QTY"

        notional = round(fill_qty * fill_price, 2)
        entry_fee = round(notional * MAKER_FEE_RATE, 4)
        self.balance = round(self.balance - entry_fee, 4)
        self.stats_exec["total_fees_usd"] = round(self.stats_exec["total_fees_usd"] + entry_fee, 4)

        fill_rec = {
            "ts": _iso_utc(now_ts),
            "price": fill_price,
            "qty": fill_qty,
            "notional_usd": notional,
            "fee_usd": entry_fee,
            "tag": fill_tag,
        }

        existing = next((p for p in self.open_positions if p["signal_id"] == order["signal_id"]), None)
        if existing is not None:
            tot_qty = round(existing["filled_qty"] + fill_qty, 6)
            avg_px = round_price_tick(
                (existing["entry_price"] * existing["filled_qty"] + fill_price * fill_qty) / max(tot_qty, 1e-9)
            )
            existing["entry_price"] = avg_px
            existing["filled_qty"] = tot_qty
            existing["notional_usd"] = round(avg_px * tot_qty, 2)
            existing["fees_paid"] = round(existing["fees_paid"] + entry_fee, 4)
            existing["partial_fills"].append(fill_rec)
            # Re-verify protective orders for exact updated quantity
            verified, err = self._place_and_verify_protective_orders(existing, now_ts)
            return existing, verified, err

        # Recalculate exact 1.2R TP from actual recorded fill price & structural SL
        sl_px = float(order["stop_loss"])
        r_dist = abs(fill_price - sl_px)
        tp_px = (
            round_price_tick(fill_price + r_dist * INITIAL_RR_RATIO)
            if order["direction"] == "LONG"
            else round_price_tick(fill_price - r_dist * INITIAL_RR_RATIO)
        )

        pos = {
            "trade_id": f"V7TRD_{int(now_ts * 1000)}",
            "signal_id": order["signal_id"],
            "strategy": order["strategy"],
            "merged_strategies": list(order["merged_strategies"]),
            "direction": order["direction"],
            "score": int(order["score"]),
            "tier": order["tier"],
            "market_regime": order.get("market_regime", "UNKNOWN"),
            "is_weekend": bool(order.get("is_weekend", False)),
            "entry_price": fill_price,
            "stop_loss": sl_px,
            "initial_sl": sl_px,
            "take_profit": tp_px,
            "r_dist": round(r_dist, 2),
            "filled_qty": fill_qty,
            "notional_usd": notional,
            "risk_budget_usd": float(order["risk_budget_usd"]) * (fill_qty / max(float(order["planned_qty"]), 1e-9)),
            "fees_paid": entry_fee,
            "slippage_paid": 0.0,
            "funding_paid": 0.0,
            "mfe_r": 0.0,
            "mae_r": 0.0,
            "opened_ts": now_ts,
            "opened_utc": _iso_utc(now_ts),
            "last_funding_slot": _funding_slot(now_ts),
            "partial_fills": [fill_rec],
            "evidence": list(order.get("evidence", [])),
            "sl_order": None,
            "tp_order": None,
            "protective_verified": False,
        }
        self.open_positions.append(pos)
        verified, err = self._place_and_verify_protective_orders(pos, now_ts)
        return pos, verified, err

    def process_pending_orders(
        self,
        live_price: float,
        closed_1m: list,
        now_ts: float = None,
    ) -> list:
        """Monitors resting scalp limit orders on closed 1m candles & live ticks."""
        ts = now_ts if now_ts is not None else time.time()
        events = []
        still_pending = []

        for o in self.pending_orders:
            direction = o["direction"]
            limit_px = float(o["limit_price"])
            sl_px = float(o["stop_loss"])
            tp_px = float(o["take_profit"])
            rem_qty = floor_qty_step(float(o["planned_qty"]) - float(o["filled_qty"]))

            if rem_qty <= 0.0:
                continue

            # 1. Expiry check
            if ts >= float(o["expires_ts"]):
                self.stats_exec["orders_expired"] += 1
                events.append({"type": "LIMIT_EXPIRED", "order": o, "reason": "Scalp limit timed out"})
                continue

            # 2. Pre-fill invalidation or runaway to TP before fill
            if float(o["filled_qty"]) <= 0.0:
                if (direction == "LONG" and live_price <= sl_px) or (direction == "SHORT" and live_price >= sl_px):
                    self.stats_exec["orders_invalidated"] += 1
                    events.append({"type": "LIMIT_INVALIDATED", "order": o, "reason": "SL breached before fill"})
                    continue
                if (direction == "LONG" and live_price >= tp_px) or (direction == "SHORT" and live_price <= tp_px):
                    self.stats_exec["orders_invalidated"] += 1
                    events.append({"type": "LIMIT_RUNAWAY_CANCELLED", "order": o, "reason": "TP reached without fill"})
                    continue

            # 3. Queue penetration vs touch-only partial fill check
            recent_1m = [c for c in (closed_1m or [])[-4:] if int(c["t"]) >= int(o["created_ts"] * 1000) - 60_000]
            touched = False
            penetrated = False

            if recent_1m:
                for b in recent_1m:
                    bl, bh = float(b["l"]), float(b["h"])
                    if direction == "LONG":
                        if bl <= limit_px:
                            touched = True
                        if bl <= limit_px * (1.0 - LIMIT_QUEUE_PENETRATION_PCT):
                            penetrated = True
                    else:
                        if bh >= limit_px:
                            touched = True
                        if bh >= limit_px * (1.0 + LIMIT_QUEUE_PENETRATION_PCT):
                            penetrated = True
            else:
                if direction == "LONG":
                    touched = live_price <= limit_px
                    penetrated = live_price <= limit_px * (1.0 - LIMIT_QUEUE_PENETRATION_PCT)
                else:
                    touched = live_price >= limit_px
                    penetrated = live_price >= limit_px * (1.0 + LIMIT_QUEUE_PENETRATION_PCT)

            if penetrated:
                pos, verified, err = self._apply_fill(o, rem_qty, limit_px, "FULL_QUEUE_PENETRATION", ts)
                o["filled_qty"] = round(float(o["filled_qty"]) + rem_qty, 6)
                self.stats_exec["full_fill_events"] += 1
                if pos is not None and not verified:
                    self.open_positions = [p for p in self.open_positions if p["trade_id"] != pos["trade_id"]]
                    events.append(self._trigger_emergency_procedure(pos, live_price, err, ts))
                elif pos is not None:
                    events.append({"type": "LIMIT_FILLED", "order": o, "position": pos})
                continue

            if touched and float(o["filled_qty"]) <= 0.0:
                part_qty = floor_qty_step(rem_qty * PARTIAL_FILL_RATIO)
                if part_qty > 0.0:
                    pos, verified, err = self._apply_fill(o, part_qty, limit_px, "TOUCH_PARTIAL_FILL", ts)
                    o["filled_qty"] = round(float(o["filled_qty"]) + part_qty, 6)
                    self.stats_exec["partial_fill_events"] += 1
                    if pos is not None and not verified:
                        self.open_positions = [p for p in self.open_positions if p["trade_id"] != pos["trade_id"]]
                        events.append(self._trigger_emergency_procedure(pos, live_price, err, ts))
                        continue
                    elif pos is not None:
                        events.append({"type": "LIMIT_PARTIAL_FILLED", "order": o, "position": pos})

            still_pending.append(o)

        self.pending_orders = still_pending
        return events

    def manage_open_positions(
        self,
        live_price: float,
        closed_1m: list = None,
        funding_8h_rate: float = DEFAULT_FUNDING_8H_RATE,
        exchange_connected: bool = True,
        now_ts: float = None,
    ) -> list:
        """
        Monitors active positions:
          - Verifies protective orders & connection integrity (emergency flatten on failure).
          - Accrues 8-hour perpetual funding & tracks MFE / MAE.
          - Conservative SL-first exit evaluation against closed 1m high/low & live price.
        """
        ts = now_ts if now_ts is not None else time.time()
        self.daily_risk.roll_utc_day_if_needed(self.balance, ts)
        events = []
        still_open = []

        for pos in self.open_positions:
            # 1. Verify protective orders & exchange health
            if not exchange_connected:
                events.append(self._trigger_emergency_procedure(pos, live_price, "EXCHANGE_DISCONNECTED_UNVERIFIED", ts))
                continue

            sl_ord = pos.get("sl_order") or {}
            tp_ord = pos.get("tp_order") or {}
            qty_ok = (
                abs(float(sl_ord.get("qty", 0.0)) - float(pos["filled_qty"])) < 1e-6
                and abs(float(tp_ord.get("qty", 0.0)) - float(pos["filled_qty"])) < 1e-6
            )
            if (not pos.get("protective_verified")) or sl_ord.get("status") != "ACTIVE" or tp_ord.get("status") != "ACTIVE" or (not qty_ok):
                events.append(self._trigger_emergency_procedure(pos, live_price, "MISSING_OR_MISMATCHED_PROTECTIVE_ORDERS", ts))
                continue

            # 2. Accrue 8-hour funding if UTC funding slot crossed
            cur_slot = _funding_slot(ts)
            prev_slot = int(pos.get("last_funding_slot", cur_slot))
            if cur_slot > prev_slot:
                slots = cur_slot - prev_slot
                notional = float(pos["entry_price"]) * float(pos["filled_qty"])
                cost = notional * float(funding_8h_rate) * slots
                fund_pnl = round(-cost if pos["direction"] == "LONG" else cost, 4)
                pos["funding_paid"] = round(float(pos["funding_paid"]) + fund_pnl, 4)
                self.balance = round(self.balance + fund_pnl, 4)
                self.stats_exec["total_funding_usd"] = round(self.stats_exec["total_funding_usd"] + fund_pnl, 4)
                pos["last_funding_slot"] = cur_slot

            # 3. Determine intrabar extreme range from latest closed 1m bars after open + live tick
            check_lo = float(live_price)
            check_hi = float(live_price)
            for b in (closed_1m or [])[-2:]:
                if int(b["t"]) >= int(pos["opened_ts"] * 1000):
                    check_lo = min(check_lo, float(b["l"]))
                    check_hi = max(check_hi, float(b["h"]))

            direction = pos["direction"]
            entry = float(pos["entry_price"])
            sl_px = float(pos["stop_loss"])
            tp_px = float(pos["take_profit"])
            r_dist = max(float(pos.get("r_dist") or abs(entry - sl_px)), 1e-9)

            # Update MFE / MAE in R-multiples
            if direction == "LONG":
                fav_r = (check_hi - entry) / r_dist
                adv_r = (check_lo - entry) / r_dist
                sl_hit = check_lo <= sl_px
                tp_hit = check_hi >= tp_px
            else:
                fav_r = (entry - check_lo) / r_dist
                adv_r = (entry - check_hi) / r_dist
                sl_hit = check_hi >= sl_px
                tp_hit = check_lo <= tp_px

            if fav_r > float(pos["mfe_r"]):
                pos["mfe_r"] = round(fav_r, 3)
            if adv_r < float(pos["mae_r"]):
                pos["mae_r"] = round(adv_r, 3)

            # 4. Conservative Exit Evaluation (SL strictly checked BEFORE TP)
            if sl_hit:
                closed = self._close_position(pos, sl_px, "STRUCTURAL_SL_HIT", is_maker_exit=False, now_ts=ts)
                events.append({"type": "CLOSED", "trade": closed, "reason": "STRUCTURAL_SL_HIT"})
            elif tp_hit:
                closed = self._close_position(pos, tp_px, "TP_1_2R_HIT", is_maker_exit=True, now_ts=ts)
                events.append({"type": "CLOSED", "trade": closed, "reason": "TP_1_2R_HIT"})
            else:
                still_open.append(pos)

        self.open_positions = still_open
        return events
