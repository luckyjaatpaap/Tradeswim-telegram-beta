import json
import os
import time
import aiohttp
from datetime import datetime, timezone
from config import (
    STARTING_CAPITAL,
    BASE_RISK_PCT,
    HIGH_CONV_RISK_PCT,
    MAX_OPEN_TRADES,
    MAX_LEVERAGE,
    DAILY_MAX_DRAWDOWN_PCT,
    MAX_CONSECUTIVE_LOSSES,
    COOLDOWN_HOURS,
    TAKER_FEE_RATE,
    SLIPPAGE_RATE,
    SUPABASE_URL,
    SUPABASE_KEY,
)

LOCAL_STATE_FILE = "wallet_state.json"


class PaperTradingEngine:
    def __init__(self):
        self.state = {
            "balance": STARTING_CAPITAL,
            "peak_balance": STARTING_CAPITAL,
            "daily_start_balance": STARTING_CAPITAL,
            "last_day": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "consecutive_losses": 0,
            "freeze_until": 0,
            "total_fees_paid": 0.0,
            "open_trades": [],
            "closed_trades": [],
            "lessons": [],
        }
        self.cloud_connected = False

    async def load(self, session: aiohttp.ClientSession):
        if SUPABASE_URL and SUPABASE_KEY:
            try:
                url = f"{SUPABASE_URL}/rest/v1/bot_state?id=eq.1&select=payload"
                headers = {
                    "apikey": SUPABASE_KEY,
                    "Authorization": f"Bearer {SUPABASE_KEY}",
                }
                async with session.get(url, headers=headers, timeout=10) as resp:
                    if resp.status == 200:
                        self.cloud_connected = True
                        rows = await resp.json()
                        if rows and rows[0].get("payload"):
                            self.state.update(rows[0]["payload"])
                            print("[Supabase] Wallet state loaded cleanly.")
                            return
                    else:
                        body = await resp.text()
                        print(f"[Supabase Load HTTP {resp.status}] {body[:120]}")
            except Exception as e:
                print(f"[Supabase Load Fallback] {e}")

        if os.path.exists(LOCAL_STATE_FILE):
            try:
                with open(LOCAL_STATE_FILE, "r") as f:
                    self.state.update(json.load(f))
            except Exception:
                pass

    async def save(self, session: aiohttp.ClientSession):
        try:
            with open(LOCAL_STATE_FILE, "w") as f:
                json.dump(self.state, f, indent=2)
        except Exception:
            pass

        if SUPABASE_URL and SUPABASE_KEY:
            try:
                url = f"{SUPABASE_URL}/rest/v1/bot_state"
                headers = {
                    "apikey": SUPABASE_KEY,
                    "Authorization": f"Bearer {SUPABASE_KEY}",
                    "Content-Type": "application/json",
                    "Prefer": "resolution=merge-duplicates",
                }
                async with session.post(
                    url,
                    headers=headers,
                    json={"id": 1, "payload": self.state},
                    timeout=10,
                ) as resp:
                    if resp.status in (200, 201, 204):
                        self.cloud_connected = True
                    else:
                        body = await resp.text()
                        print(f"[Supabase Save HTTP {resp.status}] {body[:120]}")
            except Exception as e:
                print(f"[Supabase Save Warning] {e}")

    def _roll_day_if_needed(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.state["last_day"] != today:
            self.state["last_day"] = today
            self.state["daily_start_balance"] = self.state["balance"]
            self.state["consecutive_losses"] = 0

    def can_open_trade(self, coin: str, side: str = None) -> tuple:
        self._roll_day_if_needed()
        now = time.time()
        if now < self.state["freeze_until"]:
            mins = int((self.state["freeze_until"] - now) / 60)
            return False, f"Kill-switch active ({mins} min baaki)"

        if len(self.state["open_trades"]) >= MAX_OPEN_TRADES:
            return False, f"Already {MAX_OPEN_TRADES} trades open hain"

        for t in self.state["open_trades"]:
            if t["coin"] == coin:
                return False, f"{coin} mein trade already chal raha hai"
            if side and t["side"] == side:
                return False, f"Correlation Lock: {t['coin']} mein {side} already active hai"

        daily_dd = (self.state["daily_start_balance"] - self.state["balance"]) / max(
            self.state["daily_start_balance"], 1.0
        )
        if daily_dd >= DAILY_MAX_DRAWDOWN_PCT:
            self.state["freeze_until"] = now + COOLDOWN_HOURS * 3600
            return False, "Daily -3% drawdown limit hit, bot 12h ke liye freeze"

        return True, "OK"

    def open_trade(self, signal: dict, live_price: float) -> dict:
        side = signal["decision"]
        score = int(signal["score"])
        risk_pct = HIGH_CONV_RISK_PCT if score >= 85 else BASE_RISK_PCT
        risk_usd = self.state["balance"] * risk_pct

        fill_price = live_price * (1 + SLIPPAGE_RATE) if side == "LONG" else live_price * (1 - SLIPPAGE_RATE)
        sl = float(signal["stop_loss"])
        sl_dist = abs(fill_price - sl) / fill_price
        if sl_dist < 0.008:
            sl_dist = 0.008

        notional = min(risk_usd / sl_dist, self.state["balance"] * MAX_LEVERAGE)
        leverage = round(max(1.0, min(MAX_LEVERAGE, notional / max(self.state["balance"] * 0.4, 1.0))), 1)
        margin = round(notional / leverage, 2)
        entry_fee = round(notional * TAKER_FEE_RATE, 2)

        self.state["balance"] = round(self.state["balance"] - entry_fee, 2)
        self.state["total_fees_paid"] = round(self.state["total_fees_paid"] + entry_fee, 2)

        trade = {
            "id": int(time.time()),
            "coin": signal["coin"],
            "side": side,
            "score": score,
            "entry": round(fill_price, 6),
            "stop_loss": round(sl, 6),
            "initial_sl": round(sl, 6),
            "tp1": round(float(signal["tp1"]), 6),
            "tp2": round(float(signal["tp2"]), 6),
            "tp3": round(float(signal["tp3"]), 6),
            "notional": round(notional, 2),
            "remaining_pct": 1.0,
            "margin": margin,
            "leverage": leverage,
            "risk_usd": round(risk_usd, 2),
            "fees_paid": entry_fee,
            "realized_pnl": -entry_fee,
            "tp1_hit": False,
            "tp2_hit": False,
            "opened_at": datetime.now(timezone.utc).strftime("%d %b %H:%M UTC"),
            "summary": signal.get("simple_summary", ""),
        }
        self.state["open_trades"].append(trade)
        return trade

    def _book_portion(self, trade: dict, portion: float, raw_price: float) -> float:
        side = trade["side"]
        exit_px = raw_price * (1 - SLIPPAGE_RATE) if side == "LONG" else raw_price * (1 + SLIPPAGE_RATE)
        close_notional = trade["notional"] * portion

        if side == "LONG":
            gross_pnl = close_notional * ((exit_px - trade["entry"]) / trade["entry"])
        else:
            gross_pnl = close_notional * ((trade["entry"] - exit_px) / trade["entry"])

        exit_fee = close_notional * TAKER_FEE_RATE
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

    def update_positions(self, prices: dict, atrs: dict, ema_trends: dict = None) -> list:
        """
        Tradeswim v3 Trend-Following Trade Manager:
        - TP1: 30% book + SL moves to Breakeven
        - TP2: 35% book + 35% runner continues
        - Wide 2.5x ATR(1h) Trailing Stop after TP1
        - Auto-Exit if proven 1h EMA trend flips against open position
        """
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
            atr = atrs.get(coin, px * 0.01)
            closed = False

            # 1. Check Stop-Loss
            sl_hit = (px <= t["stop_loss"]) if is_long else (px >= t["stop_loss"])
            if sl_hit:
                pnl = self._book_portion(t, t["remaining_pct"], t["stop_loss"])
                closed = True
                reason = "Trailing/Breakeven SL Hit" if t["tp1_hit"] else "Stop-Loss Hit"
                events.append({"type": "CLOSED", "trade": t, "pnl": t["realized_pnl"], "step_pnl": pnl, "reason": reason})

            # 2. Check Reverse Proven 1h EMA Crossover Exit
            elif (
                (is_long and ema_trends.get(coin) == "BEAR")
                or ((not is_long) and ema_trends.get(coin) == "BULL")
            ):
                pnl = self._book_portion(t, t["remaining_pct"], px)
                closed = True
                reason = "Proven 1H EMA Trend Reversal Exit"
                events.append({"type": "CLOSED", "trade": t, "pnl": t["realized_pnl"], "step_pnl": pnl, "reason": reason})

            else:
                # 3. TP1 (30% Book + Breakeven)
                tp1_hit = (px >= t["tp1"]) if is_long else (px <= t["tp1"])
                if not t["tp1_hit"] and tp1_hit:
                    pnl = self._book_portion(t, 0.30, t["tp1"])
                    t["tp1_hit"] = True
                    be_buffer = t["entry"] * 0.0015
                    t["stop_loss"] = round(t["entry"] + be_buffer if is_long else t["entry"] - be_buffer, 6)
                    events.append({"type": "PARTIAL", "trade": t, "pnl": pnl, "reason": "TP1 Hit (30% Booked, SL Safe at Entry)"})

                # 4. TP2 (35% Book, 35% Runner Left)
                tp2_hit = (px >= t["tp2"]) if is_long else (px <= t["tp2"])
                if t["tp1_hit"] and not t["tp2_hit"] and tp2_hit:
                    pnl = self._book_portion(t, 0.35, t["tp2"])
                    t["tp2_hit"] = True
                    events.append({"type": "PARTIAL", "trade": t, "pnl": pnl, "reason": "TP2 Hit (65% Booked, Wide Trailing Runner)"})

                # 5. Wide 2.5x ATR(1h) Trailing Stop for Runner
                if t["tp1_hit"]:
                    if is_long:
                        trail = round(px - 2.5 * atr, 6)
                        if trail > t["stop_loss"]:
                            t["stop_loss"] = trail
                    else:
                        trail = round(px + 2.5 * atr, 6)
                        if trail < t["stop_loss"]:
                            t["stop_loss"] = trail

                # 6. Full TP3 Hit
                tp3_hit = (px >= t["tp3"]) if is_long else (px <= t["tp3"])
                if tp3_hit and t["remaining_pct"] > 0:
                    pnl = self._book_portion(t, t["remaining_pct"], t["tp3"])
                    closed = True
                    events.append({"type": "CLOSED", "trade": t, "pnl": t["realized_pnl"], "step_pnl": pnl, "reason": "Full TP3 Runner Target Hit"})

            if closed:
                t["closed_at"] = datetime.now(timezone.utc).strftime("%d %b %H:%M UTC")
                self.state["closed_trades"].append(t)
                if t["realized_pnl"] < 0:
                    self.state["consecutive_losses"] += 1
                    if self.state["consecutive_losses"] >= MAX_CONSECUTIVE_LOSSES:
                        self.state["freeze_until"] = time.time() + COOLDOWN_HOURS * 3600
                else:
                    self.state["consecutive_losses"] = 0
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
            "win_rate": win_rate,
            "max_dd_pct": dd_pct,
            "fees_paid": self.state["total_fees_paid"],
        }
