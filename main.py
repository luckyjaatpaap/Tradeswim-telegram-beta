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
    STARTING_CAPITAL,
    TELEGRAM_BOT_TOKEN,
    ALLOWED_CHAT_IDS,
    PROFIT_CHAT_IDS,
    LOSS_CHAT_IDS,
    ERROR_CHAT_IDS,
    PORT,
)
from data_feed import MarketDataFeed
from quant_engine import analyze_coin
from tv_and_charts import (
    fmt_price,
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
last_update_id = 0
auto_scan_enabled = True


def safe_err_text(err) -> str:
    """API keys hide karta hai aur HTML tags escape karta hai (Python 3.11 safe)."""
    raw = str(err) or type(err).__name__
    masked = re.sub(r"key=[^&'\"\s]+", "key=***HIDDEN***", raw)
    return html.escape(masked[:220])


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
            print(f"[tg_send_text warning {cid}] {e}")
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
    """Photo message ke button par naya panel bhejta hai, text message ko in-place edit karta hai."""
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
            print(f"[tg_send_photo warning {cid}] {e}")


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
            form.add_field("performer", "AI Sniper Bot")
            form.add_field("audio", wav_bytes, filename=f"{kind}_tune.wav", content_type="audio/wav")
            await session.post(url, data=form, timeout=20)
        except Exception as e:
            print(f"[tg_send_tune warning {cid}] {e}")


async def register_bot_commands(session: aiohttp.ClientSession):
    commands = [
        {"command": "menu", "description": "🏠 Main Interactive Dashboard kholo"},
        {"command": "scan", "description": "📊 5-Coin Live Market Radar"},
        {"command": "wallet", "description": "💼 $1,000 Paper Wallet Scorecard"},
        {"command": "whales", "description": "🐋 Top Smart Money & Whale Flow"},
    ]
    await tg_api(session, "setMyCommands", {"commands": commands})


async def notify_error(session: aiohttp.ClientSession, where: str, err: Exception):
    err_type = type(err).__name__
    reason = safe_err_text(err)

    hint = "API key / internet / rate limit check karo."
    if "429" in reason:
        hint = "Free API limit temporarily full hui hai, bot khud retry karega."
    elif "401" in reason or "403" in reason or "404" in reason:
        hint = "Render Environment Variables mein GEMINI_API_KEY check karo (AI Studio key AIza... best rehti hai)."
    elif "Timeout" in err_type:
        hint = "Server slow respond kar raha tha, agle cycle mein theek ho jayega."

    msg = (
        f"🚨 <b>BOT ERROR ALERT</b>\n\n"
        f"<b>Kaha hua:</b> {html.escape(where)}\n"
        f"<b>Error Type:</b> {html.escape(err_type)}\n"
        f"<b>Asli Reason:</b> {reason}\n\n"
        f"💡 <b>Kya karna hai:</b> {hint}"
    )
    print(f"[ERROR in {where}] {traceback.format_exc()}")
    try:
        await tg_send_tune(session, "error", "Error Alert Tune", ERROR_CHAT_IDS)
        await tg_send_text(session, msg, ERROR_CHAT_IDS)
    except Exception:
        pass


# ================= INTERACTIVE MENU & KEYBOARD BUILDERS =================

def main_menu_view() -> tuple:
    s = paper.get_stats()
    sign = "+" if s["total_pnl"] >= 0 else ""
    mode = "🟢 AUTO-SNIPER ON" if auto_scan_enabled else "⏸ AUTO-SNIPER PAUSED"
    frozen = "❄️ KILL-SWITCH ACTIVE" if time.time() < paper.state["freeze_until"] else "✅ READY"

    text = (
        f"🤖 <b>AI HYBRID SNIPER — COMMAND CENTER</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💵 <b>Paper Wallet:</b> <code>${s['balance']:,.2f}</code> ({sign}{s['total_pnl_pct']}%)\n"
        f"⚡ <b>Open Trades:</b> {s['open_count']}  |  🏆 <b>Win Rate:</b> {s['win_rate']}%\n"
        f"🎯 <b>Watchlist:</b> BTC • ETH • SOL • BNB • XRP\n"
        f"📡 <b>Status:</b> {mode} ({frozen})\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👇 Neeche kisi bhi button par tap karo:"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "📊 Live Market Radar", "callback_data": "menu:radar"},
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
        "📈 <b>CHARTS & ON-DEMAND AI SNIPER</b>\n\n"
        "Kis coin ka live TradingView chart aur AI analysis dekhna hai?\n"
        "👇 Coin choose karo:"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "🟠 BTC", "callback_data": "coin:BTC"},
                {"text": "🔷 ETH", "callback_data": "coin:ETH"},
                {"text": "🟣 SOL", "callback_data": "coin:SOL"},
            ],
            [
                {"text": "🟡 BNB", "callback_data": "coin:BNB"},
                {"text": "⚪ XRP", "callback_data": "coin:XRP"},
            ],
            [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
        ]
    }
    return text, kb


def single_coin_menu_view(coin: str) -> tuple:
    cached = last_scan_cache.get(coin)
    if cached:
        q = cached["quant"]
        tv = cached["tv"]
        info = (
            f"💵 <b>Price:</b> {fmt_price(q['price'])}\n"
            f"📊 <b>Trend:</b> {q['regime']} (RSI: {q['rsi_15m']})\n"
            f"📺 <b>TradingView:</b> {tv['rating']}\n"
            f"🐋 <b>Whales:</b> {q['whale_bias']['net_bias']}\n"
        )
    else:
        info = "Live data button dabate hi fetch hoga.\n"

    text = (
        f"🎯 <b>{coin}/USDT — SNIPER HUB</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{info}"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👇 Andar ka action select karo:"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "📊 15m Chart", "callback_data": f"chart:{coin}:15m"},
                {"text": "📊 1H Chart", "callback_data": f"chart:{coin}:1h"},
            ],
            [
                {"text": f"🧠 Ask AI Council ({coin} Plan)", "callback_data": f"askai:{coin}"},
            ],
            [
                {"text": "🔙 All Coins", "callback_data": "menu:coins"},
                {"text": "🏠 Main Menu", "callback_data": "menu:home"},
            ],
        ]
    }
    return text, kb


def wallet_menu_view() -> tuple:
    s = paper.get_stats()
    sign = "+" if s["total_pnl"] >= 0 else ""
    text = (
        f"💼 <b>$1,000 PAPER WALLET SCORECARD</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💵 <b>Current Balance:</b> <code>${s['balance']:,.2f}</code>\n"
        f"📈 <b>Net Profit/Loss:</b> {sign}${s['total_pnl']:.2f} ({sign}{s['total_pnl_pct']}%)\n"
        f"🏆 <b>Win Rate:</b> {s['win_rate']}% ({s['total_trades']} closed)\n"
        f"📉 <b>Max Drawdown:</b> {s['max_dd_pct']}%\n"
        f"🧾 <b>Real Fees Paid:</b> ${s['fees_paid']:.2f}\n"
        f"⚡ <b>Open Trades:</b> {s['open_count']}"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "⚡ Active Trades", "callback_data": "wallet:open"},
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
    text = (
        f"⚙️ <b>BOT CONTROLS & ALERT TUNES</b>\n\n"
        f"👥 <b>Authorized Users:</b> {len(ALLOWED_CHAT_IDS)}\n"
        f"Yahan se tunes test karo, auto-scanner pause karo, ya $1,000 test wallet reset karo:"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "🔊 Profit Tune", "callback_data": "test:profit"},
                {"text": "🔻 Loss Tune", "callback_data": "test:loss"},
                {"text": "🚨 Error Tune", "callback_data": "test:error"},
            ],
            [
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
    atrs = {c: last_scan_cache.get(c, {}).get("atr_15m", prices[c] * 0.005) for c in prices}

    events = paper.update_positions(prices, atrs)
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
        sign = "+" if pnl >= 0 else ""
        emoji = "🟢" if is_profit else "🔴"
        caption = (
            f"{emoji} <b>{t['coin']} {t['side']} — {reason}</b>\n\n"
            f"💰 <b>Net Result:</b> {sign}${pnl:.2f}\n"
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

    btc_15m = await feed.fetch_candles(session, "BTC", PRIMARY_TF, 120)
    btc_1h = await feed.fetch_candles(session, "BTC", TREND_TF, 80)
    btc_q = analyze_coin("BTC", btc_15m, btc_1h, snapshot["BTC"], whales["BTC"], "NEUTRAL")
    btc_trend = btc_q["regime"]

    lines = ["📊 <b>5-COIN LIVE MARKET RADAR</b>", "━━━━━━━━━━━━━━━━━━━━"]

    for coin in WATCHLIST:
        c15 = btc_15m if coin == "BTC" else await feed.fetch_candles(session, coin, PRIMARY_TF, 120)
        c1h = btc_1h if coin == "BTC" else await feed.fetch_candles(session, coin, TREND_TF, 80)
        tv = await fetch_tv_consensus(session, coin, PRIMARY_TF)
        q = btc_q if coin == "BTC" else analyze_coin(coin, c15, c1h, snapshot[coin], whales[coin], btc_trend)

        last_scan_cache[coin] = {"quant": q, "tv": tv, "candles_15m": c15, "atr_15m": q["atr_15m"]}

        mood = "🟢 Up" if q["regime"] == "TRENDING_UP" else "🔴 Down" if q["regime"] == "TRENDING_DOWN" else "⚪ Sideways"
        lines.append(
            f"<b>{coin}</b>  <code>{fmt_price(q['price'])}</code>\n"
            f"   {mood}  •  TV: <b>{tv['rating']}</b>  •  🐋 {whales[coin]['net_bias']}"
        )

        if execute_trades and q["should_call_ai"]:
            allowed, _ = paper.can_open_trade(coin)
            if not allowed:
                continue

            ai_plan = await run_ai_council(session, q, tv, paper.state["lessons"], paper.state["balance"])
            if ai_plan.get("decision") in ("LONG", "SHORT") and int(ai_plan.get("score", 0)) >= 75:
                trade = paper.open_trade(ai_plan, q["price"])
                await paper.save(session)

                chart_png = render_trade_chart(coin, c15, tv, signal=ai_plan, quant=q, timeframe=PRIMARY_TF)
                dir_emoji = "🚀 BUY / LONG" if trade["side"] == "LONG" else "📉 SELL / SHORT"
                caption = (
                    f"<b>{dir_emoji}: {coin}/USDT</b>  (Score: {trade['score']}/100)\n\n"
                    f"📍 <b>Entry:</b> {fmt_price(trade['entry'])}\n"
                    f"🛡 <b>Stop-Loss:</b> {fmt_price(trade['stop_loss'])}\n"
                    f"🎯 <b>Targets:</b>\n"
                    f"  • TP1 (40%): {fmt_price(trade['tp1'])}\n"
                    f"  • TP2 (40%): {fmt_price(trade['tp2'])}\n"
                    f"  • TP3 (20%): {fmt_price(trade['tp3'])}\n\n"
                    f"💼 <b>$1,000 Plan:</b> Margin ${trade['margin']} ({trade['leverage']}x) | Risk: ${trade['risk_usd']}\n\n"
                    f"🧠 <b>Simple Reason:</b>\n{ai_plan['simple_summary']}"
                )
                kb = {"inline_keyboard": [[{"text": "💼 View Wallet", "callback_data": "menu:wallet"}, {"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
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
        txt, kb = wallet_menu_view()
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data == "menu:controls":
        txt, kb = controls_menu_view()
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data == "menu:radar":
        panel = await tg_show_panel(session, chat_id, msg, "🔍 <b>5 coins live scan ho rahe hain...</b> (3-5 sec)")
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
        panel = await tg_show_panel(session, chat_id, msg, "🐋 <b>Smart Money & Whale Flow check ho raha hai...</b>")
        target_id = panel.get("result", {}).get("message_id") or msg_id
        whales = await feed.fetch_whale_bias(session)
        lines = ["🐋 <b>SMART MONEY — LIVE WHALE FLOW</b>", "━━━━━━━━━━━━━━━━━━━━"]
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
        loading = await tg_send_text(session, f"📊 <b>{coin} ({tf.upper()})</b> HD chart load ho raha hai...", chat_id)
        loading_id = loading.get("result", {}).get("message_id")

        candles = await feed.fetch_candles(session, coin, tf, 120)
        tv = await fetch_tv_consensus(session, coin, tf)
        q = last_scan_cache.get(coin, {}).get("quant") if tf == "15m" else None
        png = render_trade_chart(coin, candles, tv, quant=q, timeframe=tf)

        other_tf = "1h" if tf == "15m" else "15m"
        kb = {
            "inline_keyboard": [
                [
                    {"text": f"📊 Switch to {other_tf.upper()}", "callback_data": f"chart:{coin}:{other_tf}"},
                    {"text": f"🧠 Ask AI ({coin})", "callback_data": f"askai:{coin}"},
                ],
                [
                    {"text": "🔙 All Coins", "callback_data": "menu:coins"},
                    {"text": "🏠 Main Menu", "callback_data": "menu:home"},
                ],
            ]
        }
        await tg_send_photo(
            session,
            png,
            f"📊 <b>{coin}/USDT ({tf.upper()}) Live Chart</b>\n"
            f"💵 Price: <code>{fmt_price(candles[-1]['c'])}</code>  |  📺 TV ({tf.upper()}): <b>{tv['rating']}</b>",
            chat_id,
            reply_markup=kb,
        )
        await tg_delete_msg(session, chat_id, loading_id)

    elif data.startswith("askai:"):
        coin = data.split(":")[1]
        panel = await tg_show_panel(session, chat_id, msg, f"🧠 <b>AI Council {coin}/USDT analyse kar raha hai...</b> (5 sec)")
        target_msg_id = panel.get("result", {}).get("message_id") or msg_id

        try:
            snapshot = await feed.fetch_market_snapshot(session)
            whales = await feed.fetch_whale_bias(session)
            c15 = await feed.fetch_candles(session, coin, PRIMARY_TF, 120)
            c1h = await feed.fetch_candles(session, coin, TREND_TF, 80)
            tv = await fetch_tv_consensus(session, coin, PRIMARY_TF)
            btc_trend = last_scan_cache.get("BTC", {}).get("quant", {}).get("regime", "NEUTRAL")
            q = analyze_coin(coin, c15, c1h, snapshot[coin], whales[coin], btc_trend)
            last_scan_cache[coin] = {"quant": q, "tv": tv, "candles_15m": c15, "atr_15m": q["atr_15m"]}

            plan = await run_ai_council(session, q, tv, paper.state["lessons"], paper.state["balance"])
            dec = plan.get("decision", "SKIP")
            badge = "🚀 LONG" if dec == "LONG" else "📉 SHORT" if dec == "SHORT" else "⏳ WAIT / SKIP"
            txt = (
                f"🧠 <b>AI COUNCIL LIVE VERDICT — {coin}/USDT</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"📌 <b>Advice:</b> {badge}  (Score: {plan.get('score', 0)}/100)\n"
                f"💵 <b>Live Price:</b> {fmt_price(q['price'])}  |  📺 <b>TV:</b> {tv['rating']}\n"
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
                    {"text": f"📊 {coin} 15m Chart", "callback_data": f"chart:{coin}:15m"},
                    {"text": "🔙 Back", "callback_data": f"coin:{coin}"},
                ],
                [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
            ]
        }
        await tg_edit_text(session, chat_id, target_msg_id, txt, kb)

    elif data == "wallet:open":
        trades = paper.state["open_trades"]
        if not trades:
            body = "Abhi koi active trade nahi chal raha (Sniper A+ setup ka wait kar raha hai)."
        else:
            body = "\n\n".join(
                f"⚡ <b>{t['coin']} {t['side']} ({t['leverage']}x)</b>\n"
                f"Entry: {fmt_price(t['entry'])} | SL: {fmt_price(t['stop_loss'])}\n"
                f"TP1: {fmt_price(t['tp1'])} | TP2: {fmt_price(t['tp2'])} | Risk: ${t['risk_usd']}"
                for t in trades
            )
        kb = {"inline_keyboard": [[{"text": "🔙 Wallet", "callback_data": "menu:wallet"}, {"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
        await tg_show_panel(session, chat_id, msg, f"⚡ <b>ACTIVE PAPER TRADES</b>\n\n{body}", kb)

    elif data == "wallet:history":
        closed = paper.state["closed_trades"][-8:]
        if not closed:
            body = "Abhi tak koi trade close nahi hua hai."
        else:
            body = "\n".join(
                f"{'🟢' if t['realized_pnl'] >= 0 else '🔴'} <b>{t['coin']} {t['side']}</b>: "
                f"{'+' if t['realized_pnl'] >= 0 else ''}${t['realized_pnl']:.2f} ({t.get('closed_at', '')})"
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
        sample = {"coin": "SOL", "side": "LONG", "leverage": 3, "entry": 142.50, "last_exit_price": 151.00, "margin": 200, "fees_paid": 0.60}
        await tg_send_photo(session, render_pnl_card(sample, 1035.20, "Sample Profit Card", 35.20), "✅ Sample Profit Screenshot", chat_id)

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
            f"🔒 <b>Yeh private AI Sniper Bot hai.</b>\n\n"
            f"Access ke liye apni yeh Chat ID bot owner ko bhejo:\n<code>{chat_id}</code>",
            chat_id,
        )
        return

    cmd = text.split()[0].lower()

    if cmd in ("/start", "/help", "/menu"):
        txt, kb = main_menu_view()
        await tg_send_text(session, txt, chat_id, kb)

    elif cmd in ("/wallet", "/status"):
        txt, kb = wallet_menu_view()
        await tg_send_text(session, txt, chat_id, kb)

    elif cmd == "/scan":
        loading = await tg_send_text(session, "🔍 5 coins live scan ho rahe hain...", chat_id)
        radar_txt = await run_full_scan(session, execute_trades=False)
        kb = {"inline_keyboard": [[{"text": "📈 Charts & AI Sniper", "callback_data": "menu:coins"}, {"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
        await tg_send_text(session, radar_txt, chat_id, kb)
        await tg_delete_msg(session, chat_id, loading.get("result", {}).get("message_id"))

    elif cmd == "/whales":
        whales = await feed.fetch_whale_bias(session)
        lines = ["🐋 <b>SMART MONEY — LIVE WHALE FLOW</b>", "━━━━━━━━━━━━━━━━━━━━"]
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
            print(f"[Telegram UI Loop Warning] {e}")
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
    return web.json_response({"status": "alive", "wallet_usd": s["balance"], "open_trades": s["open_count"]})


async def start_server():
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"[Server] Health endpoint running on port {PORT}")

    async with aiohttp.ClientSession() as session:
        await paper.load(session)
        await register_bot_commands(session)
        txt, kb = main_menu_view()
        await tg_send_text(session, "🟢 <b>AI Hybrid Sniper Upgraded & Online!</b>\n\n" + txt, ALLOWED_CHAT_IDS, reply_markup=kb)

        await asyncio.gather(
            telegram_ui_loop(session),
            market_scanner_loop(session),
        )


if __name__ == "__main__":
    asyncio.run(start_server())
