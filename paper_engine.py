"""
Tradeswim v6.2 — Risk Management, Realistic Paper Order Simulator & Journal Engine.
PAPER-TRADING MODE ONLY — Live exchange execution is strictly forbidden.
Key Guarantees:
  - Hard 3.0% aggregate daily planned risk budget (resets 00:00 UTC) across ALL engines.
  - Initial 0.50% risk per trade; NEVER escalates risk after losses.
  - Strictly max 1 open BTC/USDT position and max 1 pending order at a time.
  - Structural SL band (0.5%-3.5%) + 15x maintenance-margin & liquidation-distance check.
  - Realistic 1m fill simulation: queue penetration for full fill, touch-only = 50% partial fill,
    fees, spread, slippage, and 8-hour perpetual funding accrual.
  - Confirmed 1H candle close trailing stop (2.5x ATR(1H), never loosened) after +1.5R (40% book + cost-adjusted BE).
  - Separate deterministic & AI audit logging + per-strategy stats + MFE/MAE journal.
"""
import json
import os
import time
import aiohttp
from datetime import datetime, timezone
from config import (
    PAPER_TRADING_ONLY,
    LIVE_TRADING_ENABLED,
    ETH_DEFAULT_ENABLED,
    STARTING_CAPITAL,
    STANDARD_RISK_PCT,
    STRONG_RISK_PCT,
    A_PLUS_RISK_PCT,
    DAILY_MAX_PLANNED_RISK_PCT,
    DAILY_MAX_DRAWDOWN_PCT,
    ENABLE_DAILY_PROFIT_LOCK,
    DAILY_PROFIT_LOCK_PCT,
    MAX_OPEN_BTC_POSITIONS,
    MAX_PENDING_ORDERS,
    MIN_SL_DIST_PCT,
    MAX_SL_DIST_PCT,
    TRADE_LEVERAGE,
    MAINTENANCE_MARGIN_RATE,
    MIN_LIQ_SAFETY_MULT,
    MAX_MARGIN_UTILIZATION_PCT,
    TP1_R_MULTIPLE,
    TP1_CLOSE_PCT,
    RUNNER_TRAIL_ATR_MULT,
    MIN_RR_TO_TARGET,
    MAKER_FEE_RATE,
    TAKER_FEE_RATE,
    SLIPPAGE_RATE,
    LIMIT_QUEUE_PENETRATION_PCT,
    PARTIAL_FILL_RATIO,
    FUNDING_INTERVAL_HOURS,
    DEFAULT_FUNDING_8H_RATE,
    SUPABASE_URL,
    SUPABASE_KEY,
)

LOCAL_STATE_FILE = "wallet_state.json"
TRACKED_STRATEGIES = ("SMC", "TRAP", "AMD", "FIB")


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _funding_slot_index(ts_sec: float) -> int:
    """Monotonic index of 8-hour UTC funding timestamps (00:00, 08:00, 16:00 UTC)."""
    return int(ts_sec // (FUNDING_INTERVAL_HOURS * 3600.0))


class PaperTradingEngine:
    def __init__(self):
        if (not PAPER_TRADING_ONLY) or LIVE_TRADING_ENABLED:
            raise RuntimeError("SAFETY VIOLATION: Tradeswim v6.2 must operate in PAPER-TRADING MODE ONLY.")

        self.state = {
            "paper_mode": True,
            "balance": STARTING_CAPITAL,
            "peak_balance": STARTING_CAPITAL,
            "daily_start_balance": STARTING_CAPITAL,
            "last_day": _utc_day(),
            "daily_planned_risk_used_usd": 0.0,
            "daily_realized_pnl_usd": 0.0,
            "consecutive_losses": 0,
            "total_fees_paid": 0.0,
            "total_slippage_paid": 0.0,
            "total_funding_net": 0.0,
            "missed_limit_fills": 0,
            "partial_fill_events": 0,
            "eth_enabled": ETH_DEFAULT_ENABLED,
            "open_trades": [],
            "pending_orders": [],
            "used_setup_ids": [],
            "used_event_keys": [],
            "closed_trades": [],
            "audit_log": [],
            "risk_breaches": [],
            "lessons": [],
        }
        self.cloud_connected = False
        self.cloud_status = "Not checked yet"

    def _sb_base_url(self) -> str:
        return (SUPABASE_URL or "").strip().rstrip("/")

    def _sb_headers(self, extra: dict = None) -> dict:
        key = (SUPABASE_KEY or "").strip()
        headers = {"apikey": key}
        if key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {key}"
        if extra:
            headers.update(extra)
        return headers

    def _ensure_schema(self):
        self.state["paper_mode"] = True
        self.state.setdefault("daily_planned_risk_used_usd", 0.0)
        self.state.setdefault("daily_realized_pnl_usd", 0.0)
        self.state.setdefault("total_slippage_paid", 0.0)
        self.state.setdefault("total_funding_net", 0.0)
        self.state.setdefault("missed_limit_fills", 0)
        self.state.setdefault("partial_fill_events", 0)
        self.state.setdefault("eth_enabled", ETH_DEFAULT_ENABLED)
        self.state.setdefault("open_trades", [])
        self.state.setdefault("pending_orders", [])
        self.state.setdefault("used_setup_ids", [])
        self.state.setdefault("used_event_keys", [])
        self.state.setdefault("closed_trades", [])
        self.state.setdefault("audit_log", [])
        self.state.setdefault("risk_breaches", [])
        self.state.setdefault("lessons", [])

    def is_eth_enabled(self) -> bool:
        return bool(self.state.get("eth_enabled", ETH_DEFAULT_ENABLED))

    def has_active_coin(self, coin: str) -> bool:
        for item in self.state.get("open_trades", []) + self.state.get("pending_orders", []):
            if item.get("coin") == coin:
                return True
        return False

    # ================= CLOUD PERSISTENCE & AUDIT LOGGING =================

    async def load(self, session: aiohttp.ClientSession):
        base_url = self._sb_base_url()
        key = (SUPABASE_KEY or "").strip()

        if base_url.startswith("https://") and key:
            try:
                url = f"{base_url}/rest/v1/bot_state?id=eq.1&select=payload"
                async with session.get(url, headers=self._sb_headers(), timeout=12) as resp:
                    if resp.status == 200:
                        rows = await resp.json()
                        if rows and rows[0].get("payload"):
                            self.state.update(rows[0]["payload"])
                            self._ensure_schema()
                            self.cloud_connected = True
                            self.cloud_status = "Connected (Loaded from Supabase)"
                            return
                        else:
                            await self.save(session)
                            return
                    else:
                        body = await resp.text()
                        self.cloud_status = f"Load HTTP {resp.status}: {body[:120]}"
            except Exception as e:
                self.cloud_status = f"Load Error: {type(e).__name__}"
        else:
            self.cloud_status = "Local Mode (Supabase env unset)"

        if os.path.exists(LOCAL_STATE_FILE):
            try:
                with open(LOCAL_STATE_FILE, "r") as f:
                    self.state.update(json.load(f))
                self._ensure_schema()
            except Exception:
                pass

    async def save(self, session: aiohttp.ClientSession):
        self._ensure_schema()
        try:
            with open(LOCAL_STATE_FILE, "w") as f:
                json.dump(self.state, f, indent=2)
        except Exception:
            pass

        base_url = self._sb_base_url()
        key = (SUPABASE_KEY or "").strip()
        if not base_url.startswith("https://") or not key:
            return

        try:
            url = f"{base_url}/rest/v1/bot_state"
            headers = self._sb_headers({"Content-Type": "application/json", "Prefer": "resolution=merge-duplicates"})
            async with session.post(url, headers=headers, json={"id": 1, "payload": self.state}, timeout=12) as resp:
                if resp.status in (200, 201, 204):
                    self.cloud_connected = True
                    self.cloud_status = "Connected (Cloud Synced)"
                else:
                    body = await resp.text()
                    self.cloud_connected = False
                    self.cloud_status = f"Save HTTP {resp.status}: {body[:120]}"
        except Exception as e:
            self.cloud_status = f"Save Error: {type(e).__name__}"

    async def _push_optional_table(self, session: aiohttp.ClientSession, table: str, row: dict):
        """Best-effort insert into extended Supabase analytics tables (safe if table not migrated yet)."""
        base_url = self._sb_base_url()
        key = (SUPABASE_KEY or "").strip()
        if not base_url.startswith("https://") or not key or session is None:
            return
        try:
            url = f"{base_url}/rest/v1/{table}"
            headers = self._sb_headers({"Content-Type": "application/json", "Prefer": "return=minimal"})
            async with session.post(url, headers=headers, json=row, timeout=8) as _:
                pass
        except Exception:
            pass

    def log_audit(
        self,
        *,
        setup_id: str,
        strategy: str,
        market_regime: str,
        direction: str,
        timeframe: str,
        setup_score: int,
        deterministic_status: str,
        ai_decision: str = None,
        ai_score: int = None,
        data_freshness: str = "FRESH",
        details: dict = None,
    ) -> dict:
        """Maintains a separate deterministic vs. AI audit trail for every decision."""
        self._ensure_schema()
        entry = {
            "ts": _iso_now(),
            "setup_id": setup_id,
            "strategy": strategy,
            "market_regime": market_regime,
            "direction": direction,
            "timeframe": timeframe,
            "setup_score": int(setup_score),
            "deterministic_status": deterministic_status,
            "ai_decision": ai_decision,
            "ai_score": int(ai_score) if ai_score is not None else None,
            "data_freshness": data_freshness,
            "details": dict(details or {}),
        }
        self.state["audit_log"].append(entry)
        self.state["audit_log"] = self.state["audit_log"][-120:]
        return entry

    async def sync_audit_row(self, session: aiohttp.ClientSession, audit_entry: dict):
        await self._push_optional_table(
            session,
            "tradeswim_audit_log",
            {
                "setup_id": audit_entry["setup_id"],
                "strategy": audit_entry["strategy"],
                "market_regime": audit_entry["market_regime"],
                "direction": audit_entry["direction"],
                "timeframe": audit_entry["timeframe"],
                "setup_score": audit_entry["setup_score"],
                "deterministic_status": audit_entry["deterministic_status"],
                "ai_decision": audit_entry["ai_decision"],
                "ai_score": audit_entry["ai_score"],
                "data_freshness": audit_entry["data_freshness"],
                "payload": audit_entry["details"],
            },
        )

    async def sync_journal_row(self, session: aiohttp.ClientSession, trade: dict):
        await self._push_optional_table(
            session,
            "tradeswim_trade_journal",
            {
                "setup_id": trade.get("setup_id", str(trade.get("id"))),
                "strategy": trade.get("strategy", "SMC"),
                "market_regime": trade.get("market_regime", "UNKNOWN"),
                "direction": trade["side"],
                "timeframe": trade.get("timeframe", "15m"),
                "entry_price": trade["entry"],
                "stop_loss": trade["initial_sl"],
                "target_levels": trade.get("targets", {}),
                "strategy_score": trade.get("strategy_score", 0),
                "ai_score": trade.get("ai_score", 0),
                "ai_decision": trade.get("ai_decision", "APPROVE"),
                "supporting_evidence": trade.get("supporting_evidence", []),
                "order_created_at": trade.get("order_created_at"),
                "order_cancelled_at": trade.get("order_cancelled_at"),
                "fill_price": trade["entry"],
                "filled_qty": trade.get("filled_qty", 0.0),
                "partial_fills": trade.get("partial_fills", []),
                "fees_usd": trade.get("fees_paid", 0.0),
                "slippage_usd": trade.get("slippage_paid", 0.0),
                "funding_usd": trade.get("funding_paid", 0.0),
                "exit_reason": trade.get("exit_reason", ""),
                "net_pnl": trade.get("realized_pnl", 0.0),
                "net_r_multiple": trade.get("net_r_multiple", 0.0),
                "mfe_r": trade.get("mfe_r", 0.0),
                "mae_r": trade.get("mae_r", 0.0),
                "daily_risk_used_pct": trade.get("daily_risk_used_pct", 0.0),
                "data_quality_status": trade.get("data_quality_status", "FRESH"),
            },
        )

    # ================= DAILY RISK LEDGER & DEDUPLICATION =================

    def roll_day_if_needed(self):
        """Resets daily planned risk budget & daily starting equity at 00:00 UTC."""
        self._ensure_schema()
        today = _utc_day()
        if self.state["last_day"] != today:
            self.state["last_day"] = today
            self.state["daily_start_balance"] = self.state["balance"]
            self.state["daily_realized_pnl_usd"] = 0.0
            # Carry forward any active open/pending risk into the new day's ledger
            active_risk = sum(float(t.get("planned_risk_usd", 0.0)) for t in self.state["open_trades"]) + sum(
                float(o.get("planned_risk_usd", 0.0)) for o in self.state["pending_orders"]
            )
            self.state["daily_planned_risk_used_usd"] = round(active_risk, 4)

    def has_seen_setup(self, setup_id: str, event_key: str = None) -> bool:
        if setup_id in self.state.get("used_setup_ids", []):
            return True
        if event_key and event_key in self.state.get("used_event_keys", []):
            return True
        return False

    def mark_setup_seen(self, setup_id: str, event_key: str = None):
        ids = self.state.setdefault("used_setup_ids", [])
        if setup_id and setup_id not in ids:
            ids.append(setup_id)
        self.state["used_setup_ids"] = ids[-150:]

        if event_key:
            ek = self.state.setdefault("used_event_keys", [])
            if event_key not in ek:
                ek.append(event_key)
            self.state["used_event_keys"] = ek[-150:]

    def get_daily_risk_status(self) -> dict:
        self.roll_day_if_needed()
        start_bal = max(float(self.state["daily_start_balance"]), 1.0)
        used_usd = float(self.state.get("daily_planned_risk_used_usd", 0.0))
        used_pct = used_usd / start_bal
        rem_pct = max(0.0, DAILY_MAX_PLANNED_RISK_PCT - used_pct)
        daily_dd_pct = max(0.0, (start_bal - float(self.state["balance"])) / start_bal)
        daily_gain_pct = (float(self.state["balance"]) - start_bal) / start_bal
        return {
            "daily_start_balance": round(start_bal, 2),
            "used_usd": round(used_usd, 2),
            "used_pct": round(used_pct * 100.0, 2),
            "remaining_pct": round(rem_pct * 100.0, 2),
            "max_daily_pct": round(DAILY_MAX_PLANNED_RISK_PCT * 100.0, 2),
            "daily_dd_pct": round(daily_dd_pct * 100.0, 2),
            "daily_gain_pct": round(daily_gain_pct * 100.0, 2),
        }

    # ================= RISK MANAGER: POSITION SIZING, 15x LIQ & TARGET CHECK =================

    def _risk_pct_for_classification(self, classification: str) -> float:
        # Never escalate risk after losses; initial config keeps 0.50% across tiers
        if classification == "A+":
            return A_PLUS_RISK_PCT
        if classification == "STRONG":
            return STRONG_RISK_PCT
        return STANDARD_RISK_PCT

    def _approve_structural_target(self, setup: dict) -> tuple:
        """
        Common Risk Manager approval for strategy-specific structural targets.
        Returns (approved_tp2_price_or_0, target_label).
        """
        direction = setup["direction"]
        entry = float(setup["entry_price"])
        sl = float(setup["stop_loss"])
        r_dist = abs(entry - sl)
        if r_dist <= 0:
            return 0.0, "NONE"

        targets = setup.get("targets") or {}
        candidates = []
        for k, val in targets.items():
            if k == "tp1_15r":
                continue
            px = float(val or 0.0)
            if px <= 0:
                continue
            reward = (px - entry) if direction == "LONG" else (entry - px)
            rr = reward / r_dist
            # Approve structural target if it provides >= 2.0R (beyond TP1 1.5R) and <= 8.0R
            if max(MIN_RR_TO_TARGET, 2.0) <= rr <= 8.0:
                candidates.append((rr, k, round(px, 6)))

        if not candidates:
            return 0.0, "RUNNER_ONLY"
        # Select nearest validated structural target beyond 1.5R
        candidates.sort(key=lambda x: x[0])
        return candidates[0][2], candidates[0][1]

    def validate_and_size_setup(self, setup: dict, spread_info: dict = None) -> dict:
        """
        Strict deterministic risk gate run BEFORE AI Council and BEFORE order arming.
        Checks:
          1. Paper-only & coin active gate.
          2. No duplicate setup_id / event_key.
          3. Max 1 open BTC/USDT position and max 1 pending order.
          4. Structural stop distance inside 0.50%-3.50% (never forces an invalid stop).
          5. 15x leverage liquidation-distance & maintenance-margin safety (incl. fees/slippage/spread).
          6. Aggregate 3% daily planned risk budget & -3% daily drawdown cap.
        """
        self.roll_day_if_needed()

        if (not PAPER_TRADING_ONLY) or LIVE_TRADING_ENABLED:
            return {"approved": False, "reason": "LIVE_TRADING_FORBIDDEN"}

        coin = setup["coin"]
        if coin == "ETH" and not self.is_eth_enabled():
            return {"approved": False, "reason": "ETH_SLEEP_MODE"}

        if setup.get("data_freshness") != "FRESH":
            return {"approved": False, "reason": f"DATA_NOT_FRESH ({setup.get('data_freshness')})"}

        if not setup.get("structural_valid"):
            return {"approved": False, "reason": "STRUCTURAL_VALIDATION_FAILED"}

        if self.has_seen_setup(setup["setup_id"], setup.get("event_key")):
            return {"approved": False, "reason": "DUPLICATE_SETUP_OR_EVENT"}

        # Enforce max 1 open BTC position & max 1 pending order
        if len(self.state["open_trades"]) >= MAX_OPEN_BTC_POSITIONS:
            return {"approved": False, "reason": f"MAX_OPEN_POSITION_REACHED ({MAX_OPEN_BTC_POSITIONS})"}
        if len(self.state["pending_orders"]) >= MAX_PENDING_ORDERS:
            return {"approved": False, "reason": f"MAX_PENDING_ORDER_REACHED ({MAX_PENDING_ORDERS})"}

        # Daily drawdown & optional profit-lock check
        start_bal = max(float(self.state["daily_start_balance"]), 1.0)
        equity = float(self.state["balance"])
        daily_dd = (start_bal - equity) / start_bal
        if daily_dd >= DAILY_MAX_DRAWDOWN_PCT:
            return {"approved": False, "reason": f"DAILY_LOSS_LIMIT_REACHED ({daily_dd*100:.2f}% >= 3.0%)"}

        if ENABLE_DAILY_PROFIT_LOCK:
            daily_gain = (equity - start_bal) / start_bal
            if daily_gain >= DAILY_PROFIT_LOCK_PCT:
                return {"approved": False, "reason": f"DAILY_PROFIT_LOCK_ACTIVE (+{daily_gain*100:.2f}%)"}

        # Structural SL band verification (never force stop into band)
        entry = float(setup["entry_price"])
        sl = float(setup["stop_loss"])
        r_dist = (entry - sl) if setup["direction"] == "LONG" else (sl - entry)
        if r_dist <= 0 or entry <= 0:
            return {"approved": False, "reason": "INVALID_STOP_DIRECTION"}

        sl_dist_pct = r_dist / entry
        if sl_dist_pct < MIN_SL_DIST_PCT or sl_dist_pct > MAX_SL_DIST_PCT:
            return {
                "approved": False,
                "reason": f"SL_OUT_OF_BAND ({sl_dist_pct*100:.2f}% not in {MIN_SL_DIST_PCT*100:.1f}%-{MAX_SL_DIST_PCT*100:.1f}%)",
            }

        # Estimated round-trip transaction costs (maker entry + taker SL + slippage + half spread)
        spread_frac = (
            float(spread_info.get("spread_bps", 2.0)) / 10_000.0
            if (spread_info and spread_info.get("is_valid"))
            else 0.0002
        )
        est_cost_pct = MAKER_FEE_RATE + TAKER_FEE_RATE + SLIPPAGE_RATE + (0.5 * spread_frac)
        effective_stop_pct = sl_dist_pct + est_cost_pct

        # 15x Liquidation & Maintenance-Margin Safety Check
        # Isolated leverage liquidation distance ~ (1 / leverage) - maintenance_margin_rate
        liq_dist_pct = (1.0 / TRADE_LEVERAGE) - MAINTENANCE_MARGIN_RATE
        if liq_dist_pct < MIN_LIQ_SAFETY_MULT * effective_stop_pct:
            return {
                "approved": False,
                "reason": f"LIQUIDATION_SAFETY_FAIL (Liq {liq_dist_pct*100:.2f}% < {MIN_LIQ_SAFETY_MULT}x EffSL {effective_stop_pct*100:.2f}%)",
            }

        # Position Sizing (include estimated costs inside planned risk budget)
        risk_pct = self._risk_pct_for_classification(setup.get("classification", "STANDARD"))
        risk_usd = round(equity * risk_pct, 4)

        # Check aggregate daily planned risk cap (<= 3.0% of starting daily equity)
        used_usd = float(self.state.get("daily_planned_risk_used_usd", 0.0))
        projected_daily_risk_pct = (used_usd + risk_usd) / start_bal
        if projected_daily_risk_pct > DAILY_MAX_PLANNED_RISK_PCT + 1e-9:
            return {
                "approved": False,
                "reason": f"DAILY_RISK_BUDGET_EXHAUSTED ({projected_daily_risk_pct*100:.2f}% > 3.00%)",
            }

        notional = risk_usd / effective_stop_pct
        required_margin = notional / TRADE_LEVERAGE

        if required_margin > equity * MAX_MARGIN_UTILIZATION_PCT:
            return {
                "approved": False,
                "reason": f"MARGIN_SAFETY_FAIL (${required_margin:.2f} > {MAX_MARGIN_UTILIZATION_PCT*100:.0f}% equity)",
            }

        approved_tp2, tp2_label = self._approve_structural_target(setup)
        qty = notional / entry

        return {
            "approved": True,
            "reason": "OK",
            "risk_pct": risk_pct,
            "risk_usd": round(risk_usd, 2),
            "planned_risk_usd": round(risk_usd, 4),
            "sl_dist_pct": round(sl_dist_pct * 100.0, 3),
            "est_cost_pct": round(est_cost_pct * 100.0, 3),
            "effective_stop_pct": round(effective_stop_pct * 100.0, 3),
            "liq_dist_pct": round(liq_dist_pct * 100.0, 2),
            "notional": round(notional, 2),
            "qty": round(qty, 6),
            "required_margin": round(required_margin, 2),
            "leverage": float(TRADE_LEVERAGE),
            "projected_daily_risk_pct": round(projected_daily_risk_pct, 5),
            "approved_tp2": approved_tp2,
            "approved_tp2_label": tp2_label,
        }

    # ================= PENDING LIMIT ORDER ARMING & 1m REALISTIC FILL SIM =================

    def arm_limit_order(
        self,
        setup: dict,
        risk_plan: dict,
        ai_review: dict,
        market_regime: str,
        data_quality_status: str = "FRESH",
    ) -> dict:
        """
        Arms a paper Maker Limit Order and reserves its planned risk in the 3% daily ledger.
        Never mutates entry_price or stop_loss from AI output.
        """
        if not risk_plan.get("approved"):
            raise ValueError(f"Cannot arm unapproved setup: {risk_plan.get('reason')}")

        now = time.time()
        meta = setup.get("metadata") or {}
        ob = meta.get("ob") or {}
        amd_box = meta.get("accumulation_box") or {}

        order = {
            "id": int(now * 1000),
            "setup_id": setup["setup_id"],
            "event_key": setup.get("event_key", ""),
            "strategy": setup["strategy"],
            "merged_strategies": setup.get("merged_strategies", [setup["strategy"]]),
            "classification": setup.get("classification", "STANDARD"),
            "market_regime": market_regime,
            "coin": setup["coin"],
            "side": setup["direction"],
            "timeframe": setup["timeframe"],
            "strategy_score": int(setup["setup_score"]),
            "ai_score": int(ai_review.get("score", 0)),
            "ai_decision": ai_review.get("decision", "APPROVE"),
            "limit_price": float(setup["entry_price"]),
            "stop_loss": float(setup["stop_loss"]),
            "tp1_15r": float(setup["targets"]["tp1_15r"]),
            "approved_tp2": float(risk_plan.get("approved_tp2", 0.0)),
            "approved_tp2_label": risk_plan.get("approved_tp2_label", "RUNNER_ONLY"),
            "targets": dict(setup.get("targets", {})),
            "cancel_price": float(setup["cancel_price"]),
            "planned_notional": float(risk_plan["notional"]),
            "planned_qty": float(risk_plan["qty"]),
            "filled_qty": 0.0,
            "filled_notional": 0.0,
            "planned_risk_usd": float(risk_plan["planned_risk_usd"]),
            "risk_pct": float(risk_plan["risk_pct"]),
            "leverage": float(risk_plan["leverage"]),
            "supporting_evidence": list(setup.get("supporting_evidence", [])),
            "invalidation_conditions": list(setup.get("invalidation_conditions", [])),
            "trigger_label": meta.get("trigger_label", f"{setup['strategy']} Limit"),
            "summary": ai_review.get("simple_summary", ""),
            "data_quality_status": data_quality_status,
            "ob_tf": ob.get("tf", setup["timeframe"]),
            "ob_low": float(ob.get("low", 0.0)),
            "ob_high": float(ob.get("high", 0.0)),
            "poi_score": int(ob.get("poi", setup["setup_score"])),
            "choch_level": float(meta.get("choch_level", 0.0)),
            "amd_opp_boundary": float(
                amd_box.get("range_high", 0.0) if setup["direction"] == "LONG" else amd_box.get("range_low", 0.0)
            ),
            "order_created_at": _iso_now(),
            "order_cancelled_at": None,
            "created_ts": now,
            "expires_at": now + float(setup.get("expiry_hours", 4.0)) * 3600.0,
        }

        self.state["pending_orders"].append(order)
        # Reserve planned risk immediately in daily ledger (refunded if cancelled unfilled)
        self.state["daily_planned_risk_used_usd"] = round(
            float(self.state.get("daily_planned_risk_used_usd", 0.0)) + order["planned_risk_usd"], 4
        )
        self.mark_setup_seen(order["setup_id"], order["event_key"])
        return order

    def _apply_fill_to_position(
        self,
        order: dict,
        fill_price: float,
        fill_fraction: float,
        fill_reason: str,
        last_1h_close_ts: int,
    ) -> dict:
        """Creates or tops up a paper position with realistic maker fees and partial-fill log."""
        side = order["side"]
        fill_notional = round(order["planned_notional"] * fill_fraction, 2)
        fill_qty = round(fill_notional / max(fill_price, 1e-9), 6)
        entry_fee = round(fill_notional * MAKER_FEE_RATE, 4)

        self.state["balance"] = round(self.state["balance"] - entry_fee, 4)
        self.state["total_fees_paid"] = round(self.state["total_fees_paid"] + entry_fee, 4)

        fill_record = {
            "ts": _iso_now(),
            "price": round(fill_price, 6),
            "qty": fill_qty,
            "notional": fill_notional,
            "fraction": round(fill_fraction, 2),
            "fee_usd": entry_fee,
            "reason": fill_reason,
        }

        # Check if position already exists from an earlier partial fill of the SAME setup_id
        existing = next((t for t in self.state["open_trades"] if t.get("setup_id") == order["setup_id"]), None)
        if existing is not None:
            tot_not = existing["notional"] + fill_notional
            avg_px = (existing["entry"] * existing["notional"] + fill_price * fill_notional) / max(tot_not, 1e-9)
            existing["entry"] = round(avg_px, 6)
            existing["notional"] = round(tot_not, 2)
            existing["filled_qty"] = round(existing["filled_qty"] + fill_qty, 6)
            existing["margin"] = round(existing["notional"] / max(existing["leverage"], 1.0), 2)
            existing["fees_paid"] = round(existing["fees_paid"] + entry_fee, 4)
            existing["realized_pnl"] = round(existing["realized_pnl"] - entry_fee, 4)
            existing["partial_fills"].append(fill_record)
            return existing

        start_bal = max(float(self.state["daily_start_balance"]), 1.0)
        daily_used_pct = round((float(self.state["daily_planned_risk_used_usd"]) / start_bal) * 100.0, 2)
        sl = float(order["stop_loss"])
        r_dist = abs(fill_price - sl)
        tp1_15r = round(fill_price + TP1_R_MULTIPLE * r_dist, 6) if side == "LONG" else round(fill_price - TP1_R_MULTIPLE * r_dist, 6)

        trade = {
            "id": int(time.time() * 1000),
            "setup_id": order["setup_id"],
            "strategy": order["strategy"],
            "merged_strategies": order.get("merged_strategies", [order["strategy"]]),
            "classification": order.get("classification", "STANDARD"),
            "market_regime": order.get("market_regime", "UNKNOWN"),
            "coin": order["coin"],
            "side": side,
            "timeframe": order.get("timeframe", "15m"),
            "strategy_score": order.get("strategy_score", 0),
            "score": order.get("ai_score", 0),
            "ai_score": order.get("ai_score", 0),
            "ai_decision": order.get("ai_decision", "APPROVE"),
            "entry": round(fill_price, 6),
            "stop_loss": round(sl, 6),
            "initial_sl": round(sl, 6),
            "r_dist": round(r_dist, 6),
            "tp1": tp1_15r,
            "tp2": float(order.get("approved_tp2", 0.0)),
            "tp2_label": order.get("approved_tp2_label", "RUNNER_ONLY"),
            "targets": dict(order.get("targets", {})),
            "notional": fill_notional,
            "filled_qty": fill_qty,
            "remaining_pct": 1.0,
            "margin": round(fill_notional / max(order["leverage"], 1.0), 2),
            "leverage": float(order["leverage"]),
            "risk_usd": round(order["planned_risk_usd"] * fill_fraction, 2),
            "planned_risk_usd": round(order["planned_risk_usd"] * fill_fraction, 4),
            "fees_paid": entry_fee,
            "slippage_paid": 0.0,
            "funding_paid": 0.0,
            "realized_pnl": -entry_fee,
            "tp1_hit": False,
            "tp2_hit": False,
            "trail_armed": False,
            "last_trail_1h_ts": int(last_1h_close_ts or 0),
            "last_funding_slot": _funding_slot_index(time.time()),
            "mfe_r": 0.0,
            "mae_r": 0.0,
            "net_r_multiple": 0.0,
            "partial_fills": [fill_record],
            "supporting_evidence": list(order.get("supporting_evidence", [])),
            "order_created_at": order.get("order_created_at"),
            "order_cancelled_at": None,
            "daily_risk_used_pct": daily_used_pct,
            "data_quality_status": order.get("data_quality_status", "FRESH"),
            "trigger_label": order.get("trigger_label", ""),
            "ob_tf": order.get("ob_tf", "15m"),
            "poi_score": order.get("poi_score", 0),
            "opened_at": datetime.now(timezone.utc).strftime("%d %b %H:%M UTC"),
            "summary": order.get("summary", ""),
            "exit_reason": "",
        }
        self.state["open_trades"].append(trade)
        return trade

    def check_pending_orders(
        self,
        *,
        prices: dict,
        closed_1m_by_coin: dict,
        trend_ctx_by_coin: dict,
        freshness_by_coin: dict,
    ) -> list:
        """
        Monitors simulated maker limit orders every 30s using closed 1m candles:
          - Cancels on expiry, stale data, EMA trend flip, spike guard, SL invalidation,
            AMD opposite-boundary sweep, or 2.2R runaway without retest.
          - Simulates realistic queue uncertainty:
              * Penetration >= 0.03% past limit -> 100% remaining fill.
              * Touch-only without penetration -> 50% partial fill (remaining stays resting).
        """
        events = []
        still_pending = []
        now = time.time()

        for o in self.state.get("pending_orders", []):
            coin = o["coin"]
            px = prices.get(coin)
            tctx = trend_ctx_by_coin.get(coin) or {}
            fresh_info = freshness_by_coin.get(coin) or {"fresh": True}
            bars_1m = closed_1m_by_coin.get(coin) or []

            if not px:
                still_pending.append(o)
                continue

            is_long = o["side"] == "LONG"
            limit_px = float(o["limit_price"])
            unfilled_frac = max(0.0, 1.0 - (float(o.get("filled_notional", 0.0)) / max(float(o["planned_notional"]), 1e-9)))

            def _cancel_order(reason_txt: str):
                o["order_cancelled_at"] = _iso_now()
                # Refund ONLY the unfilled portion of reserved planned daily risk
                refund_usd = round(float(o["planned_risk_usd"]) * unfilled_frac, 4)
                self.state["daily_planned_risk_used_usd"] = round(
                    max(0.0, float(self.state.get("daily_planned_risk_used_usd", 0.0)) - refund_usd), 4
                )
                if o.get("filled_notional", 0.0) <= 0.0:
                    self.state["missed_limit_fills"] = int(self.state.get("missed_limit_fills", 0)) + 1
                events.append({"type": "LIMIT_CANCELLED", "order": o, "reason": reason_txt})

            # 1. Stale data feed cancellation
            if not fresh_info.get("fresh", True):
                _cancel_order("Data feed became stale/inconsistent")
                continue

            # 2. Time expiry
            if now >= float(o.get("expires_at", 0)):
                _cancel_order("Limit order expired")
                continue

            # 3. Trend flip or spike guard cancellation
            e1 = tctx.get("ema_1h_trend")
            e4 = tctx.get("ema_4h_trend")
            if (is_long and (e1 == "BEAR" or e4 == "BEAR")) or ((not is_long) and (e1 == "BULL" or e4 == "BULL")):
                _cancel_order("Confirmed EMA trend flipped")
                continue
            if (is_long and tctx.get("spike_blocks_long")) or ((not is_long) and tctx.get("spike_blocks_short")):
                _cancel_order("Opposing spike guard triggered")
                continue

            # 4. Structural SL breached before fill (only if completely unfilled)
            if o.get("filled_notional", 0.0) <= 0.0:
                if (is_long and px <= o["stop_loss"]) or ((not is_long) and px >= o["stop_loss"]):
                    _cancel_order("Setup invalidated (SL breached before fill)")
                    continue
                # AMD opposite boundary swept before fill
                opp_b = float(o.get("amd_opp_boundary", 0.0))
                if o.get("strategy") == "AMD" and opp_b > 0:
                    if (is_long and px > opp_b * 1.001) or ((not is_long) and px < opp_b * 0.999):
                        _cancel_order("AMD opposite accumulation boundary swept before fill")
                        continue

            # 5. Runaway 2.2R without retest
            cancel_px = float(o.get("cancel_price", 0.0))
            if cancel_px > 0 and ((is_long and px >= cancel_px) or ((not is_long) and px <= cancel_px)):
                _cancel_order("Price ran 2.2R without retest")
                continue

            # 6. Realistic 1m Queue / Penetration Fill Evaluation
            recent_1m = [c for c in bars_1m[-5:] if int(c["t"]) >= int(o["created_ts"] * 1000) - 60_000]
            touched = False
            penetrated = False

            if recent_1m:
                for b in recent_1m:
                    bl, bh = float(b["l"]), float(b["h"])
                    if is_long:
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
                # Fallback to live tick if 1m candle hasn't closed yet since order creation
                if is_long:
                    if px <= limit_px:
                        touched = True
                    if px <= limit_px * (1.0 - LIMIT_QUEUE_PENETRATION_PCT):
                        penetrated = True
                else:
                    if px >= limit_px:
                        touched = True
                    if px >= limit_px * (1.0 + LIMIT_QUEUE_PENETRATION_PCT):
                        penetrated = True

            last_1h_ts = int(tctx.get("last_1h_close_ts", 0))

            if penetrated and unfilled_frac > 0.01:
                trade = self._apply_fill_to_position(o, limit_px, unfilled_frac, "FULL_QUEUE_PENETRATION", last_1h_ts)
                o["filled_notional"] = o["planned_notional"]
                o["filled_qty"] = trade["filled_qty"]
                events.append({"type": "LIMIT_FILLED", "order": o, "trade": trade, "partial": False})
                continue

            if touched and o.get("filled_notional", 0.0) <= 0.0 and unfilled_frac > 0.01:
                # Touch-only without queue penetration -> realistic 50% partial fill
                p_frac = PARTIAL_FILL_RATIO
                trade = self._apply_fill_to_position(o, limit_px, p_frac, "TOUCH_PARTIAL_FILL", last_1h_ts)
                o["filled_notional"] = round(o["planned_notional"] * p_frac, 2)
                o["filled_qty"] = trade["filled_qty"]
                self.state["partial_fill_events"] = int(self.state.get("partial_fill_events", 0)) + 1
                events.append({"type": "LIMIT_PARTIAL_FILLED", "order": o, "trade": trade, "partial": True})
                still_pending.append(o)
                continue

            still_pending.append(o)

        self.state["pending_orders"] = still_pending
        return events

    # ================= POSITION MANAGEMENT: FUNDING, MFE/MAE, 1H-CLOSE TRAIL =================

    def _accrue_funding(self, trade: dict, funding_hourly: float, now_ts: float):
        """Simulates 8-hour perpetual funding settlement whenever a UTC 8h slot passes."""
        cur_slot = _funding_slot_index(now_ts)
        prev_slot = int(trade.get("last_funding_slot", cur_slot))
        if cur_slot <= prev_slot:
            return
        intervals = cur_slot - prev_slot
        rate_8h = (funding_hourly * FUNDING_INTERVAL_HOURS) if funding_hourly else DEFAULT_FUNDING_8H_RATE
        active_notional = float(trade["notional"]) * float(trade["remaining_pct"])
        # Positive rate: LONG pays, SHORT receives
        signed_cost = active_notional * rate_8h * intervals
        pnl_impact = round(-signed_cost if trade["side"] == "LONG" else signed_cost, 4)

        trade["funding_paid"] = round(float(trade.get("funding_paid", 0.0)) + pnl_impact, 4)
        trade["realized_pnl"] = round(float(trade["realized_pnl"]) + pnl_impact, 4)
        self.state["balance"] = round(float(self.state["balance"]) + pnl_impact, 4)
        self.state["total_funding_net"] = round(float(self.state.get("total_funding_net", 0.0)) + pnl_impact, 4)
        trade["last_funding_slot"] = cur_slot

    def _book_portion(self, trade: dict, portion: float, raw_price: float, is_maker: bool = False) -> float:
        portion = min(float(portion), float(trade["remaining_pct"]))
        if portion <= 0.0:
            return 0.0

        side = trade["side"]
        close_notional = float(trade["notional"]) * portion
        if is_maker:
            exit_px = float(raw_price)
            fee_rate = MAKER_FEE_RATE
            slip_usd = 0.0
        else:
            exit_px = float(raw_price) * (1.0 - SLIPPAGE_RATE) if side == "LONG" else float(raw_price) * (1.0 + SLIPPAGE_RATE)
            fee_rate = TAKER_FEE_RATE
            slip_usd = round(close_notional * SLIPPAGE_RATE, 4)

        if side == "LONG":
            gross_pnl = close_notional * ((exit_px - trade["entry"]) / trade["entry"])
        else:
            gross_pnl = close_notional * ((trade["entry"] - exit_px) / trade["entry"])

        exit_fee = round(close_notional * fee_rate, 4)
        net_pnl = round(gross_pnl - exit_fee, 4)

        trade["fees_paid"] = round(float(trade["fees_paid"]) + exit_fee, 4)
        trade["slippage_paid"] = round(float(trade.get("slippage_paid", 0.0)) + slip_usd, 4)
        trade["realized_pnl"] = round(float(trade["realized_pnl"]) + net_pnl, 4)
        trade["remaining_pct"] = round(max(0.0, float(trade["remaining_pct"]) - portion), 4)
        trade["last_exit_price"] = round(exit_px, 6)

        self.state["balance"] = round(float(self.state["balance"]) + net_pnl, 4)
        self.state["daily_realized_pnl_usd"] = round(float(self.state.get("daily_realized_pnl_usd", 0.0)) + net_pnl, 4)
        self.state["total_fees_paid"] = round(float(self.state["total_fees_paid"]) + exit_fee, 4)
        self.state["total_slippage_paid"] = round(float(self.state.get("total_slippage_paid", 0.0)) + slip_usd, 4)
        if self.state["balance"] > self.state["peak_balance"]:
            self.state["peak_balance"] = self.state["balance"]
        return net_pnl

    def update_positions(
        self,
        *,
        prices: dict,
        trend_ctx_by_coin: dict,
        funding_by_coin: dict = None,
        now_ts: float = None,
    ) -> list:
        """
        Manages open positions:
          - Accrues 8h funding & updates MFE / MAE in R-multiples.
          - Conservative SL check first.
          - At +1.5R: closes 40% at Maker fee + moves stop to cost-adjusted breakeven.
          - Remaining 60%:
              * Approved structural target (if >= 2.0R) books 30% at Maker fee.
              * 2.5 x ATR(1H) trailing stop updated ONLY on confirmed closed 1H candle (never loosened).
              * Exits on confirmed 1H EMA trend reversal.
        """
        self.roll_day_if_needed()
        events = []
        still_open = []
        funding_by_coin = funding_by_coin or {}
        now_ts = now_ts if now_ts is not None else time.time()

        for t in self.state["open_trades"]:
            coin = t["coin"]
            px = prices.get(coin)
            if not px:
                still_open.append(t)
                continue

            px = float(px)
            tctx = trend_ctx_by_coin.get(coin) or {}
            is_long = t["side"] == "LONG"
            r_dist = max(float(t.get("r_dist") or abs(t["entry"] - t["initial_sl"])), 1e-9)

            # 1. Accrue 8-hour funding
            self._accrue_funding(t, float(funding_by_coin.get(coin, 0.0)), now_ts)

            # 2. Update MFE / MAE in R-multiples
            cur_r = ((px - t["entry"]) / r_dist) if is_long else ((t["entry"] - px) / r_dist)
            if cur_r > float(t.get("mfe_r", 0.0)):
                t["mfe_r"] = round(cur_r, 3)
            if cur_r < float(t.get("mae_r", 0.0)):
                t["mae_r"] = round(cur_r, 3)

            closed = False
            close_reason = ""

            # 3. Stop-Loss check (strictly evaluated first)
            sl_hit = (px <= t["stop_loss"]) if is_long else (px >= t["stop_loss"])
            if sl_hit:
                self._book_portion(t, t["remaining_pct"], t["stop_loss"], is_maker=False)
                closed = True
                close_reason = "Confirmed 1H Trail / Cost-Adj BE Hit" if t.get("tp1_hit") else "Structural Stop-Loss Hit"

            # 4. Confirmed 1H EMA Trend Reversal Exit
            elif (
                (is_long and tctx.get("ema_1h_trend") == "BEAR")
                or ((not is_long) and tctx.get("ema_1h_trend") == "BULL")
            ):
                self._book_portion(t, t["remaining_pct"], px, is_maker=False)
                closed = True
                close_reason = "Confirmed 1H EMA Trend Reversal Exit"

            else:
                # 5. +1.5R Fast Lock: 40% Maker close + Cost-Adjusted Breakeven
                tp1_px = float(t.get("tp1", 0.0))
                hit_tp1 = tp1_px > 0 and ((px >= tp1_px) if is_long else (px <= tp1_px))
                if not t.get("tp1_hit") and hit_tp1:
                    pnl = self._book_portion(t, TP1_CLOSE_PCT, tp1_px, is_maker=True)
                    t["tp1_hit"] = True
                    t["trail_armed"] = True

                    # Cost-adjusted breakeven (covers maker + taker + slippage + any negative funding)
                    cost_buf_pct = MAKER_FEE_RATE + TAKER_FEE_RATE + SLIPPAGE_RATE
                    fund_drag_pct = max(0.0, -float(t.get("funding_paid", 0.0))) / max(float(t["notional"]), 1.0)
                    total_be_pct = cost_buf_pct + fund_drag_pct
                    be_sl = round(
                        t["entry"] * (1.0 + total_be_pct) if is_long else t["entry"] * (1.0 - total_be_pct), 6
                    )
                    # Never loosen stop
                    if (is_long and be_sl > t["stop_loss"]) or ((not is_long) and be_sl < t["stop_loss"]):
                        t["stop_loss"] = be_sl

                    events.append(
                        {
                            "type": "PARTIAL",
                            "trade": t,
                            "pnl": round(pnl, 2),
                            "reason": f"+{TP1_R_MULTIPLE:.1f}R Hit (40% Booked, Cost-Adj BE, 60% 1H-Close Trail)",
                        }
                    )

                # 6. Risk-Manager-Approved Strategy Structural Target (if reached after TP1)
                tp2_px = float(t.get("tp2", 0.0))
                if t.get("tp1_hit") and (not t.get("tp2_hit")) and tp2_px > 0 and t["remaining_pct"] > 0.31:
                    hit_tp2 = (px >= tp2_px) if is_long else (px <= tp2_px)
                    if hit_tp2:
                        pnl2 = self._book_portion(t, 0.30, tp2_px, is_maker=True)
                        t["tp2_hit"] = True
                        events.append(
                            {
                                "type": "PARTIAL",
                                "trade": t,
                                "pnl": round(pnl2, 2),
                                "reason": f"Structural Target Hit ({t.get('tp2_label', 'TP2')} — 30% Booked)",
                            }
                        )

                # 7. Remaining 60% / 30% Trailing Stop: Update ONLY after a NEW confirmed closed 1H candle!
                if t.get("trail_armed") and tctx.get("last_1h_close_ts") and tctx.get("last_1h_close") and tctx.get("atr_1h"):
                    closed_1h_ts = int(tctx["last_1h_close_ts"])
                    if closed_1h_ts > int(t.get("last_trail_1h_ts", 0)):
                        c1h_px = float(tctx["last_1h_close"])
                        atr_1h = float(tctx["atr_1h"])
                        if is_long:
                            new_trail = round(c1h_px - RUNNER_TRAIL_ATR_MULT * atr_1h, 6)
                            if new_trail > t["stop_loss"]:
                                t["stop_loss"] = new_trail
                        else:
                            new_trail = round(c1h_px + RUNNER_TRAIL_ATR_MULT * atr_1h, 6)
                            if new_trail < t["stop_loss"]:
                                t["stop_loss"] = new_trail
                        t["last_trail_1h_ts"] = closed_1h_ts

            if closed:
                # Cancel any lingering unfilled partial-fill remainder for the same setup_id
                self.state["pending_orders"] = [
                    o for o in self.state.get("pending_orders", []) if o.get("setup_id") != t.get("setup_id")
                ]

                planned_r = max(float(t.get("planned_risk_usd") or t.get("risk_usd") or 1.0), 0.01)
                t["net_r_multiple"] = round(float(t["realized_pnl"]) / planned_r, 3)
                t["exit_reason"] = close_reason
                t["closed_at"] = _iso_now()
                self.state["closed_trades"].append(t)

                # Record any risk-limit breach if slippage/gaps exceeded planned risk by >15%
                if float(t["realized_pnl"]) < -planned_r * 1.15:
                    self.state["risk_breaches"].append(
                        {
                            "ts": _iso_now(),
                            "setup_id": t.get("setup_id"),
                            "planned_risk_usd": round(planned_r, 2),
                            "realized_loss_usd": round(-float(t["realized_pnl"]), 2),
                            "reason": close_reason,
                        }
                    )
                    self.state["risk_breaches"] = self.state["risk_breaches"][-50:]

                if float(t["realized_pnl"]) < 0:
                    self.state["consecutive_losses"] = int(self.state.get("consecutive_losses", 0)) + 1
                else:
                    self.state["consecutive_losses"] = 0

                events.append(
                    {
                        "type": "CLOSED",
                        "trade": t,
                        "pnl": round(float(t["realized_pnl"]), 2),
                        "reason": close_reason,
                    }
                )
            else:
                still_open.append(t)

        self.state["open_trades"] = still_open
        return events

    # ================= LIVE POSITIONS & PER-STRATEGY ANALYTICS =================

    def compute_live_positions(self, prices: dict) -> dict:
        detailed = []
        total_floating = 0.0
        total_net_open = 0.0

        for t in self.state["open_trades"]:
            coin = t["coin"]
            entry = float(t["entry"])
            live_px = float(prices.get(coin) or entry)
            is_long = t["side"] == "LONG"

            rem_pct = float(t.get("remaining_pct", 1.0))
            rem_notional = float(t["notional"]) * rem_pct
            margin = max(float(t.get("margin", 1.0)), 1.0)

            if is_long:
                move_pct = ((live_px - entry) / max(entry, 1e-9)) * 100.0
                floating_gross = rem_notional * ((live_px - entry) / max(entry, 1e-9))
                dist_sl_pct = ((live_px - float(t["stop_loss"])) / max(live_px, 1e-9)) * 100.0
            else:
                move_pct = ((entry - live_px) / max(entry, 1e-9)) * 100.0
                floating_gross = rem_notional * ((entry - live_px) / max(entry, 1e-9))
                dist_sl_pct = ((float(t["stop_loss"]) - live_px) / max(live_px, 1e-9)) * 100.0

            floating_pnl = round(floating_gross, 2)
            booked_pnl = round(float(t.get("realized_pnl", 0.0)), 2)
            net_trade_pnl = round(booked_pnl + floating_pnl, 2)
            roi_pct = round((net_trade_pnl / margin) * 100.0, 1)

            if not t.get("tp1_hit"):
                next_tp_lbl = f"+{TP1_R_MULTIPLE:.1f}R Fast Lock (40%)"
                next_tp_px = float(t.get("tp1", 0.0))
                stage_txt = "Waiting for +1.5R (40% Book + Cost-Adj BE)"
            elif t.get("tp2", 0.0) > 0 and not t.get("tp2_hit"):
                next_tp_lbl = f"Struct Target ({t.get('tp2_label', 'TP2')})"
                next_tp_px = float(t["tp2"])
                stage_txt = "Confirmed 1H-Close 2.5x ATR Trail + Struct Target"
            else:
                next_tp_lbl = "1H-CLOSE TRAIL RUNNER"
                next_tp_px = 0.0
                stage_txt = "Confirmed 1H-Close 2.5x ATR Trail + 1H EMA Flip"

            if next_tp_px > 0:
                dist_tp_pct = (
                    ((next_tp_px - live_px) / max(live_px, 1e-9)) * 100.0
                    if is_long
                    else ((live_px - next_tp_px) / max(live_px, 1e-9)) * 100.0
                )
            else:
                dist_tp_pct = 0.0

            total_floating += floating_pnl
            total_net_open += net_trade_pnl
            detailed.append(
                {
                    "trade": t,
                    "live_price": live_px,
                    "move_pct": round(move_pct, 2),
                    "floating_pnl": floating_pnl,
                    "booked_pnl": booked_pnl,
                    "net_trade_pnl": net_trade_pnl,
                    "roi_pct": roi_pct,
                    "dist_sl_pct": round(dist_sl_pct, 2),
                    "next_tp_lbl": next_tp_lbl,
                    "next_tp_px": next_tp_px,
                    "dist_tp_pct": round(dist_tp_pct, 2),
                    "stage_txt": stage_txt,
                }
            )

        pending_view = []
        now = time.time()
        for o in self.state.get("pending_orders", []):
            coin = o["coin"]
            live_px = float(prices.get(coin) or o["limit_price"])
            dist_pct = abs(live_px - float(o["limit_price"])) / max(live_px, 1e-9) * 100.0
            mins_left = max(0, int((float(o.get("expires_at", now)) - now) / 60))
            pending_view.append({"order": o, "live_price": live_px, "dist_pct": round(dist_pct, 2), "mins_left": mins_left})

        live_equity = round(float(self.state["balance"]) + total_floating, 2)
        live_total_pnl = round(live_equity - STARTING_CAPITAL, 2)
        return {
            "items": detailed,
            "pending": pending_view,
            "total_floating_pnl": round(total_floating, 2),
            "total_net_open_pnl": round(total_net_open, 2),
            "live_equity": live_equity,
            "live_total_pnl": live_total_pnl,
            "live_total_pnl_pct": round((live_total_pnl / STARTING_CAPITAL) * 100.0, 2),
        }

    def get_strategy_stats(self) -> dict:
        """Separate performance metrics for SMC, TRAP, AMD, and FIB."""
        closed = self.state.get("closed_trades", [])
        stats = {}
        for s_name in TRACKED_STRATEGIES:
            rows = [t for t in closed if t.get("strategy", "SMC") == s_name]
            n = len(rows)
            wins = [t for t in rows if float(t.get("realized_pnl", 0.0)) > 0]
            gross_w = sum(float(t["realized_pnl"]) for t in wins)
            gross_l = sum(-float(t["realized_pnl"]) for t in rows if float(t.get("realized_pnl", 0.0)) <= 0)
            net = sum(float(t.get("realized_pnl", 0.0)) for t in rows)
            avg_r = sum(float(t.get("net_r_multiple", 0.0)) for t in rows) / n if n else 0.0
            avg_mfe = sum(float(t.get("mfe_r", 0.0)) for t in rows) / n if n else 0.0
            avg_mae = sum(float(t.get("mae_r", 0.0)) for t in rows) / n if n else 0.0
            pf = round(gross_w / gross_l, 2) if gross_l > 1e-9 else (99.0 if gross_w > 0 else 0.0)
            stats[s_name] = {
                "trades": n,
                "wins": len(wins),
                "win_rate": round((len(wins) / n) * 100.0, 1) if n else 0.0,
                "net_pnl": round(net, 2),
                "profit_factor": pf,
                "avg_r": round(avg_r, 2),
                "avg_mfe_r": round(avg_mfe, 2),
                "avg_mae_r": round(avg_mae, 2),
            }
        return stats

    def get_stats(self) -> dict:
        closed = self.state.get("closed_trades", [])
        wins = [t for t in closed if float(t.get("realized_pnl", 0.0)) > 0]
        total_pnl = round(float(self.state["balance"]) - STARTING_CAPITAL, 2)
        win_rate = round((len(wins) / len(closed) * 100.0), 1) if closed else 0.0
        dd_pct = round(
            ((float(self.state["peak_balance"]) - float(self.state["balance"])) / max(float(self.state["peak_balance"]), 1.0)) * 100.0,
            2,
        )
        return {
            "balance": round(float(self.state["balance"]), 2),
            "total_pnl": total_pnl,
            "total_pnl_pct": round((total_pnl / STARTING_CAPITAL) * 100.0, 2),
            "total_trades": len(closed),
            "open_count": len(self.state["open_trades"]),
            "pending_count": len(self.state.get("pending_orders", [])),
            "win_rate": win_rate,
            "max_dd_pct": dd_pct,
            "fees_paid": round(float(self.state.get("total_fees_paid", 0.0)), 2),
            "slippage_paid": round(float(self.state.get("total_slippage_paid", 0.0)), 2),
            "funding_net": round(float(self.state.get("total_funding_net", 0.0)), 2),
            "missed_fills": int(self.state.get("missed_limit_fills", 0)),
            "partial_fills": int(self.state.get("partial_fill_events", 0)),
            "risk_breaches": len(self.state.get("risk_breaches", [])),
            "daily_risk": self.get_daily_risk_status(),
            "strategy_stats": self.get_strategy_stats(),
        }
