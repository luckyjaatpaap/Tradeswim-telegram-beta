import asyncio
import html
import json
import re
import time
import traceback
from datetime import datetime, timezone
import aiohttp
from aiohttp import web
from config import (
    WATCHLIST,
    PRIMARY_TF,
    TREND_TF,
    PRIMARY_CANDLE_LIMIT,
    TREND_CANDLE_LIMIT,
    COIN_EMA_CONFIG,
    STARTING_CAPITAL,
    TELEGRAM_BOT_TOKEN,
    ALLOWED_CHAT_IDS,
    PROFIT_CHAT_IDS,
    LOSS_CHAT_IDS,
    ERROR_CHAT_IDS,
    PORT,
)
from data_feed import MarketDataFeed
from quant_engine import analyze_coin, get_coin_ema_pair
from tv_and_charts import (
    fmt_price,
    fmt_pnl,
    fetch_tv_consensus,
    render_trade_chart,
    render_pnl_card,
    generate_tone_wav,
)
from paper_engine import PaperTradingEngine
from ai_council import run_ai_council, generate_postmortem_lesson

feed = MarketDataFeed()
paper = PaperTradingEngine()
last_scan_cache = {}
last_ai_call_ts = {}
last_cross_alerted = {}
last_update_id = 0
auto_scan_enabled = True


def safe_err_text(err) -> str:
    raw = str(err) or type(err).__name__
    masked = re.sub(r"key=[^&'\"\s]+", "key=***HIDDEN***", raw)
    return html.escape(masked[:220])


def validate_ai_plan(plan: dict, quant: dict) -> tuple:
    dec = plan.get("decision")
    score = int(plan.get("score", 0) or 0)
    if dec not in ("LONG", "SHORT") or score < 75:
        return False, "Score < 75 ya SKIP"

    if dec == "LONG" and quant["ema_1h_trend"] != "BULL":
        return False, "Blocked: 1H Proven EMA Trend BEAR hai"
    if dec == "SHORT" and quant["ema_1h_trend"] != "BEAR":
        return False, "Blocked: 1H Proven EMA Trend BULL hai"

    if quant["coin"] == "ETH":
        if dec == "LONG" and quant["btc_guard"] == "BLOCK_ETH_LONGS_BTC_BEARISH":
            return False, "Blocked: BTC Macro Guard BEARISH"
        if dec == "SHORT" and quant["btc_guard"] == "BLOCK_ETH_SHORTS_BTC_BULLISH":
            return False, "Blocked: BTC Macro Guard BULLISH"

    px = float(quant["price"])
    sl = float(plan.get("stop_loss", 0) or 0)
    tp1 = float(plan.get("tp1", 0) or 0)
    tp2 = float(plan.get("tp2", 0) or 0)
    tp3 = float(plan.get("tp3", 0) or 0)

    if dec == "LONG":
        if not (0 < sl < px < tp1 < tp2 < tp3):
            return False, "Invalid LONG SL/TP order"
    else:
        if not (sl > px > tp1 > tp2 > tp3 > 0):
            return False, "Invalid SHORT SL/TP order"

    return True, "OK"


# ================= TELEGRAM MULTI-USER HELPERS =================

def _to_id_list(target) -> list:
    if target is None:
        return ALLOWED_CHAT_IDS
    if isinstance(target, (list, tuple, set)):
        return [str(x) for x in target if x]
    return [str(target)]


async def tg_api(session: aiohttp.ClientSession, method: str, payload: dict):
    if not TELEGRAM_BOT_TOKEN:
        return {}
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    async with session.post(url, json=payload, timeout=20) as resp:
        return await resp.json()


async def tg_send_text(
    session: aiohttp.ClientSession,
    text: str,
    chat_id=None,
    reply_markup: dict = None,
):
    first_res = {}
    for cid in _to_id_list(chat_id):
        try:
            payload = {"chat_id": cid, "text": text, "parse_mode": "HTML"}
            if reply_markup:
                payload["reply_markup"] = reply_markup
            res = await tg_api(session, "sendMessage", payload)
            if not first_res:
                first_res = res
        except Exception as e:
            print(f"[tg_send_text warning {cid}] {e}", flush=True)
    return first_res


async def tg_edit_text(
    session: aiohttp.ClientSession,
    chat_id: str,
    message_id: int,
    text: str,
    reply_markup: dict = None,
):
    payload = {
        "chat_id": str(chat_id),
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    res = await tg_api(session, "editMessageText", payload)
    if not res.get("ok") and "message is not modified" not in str(res.get("description", "")).lower():
        await tg_send_text(session, text, chat_id, reply_markup)


async def tg_show_panel(
    session: aiohttp.ClientSession,
    chat_id: str,
    msg: dict,
    text: str,
    reply_markup: dict = None,
):
    if msg.get("photo"):
        return await tg_send_text(session, text, chat_id, reply_markup)
    await tg_edit_text(session, chat_id, msg.get("message_id"), text, reply_markup)
    return {"result": {"message_id": msg.get("message_id")}}


async def tg_delete_msg(session: aiohttp.ClientSession, chat_id: str, message_id: int):
    if not message_id:
        return
    try:
        await tg_api(session, "deleteMessage", {"chat_id": str(chat_id), "message_id": message_id})
    except Exception:
        pass


async def tg_answer_cb(session: aiohttp.ClientSession, cb_id: str, text: str = ""):
    payload = {"callback_query_id": cb_id}
    if text:
        payload["text"] = text
    await tg_api(session, "answerCallbackQuery", payload)


async def tg_send_photo(
    session: aiohttp.ClientSession,
    img_bytes: bytes,
    caption: str,
    chat_id=None,
    reply_markup: dict = None,
):
    if not TELEGRAM_BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    for cid in _to_id_list(chat_id):
        try:
            form = aiohttp.FormData()
            form.add_field("chat_id", cid)
            form.add_field("caption", caption)
            form.add_field("parse_mode", "HTML")
            if reply_markup:
                form.add_field("reply_markup", json.dumps(reply_markup))
            form.add_field("photo", img_bytes, filename="chart.png", content_type="image/png")
            await session.post(url, data=form, timeout=25)
        except Exception as e:
            print(f"[tg_send_photo warning {cid}] {e}", flush=True)


async def tg_send_tune(session: aiohttp.ClientSession, kind: str, title: str, chat_id=None):
    if not TELEGRAM_BOT_TOKEN:
        return
    wav_bytes = generate_tone_wav(kind)
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendAudio"
    for cid in _to_id_list(chat_id):
        try:
            form = aiohttp.FormData()
            form.add_field("chat_id", cid)
            form.add_field("title", title)
            form.add_field("performer", "Tradeswim v3")
            form.add_field("audio", wav_bytes, filename=f"{kind}_tune.wav", content_type="audio/wav")
            await session.post(url, data=form, timeout=20)
        except Exception as e:
            print(f"[tg_send_tune warning {cid}] {e}", flush=True)


async def register_bot_commands(session: aiohttp.ClientSession):
    commands = [
        {"command": "menu", "description": "🏠 Tradeswim v3 Command Center"},
        {"command": "live", "description": "⚡ Active Trades Live P&L Report"},
        {"command": "scan", "description": "📊 BTC & ETH Proven 1H/4H Radar"},
        {"command": "wallet", "description": "💼 $1,000 Paper Wallet Scorecard"},
        {"command": "whales", "description": "🐋 BTC & ETH Live Whale Flow"},
    ]
    await tg_api(session, "setMyCommands", {"commands": commands})


async def notify_error(session: aiohttp.ClientSession, where: str, err: Exception):
    err_type = type(err).__name__
    reason = safe_err_text(err)

    hint = "API key / internet / rate limit check karo."
    if "429" in reason:
        hint = "Free API limit temporarily full hui hai, bot khud retry karega."
    elif "401" in reason or "403" in reason or "404" in reason:
        hint = "Render Environment Variables mein GEMINI_API_KEY check karo."
    elif "Timeout" in err_type:
        hint = "Server slow respond kar raha tha, agle cycle mein theek ho jayega."

    msg = (
        f"🚨 <b>BOT ERROR ALERT</b>\n\n"
        f"<b>Kaha hua:</b> {html.escape(where)}\n"
        f"<b>Error Type:</b> {html.escape(err_type)}\n"
        f"<b>Asli Reason:</b> {reason}\n\n"
        f"💡 <b>Kya karna hai:</b> {hint}"
    )
    print(f"[ERROR in {where}] {traceback.format_exc()}", flush=True)
    try:
        await tg_send_tune(session, "error", "Error Alert Tune", ERROR_CHAT_IDS)
        await tg_send_text(session, msg, ERROR_CHAT_IDS)
    except Exception:
        pass


# ================= LIVE ACTIVE TRADES HELPER =================

async def fetch_live_prices_safe(session: aiohttp.ClientSession) -> dict:
    try:
        snapshot = await feed.fetch_market_snapshot(session)
        return {c: float(d["price"]) for c, d in snapshot.items()}
    except Exception:
        return {
            c: float(d["quant"]["price"])
            for c, d in last_scan_cache.items()
            if d.get("quant")
        }


def build_live_trades_view(live_data: dict) -> tuple:
    items = live_data["items"]
    if not items:
        text = (
            "⚡ <b>LIVE ACTIVE TRADES (REAL-TIME P&amp;L)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Abhi koi bhi trade active nahi hai.\n\n"
            "Bot har 5 minute mein proven <b>1H/4H EMA</b> setup scan kar raha hai — "
            "jaise hi solid signal milega, trade khud lag jayega."
        )
    else:
        blocks = ["⚡ <b>LIVE ACTIVE TRADES (REAL-TIME P&amp;L)</b>"]
        for it in items:
            t = it["trade"]
            pnl_icon = "🟢" if it["net_trade_pnl"] >= 0 else "🔴"
            coin_icon = "🟠" if t["coin"] == "BTC" else "🔷"
            roi_sign = "+" if it["roi_pct"] >= 0 else ""
            move_sign = "+" if it["move_pct"] >= 0 else ""
            move_word = "favor mein" if it["move_pct"] >= 0 else "against"

            tp1_mark = "✅ Booked" if t.get("tp1_hit") else "⏳"
            tp2_mark = "✅ Booked" if t.get("tp2_hit") else "⏳"
            rem_pct_int = int(round(float(t.get("remaining_pct", 1.0)) * 100))

            sl_note = f"{it['dist_sl_pct']:.2f}% door" if it["dist_sl_pct"] >= 0 else "SL zone par!"
            tp_note = f"{it['dist_tp_pct']:.2f}% baaki" if it["dist_tp_pct"] >= 0 else "Target ke paar!"

            block = (
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"{coin_icon} <b>{t['coin']}/USDT — {t['side']} ({t['leverage']}x)</b>  [Score: {t['score']}]\n"
                f"{pnl_icon} <b>Live Net P&amp;L: {fmt_pnl(it['net_trade_pnl'])} ({roi_sign}{it['roi_pct']}% ROI)</b>\n\n"
                f"📍 <b>Entry Price:</b> <code>{fmt_price(t['entry'])}</code>\n"
                f"💵 <b>Live Price:</b>  <code>{fmt_price(it['live_price'])}</code> ({move_sign}{it['move_pct']}% {move_word})\n"
                f"🛡 <b>Stop-Loss:</b>   <code>{fmt_price(t['stop_loss'])}</code> ({sl_note})\n"
                f"🎯 <b>Next Target ({it['next_tp_lbl']}):</b> <code>{fmt_price(it['next_tp_px'])}</code> ({tp_note})\n\n"
                f"📊 <b>Targets Status:</b>\n"
                f"  • TP1 (30%): {fmt_price(t['tp1'])} {tp1_mark}\n"
                f"  • TP2 (35%): {fmt_price(t['tp2'])} {tp2_mark}\n"
                f"  • TP3 (35%): {fmt_price(t['tp3'])} ⏳\n\n"
                f"💼 <b>Full Trade Detail:</b>\n"
                f"  • Margin: <b>${t['margin']:.2f}</b> | Max Risk: <b>${t['risk_usd']:.2f}</b>\n"
                f"  • Position Bachi Hai: <b>{rem_pct_int}%</b>\n"
                f"  • Floating P&amp;L: <b>{fmt_pnl(it['floating_pnl'])}</b> | Booked+Fees: <b>{fmt_pnl(it['booked_pnl'])}</b>\n"
                f"  • Status: <i>{it['stage_txt']}</i>\n"
                f"  • Opened: {t.get('opened_at', '-')}"
            )
            blocks.append(block)

        tot_icon = "🟢" if live_data["total_floating_pnl"] >= 0 else "🔴"
        eq_sign = "+" if live_data["live_total_pnl_pct"] >= 0 else ""
        blocks.append(
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"{tot_icon} <b>Total Live Floating P&amp;L:</b> <code>{fmt_pnl(live_data['total_floating_pnl'])}</code>\n"
            f"🏦 <b>Live Total Equity:</b> <code>${live_data['live_equity']:,.2f}</code> ({eq_sign}{live_data['live_total_pnl_pct']}%)\n"
            f"🕒 Updated: {datetime.now(timezone.utc).strftime('%H:%M:%S UTC')}"
        )
        text = "\n".join(blocks)

    kb = {
        "inline_keyboard": [
            [
                {"text": "🔄 Refresh Live P&L", "callback_data": "wallet:open"},
                {"text": "💼 Wallet Scorecard", "callback_data": "menu:wallet"},
            ],
            [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
        ]
    }
    return text, kb


# ================= INTERACTIVE MENU & KEYBOARD BUILDERS =================

def main_menu_view() -> tuple:
    s = paper.get_stats()
    pct_sign = "+" if s["total_pnl_pct"] >= 0 else ""
    mode = "🟢 AUTO-SNIPER ON" if auto_scan_enabled else "⏸ AUTO-SNIPER PAUSED"
    frozen = "❄️ KILL-SWITCH" if time.time() < paper.state["freeze_until"] else "✅ READY"
    cloud_txt = "☁️ Cloud Sync ON" if paper.cloud_connected else "💾 Local Only"

    btc_1h = COIN_EMA_CONFIG["BTC"]["1h"]
    eth_1h = COIN_EMA_CONFIG["ETH"]["1h"]
    open_badge = f" ({s['open_count']})" if s["open_count"] > 0 else ""

    text = (
        f"🤖 <b>TRADESWIM v3 — RESEARCH-PROVEN SNIPER</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💵 <b>Paper Wallet:</b> <code>${s['balance']:,.2f}</code> ({pct_sign}{s['total_pnl_pct']}%)\n"
        f"⚡ <b>Open Trades:</b> {s['open_count']}  |  🏆 <b>Win Rate:</b> {s['win_rate']}%\n"
        f"📈 <b>BTC Engine:</b> 1H EMA {btc_1h[0]}/{btc_1h[1]} • 4H 11/102\n"
        f"📈 <b>ETH Engine:</b> 1H EMA {eth_1h[0]}/{eth_1h[1]} • 4H 2/169\n"
        f"🛡 <b>Guards:</b> Correlation Lock • {cloud_txt}\n"
        f"📡 <b>Status:</b> {mode} ({frozen})\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👇 Neeche kisi bhi button par tap karo:"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": f"⚡ Live Trades P&L{open_badge}", "callback_data": "wallet:open"},
            ],
            [
                {"text": "📊 Live 1H/4H Radar", "callback_data": "menu:radar"},
                {"text": "📈 Charts & AI Sniper", "callback_data": "menu:coins"},
            ],
            [
                {"text": "💼 $1,000 Wallet", "callback_data": "menu:wallet"},
                {"text": "🐋 Whale Tracker", "callback_data": "menu:whales"},
            ],
            [
                {"text": "⚙️ Controls & Tunes", "callback_data": "menu:controls"},
                {"text": "🔄 Refresh Home", "callback_data": "menu:home"},
            ],
        ]
    }
    return text, kb


def coins_menu_view() -> tuple:
    text = (
        "📈 <b>PROVEN CHARTS &amp; AI SNIPER (v3)</b>\n\n"
        "Kis coin ka 1H/4H research-proven chart aur AI Council verdict dekhna hai?\n"
        "👇 Coin choose karo:"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "🟠 BTC / USDT", "callback_data": "coin:BTC"},
                {"text": "🔷 ETH / USDT", "callback_data": "coin:ETH"},
            ],
            [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
        ]
    }
    return text, kb


def single_coin_menu_view(coin: str) -> tuple:
    f1, s1 = get_coin_ema_pair(coin, "1h")
    f4, s4 = get_coin_ema_pair(coin, "4h")
    cached = last_scan_cache.get(coin)
    if cached:
        q = cached["quant"]
        tv = cached["tv"]
        info = (
            f"💵 <b>Price:</b> {fmt_price(q['price'])}\n"
            f"📈 <b>1H EMA ({f1}/{s1}):</b> {q['ema_1h_trend']}  |  <b>4H ({f4}/{s4}):</b> {q['ema_4h_trend']}\n"
            f"🎯 <b>Alignment:</b> {q['aligned_bias']} (RSI: {q['rsi_1h']} | ADX: {q['adx_1h']})\n"
            f"📺 <b>TradingView (1H):</b> {tv['rating']}  |  🐋 <b>Whales:</b> {q['whale_bias']['net_bias']}\n"
        )
    else:
        info = f"Proven EMAs: 1H ({f1}/{s1}) • 4H ({f4}/{s4})\nLive data button dabate hi fetch hoga.\n"

    text = (
        f"🎯 <b>{coin}/USDT — v3 SNIPER HUB</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{info}"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👇 Action select karo:"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": f"📊 1H Chart ({f1}/{s1})", "callback_data": f"chart:{coin}:1h"},
                {"text": f"📊 4H Chart ({f4}/{s4})", "callback_data": f"chart:{coin}:4h"},
            ],
            [
                {"text": f"🧠 Ask AI Council ({coin} Plan)", "callback_data": f"askai:{coin}"},
            ],
            [
                {"text": "🔙 BTC / ETH", "callback_data": "menu:coins"},
                {"text": "🏠 Main Menu", "callback_data": "menu:home"},
            ],
        ]
    }
    return text, kb


def wallet_menu_view(live_data: dict = None) -> tuple:
    s = paper.get_stats()
    pct_sign = "+" if s["total_pnl_pct"] >= 0 else ""

    live_block = ""
    if live_data and s["open_count"] > 0:
        eq_sign = "+" if live_data["live_total_pnl_pct"] >= 0 else ""
        live_block = (
            f"⚡ <b>Live Floating P&amp;L:</b> {fmt_pnl(live_data['total_floating_pnl'])}\n"
            f"🏦 <b>Live Total Equity:</b> <code>${live_data['live_equity']:,.2f}</code> ({eq_sign}{live_data['live_total_pnl_pct']}%)\n"
        )

    text = (
        f"💼 <b>$1,000 PAPER WALLET SCORECARD</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💵 <b>Realized Balance:</b> <code>${s['balance']:,.2f}</code>\n"
        f"{live_block}"
        f"📈 <b>Booked Profit/Loss:</b> {fmt_pnl(s['total_pnl'])} ({pct_sign}{s['total_pnl_pct']}%)\n"
        f"🏆 <b>Win Rate:</b> {s['win_rate']}% ({s['total_trades']} closed)\n"
        f"📉 <b>Max Drawdown:</b> {s['max_dd_pct']}%\n"
        f"🧾 <b>Real Fees Paid:</b> ${s['fees_paid']:.2f}\n"
        f"⚡ <b>Open Trades:</b> {s['open_count']}"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "⚡ Active Trades (Live P&L)", "callback_data": "wallet:open"},
                {"text": "📜 Closed History", "callback_data": "wallet:history"},
            ],
            [
                {"text": "🧠 AI Self-Learning Journal", "callback_data": "wallet:journal"},
            ],
            [
                {"text": "🔄 Refresh", "callback_data": "menu:wallet"},
                {"text": "🏠 Main Menu", "callback_data": "menu:home"},
            ],
        ]
    }
    return text, kb


def controls_menu_view() -> tuple:
    toggle_lbl = "⏸ Pause Auto-Scanner" if auto_scan_enabled else "▶️ Resume Auto-Scanner"
    cloud_icon = "☁️ Connected" if paper.cloud_connected else "❌ Not Connected"
    status_safe = html.escape(str(paper.cloud_status))
    text = (
        f"⚙️ <b>TRADESWIM v3 CONTROLS</b>\n\n"
        f"👥 <b>Authorized Users:</b> {len(ALLOWED_CHAT_IDS)}\n"
        f"☁️ <b>Supabase Sync:</b> {cloud_icon}\n"
        f"🧾 <b>Cloud Detail:</b> <code>{status_safe}</code>\n\n"
        f"Yahan se tunes test karo, cloud sync check karo, ya wallet reset karo:"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "🔊 Profit Tune", "callback_data": "test:profit"},
                {"text": "🔻 Loss Tune", "callback_data": "test:loss"},
                {"text": "🚨 Error Tune", "callback_data": "test:error"},
            ],
            [
                {"text": "☁️ Re-Test Supabase Sync", "callback_data": "ctrl:test_cloud"},
                {"text": "🖼 Sample Profit Card", "callback_data": "test:card"},
            ],
            [
                {"text": toggle_lbl, "callback_data": "ctrl:toggle_auto"},
            ],
            [
                {"text": "🔄 Reset $1,000 Wallet", "callback_data": "ctrl:reset_ask"},
                {"text": "🏠 Main Menu", "callback_data": "menu:home"},
            ],
        ]
    }
    return text, kb


# ================= CORE MARKET ENGINE =================

async def monitor_open_trades(session: aiohttp.ClientSession):
    if not paper.state["open_trades"]:
        return

    snapshot = await feed.fetch_market_snapshot(session)
    prices = {c: d["price"] for c, d in snapshot.items()}
    atrs = {c: last_scan_cache.get(c, {}).get("atr_1h", prices[c] * 0.01) for c in prices}
    ema_trends = {
        c: last_scan_cache.get(c, {}).get("quant", {}).get("ema_1h_trend")
        for c in prices
    }

    events = paper.update_positions(prices, atrs, ema_trends=ema_trends)
    if not events:
        return

    for ev in events:
        t = ev["trade"]
        pnl = ev["pnl"]
        reason = ev["reason"]
        is_profit = pnl >= 0

        target_chats = PROFIT_CHAT_IDS if is_profit else LOSS_CHAT_IDS
        tune_kind = "profit" if is_profit else "loss"
        tune_title = "Profit Booked Chime" if is_profit else "Stop-Loss Alert Tone"

        await tg_send_tune(session, tune_kind, tune_title, target_chats)

        card_png = render_pnl_card(t, paper.state["balance"], reason, pnl)
        emoji = "🟢" if is_profit else "🔴"
        caption = (
            f"{emoji} <b>{t['coin']} {t['side']} — {reason}</b>\n\n"
            f"💰 <b>Net Result:</b> {fmt_pnl(pnl)}\n"
            f"🏦 <b>Updated $1,000 Wallet:</b> ${paper.state['balance']:,.2f}\n"
            f"🧾 <b>Fees + Slippage:</b> -${t['fees_paid']:.2f}"
        )

        if ev["type"] == "CLOSED":
            lesson = await generate_postmortem_lesson(session, t, reason)
            paper.state["lessons"].append(lesson)
            paper.state["lessons"] = paper.state["lessons"][-15:]
            caption += f"\n\n🧠 <b>Bot ne kya seekha:</b>\n{lesson}"

        kb = {"inline_keyboard": [[{"text": "💼 Open Wallet", "callback_data": "menu:wallet"}, {"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
        await tg_send_photo(session, card_png, caption, target_chats, reply_markup=kb)

    await paper.save(session)


async def run_full_scan(session: aiohttp.ClientSession, execute_trades: bool = True) -> str:
    if execute_trades and (not auto_scan_enabled or feed.is_danger_window()):
        return ""

    snapshot = await feed.fetch_market_snapshot(session)
    whales = await feed.fetch_whale_bias(session)

    btc_1h = await feed.fetch_candles(session, "BTC", PRIMARY_TF, PRIMARY_CANDLE_LIMIT)
    btc_4h = await feed.fetch_candles(session, "BTC", TREND_TF, TREND_CANDLE_LIMIT)
    btc_q = analyze_coin("BTC", btc_1h, btc_4h, snapshot["BTC"], whales["BTC"], "MIXED")
    btc_bias = btc_q["aligned_bias"]

    lines = ["📊 <b>TRADESWIM v3 — PROVEN 1H/4H RADAR</b>", "━━━━━━━━━━━━━━━━━━━━"]

    for coin in WATCHLIST:
        c1h = btc_1h if coin == "BTC" else await feed.fetch_candles(session, coin, PRIMARY_TF, PRIMARY_CANDLE_LIMIT)
        c4h = btc_4h if coin == "BTC" else await feed.fetch_candles(session, coin, TREND_TF, TREND_CANDLE_LIMIT)
        tv = await fetch_tv_consensus(session, coin, PRIMARY_TF)
        q = btc_q if coin == "BTC" else analyze_coin(coin, c1h, c4h, snapshot[coin], whales[coin], btc_bias)

        last_scan_cache[coin] = {"quant": q, "tv": tv, "candles_1h": c1h, "atr_1h": q["atr_1h"]}

        align_icon = "🟢" if q["aligned_bias"] == "BULLISH" else "🔴" if q["aligned_bias"] == "BEARISH" else "⚪"
        cross_tag = f" ⚡ {q['fresh_cross_1h']}" if q["fresh_cross_1h"] != "NONE" else ""
        lines.append(
            f"<b>{coin}</b>  <code>{fmt_price(q['price'])}</code>{cross_tag}\n"
            f"   {align_icon} 1H({q['ema_fast_1h_period']}/{q['ema_slow_1h_period']}): <b>{q['ema_1h_trend']}</b> • "
            f"4H({q['ema_fast_4h_period']}/{q['ema_slow_4h_period']}): <b>{q['ema_4h_trend']}</b>\n"
            f"   📺 TV: <b>{tv['rating']}</b> • 🐋 {whales[coin]['net_bias']} • ADX: {q['adx_1h']}"
        )

        if execute_trades and q["should_call_ai"]:
            allowed, _ = paper.can_open_trade(coin)
            if not allowed:
                continue

            now_ts = time.time()
            is_new_cross = q["cross_ts"] > 0 and q["cross_ts"] != last_cross_alerted.get(coin)
            if (not is_new_cross) and (now_ts - last_ai_call_ts.get(coin, 0) < 2700):
                continue

            last_ai_call_ts[coin] = now_ts
            if is_new_cross:
                last_cross_alerted[coin] = q["cross_ts"]

            ai_plan = await run_ai_council(session, q, tv, paper.state["lessons"], paper.state["balance"])
            is_valid, _ = validate_ai_plan(ai_plan, q)
            if not is_valid:
                continue

            decision = ai_plan["decision"]
            allowed_side, _ = paper.can_open_trade(coin, side=decision)
            if not allowed_side:
                continue

            trade = paper.open_trade(ai_plan, q["price"])
            await paper.save(session)

            chart_png = render_trade_chart(coin, c1h, tv, signal=ai_plan, quant=q, timeframe=PRIMARY_TF)
            dir_emoji = "🚀 BUY / LONG" if trade["side"] == "LONG" else "📉 SELL / SHORT"
            caption = (
                f"<b>{dir_emoji}: {coin}/USDT</b>  (Score: {trade['score']}/100)\n"
                f"🎯 <b>Trigger:</b> {q['setup_trigger']}\n\n"
                f"📍 <b>Entry:</b> {fmt_price(trade['entry'])}\n"
                f"🛡 <b>Stop-Loss:</b> {fmt_price(trade['stop_loss'])}\n"
                f"🎯 <b>Trend-Runner Targets:</b>\n"
                f"  • TP1 (30% + BE): {fmt_price(trade['tp1'])}\n"
                f"  • TP2 (35% Book): {fmt_price(trade['tp2'])}\n"
                f"  • TP3 (35% Runner): {fmt_price(trade['tp3'])}\n\n"
                f"💼 <b>$1,000 Plan:</b> Margin ${trade['margin']} ({trade['leverage']}x) | Risk: ${trade['risk_usd']}\n\n"
                f"🧠 <b>Simple Reason:</b>\n{ai_plan['simple_summary']}"
            )
            kb = {
                "inline_keyboard": [
                    [
                        {"text": "⚡ Check Live P&L", "callback_data": "wallet:open"},
                        {"text": "💼 View Wallet", "callback_data": "menu:wallet"},
                    ],
                    [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
                ]
            }
            await tg_send_photo(session, chart_png, caption, ALLOWED_CHAT_IDS, reply_markup=kb)

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"🕒 Updated: {datetime.now(timezone.utc).strftime('%H:%M UTC')}")
    return "\n".join(lines)


# ================= CALLBACK & COMMAND ROUTER =================

def _is_authorized(chat_id: str) -> bool:
    return (not ALLOWED_CHAT_IDS) or (str(chat_id) in ALLOWED_CHAT_IDS)


async def handle_callback(session: aiohttp.ClientSession, cb: dict):
    global auto_scan_enabled
    cb_id = cb["id"]
    data = cb.get("data", "")
    msg = cb.get("message", {})
    chat_id = str(msg.get("chat", {}).get("id", ""))
    msg_id = msg.get("message_id")

    if not _is_authorized(chat_id):
        await tg_answer_cb(session, cb_id, "🔒 Private bot hai — owner se apni Chat ID add karwao.")
        return

    await tg_answer_cb(session, cb_id)

    if data == "menu:home":
        txt, kb = main_menu_view()
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data == "menu:coins":
        txt, kb = coins_menu_view()
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data == "menu:wallet":
        live_data = None
        if paper.state["open_trades"]:
            prices = await fetch_live_prices_safe(session)
            live_data = paper.compute_live_positions(prices)
        txt, kb = wallet_menu_view(live_data)
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data == "menu:controls":
        txt, kb = controls_menu_view()
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data == "menu:radar":
        panel = await tg_show_panel(session, chat_id, msg, "🔍 <b>BTC &amp; ETH 1H/4H proven radar scan ho raha hai...</b>")
        target_id = panel.get("result", {}).get("message_id") or msg_id
        radar_txt = await run_full_scan(session, execute_trades=False)
        kb = {
            "inline_keyboard": [
                [
                    {"text": "📈 Charts & AI Sniper", "callback_data": "menu:coins"},
                    {"text": "🔄 Refresh Radar", "callback_data": "menu:radar"},
                ],
                [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
            ]
        }
        await tg_edit_text(session, chat_id, target_id, radar_txt, kb)

    elif data == "menu:whales":
        panel = await tg_show_panel(session, chat_id, msg, "🐋 <b>BTC &amp; ETH Live Whale Flow check ho raha hai...</b>")
        target_id = panel.get("result", {}).get("message_id") or msg_id
        whales = await feed.fetch_whale_bias(session)
        lines = ["🐋 <b>SMART MONEY — BTC &amp; ETH WHALE FLOW</b>", "━━━━━━━━━━━━━━━━━━━━"]
        for c in WATCHLIST:
            w = whales[c]
            icon = "🟢" if w["net_bias"] == "BULLISH" else "🔴" if w["net_bias"] == "BEARISH" else "⚪"
            pro_txt = f" | Pro Long: {w['top_trader_long_pct']}%" if w.get("top_trader_long_pct") is not None else ""
            lines.append(
                f"{icon} <b>{c}</b>: <b>{w['net_bias']}</b>{pro_txt}\n"
                f"   Buy: ${w['long_usd']:,.0f}  |  Sell: ${w['short_usd']:,.0f} ({w['whale_count']} prints)"
            )
        kb = {
            "inline_keyboard": [
                [
                    {"text": "🔄 Refresh Whales", "callback_data": "menu:whales"},
                    {"text": "🏠 Main Menu", "callback_data": "menu:home"},
                ]
            ]
        }
        await tg_edit_text(session, chat_id, target_id, "\n".join(lines), kb)

    elif data.startswith("coin:"):
        coin = data.split(":")[1]
        txt, kb = single_coin_menu_view(coin)
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data.startswith("chart:"):
        _, coin, tf = data.split(":")
        loading = await tg_send_text(session, f"📊 <b>{coin} ({tf.upper()})</b> HD proven chart load ho raha hai...", chat_id)
        loading_id = loading.get("result", {}).get("message_id")

        lim = PRIMARY_CANDLE_LIMIT if tf.lower() == "1h" else TREND_CANDLE_LIMIT
        candles = await feed.fetch_candles(session, coin, tf, lim)
        tv = await fetch_tv_consensus(session, coin, tf)
        q = last_scan_cache.get(coin, {}).get("quant") if tf.lower() == "1h" else None
        png = render_trade_chart(coin, candles, tv, quant=q, timeframe=tf)

        fp, sp = get_coin_ema_pair(coin, tf)
        other_tf = "4h" if tf.lower() == "1h" else "1h"
        kb = {
            "inline_keyboard": [
                [
                    {"text": f"📊 Switch to {other_tf.upper()}", "callback_data": f"chart:{coin}:{other_tf}"},
                    {"text": f"🧠 Ask AI ({coin})", "callback_data": f"askai:{coin}"},
                ],
                [
                    {"text": "🔙 BTC / ETH", "callback_data": "menu:coins"},
                    {"text": "🏠 Main Menu", "callback_data": "menu:home"},
                ],
            ]
        }
        await tg_send_photo(
            session,
            png,
            f"📊 <b>{coin}/USDT ({tf.upper()}) — Proven EMA {fp}/{sp}</b>\n"
            f"💵 Price: <code>{fmt_price(candles[-1]['c'])}</code>  |  📺 TV ({tf.upper()}): <b>{tv['rating']}</b>",
            chat_id,
            reply_markup=kb,
        )
        await tg_delete_msg(session, chat_id, loading_id)

    elif data.startswith("askai:"):
        coin = data.split(":")[1]
        panel = await tg_show_panel(session, chat_id, msg, f"🧠 <b>AI Council {coin}/USDT (1H/4H Proven Engine) check kar raha hai...</b>")
        target_msg_id = panel.get("result", {}).get("message_id") or msg_id

        try:
            snapshot = await feed.fetch_market_snapshot(session)
            whales = await feed.fetch_whale_bias(session)
            c1h = await feed.fetch_candles(session, coin, PRIMARY_TF, PRIMARY_CANDLE_LIMIT)
            c4h = await feed.fetch_candles(session, coin, TREND_TF, TREND_CANDLE_LIMIT)
            tv = await fetch_tv_consensus(session, coin, PRIMARY_TF)
            btc_bias = last_scan_cache.get("BTC", {}).get("quant", {}).get("aligned_bias", "MIXED")
            q = analyze_coin(coin, c1h, c4h, snapshot[coin], whales[coin], btc_bias)
            last_scan_cache[coin] = {"quant": q, "tv": tv, "candles_1h": c1h, "atr_1h": q["atr_1h"]}

            plan = await run_ai_council(session, q, tv, paper.state["lessons"], paper.state["balance"])
            dec = plan.get("decision", "SKIP")
            badge = "🚀 LONG" if dec == "LONG" else "📉 SHORT" if dec == "SHORT" else "⏳ WAIT / SKIP"
            txt = (
                f"🧠 <b>AI COUNCIL v3 VERDICT — {coin}/USDT</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"📌 <b>Advice:</b> {badge}  (Score: {plan.get('score', 0)}/100)\n"
                f"💵 <b>Price:</b> {fmt_price(q['price'])}  |  📺 <b>TV(1H):</b> {tv['rating']}\n"
                f"📈 <b>1H EMA ({q['ema_fast_1h_period']}/{q['ema_slow_1h_period']}):</b> {q['ema_1h_trend']}  |  "
                f"<b>4H ({q['ema_fast_4h_period']}/{q['ema_slow_4h_period']}):</b> {q['ema_4h_trend']}\n"
            )
            if dec in ("LONG", "SHORT"):
                txt += (
                    f"📍 <b>Entry:</b> {fmt_price(plan.get('entry', q['price']))}\n"
                    f"🛡 <b>SL:</b> {fmt_price(plan.get('stop_loss', 0))}\n"
                    f"🎯 <b>TP1 / TP2 / TP3:</b> {fmt_price(plan.get('tp1', 0))} / {fmt_price(plan.get('tp2', 0))} / {fmt_price(plan.get('tp3', 0))}\n"
                )
            txt += f"\n💬 <b>Simple Reason:</b>\n{plan.get('simple_summary', 'Market clear nahi hai.')}"
        except Exception as e:
            clean_err = safe_err_text(e)
            txt = f"⚠️ <b>AI Analysis Error:</b>\n{clean_err}"

        kb = {
            "inline_keyboard": [
                [
                    {"text": f"📊 {coin} 1H Chart", "callback_data": f"chart:{coin}:1h"},
                    {"text": "🔙 Back", "callback_data": f"coin:{coin}"},
                ],
                [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
            ]
        }
        await tg_edit_text(session, chat_id, target_msg_id, txt, kb)

    elif data == "wallet:open":
        if not paper.state["open_trades"]:
            live_data = paper.compute_live_positions({})
            txt, kb = build_live_trades_view(live_data)
            await tg_show_panel(session, chat_id, msg, txt, kb)
        else:
            panel = await tg_show_panel(session, chat_id, msg, "⚡ <b>Live market price aur P&amp;L calculate ho raha hai...</b>")
            target_id = panel.get("result", {}).get("message_id") or msg_id
            prices = await fetch_live_prices_safe(session)
            live_data = paper.compute_live_positions(prices)
            txt, kb = build_live_trades_view(live_data)
            await tg_edit_text(session, chat_id, target_id, txt, kb)

    elif data == "wallet:history":
        closed = paper.state["closed_trades"][-8:]
        if not closed:
            body = "Abhi tak koi trade close nahi hua hai."
        else:
            body = "\n".join(
                f"{'🟢' if t['realized_pnl'] >= 0 else '🔴'} <b>{t['coin']} {t['side']}</b>: "
                f"{fmt_pnl(t['realized_pnl'])} ({t.get('closed_at', '')})"
                for t in reversed(closed)
            )
        kb = {"inline_keyboard": [[{"text": "🔙 Wallet", "callback_data": "menu:wallet"}, {"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
        await tg_show_panel(session, chat_id, msg, f"📜 <b>RECENT CLOSED TRADES</b>\n\n{body}", kb)

    elif data == "wallet:journal":
        lessons = paper.state["lessons"][-6:]
        body = "\n".join(f"• {l}" for l in lessons) if lessons else "Pehla trade close hote hi bot yahan apna lesson save karega."
        kb = {"inline_keyboard": [[{"text": "🔙 Wallet", "callback_data": "menu:wallet"}, {"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
        await tg_show_panel(session, chat_id, msg, f"🧠 <b>AI SELF-LEARNING JOURNAL</b>\n\n{body}", kb)

    elif data == "test:profit":
        await tg_send_tune(session, "profit", "Profit Booked Tune", chat_id)
    elif data == "test:loss":
        await tg_send_tune(session, "loss", "Stop-Loss Tune", chat_id)
    elif data == "test:error":
        await tg_send_tune(session, "error", "Error Alert Tune", chat_id)
    elif data == "test:card":
        sample = {"coin": "BTC", "side": "LONG", "leverage": 3, "entry": 46500.00, "last_exit_price": 47450.00, "margin": 200, "fees_paid": 0.60}
        await tg_send_photo(session, render_pnl_card(sample, 1035.20, "Sample Profit Card", 35.20), "✅ Sample Profit Screenshot", chat_id)

    elif data == "ctrl:test_cloud":
        await paper.save(session)
        txt, kb = controls_menu_view()
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data == "ctrl:toggle_auto":
        auto_scan_enabled = not auto_scan_enabled
        txt, kb = controls_menu_view()
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data == "ctrl:reset_ask":
        kb = {
            "inline_keyboard": [
                [
                    {"text": "✅ Haan, $1,000 Reset Karo", "callback_data": "ctrl:reset_confirm"},
                    {"text": "❌ Cancel", "callback_data": "menu:controls"},
                ]
            ]
        }
        await tg_show_panel(
            session,
            chat_id,
            msg,
            "⚠️ <b>Pakka $1,000 Paper Wallet fresh start karna hai?</b>\nSaare open trades aur purani history zero ho jayegi.",
            kb,
        )

    elif data == "ctrl:reset_confirm":
        paper.state["balance"] = STARTING_CAPITAL
        paper.state["peak_balance"] = STARTING_CAPITAL
        paper.state["daily_start_balance"] = STARTING_CAPITAL
        paper.state["consecutive_losses"] = 0
        paper.state["freeze_until"] = 0
        paper.state["total_fees_paid"] = 0.0
        paper.state["open_trades"] = []
        paper.state["closed_trades"] = []
        await paper.save(session)
        txt, kb = main_menu_view()
        await tg_show_panel(session, chat_id, msg, "✅ <b>Wallet $1,000.00 par reset ho gaya!</b>\n\n" + txt, kb)


async def handle_text_command(session: aiohttp.ClientSession, msg: dict):
    text = (msg.get("text") or "").strip()
    chat_id = str(msg.get("chat", {}).get("id", ""))
    if not text or not chat_id:
        return

    if not _is_authorized(chat_id):
        await tg_send_text(
            session,
            f"🔒 <b>Yeh private Tradeswim v3 Bot hai.</b>\n\n"
            f"Access ke liye apni yeh Chat ID bot owner ko bhejo:\n<code>{chat_id}</code>",
            chat_id,
        )
        return

    cmd = text.split()[0].lower()

    if cmd in ("/start", "/help", "/menu"):
        txt, kb = main_menu_view()
        await tg_send_text(session, txt, chat_id, kb)

    elif cmd in ("/live", "/trades"):
        prices = await fetch_live_prices_safe(session) if paper.state["open_trades"] else {}
        live_data = paper.compute_live_positions(prices)
        txt, kb = build_live_trades_view(live_data)
        await tg_send_text(session, txt, chat_id, kb)

    elif cmd in ("/wallet", "/status"):
        live_data = None
        if paper.state["open_trades"]:
            prices = await fetch_live_prices_safe(session)
            live_data = paper.compute_live_positions(prices)
        txt, kb = wallet_menu_view(live_data)
        await tg_send_text(session, txt, chat_id, kb)

    elif cmd == "/scan":
        loading = await tg_send_text(session, "🔍 BTC &amp; ETH 1H/4H proven radar scan ho raha hai...", chat_id)
        radar_txt = await run_full_scan(session, execute_trades=False)
        kb = {"inline_keyboard": [[{"text": "📈 Charts & AI Sniper", "callback_data": "menu:coins"}, {"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
        await tg_send_text(session, radar_txt, chat_id, kb)
        await tg_delete_msg(session, chat_id, loading.get("result", {}).get("message_id"))

    elif cmd == "/whales":
        whales = await feed.fetch_whale_bias(session)
        lines = ["🐋 <b>SMART MONEY — BTC &amp; ETH WHALE FLOW</b>", "━━━━━━━━━━━━━━━━━━━━"]
        for c in WATCHLIST:
            w = whales[c]
            lines.append(f"<b>{c}</b>: {w['net_bias']} (Buy: ${w['long_usd']:,.0f} | Sell: ${w['short_usd']:,.0f})")
        kb = {"inline_keyboard": [[{"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
        await tg_send_text(session, "\n".join(lines), chat_id, kb)

    else:
        txt, kb = main_menu_view()
        await tg_send_text(session, txt, chat_id, kb)


# ================= FAST CONCURRENT LOOPS & RENDER SERVER =================

async def telegram_ui_loop(session: aiohttp.ClientSession):
    global last_update_id
    while True:
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
            params = {
                "offset": last_update_id + 1,
                "timeout": 20,
                "allowed_updates": '["message","callback_query"]',
            }
            async with session.get(url, params=params, timeout=30) as resp:
                data = await resp.json()

            for upd in data.get("result", []):
                last_update_id = upd["update_id"]
                if "callback_query" in upd:
                    asyncio.create_task(handle_callback(session, upd["callback_query"]))
                elif "message" in upd:
                    asyncio.create_task(handle_text_command(session, upd["message"]))
        except Exception as e:
            print(f"[Telegram UI Loop Warning] {e}", flush=True)
            await asyncio.sleep(3)


async def market_scanner_loop(session: aiohttp.ClientSession):
    tick = 0
    while True:
        try:
            await monitor_open_trades(session)
            if tick % 10 == 0:
                await run_full_scan(session, execute_trades=True)
        except Exception as e:
            await notify_error(session, "Market Scanner / Paper Engine", e)

        tick += 1
        await asyncio.sleep(30)


async def health_handler(request):
    s = paper.get_stats()
    return web.json_response(
        {
            "status": "alive",
            "version": "v3-research-proven",
            "cloud_sync": paper.cloud_connected,
            "cloud_status": paper.cloud_status,
            "wallet_usd": s["balance"],
            "open_trades": s["open_count"],
        }
    )


async def start_server():
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"[Server] Tradeswim v3 running on port {PORT}", flush=True)

    async with aiohttp.ClientSession() as session:
        await paper.load(session)
        await register_bot_commands(session)
        txt, kb = main_menu_view()
        await tg_send_text(
            session,
            "🟢 <b>Tradeswim v3 (Cloud Sync + Live P&amp;L) Online!</b>\n\n" + txt,
            ALLOWED_CHAT_IDS,
            reply_markup=kb,
        )

        await asyncio.gather(
            telegram_ui_loop(session),
            market_scanner_loop(session),
        )


if __name__ == "__main__":
    asyncio.run(start_server())
