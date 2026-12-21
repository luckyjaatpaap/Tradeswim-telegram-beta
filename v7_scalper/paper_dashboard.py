"""
Tradeswim v7 — Module 15: Independent Paper Trading Runner, Interactive Telegram UI & Web Dashboard
Completely separate from Tradeswim v6.3 (main.py).
Run independently via:
    python -m v7_scalper.paper_dashboard
Endpoints:
    GET  /health          -> JSON status & paper-only lock check
    GET  /dashboard       -> Live HTML status, daily movement KPI & 23-metric dashboard
    GET  /metrics         -> Full 23-metric analytics JSON
    GET  /journal.csv     -> Trade-by-trade CSV download
    POST /emergency/clear -> Manual operator reset after emergency halt inspection
"""
import asyncio
import html
import os
import time
import traceback
from datetime import datetime, timezone
import aiohttp
from aiohttp import web

from v7_scalper.config_v7 import (
    V7_VERSION,
    PAPER_TRADING_ONLY,
    LIVE_TRADING_ENABLED,
    STARTING_CAPITAL,
    RISK_PER_TRADE_PCT,
    INITIAL_RR_RATIO,
    V7_DASHBOARD_PORT,
    V7_TELEGRAM_BOT_TOKEN,
    V7_TELEGRAM_CHAT_ID,
    V7_JOURNAL_CSV,
)
from v7_scalper.market_data import V7MarketDataManager, validate_bundle_freshness
from v7_scalper.mtf_analyzer import analyze_mtf_context
from v7_scalper.smc_scalp_engine import run_smc_scalp_engine
from v7_scalper.trap_scalp_engine import run_trap_scalp_engine
from v7_scalper.fib_scalp_engine import run_fib_scalp_engine
from v7_scalper.amd_filter import run_amd_confluence_filter
from v7_scalper.signal_scorer import coordinate_v7_signals
from v7_scalper.risk_and_sizing import DailyRiskController, V7RiskAndSizingEngine
from v7_scalper.execution_and_manager import V7ExecutionAndTradeManager
from v7_scalper.journal_and_analytics import (
    V7ExecutionLogger,
    V7TradeJournal,
    compute_v7_analytics,
)

if (not PAPER_TRADING_ONLY) or LIVE_TRADING_ENABLED:
    raise RuntimeError("SAFETY LOCK: v7_scalper.paper_dashboard cannot run outside PAPER_TRADING_ONLY mode.")


def _parse_chat_ids(raw: str) -> list:
    return [x.strip() for x in (raw or "").split(",") if x.strip()]


V7_ALLOWED_CHAT_IDS = _parse_chat_ids(V7_TELEGRAM_CHAT_ID)


class V7PaperBotController:
    def __init__(self):
        self.logger = V7ExecutionLogger()
        self.data_mgr = V7MarketDataManager()
        self.daily_risk = DailyRiskController(STARTING_CAPITAL)
        self.risk_sizer = V7RiskAndSizingEngine(RISK_PER_TRADE_PCT)
        self.exec_mgr = V7ExecutionAndTradeManager(self.daily_risk, STARTING_CAPITAL)
        self.journal = V7TradeJournal()
        self.last_snapshot = {}
        self.cycle_count = 0
        self.last_update_id = 0

        saved_exec = self.journal.load_all()
        if saved_exec:
            self.exec_mgr.load_state(saved_exec)
            self.logger.log("INFO", "BOOT", f"Loaded v7 paper state | Balance=${self.exec_mgr.balance:.2f} | Closed={len(self.journal.closed_trades)}")
        else:
            self.logger.log("INFO", "BOOT", f"Initialized fresh v7 paper wallet | Balance=${STARTING_CAPITAL:.2f}")

    # ================= TELEGRAM HELPERS (DEDICATED v7 BOT) =================

    async def tg_api(self, session: aiohttp.ClientSession, method: str, payload: dict):
        if not V7_TELEGRAM_BOT_TOKEN:
            return {}
        url = f"https://api.telegram.org/bot{V7_TELEGRAM_BOT_TOKEN}/{method}"
        async with session.post(url, json=payload, timeout=20) as resp:
            return await resp.json()

    async def notify_v7_telegram(self, session: aiohttp.ClientSession, text: str, chat_id=None, reply_markup: dict = None):
        if not V7_TELEGRAM_BOT_TOKEN:
            return
        targets = [str(chat_id)] if chat_id else V7_ALLOWED_CHAT_IDS
        for cid in targets:
            try:
                payload = {"chat_id": cid, "text": text, "parse_mode": "HTML"}
                if reply_markup:
                    payload["reply_markup"] = reply_markup
                await self.tg_api(session, "sendMessage", payload)
            except Exception as e:
                self.logger.log("WARN", "TG_V7", f"Send failed ({cid}): {e}")

    async def tg_edit(self, session: aiohttp.ClientSession, chat_id: str, msg_id: int, text: str, reply_markup: dict = None):
        payload = {"chat_id": str(chat_id), "message_id": msg_id, "text": text, "parse_mode": "HTML"}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        res = await self.tg_api(session, "editMessageText", payload)
        if not res.get("ok") and "message is not modified" not in str(res.get("description", "")).lower():
            await self.notify_v7_telegram(session, text, chat_id=chat_id, reply_markup=reply_markup)

    async def register_v7_commands(self, session: aiohttp.ClientSession):
        if not V7_TELEGRAM_BOT_TOKEN:
            return
        cmds = [
            {"command": "start", "description": "🏠 Tradeswim v7.0 Quick Scalper Menu"},
            {"command": "menu", "description": "🏠 Main Dashboard & Status"},
            {"command": "radar", "description": "📡 4-Engine Scalp Radar & Regime"},
            {"command": "live", "description": "⚡ Active Position & Pending Limits"},
            {"command": "metrics", "description": "📊 23-Metric Paper Stats & Daily KPI"},
        ]
        try:
            await self.tg_api(session, "setMyCommands", {"commands": cmds})
        except Exception as e:
            self.logger.log("WARN", "TG_V7", f"setMyCommands failed: {e}")

    def _is_authorized(self, chat_id: str) -> bool:
        return (not V7_ALLOWED_CHAT_IDS) or (str(chat_id) in V7_ALLOWED_CHAT_IDS)

    def build_menu_view(self) -> tuple:
        m = compute_v7_analytics(self.journal.closed_trades, STARTING_CAPITAL)
        d = self.daily_risk.get_daily_summary(self.exec_mgr.balance)
        snap = self.last_snapshot or {}
        mtf = snap.get("mtf_ctx") or {}
        px = snap.get("price", 0.0)
        halt_txt = f"🚨 HALTED ({d['emergency_reason']})" if d["emergency_halt"] else "🟢 ACTIVE (15s Scan)"

        text = (
            f"⚡ <b>TRADESWIM {V7_VERSION.upper()}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🧪 <b>Mode:</b> PAPER ONLY (15x • 1% Risk • Fixed 1:{INITIAL_RR_RATIO} RR)\n"
            f"💵 <b>Paper Wallet:</b> <code>${self.exec_mgr.balance:,.2f}</code> ({m['net_roi_pct']:+.2f}%)\n"
            f"🟠 <b>BTC/USDT:</b> <code>${px:,.2f}</code> | <b>Regime:</b> {mtf.get('market_regime', 'WARMING_UP')}\n"
            f"🛡 <b>UTC Day ({d['utc_day']}):</b> {d['daily_trades']}/{d['max_daily_trades']} Trades • "
            f"Loss Streak: {d['daily_consecutive_losses']}/{d['max_consecutive_losses']}\n"
            f"📈 <b>Today PnL:</b> ${d['daily_realized_pnl_usd']:+.2f} | <b>BTC Move:</b> {d['gross_favorable_move_usdt']:+.1f} USDT\n"
            f"⚡ <b>Open / Pending:</b> {len(self.exec_mgr.open_positions)} Live • {len(self.exec_mgr.pending_orders)} Limit\n"
            f"📡 <b>Status:</b> {halt_txt}\n"
            f"━━━━━━━━━━━━━━━━━━━━"
        )
        kb = {
            "inline_keyboard": [
                [
                    {"text": "📡 v7 Scalp Radar", "callback_data": "v7:radar"},
                    {"text": "⚡ Live & Limits", "callback_data": "v7:live"},
                ],
                [
                    {"text": "📊 23-Metric Stats", "callback_data": "v7:metrics"},
                    {"text": "🧾 Recent Logs", "callback_data": "v7:logs"},
                ],
                [{"text": "🔄 Refresh Menu", "callback_data": "v7:home"}],
            ]
        }
        return text, kb

    def build_radar_view(self) -> tuple:
        snap = self.last_snapshot or {}
        mtf = snap.get("mtf_ctx") or {}
        eng = snap.get("engines") or {}
        if not snap:
            text = "📡 <b>v7 SCALP RADAR</b>\nFirst market scan complete hone ka wait kar raha hai (~15s)..."
        else:
            blocks = mtf.get("block_reasons") or []
            gate = "🟢 TRADING OPEN" if mtf.get("trading_allowed") else f"🛡 FILTERED ({', '.join(blocks[:2])})"
            text = (
                f"📡 <b>TRADESWIM v7 — 4-ENGINE SCALP RADAR</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🟠 <b>BTC/USDT:</b> <code>${snap.get('price', 0):,.2f}</code> | <b>Spread:</b> {mtf.get('spread_bps', '-')} bps\n"
                f"🧭 <b>Bias:</b> 1H={mtf.get('bias_1h', '-')} • 15m={mtf.get('bias_15m', '-')} • 5m={mtf.get('bias_5m', '-')}\n"
                f"📊 <b>Quality:</b> {mtf.get('market_regime', '-')} ({mtf.get('weekend_status', '-')})\n"
                f"   ATR5m: {mtf.get('atr_5m_pct', '-')}% • ADX15: {mtf.get('adx_15m', '-')} • CHOP15: {mtf.get('chop_15m', '-')} • RVOL: {mtf.get('rvol_5m_recent_max', '-')}x\n"
                f"🚦 <b>Gate:</b> {gate}\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🅰️ <b>SMC Quick:</b> {html.escape(str(eng.get('SMC_SCALP', '-')))}\n"
                f"🅱️ <b>HTF Trap:</b> {html.escape(str(eng.get('TRAP_SCALP', '-')))}\n"
                f"🅲 <b>Fibonacci:</b> {html.escape(str(eng.get('FIB_SCALP', '-')))}\n"
                f"🅳 <b>AMD Boost:</b> {html.escape(str(eng.get('AMD_FILTER', '-')))}\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"📶 Feed: <b>{snap.get('freshness', '-')}</b> • {datetime.now(timezone.utc).strftime('%H:%M:%S UTC')}"
            )
        kb = {"inline_keyboard": [[{"text": "🔄 Refresh Radar", "callback_data": "v7:radar"}, {"text": "🏠 Menu", "callback_data": "v7:home"}]]}
        return text, kb

    def build_live_view(self) -> tuple:
        px = float((self.last_snapshot or {}).get("price", 0.0))
        lines = ["⚡ <b>v7 LIVE POSITION &amp; PENDING LIMITS</b>", "━━━━━━━━━━━━━━━━━━━━"]
        if not self.exec_mgr.open_positions and not self.exec_mgr.pending_orders:
            lines.append("Abhi koi open BTC position ya pending scalp limit nahi hai.")
        for p in self.exec_mgr.open_positions:
            ent = float(p["entry_price"])
            qty = float(p["filled_qty"])
            upnl = ((px - ent) * qty if p["direction"] == "LONG" else (ent - px) * qty) if px > 0 else 0.0
            lines.append(
                f"🟠 <b>OPEN {p['direction']}</b> [{p['strategy']} • {p['score']}/100]\n"
                f"📍 Entry: <code>${ent:,.2f}</code> | Live: <code>${px:,.2f}</code>\n"
                f"💰 Float PnL: <b>${upnl:+.2f}</b> | Qty: {qty} BTC\n"
                f"🛡 SL: <code>${p['stop_loss']:,.2f}</code> | 🎯 TP(1.2R): <code>${p['take_profit']:,.2f}</code>\n"
                f"✅ Protective Verified: <b>{p['protective_verified']}</b>"
            )
        for o in self.exec_mgr.pending_orders:
            lines.append(
                f"🎯 <b>PENDING {o['direction']} LIMIT</b> [{o['strategy']} • {o['score']}/100]\n"
                f"📌 Limit: <code>${o['limit_price']:,.2f}</code> | SL: <code>${o['stop_loss']:,.2f}</code> | TP: <code>${o['take_profit']:,.2f}</code>\n"
                f"📦 Qty: {o['filled_qty']}/{o['planned_qty']} BTC"
            )
        kb = {"inline_keyboard": [[{"text": "🔄 Refresh Live", "callback_data": "v7:live"}, {"text": "🏠 Menu", "callback_data": "v7:home"}]]}
        return "\n".join(lines), kb

    def build_metrics_view(self) -> tuple:
        m = compute_v7_analytics(self.journal.closed_trades, STARTING_CAPITAL)
        d = self.daily_risk.get_daily_summary(self.exec_mgr.balance)
        loc = d["local_today"]
        sc = m["strategy_contribution"]
        text = (
            f"📊 <b>TRADESWIM v7 — PAPER SCORECARD</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"💵 <b>Balance:</b> <code>${self.exec_mgr.balance:,.2f}</code> (Net: ${m['net_profit_usd']:+.2f} / {m['net_roi_pct']:+.2f}%)\n"
            f"🎯 <b>Trades:</b> {m['total_trades']} (W:{m['winning_trades']} / L:{m['losing_trades']} | WR: <b>{m['win_rate_pct']}%</b>)\n"
            f"📈 <b>PF:</b> {m['profit_factor']} | <b>AvgR:</b> {m['avg_r_per_trade']:+.3f} | <b>Exp:</b> ${m['expectancy_usd']:+.2f}\n"
            f"📉 <b>Max DD:</b> -{m['max_drawdown_pct']}% | <b>Max Loss Streak:</b> {m['max_consecutive_losses']}\n"
            f"🧾 <b>Costs:</b> Fee -${m['fees_paid_usd']:.2f} | Slip -${m['slippage_cost_usd']:.2f} | Fund ${m['funding_paid_usd']:+.2f}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📅 <b>Today ({loc['timezone']} {loc['local_day']}):</b> {loc['total_trades']} tr | PnL ${loc['daily_realized_pnl_usd']:+.2f} | Move {loc['gross_favorable_move_usdt']:+.1f} USDT\n"
            f"⚙️ <b>Engines:</b> SMC({sc['SMC_SCALP']['trades']}tr/${sc['SMC_SCALP']['net_pnl_usd']:+.1f}) • "
            f"TRAP({sc['TRAP_SCALP']['trades']}tr/${sc['TRAP_SCALP']['net_pnl_usd']:+.1f}) • "
            f"FIB({sc['FIB_SCALP']['trades']}tr/${sc['FIB_SCALP']['net_pnl_usd']:+.1f})"
        )
        kb = {"inline_keyboard": [[{"text": "🔄 Refresh Stats", "callback_data": "v7:metrics"}, {"text": "🏠 Menu", "callback_data": "v7:home"}]]}
        return text, kb

    def build_logs_view(self) -> tuple:
        recent = self.logger.recent_lines[-10:]
        body = "\n".join(f"• <code>{html.escape(x[-110:])}</code>" for x in recent) if recent else "No logs yet."
        rejs = self.journal.rejected_history[-5:]
        rej_txt = "\n".join(
            f"• {r['strategy']} {r['direction']} ({r['score']}) -> {html.escape(str(r['reason'])[:60])}"
            for r in reversed(rejs)
        ) or "No rejected signals yet."
        text = f"🧾 <b>RECENT v7 LOGS</b>\n{body}\n\n🚫 <b>LAST REJECTIONS</b>\n{rej_txt}"
        kb = {"inline_keyboard": [[{"text": "🔄 Refresh Logs", "callback_data": "v7:logs"}, {"text": "🏠 Menu", "callback_data": "v7:home"}]]}
        return text, kb

    async def handle_tg_command(self, session: aiohttp.ClientSession, msg: dict):
        text = (msg.get("text") or "").strip()
        chat_id = str(msg.get("chat", {}).get("id", ""))
        if not text or not chat_id:
            return
        if not self._is_authorized(chat_id):
            await self.notify_v7_telegram(session, f"🔒 Private Tradeswim v7 Bot. Your Chat ID: <code>{chat_id}</code>", chat_id=chat_id)
            return

        cmd = text.split()[0].lower()
        if cmd in ("/start", "/menu", "/help", "/status"):
            txt, kb = self.build_menu_view()
        elif cmd == "/radar":
            txt, kb = self.build_radar_view()
        elif cmd == "/live":
            txt, kb = self.build_live_view()
        elif cmd == "/metrics":
            txt, kb = self.build_metrics_view()
        else:
            txt, kb = self.build_menu_view()
        await self.notify_v7_telegram(session, txt, chat_id=chat_id, reply_markup=kb)

    async def handle_tg_callback(self, session: aiohttp.ClientSession, cb: dict):
        cb_id = cb["id"]
        data = cb.get("data", "")
        msg = cb.get("message", {})
        chat_id = str(msg.get("chat", {}).get("id", ""))
        msg_id = msg.get("message_id")

        if not self._is_authorized(chat_id):
            await self.tg_api(session, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "🔒 Private bot"})
            return

        await self.tg_api(session, "answerCallbackQuery", {"callback_query_id": cb_id})
        if data == "v7:radar":
            txt, kb = self.build_radar_view()
        elif data == "v7:live":
            txt, kb = self.build_live_view()
        elif data == "v7:metrics":
            txt, kb = self.build_metrics_view()
        elif data == "v7:logs":
            txt, kb = self.build_logs_view()
        else:
            txt, kb = self.build_menu_view()
        await self.tg_edit(session, chat_id, msg_id, txt, kb)

    async def telegram_poll_loop(self, session: aiohttp.ClientSession):
        if not V7_TELEGRAM_BOT_TOKEN:
            self.logger.log("INFO", "TG_V7", "V7_TELEGRAM_BOT_TOKEN not set — Telegram UI disabled (Web Dashboard active).")
            return
        self.logger.log("INFO", "TG_V7", "Starting v7 Telegram command polling loop.")
        while True:
            try:
                url = f"https://api.telegram.org/bot{V7_TELEGRAM_BOT_TOKEN}/getUpdates"
                params = {
                    "offset": self.last_update_id + 1,
                    "timeout": 20,
                    "allowed_updates": '["message","callback_query"]',
                }
                async with session.get(url, params=params, timeout=30) as resp:
                    data = await resp.json()
                for upd in data.get("result", []):
                    self.last_update_id = upd["update_id"]
                    if "callback_query" in upd:
                        asyncio.create_task(self.handle_tg_callback(session, upd["callback_query"]))
                    elif "message" in upd:
                        asyncio.create_task(self.handle_tg_command(session, upd["message"]))
            except Exception as e:
                self.logger.log("WARN", "TG_V7", f"Poll warning: {e}")
                await asyncio.sleep(3)

    # ================= CORE 15s SCALPING SCANNER LOOP =================

    async def run_one_cycle(self, session: aiohttp.ClientSession):
        now_ts = time.time()
        self.cycle_count += 1
        bundle = await self.data_mgr.fetch_mtf_bundle(session)
        freshness = validate_bundle_freshness(bundle["candles"], bundle["spread"])
        closed = freshness["closed_candles"]

        if not freshness["fresh"] or not closed.get("1m"):
            self.logger.log("WARN", "DATA", f"Feed not fresh: {freshness['issues']}")
            if self.exec_mgr.open_positions:
                fallback_px = float(self.last_snapshot.get("price", 0.0)) or float(
                    self.exec_mgr.open_positions[0]["entry_price"]
                )
                ev_em = self.exec_mgr.manage_open_positions(
                    live_price=fallback_px,
                    closed_1m=[],
                    funding_8h_rate=bundle["funding_8h_rate"],
                    exchange_connected=False,
                    now_ts=now_ts,
                )
                await self._handle_exec_events(session, ev_em)
                self.journal.save_all(self.exec_mgr.export_state())
            return

        live_px = float(bundle["spread"]["mid"]) if bundle["spread"].get("is_valid") else float(closed["1m"][-1]["c"])
        mtf_ctx = analyze_mtf_context(
            closed["1h"], closed["15m"], closed["5m"], closed["1m"], bundle["spread"], now_ts=now_ts
        )

        # 1. Monitor existing pending limit orders & open positions
        p_events = self.exec_mgr.process_pending_orders(live_px, closed["1m"], now_ts=now_ts)
        o_events = self.exec_mgr.manage_open_positions(
            live_price=live_px,
            closed_1m=closed["1m"],
            funding_8h_rate=bundle["funding_8h_rate"],
            exchange_connected=True,
            now_ts=now_ts,
        )
        await self._handle_exec_events(session, p_events + o_events)

        # 2. Run all 4 independent v7 engines on strictly closed candles
        smc_res = run_smc_scalp_engine(closed["15m"], closed["5m"], closed["1m"], mtf_ctx)
        trap_res = run_trap_scalp_engine(closed["15m"], closed["5m"], closed["1m"], mtf_ctx)
        fib_res = run_fib_scalp_engine(closed["5m"], closed["1m"], mtf_ctx, smc_obs=smc_res["active_obs"])
        amd_res = run_amd_confluence_filter(closed["5m"])

        raw_candidates = (
            list(smc_res["candidates"])
            + list(trap_res["candidates"])
            + list(fib_res["candidates"])
        )

        # 3. 100-Point Weighted Scorer & Central Coordinator
        coord = coordinate_v7_signals(
            raw_candidates=raw_candidates,
            mtf_ctx=mtf_ctx,
            fib_zones=fib_res["active_fib_zones"],
            amd_boosters=amd_res["boosters"],
            data_freshness=freshness["status"],
        )

        for rej in coord["rejected_signals"]:
            self.journal.record_rejected_signal(rej)

        approved = coord["approved_signal"]
        if approved is not None and not self.exec_mgr.has_seen_signal(approved["signal_id"]):
            allowed, daily_reason = self.daily_risk.can_open_new_trade(
                self.exec_mgr.balance,
                len(self.exec_mgr.open_positions),
                len(self.exec_mgr.pending_orders),
                now_ts=now_ts,
            )
            if not allowed:
                self.journal.record_rejected_signal({"signal": approved, "reason": daily_reason, "score": approved["score"]})
                self.logger.log("INFO", "DAILY_RISK", f"Blocked {approved['signal_id']}: {daily_reason}")
            else:
                sizing = self.risk_sizer.evaluate_and_size(
                    approved, self.exec_mgr.balance, bundle["spread"], bundle["funding_8h_rate"]
                )
                if not sizing["approved"]:
                    self.journal.record_rejected_signal(
                        {"signal": approved, "reason": sizing["reason"], "score": approved["score"]}
                    )
                    self.logger.log("INFO", "SIZING", f"Rejected {approved['signal_id']}: {sizing['reason']}")
                else:
                    res = self.exec_mgr.submit_limit_order(approved, sizing, mtf_ctx, live_px, now_ts=now_ts)
                    if res["status"] == "SUBMITTED":
                        o = res["order"]
                        self.journal.record_signal(approved, "SUBMITTED", f"Qty={o['planned_qty']} BTC")
                        msg = (
                            f"⚡ <b>[v7 PAPER] {o['direction']} LIMIT ARMED</b> | "
                            f"{'+'.join(o['merged_strategies'])} ({o['score']}/100 {o['tier']})\n"
                            f"Limit: ${o['limit_price']} | SL: ${o['stop_loss']} | TP(1.2R): ${o['take_profit']} | Qty: {o['planned_qty']} BTC"
                        )
                        self.logger.log("INFO", "ORDER", f"Submitted {o['order_id']} {o['direction']} @ {o['limit_price']} (Score {o['score']})")
                        await self.notify_v7_telegram(session, msg)
                    else:
                        self.journal.record_rejected_signal(
                            {"signal": approved, "reason": res["reason"], "score": approved["score"]}
                        )
                        self.logger.log("INFO", "ORDER", f"Order rejected: {res['reason']}")

        self.last_snapshot = {
            "price": live_px,
            "freshness": freshness["status"],
            "mtf_ctx": mtf_ctx,
            "engines": {
                "SMC_SCALP": smc_res["summary"],
                "TRAP_SCALP": trap_res["summary"],
                "FIB_SCALP": fib_res["summary"],
                "AMD_FILTER": amd_res["summary"],
            },
            "updated_ts": int(now_ts),
        }
        if self.cycle_count == 1 or self.cycle_count % 20 == 0:
            self.logger.log(
                "INFO",
                "SCAN",
                f"BTC=${live_px:,.2f} | Regime={mtf_ctx['market_regime']} | Gate={mtf_ctx['trading_allowed']} | Bal=${self.exec_mgr.balance:.2f} | Open={len(self.exec_mgr.open_positions)} | Pend={len(self.exec_mgr.pending_orders)}",
            )
        self.journal.save_all(self.exec_mgr.export_state())

    async def _handle_exec_events(self, session: aiohttp.ClientSession, events: list):
        for ev in events:
            et = ev["type"]
            if et in ("LIMIT_FILLED", "LIMIT_PARTIAL_FILLED"):
                pos = ev["position"]
                self.logger.log(
                    "INFO",
                    "EXEC",
                    f"{et}: {pos['trade_id']} {pos['direction']} Qty={pos['filled_qty']} @ {pos['entry_price']} | SL={pos['stop_loss']} TP={pos['take_profit']} Verified={pos['protective_verified']}",
                )
                await self.notify_v7_telegram(
                    session,
                    f"✅ <b>[v7 PAPER] {et}</b> {pos['direction']} Qty {pos['filled_qty']} BTC @ ${pos['entry_price']}\n"
                    f"SL: ${pos['stop_loss']} | TP(1.2R): ${pos['take_profit']} | Protective Verified: {pos['protective_verified']}",
                )
            elif et in ("LIMIT_EXPIRED", "LIMIT_INVALIDATED", "LIMIT_RUNAWAY_CANCELLED"):
                o = ev["order"]
                self.logger.log("INFO", "EXEC", f"{et}: {o['order_id']} ({ev['reason']})")
            elif et in ("CLOSED", "EMERGENCY_CLOSED"):
                tr = ev["trade"]
                self.journal.record_closed_trade(tr)
                lvl = "ERROR" if et == "EMERGENCY_CLOSED" else "INFO"
                self.logger.log(
                    lvl,
                    "TRADE_CLOSE",
                    f"{et}: {tr['trade_id']} [{tr['strategy']}] {tr['direction']} NetPnL=${tr['net_pnl_usd']:+.2f} ({tr['net_r']:+.2f}R) Move={tr['gross_move_usdt']:+.1f} USDT | {tr['exit_reason']}",
                )
                icon = "🚨" if et == "EMERGENCY_CLOSED" else ("🟢" if tr["net_pnl_usd"] >= 0 else "🔴")
                await self.notify_v7_telegram(
                    session,
                    f"{icon} <b>[v7 PAPER] {tr['strategy']} {tr['direction']} CLOSED</b> ({tr['exit_reason']})\n"
                    f"Net P&L: ${tr['net_pnl_usd']:+.2f} ({tr['net_r']:+.2f}R) | Move: {tr['gross_move_usdt']:+.1f} USDT\n"
                    f"Balance: ${tr['balance_after']:,.2f}",
                )

    def render_html_dashboard(self) -> str:
        metrics = compute_v7_analytics(self.journal.closed_trades, STARTING_CAPITAL)
        daily = self.daily_risk.get_daily_summary(self.exec_mgr.balance)
        snap = self.last_snapshot or {}
        mtf = snap.get("mtf_ctx") or {}
        eng = snap.get("engines") or {}

        open_rows = "".join(
            f"<tr><td>{p['trade_id']}</td><td>{p['strategy']}</td><td>{p['direction']}</td>"
            f"<td>{p['entry_price']}</td><td>{p['stop_loss']}</td><td>{p['take_profit']}</td>"
            f"<td>{p['filled_qty']}</td><td>{p['protective_verified']}</td></tr>"
            for p in self.exec_mgr.open_positions
        ) or "<tr><td colspan='8'>No open position</td></tr>"

        recent_logs = "<br>".join(html.escape(x) for x in self.logger.recent_lines[-15:])

        return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta http-equiv="refresh" content="15">
<title>Tradeswim v7 Paper Dashboard</title>
<style>
body {{ font-family: monospace; background:#0d1117; color:#e6edf3; padding:20px; }}
.grid {{ display:grid; grid-template-columns: repeat(auto-fit, minmax(280px,1fr)); gap:14px; }}
.card {{ background:#161b22; border:1px solid #30363d; border-radius:8px; padding:14px; }}
table {{ width:100%; border-collapse:collapse; margin-top:8px; font-size:12px; }}
th,td {{ border:1px solid #30363d; padding:6px; text-align:left; }}
.ok {{ color:#3fb950; }} .warn {{ color:#d29922; }} .bad {{ color:#f85149; }}
</style></head><body>
<h2>⚡ Tradeswim {V7_VERSION} — PAPER TRADING ONLY (RR 1:{INITIAL_RR_RATIO} | 1% Risk)</h2>
<div class="grid">
  <div class="card"><h3>Wallet & Daily UTC Risk ({daily['utc_day']})</h3>
    Balance: <b>${self.exec_mgr.balance:,.2f}</b> (Net ROI: {metrics['net_roi_pct']:+.2f}%)<br>
    Daily Trades: <b>{daily['daily_trades']} / {daily['max_daily_trades']}</b> | Consec Losses: <b>{daily['daily_consecutive_losses']} / {daily['max_consecutive_losses']}</b><br>
    Daily PnL: <b>${daily['daily_realized_pnl_usd']:+.2f}</b> (DD -{daily['daily_drawdown_pct']:.2f}% / Lock +{daily['daily_profit_lock_pct']:.1f}%)<br>
    Emergency Halt: <b class="{'bad' if daily['emergency_halt'] else 'ok'}">{daily['emergency_halt']}</b>
  </div>
  <div class="card"><h3>Daily BTC Price Movement KPI (500–1,000 USDT)</h3>
    UTC Gross Move: <b>{daily['gross_favorable_move_usdt']:+.1f} USDT</b> | Net Move: <b>{daily['net_move_usdt']:+.1f} USDT</b><br>
    Local ({daily['local_today']['timezone']} {daily['local_today']['local_day']}): <b>{daily['local_today']['gross_favorable_move_usdt']:+.1f} USDT</b> ({daily['local_today']['total_trades']} trades)<br>
    Costs Today: Fee -${daily['fees_usd']:.2f} | Slip -${daily['slippage_usd']:.2f} | Fund ${daily['funding_usd']:+.2f}
  </div>
  <div class="card"><h3>Market Quality & 4 Engines</h3>
    BTC Price: <b>${snap.get('price', 0):,.2f}</b> | Spread: <b>{mtf.get('spread_bps', '-')} bps</b> | Feed: <b>{snap.get('freshness', '-')}</b><br>
    Regime: <b>{mtf.get('market_regime', '-')}</b> ({mtf.get('weekend_status', '-')}) | ADX15: {mtf.get('adx_15m', '-')} | CHOP: {mtf.get('chop_15m', '-')}<br>
    A) SMC: {html.escape(str(eng.get('SMC_SCALP', '-')))}<br>
    B) TRAP: {html.escape(str(eng.get('TRAP_SCALP', '-')))}<br>
    C) FIB: {html.escape(str(eng.get('FIB_SCALP', '-')))}<br>
    D) AMD: {html.escape(str(eng.get('AMD_FILTER', '-')))}
  </div>
  <div class="card"><h3>23-Metric Paper Summary</h3>
    Trades: <b>{metrics['total_trades']}</b> (W:{metrics['winning_trades']} / L:{metrics['losing_trades']} | WR: <b>{metrics['win_rate_pct']}%</b>)<br>
    PF: <b>{metrics['profit_factor']}</b> | AvgR: <b>{metrics['avg_r_per_trade']:+.3f}</b> | Exp: <b>${metrics['expectancy_usd']:+.2f}</b><br>
    MaxDD: <b>-{metrics['max_drawdown_pct']}%</b> | Sharpe: <b>{metrics['sharpe_ratio']}</b> | Sortino: <b>{metrics['sortino_ratio']}</b><br>
    <a href="/metrics" style="color:#58a6ff;">Full JSON Metrics</a> | <a href="/journal.csv" style="color:#58a6ff;">Download CSV Journal</a>
  </div>
</div>
<div class="card" style="margin-top:14px;"><h3>Open Position (Max 1)</h3>
  <table><tr><th>ID</th><th>Strategy</th><th>Dir</th><th>Entry</th><th>SL</th><th>TP (1.2R)</th><th>Qty</th><th>Protective Verified</th></tr>{open_rows}</table>
</div>
<div class="card" style="margin-top:14px;"><h3>Recent Execution Logs</h3><div style="font-size:11px;">{recent_logs}</div></div>
</body></html>"""


async def scanner_loop(ctrl: V7PaperBotController, session: aiohttp.ClientSession):
    while True:
        try:
            await ctrl.run_one_cycle(session)
        except Exception as e:
            ctrl.logger.log("ERROR", "LOOP", f"{type(e).__name__}: {e} | {traceback.format_exc()[-240:]}")
        await asyncio.sleep(15)


async def run_v7_paper_bot():
    ctrl = V7PaperBotController()
    app = web.Application()

    async def h_health(_req):
        return web.json_response(
            {
                "status": "alive",
                "version": V7_VERSION,
                "paper_trading_only": PAPER_TRADING_ONLY,
                "live_trading_enabled": LIVE_TRADING_ENABLED,
                "balance_usd": round(ctrl.exec_mgr.balance, 2),
                "open_positions": len(ctrl.exec_mgr.open_positions),
                "pending_orders": len(ctrl.exec_mgr.pending_orders),
                "emergency_halt": ctrl.daily_risk.state["emergency_halt"],
            }
        )

    async def h_dashboard(_req):
        return web.Response(text=ctrl.render_html_dashboard(), content_type="text/html")

    async def h_metrics(_req):
        return web.json_response(
            {
                "daily": ctrl.daily_risk.get_daily_summary(ctrl.exec_mgr.balance),
                "analytics": compute_v7_analytics(ctrl.journal.closed_trades, STARTING_CAPITAL),
                "exec_stats": ctrl.exec_mgr.stats_exec,
            }
        )

    async def h_csv(_req):
        return web.FileResponse(V7_JOURNAL_CSV)

    async def h_clear_emergency(_req):
        ctrl.daily_risk.clear_emergency_halt()
        ctrl.journal.save_all(ctrl.exec_mgr.export_state())
        ctrl.logger.log("WARN", "OPERATOR", "Emergency halt manually cleared via API.")
        return web.json_response({"ok": True, "emergency_halt": False})

    app.router.add_get("/", h_health)
    app.router.add_get("/health", h_health)
    app.router.add_get("/dashboard", h_dashboard)
    app.router.add_get("/metrics", h_metrics)
    app.router.add_get("/journal.csv", h_csv)
    app.router.add_post("/emergency/clear", h_clear_emergency)

    port = int(os.getenv("V7_PORT") or os.getenv("PORT") or V7_DASHBOARD_PORT)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    ctrl.logger.log("INFO", "HTTP", f"Tradeswim {V7_VERSION} Dashboard listening on port {port} (PAPER ONLY)")

    async with aiohttp.ClientSession() as session:
        await ctrl.register_v7_commands(session)
        txt, kb = ctrl.build_menu_view()
        await ctrl.notify_v7_telegram(
            session,
            f"🟢 <b>Tradeswim v7.0 Quick Scalper (PAPER ONLY) Online!</b>\n\n" + txt,
            reply_markup=kb,
        )
        await asyncio.gather(
            ctrl.telegram_poll_loop(session),
            scanner_loop(ctrl, session),
        )


if __name__ == "__main__":
    asyncio.run(run_v7_paper_bot())
