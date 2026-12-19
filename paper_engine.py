import json
import os
import time
import aiohttp
from datetime import datetime, timezone
from config import (
    ETH_DEFAULT_ENABLED,
    STARTING_CAPITAL,
    BASE_RISK_PCT,
    HIGH_CONV_RISK_PCT,
    MAX_OPEN_TRADES,
    TRADE_LEVERAGE,
    MAX_LEVERAGE,
    ENABLE_LOSS_LOCKS,
    DAILY_MAX_DRAWDOWN_PCT,
    MAX_CONSECUTIVE_LOSSES,
    COOLDOWN_HOURS,
    MAKER_FEE_RATE,
    TAKER_FEE_RATE,
    SLIPPAGE_RATE,
    SUPABASE_URL,
    SUPABASE_KEY,
)

LOCAL_STATE_FILE = "wallet_state.json"
SAME_SIDE_MAX_LOSSES = 2
SAME_SIDE_LOCK_HOURS = 24
GLOBAL_STREAK_FREEZE_HOURS = 24


class PaperTradingEngine:
    def __init__(self):
        self.state = {
            "balance": STARTING_CAPITAL,
            "peak_balance": STARTING_CAPITAL,
            "daily_start_balance": STARTING_CAPITAL,
            "last_day": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "consecutive_losses": 0,
            "freeze_until": 0,
            "side_loss_streaks": {"LONG": 0, "SHORT": 0},
            "side_cooldowns": {"LONG": 0, "SHORT": 0},
            "total_fees_paid": 0.0,
            "eth_enabled": ETH_DEFAULT_ENABLED,
            "open_trades": [],
            "pending_orders": [],
            "used_setup_keys": [],
            "closed_trades": [],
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
        self.state.setdefault("eth_enabled", ETH_DEFAULT_ENABLED)
        self.state.setdefault("side_loss_streaks", {"LONG": 0, "SHORT": 0})
        self.state.setdefault("side_cooldowns", {"LONG": 0, "SHORT": 0})
        self.state["side_loss_streaks"].setdefault("LONG", 0)
        self.state["side_loss_streaks"].setdefault("SHORT", 0)
        self.state["side_cooldowns"].setdefault("LONG", 0)
        self.state["side_cooldowns"].setdefault("SHORT", 0)
        self.state.setdefault("pending_orders", [])
        self.state.setdefault("used_setup_keys", [])
        self.state.setdefault("open_trades", [])
        self.state.setdefault("closed_trades", [])
        self.state.setdefault("lessons", [])

    def is_eth_enabled(self) -> bool:
        return bool(self.state.get("eth_enabled", ETH_DEFAULT_ENABLED))

    def has_active_coin(self, coin: str) -> bool:
        for item in self.state.get("open_trades", []) + self.state.get("pending_orders", []):
            if item.get("coin") == coin:
                return True
        return False

    def clear_all_locks(self):
        self.state["freeze_until"] = 0
        self.state["consecutive_losses"] = 0
        self.state["side_loss_streaks"] = {"LONG": 0, "SHORT": 0}
        self.state["side_cooldowns"] = {"LONG": 0, "SHORT": 0}

    def get_lock_summary(self) -> str:
        if not ENABLE_LOSS_LOCKS:
            return "🔓 ZERO-LOCK PAPER MODE (Fast Testing)"
        now = time.time()
        parts = []
        if now < self.state.get("freeze_until", 0):
            hrs = round((self.state["freeze_until"] - now) / 3600.0, 1)
            parts.append(f"❄️ Global Freeze ({hrs}h)")
        for side in ("LONG", "SHORT"):
            cd = self.state.get("side_cooldowns", {}).get(side, 0)
            if now < cd:
                hrs = round((cd - now) / 3600.0, 1)
                parts.append(f"🔒 {side} Lock ({hrs}h)")
        if not parts:
            cl = self.state.get("consecutive_losses", 0)
            return f"✅ READY (Loss Streak: {cl}/{MAX_CONSECUTIVE_LOSSES})"
        return " | ".join(parts)

    def get_streak_context(self, side: str) -> dict:
        self._ensure_schema()
        if not ENABLE_LOSS_LOCKS:
            return {
                "consecutive_losses": 0,
                "same_side_losses": 0,
                "recent_win_rate": self.get_stats()["win_rate"],
            }
        return {
            "consecutive_losses": int(self.state.get("consecutive_losses", 0)),
            "same_side_losses": int(self.state["side_loss_streaks"].get(side, 0)),
            "recent_win_rate": self.get_stats()["win_rate"],
        }

    async def load(self, session: aiohttp.ClientSession):
        base_url = self._sb_base_url()
        key = (SUPABASE_KEY or "").strip()

        if not base_url or not key:
            self.cloud_status = "Missing SUPABASE_URL or SUPABASE_KEY in Render Env"
            print(f"[Supabase] {self.cloud_status}", flush=True)
        elif not base_url.startswith("https://"):
            self.cloud_status = "Invalid SUPABASE_URL (https://...supabase.co daalo)"
            print(f"[Supabase] {self.cloud_status}", flush=True)
        else:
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
                            print(f"[Supabase] {self.cloud_status}", flush=True)
                            return
                        else:
                            await self.save(session)
                            if self.cloud_connected:
                                self.cloud_status = "Connected (Initialized Row 1)"
                                print(f"[Supabase] {self.cloud_status}", flush=True)
                                return
                    else:
                        body = await resp.text()
                        self.cloud_status = f"Load HTTP {resp.status}: {body[:140]}"
                        print(f"[Supabase] {self.cloud_status}", flush=True)
            except Exception as e:
                self.cloud_status = f"Load Error: {type(e).__name__}: {str(e)[:120]}"
                print(f"[Supabase] {self.cloud_status}", flush=True)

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
            headers = self._sb_headers(
                {
                    "Content-Type": "application/json",
                    "Prefer": "resolution=merge-duplicates",
                }
            )
            async with session.post(
                url,
                headers=headers,
                json={"id": 1, "payload": self.state},
                timeout=12,
            ) as resp:
                if resp.status in (200, 201, 204):
                    self.cloud_connected = True
                    self.cloud_status = "Connected (Cloud Synced)"
                else:
                    body = await resp.text()
                    self.cloud_connected = False
                    self.cloud_status = f"Save HTTP {resp.status}: {body[:140]}"
                    print(f"[Supabase] {self.cloud_status}", flush=True)
        except Exception as e:
            self.cloud_status = f"Save Error: {type(e).__name__}: {str(e)[:120]}"
            print(f"[Supabase] {self.cloud_status}", flush=True)

    def _roll_day_if_needed(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.state["last_day"] != today:
            self.state["last_day"] = today
            self.state["daily_start_balance"] = self.state["balance"]

    def has_seen_setup(self, setup_key: str) -> bool:
        return setup_key in self.state.get("used_setup_keys", [])

    def mark_setup_seen(self, setup_key: str):
        keys = self.state.setdefault("used_setup_keys", [])
        if setup_key not in keys:
            keys.append(setup_key)
        self.state["used_setup_keys"] = keys[-60:]

    def can_open_trade(self, coin: str, side: str = None) -> tuple:
        self._ensure_schema()
        self._roll_day_if_needed()

        if coin == "ETH" and not self.is_eth_enabled():
            return False, "ETH Sleep Mode par hai (Sirf BTC active)"

        now = time.time()
        if ENABLE_LOSS_LOCKS:
            if now < self.state["freeze_until"]:
                hrs = round((self.state["freeze_until"] - now) / 3600.0, 1)
                return False, f"Global Kill-Switch active ({hrs}h baaki)"

            if side:
                side_cd = float(self.state["side_cooldowns"].get(side, 0))
                if now < side_cd:
                    hrs = round((side_cd - now) / 3600.0, 1)
                    return False, f"Same-Side Lock: {side} 2 SL ke baad {hrs}h locked hai"

        active_all = self.state["open_trades"] + self.state.get("pending_orders", [])
        if len(active_all) >= MAX_OPEN_TRADES:
            return False, f"Already {MAX_OPEN_TRADES} active/pending positions hain"

        for item in active_all:
            if item["coin"] == coin:
                return False, f"{coin} mein trade ya limit order already active hai"
            if side and item["side"] == side:
                return False, f"Correlation Lock: {item['coin']} mein {side} already active/armed hai"

        if ENABLE_LOSS_LOCKS:
            daily_dd = (self.state["daily_start_balance"] - self.state["balance"]) / max(
                self.state["daily_start_balance"], 1.0
            )
            if daily_dd >= DAILY_MAX_DRAWDOWN_PCT:
                self.state["freeze_until"] = now + COOLDOWN_HOURS * 3600
                return False, "Daily -3% drawdown limit hit, bot 12h ke liye freeze"

        return True, "OK"

    def arm_limit_order(self, setup: dict, ai_review: dict) -> dict:
        """Arms a Zero-Slippage Maker Limit Order (15x Leverage | Base 1.25% / A+ 1.75% risk)."""
        now = time.time()
        score = int(ai_review.get("score", 80))
        in_drawdown_streak = ENABLE_LOSS_LOCKS and (int(self.state.get("consecutive_losses", 0)) >= 1)
        is_a_plus = (not in_drawdown_streak) and (bool(setup.get("is_a_plus")) or (score >= 85))
        risk_pct = HIGH_CONV_RISK_PCT if is_a_plus else BASE_RISK_PCT

        order = {
            "id": int(now),
            "setup_key": setup["setup_key"],
            "coin": setup["coin"],
            "side": setup["side"],
            "score": score,
            "is_a_plus": is_a_plus,
            "risk_pct": risk_pct,
            "entry_mode": setup["entry_mode"],
            "exit_mode": setup["exit_mode"],
            "tp1_r": float(setup.get("tp1_r", 1.5)),
            "tp1_close_pct": float(setup.get("tp1_close_pct", 0.40)),
            "trail_atr_mult": float(setup.get("trail_atr_mult", 2.5)),
            "poi_score": int(setup.get("poi_score", 2)),
            "sl_hunt": bool(setup.get("sl_hunt", False)),
            "ob_tf": setup["ob"]["tf"],
            "ob_low": float(setup["ob"]["low"]),
            "ob_high": float(setup["ob"]["high"]),
            "choch_level": float(setup.get("choch_level", 0.0)),
            "limit_price": round(float(setup["limit_price"]), 6),
            "stop_loss": round(float(setup["stop_loss"]), 6),
            "tp_2r": round(float(setup["tp_2r"]), 6),
            "cancel_price": round(float(setup["cancel_price"]), 6),
            "trigger_label": setup["trigger_label"],
            "summary": ai_review.get("simple_summary", setup["trigger_label"]),
            "armed_at": datetime.now(timezone.utc).strftime("%d %b %H:%M UTC"),
            "expires_at": now + float(setup.get("expiry_hours", 4.0)) * 3600.0,
        }
        self.state.setdefault("pending_orders", []).append(order)
        self.mark_setup_seen(setup["setup_key"])
        return order

    def _fill_limit_order(self, order: dict, fill_price: float, is_maker: bool = True) -> dict:
        side = order["side"]
        risk_pct = float(order.get("risk_pct", BASE_RISK_PCT))
        risk_usd = self.state["balance"] * risk_pct

        sl = float(order["stop_loss"])
        sl_dist = abs(fill_price - sl) / max(fill_price, 1e-9)
        if sl_dist < 0.005:
            sl_dist = 0.005

        notional = min(risk_usd / sl_dist, self.state["balance"] * MAX_LEVERAGE)
        leverage = round(float(TRADE_LEVERAGE), 1)
        margin = round(notional / max(leverage, 1.0), 2)
        fee_rate = MAKER_FEE_RATE if is_maker else TAKER_FEE_RATE
        entry_fee = round(notional * fee_rate, 2)

        self.state["balance"] = round(self.state["balance"] - entry_fee, 2)
        self.state["total_fees_paid"] = round(self.state["total_fees_paid"] + entry_fee, 2)

        r_dist = abs(fill_price - sl)
        tp1_r = float(order.get("tp1_r", 1.5))
        tp1_close_pct = float(order.get("tp1_close_pct", 0.40))
        tp1_px = round(fill_price + tp1_r * r_dist, 6) if side == "LONG" else round(fill_price - tp1_r * r_dist, 6)

        trade = {
            "id": int(time.time()),
            "coin": order["coin"],
            "side": side,
            "score": order["score"],
            "is_a_plus": order.get("is_a_plus", False),
            "entry_mode": order.get("entry_mode", "CHOCH_LIMIT"),
            "exit_mode": order.get("exit_mode", "FAST_LOCK_RUNNER"),
            "tp1_r": tp1_r,
            "tp1_close_pct": tp1_close_pct,
            "trail_atr_mult": float(order.get("trail_atr_mult", 2.5)),
            "poi_score": int(order.get("poi_score", 2)),
            "sl_hunt": bool(order.get("sl_hunt", False)),
            "ob_tf": order.get("ob_tf", "1H"),
            "entry": round(fill_price, 6),
            "stop_loss": round(sl, 6),
            "initial_sl": round(sl, 6),
            "tp1": tp1_px,
            "tp2": 0.0,
            "tp3": 0.0,
            "notional": round(notional, 2),
            "remaining_pct": 1.0,
            "margin": margin,
            "leverage": leverage,
            "risk_usd": round(risk_usd, 2),
            "fees_paid": entry_fee,
            "realized_pnl": -entry_fee,
            "tp1_hit": False,
            "trail_armed": False,
            "trigger_label": order.get("trigger_label", "SMC Limit"),
            "opened_at": datetime.now(timezone.utc).strftime("%d %b %H:%M UTC"),
            "summary": order.get("summary", ""),
        }
        self.state["open_trades"].append(trade)
        return trade

    def check_pending_orders(
        self,
        prices: dict,
        ema_1h_trends: dict,
        ema_4h_trends: dict,
        shield_info: dict = None,
    ) -> list:
        """Monitors armed SMC Limit Orders every 30s for Fills, Expiry, EMA Flip, or EMA42/Spike Shield."""
        events = []
        still_pending = []
        now = time.time()
        shield_info = shield_info or {}

        for o in self.state.get("pending_orders", []):
            coin = o["coin"]
            px = prices.get(coin)
            if not px:
                still_pending.append(o)
                continue

            is_long = o["side"] == "LONG"
            e1 = ema_1h_trends.get(coin)
            e4 = ema_4h_trends.get(coin)

            if now >= float(o.get("expires_at", 0)):
                events.append({"type": "LIMIT_CANCELLED", "order": o, "reason": "Limit Order Time Expired"})
                continue

            s_tuple = shield_info.get(coin)
            if s_tuple and not s_tuple[0]:
                events.append(
                    {
                        "type": "LIMIT_CANCELLED",
                        "order": o,
                        "reason": f"Auto-Cancelled by {s_tuple[1]}",
                    }
                )
                continue

            if (is_long and (e1 == "BEAR" or e4 == "BEAR")) or ((not is_long) and (e1 == "BULL" or e4 == "BULL")):
                events.append({"type": "LIMIT_CANCELLED", "order": o, "reason": "Proven EMA Trend Flipped"})
                continue

            if (is_long and px <= o["stop_loss"]) or ((not is_long) and px >= o["stop_loss"]):
                events.append({"type": "LIMIT_CANCELLED", "order": o, "reason": "OB Invalidated (Price broke SL zone)"})
                continue

            cancel_px = float(o.get("cancel_price", 0))
            if cancel_px > 0 and ((is_long and px >= cancel_px) or ((not is_long) and px <= cancel_px)):
                events.append({"type": "LIMIT_CANCELLED", "order": o, "reason": "Price Ran Away Without Retest"})
                continue

            touched = (is_long and px <= o["limit_price"]) or ((not is_long) and px >= o["limit_price"])
            if touched:
                trade = self._fill_limit_order(o, float(o["limit_price"]), is_maker=True)
                events.append({"type": "LIMIT_FILLED", "order": o, "trade": trade})
                continue

            still_pending.append(o)

        self.state["pending_orders"] = still_pending
        return events

    def _book_portion(
        self, trade: dict, portion: float, raw_price: float, is_maker: bool = False
    ) -> float:
        side = trade["side"]
        if is_maker:
            exit_px = raw_price
            fee_rate = MAKER_FEE_RATE
        else:
            exit_px = raw_price * (1 - SLIPPAGE_RATE) if side == "LONG" else raw_price * (1 + SLIPPAGE_RATE)
            fee_rate = TAKER_FEE_RATE

        close_notional = trade["notional"] * portion
        if side == "LONG":
            gross_pnl = close_notional * ((exit_px - trade["entry"]) / trade["entry"])
        else:
            gross_pnl = close_notional * ((trade["entry"] - exit_px) / trade["entry"])

        exit_fee = close_notional * fee_rate
        net_pnl = round(gross_pnl - exit_fee, 2)

        trade["fees_paid"] = round(trade["fees_paid"] + exit_fee, 2)
        trade["realized_pnl"] = round(trade["realized_pnl"] + net_pnl, 2)
        trade["remaining_pct"] = round(max(0.0, trade["remaining_pct"] - portion), 2)
        trade["last_exit_price"] = round(exit_px, 6)

        self.state["balance"] = round(self.state["balance"] + net_pnl, 2)
        self.state["total_fees_paid"] = round(self.state["total_fees_paid"] + exit_fee, 2)
        if self.state["balance"] > self.state["peak_balance"]:
            self.state["peak_balance"] = self.state["balance"]
        return net_pnl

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

            exit_mode = t.get("exit_mode", "FAST_LOCK_RUNNER")
            tp1_px = float(t.get("tp1", 0.0))
            tp1_r = float(t.get("tp1_r", 1.5))
            tp1_pct_int = int(round(float(t.get("tp1_close_pct", 0.40)) * 100))

            if not t.get("tp1_hit"):
                next_tp_lbl = f"{tp1_r:.1f}R Fast Lock"
                next_tp_px = tp1_px
                if exit_mode == "NO_BE_WIDE_TRAIL":
                    stage_txt = f"{tp1_r:.1f}R tak wait (No Early BE — Wide ETH Trail)"
                else:
                    stage_txt = f"{tp1_r:.1f}R Fast Lock ({tp1_pct_int}% Book + BE + Uncapped Runner)"
            else:
                next_tp_lbl = "UNCAPPED RUNNER"
                next_tp_px = 0.0
                tr_m = t.get("trail_atr_mult", 2.5)
                stage_txt = f"Runner Active ({tr_m}x ATR Trail + 1H EMA Flip)"

            if next_tp_px > 0:
                if is_long:
                    dist_tp_pct = ((next_tp_px - live_px) / max(live_px, 1e-9)) * 100.0
                else:
                    dist_tp_pct = ((live_px - next_tp_px) / max(live_px, 1e-9)) * 100.0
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
            pending_view.append(
                {
                    "order": o,
                    "live_price": live_px,
                    "dist_pct": round(dist_pct, 2),
                    "mins_left": mins_left,
                }
            )

        total_floating = round(total_floating, 2)
        total_net_open = round(total_net_open, 2)
        live_equity = round(self.state["balance"] + total_floating, 2)
        live_total_pnl = round(live_equity - STARTING_CAPITAL, 2)

        return {
            "items": detailed,
            "pending": pending_view,
            "total_floating_pnl": total_floating,
            "total_net_open_pnl": total_net_open,
            "live_equity": live_equity,
            "live_total_pnl": live_total_pnl,
            "live_total_pnl_pct": round((live_total_pnl / STARTING_CAPITAL) * 100.0, 2),
        }

    def update_positions(self, prices: dict, atrs: dict, ema_trends: dict = None) -> list:
        """
        Tradeswim v6 Fast-Lock + Uncapped Runner Exit Engine:
        - BTC (FAST_LOCK_RUNNER): At 1.5R -> Book 40% Maker + Move SL to Breakeven + 60% 2.5x ATR(1H) Uncapped Trail
        - ETH (NO_BE_WIDE_TRAIL): At 2.0R -> Arm 3.0x ATR(1H) Wide Trail on 100%
        - Both: Reverse Proven 1H EMA Flip Auto-Exit
        """
        self._ensure_schema()
        events = []
        still_open = []
        ema_trends = ema_trends or {}

        for t in self.state["open_trades"]:
            coin = t["coin"]
            px = prices.get(coin)
            if not px:
                still_open.append(t)
                continue

            is_long = t["side"] == "LONG"
            atr = float(atrs.get(coin) or (px * 0.01))
            exit_mode = t.get("exit_mode", "FAST_LOCK_RUNNER")
            trail_mult = float(t.get("trail_atr_mult", 3.0 if exit_mode == "NO_BE_WIDE_TRAIL" else 2.5))
            tp1_r = float(t.get("tp1_r", 1.5 if exit_mode == "FAST_LOCK_RUNNER" else 2.0))
            tp1_close_pct = float(t.get("tp1_close_pct", 0.40 if exit_mode == "FAST_LOCK_RUNNER" else 0.30))
            closed = False

            sl_hit = (px <= t["stop_loss"]) if is_long else (px >= t["stop_loss"])
            if sl_hit:
                pnl = self._book_portion(t, t["remaining_pct"], t["stop_loss"], is_maker=False)
                closed = True
                reason = "Trailing/Breakeven SL Hit" if (t.get("trail_armed") or t.get("tp1_hit")) else "Structural Stop-Loss Hit"
                events.append({"type": "CLOSED", "trade": t, "pnl": t["realized_pnl"], "step_pnl": pnl, "reason": reason})

            elif (
                (is_long and ema_trends.get(coin) == "BEAR")
                or ((not is_long) and ema_trends.get(coin) == "BULL")
            ):
                pnl = self._book_portion(t, t["remaining_pct"], px, is_maker=False)
                closed = True
                reason = "Proven 1H EMA Trend Reversal Exit"
                events.append({"type": "CLOSED", "trade": t, "pnl": t["realized_pnl"], "step_pnl": pnl, "reason": reason})

            else:
                tp1_px = float(t.get("tp1", 0.0))
                hit_tp1 = tp1_px > 0 and ((px >= tp1_px) if is_long else (px <= tp1_px))

                if not t.get("tp1_hit") and hit_tp1:
                    t["tp1_hit"] = True
                    t["trail_armed"] = True
                    if exit_mode == "NO_BE_WIDE_TRAIL" or tp1_close_pct <= 0.0:
                        events.append(
                            {
                                "type": "MILESTONE",
                                "trade": t,
                                "pnl": 0.0,
                                "reason": f"{tp1_r:.1f}R Reached — Wide {trail_mult}x ATR(1H) Trail Armed (100% Runner)",
                            }
                        )
                    else:
                        pnl = self._book_portion(t, tp1_close_pct, tp1_px, is_maker=True)
                        be_buf = t["entry"] * 0.0012
                        be_sl = round(t["entry"] + be_buf if is_long else t["entry"] - be_buf, 6)
                        if (is_long and be_sl > t["stop_loss"]) or ((not is_long) and be_sl < t["stop_loss"]):
                            t["stop_loss"] = be_sl
                        pct_lbl = int(round(tp1_close_pct * 100))
                        rem_lbl = 100 - pct_lbl
                        events.append(
                            {
                                "type": "PARTIAL",
                                "trade": t,
                                "pnl": pnl,
                                "reason": f"{tp1_r:.1f}R Fast Lock ({pct_lbl}% Booked, SL Breakeven, {rem_lbl}% Uncapped Runner)",
                            }
                        )

                if t.get("trail_armed") or t.get("tp1_hit"):
                    if is_long:
                        trail = round(px - trail_mult * atr, 6)
                        if trail > t["stop_loss"]:
                            t["stop_loss"] = trail
                    else:
                        trail = round(px + trail_mult * atr, 6)
                        if trail < t["stop_loss"]:
                            t["stop_loss"] = trail

            if closed:
                t["closed_at"] = datetime.now(timezone.utc).strftime("%d %b %H:%M UTC")
                self.state["closed_trades"].append(t)
                side = t["side"]
                now = time.time()

                if t["realized_pnl"] < 0:
                    self.state["consecutive_losses"] += 1
                    self.state["side_loss_streaks"][side] = self.state["side_loss_streaks"].get(side, 0) + 1

                    if ENABLE_LOSS_LOCKS:
                        if self.state["side_loss_streaks"][side] >= SAME_SIDE_MAX_LOSSES:
                            self.state["side_cooldowns"][side] = now + SAME_SIDE_LOCK_HOURS * 3600
                            events[-1]["lock_note"] = f"🔒 {side} side 24h ke liye auto-lock ho gayi (2 lagatar {side} SL)."

                        if self.state["consecutive_losses"] >= MAX_CONSECUTIVE_LOSSES:
                            self.state["freeze_until"] = now + GLOBAL_STREAK_FREEZE_HOURS * 3600
                            events[-1]["lock_note"] = "❄️ 3 lagatar SL hit — poora bot 24h ke liye Kill-Switch freeze ho gaya."
                else:
                    self.state["consecutive_losses"] = 0
                    self.state["side_loss_streaks"][side] = 0
                    self.state["side_cooldowns"][side] = 0
            else:
                still_open.append(t)

        self.state["open_trades"] = still_open
        return events

    def get_stats(self) -> dict:
        closed = self.state["closed_trades"]
        wins = [t for t in closed if t["realized_pnl"] > 0]
        total_pnl = round(self.state["balance"] - STARTING_CAPITAL, 2)
        win_rate = round((len(wins) / len(closed) * 100), 1) if closed else 0.0
        dd_pct = round(
            ((self.state["peak_balance"] - self.state["balance"]) / max(self.state["peak_balance"], 1.0)) * 100,
            2,
        )
        return {
            "balance": self.state["balance"],
            "total_pnl": total_pnl,
            "total_pnl_pct": round((total_pnl / STARTING_CAPITAL) * 100, 2),
            "total_trades": len(closed),
            "open_count": len(self.state["open_trades"]),
            "pending_count": len(self.state.get("pending_orders", [])),
            "win_rate": win_rate,
            "max_dd_pct": dd_pct,
            "fees_paid": self.state["total_fees_paid"],
        }
