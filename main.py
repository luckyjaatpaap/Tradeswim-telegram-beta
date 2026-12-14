import asyncio
import traceback
import aiohttp
from aiohttp import web
from config import (
    WATCHLIST,
    PRIMARY_TF,
    TREND_TF,
    TELEGRAM_BOT_TOKEN,
    TELEGRAM_CHAT_ID,
    PROFIT_CHAT_ID,
    LOSS_CHAT_ID,
    ERROR_CHAT_ID,
    PORT,
)
from data_feed import MarketDataFeed
from quant_engine import analyze_coin
from tv_and_charts import (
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


# ================= TELEGRAM HELPER (CLEAN MESSAGES + SCREENSHOTS + TUNES) =================

async def tg_send_text(session: aiohttp.ClientSession, text: str, chat_id: str = None):
    if not TELEGRAM_BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    await session.post(
        url,
        json={"chat_id": chat_id or TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"},
        timeout=15,
    )


async def tg_send_photo(session: aiohttp.ClientSession, img_bytes: bytes, caption: str, chat_id: str = None):
    if not TELEGRAM_BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id or TELEGRAM_CHAT_ID))
    form.add_field("caption", caption)
    form.add_field("parse_mode", "HTML")
    form.add_field("photo", img_bytes, filename="chart.png", content_type="image/png")
    await session.post(url, data=form, timeout=20)


async def tg_send_tune(session: aiohttp.ClientSession, kind: str, title: str, chat_id: str):
    """Profit / Loss / Error ke liye alag audio chime bhejta hai."""
    if not TELEGRAM_BOT_TOKEN:
        return
    wav_bytes = generate_tone_wav(kind)
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendAudio"
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    form.add_field("title", title)
    form.add_field("performer", "AI Sniper Bot")
    form.add_field("audio", wav_bytes, filename=f"{kind}_tune.wav", content_type="audio/wav")
    await session.post(url, data=form, timeout=20)


async def notify_error(session: aiohttp.ClientSession, where: str, err: Exception):
    """Error aate hi alag Error Tune + ekdum saaf reason Telegram par bhejta hai."""
    err_type = type(err).__name__
    reason = str(err) or "Unknown error"
    hint = "API key / internet / rate limit check karo."
    if "429" in reason:
        hint = "Free API limit temporarily full hui hai, bot 5 min baad khud retry karega."
    elif "401" in reason or "403" in reason:
        hint = "Render Environment Variables mein API Key galat ya missing hai."
    elif "Timeout" in err_type:
        hint = "Exchange/AI server slow respond kar raha tha, agle cycle mein theek ho jayega."

    msg = (
        f"🚨 <b>BOT ERROR ALERT</b>\n\n"
        f"<b>Kaha hua:</b> {where}\n"
        f"<b>Error Type:</b> {err_type}\n"
        f"<b>Asli Reason:</b> {reason[:220]}\n\n"
        f"💡 <b>Kya karna hai:</b> {hint}"
    )
    print(f"[ERROR in {where}] {traceback.format_exc()}")
    try:
        await tg_send_tune(session, "error", "Error Alert Tune", ERROR_CHAT_ID)
        await tg_send_text(session, msg, ERROR_CHAT_ID)
    except Exception:
        pass


# ================= CORE LIVE MARKET SCANNER & MONITOR =================

async def monitor_open_trades(session: aiohttp.ClientSession):
    """Har 30 second mein live prices check karke TP1/TP2/TP3/SL aur PnL Card bhejta hai."""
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

        target_chat = PROFIT_CHAT_ID if is_profit else LOSS_CHAT_ID
        tune_kind = "profit" if is_profit else "loss"
        tune_title = "Profit Booked Chime" if is_profit else "Stop-Loss Alert Tone"

        # 1. Alag Tune bhejo
        await tg_send_tune(session, tune_kind, tune_title, target_chat)

        # 2. PnL Flex Card Screenshot bhejo (Simple Hinglish Caption)
        card_png = render_pnl_card(t, paper.state["balance"], reason, pnl)
        sign = "+" if pnl >= 0 else ""
        emoji = "🟢" if is_profit else "🔴"
        caption = (
            f"{emoji} <b>{t['coin']} {t['side']} — {reason}</b>\n\n"
            f"💰 <b>Net Result:</b> {sign}${pnl:.2f}\n"
            f"🏦 <b>Updated $1,000 Wallet:</b> ${paper.state['balance']:,.2f}\n"
            f"🧾 <b>Fees + Slippage:</b> -${t['fees_paid']:.2f}"
        )

        # 3. Agar trade poora close hua toh Self-Learning Post-Mortem save karo
        if ev["type"] == "CLOSED":
            lesson = await generate_postmortem_lesson(session, t, reason)
            paper.state["lessons"].append(lesson)
            paper.state["lessons"] = paper.state["lessons"][-15:]
            caption += f"\n\n🧠 <b>Bot ne kya seekha:</b>\n{lesson}"

        await tg_send_photo(session, card_png, caption, target_chat)

    await paper.save(session)


async def run_full_scan(session: aiohttp.ClientSession, force_report_chat: str = None):
    """5 coins ka full scan: Hyperliquid + TradingView + Whales + AI Council."""
    if feed.is_danger_window() and not force_report_chat:
        return  # High-impact US macro/NY open window mein safe pause

    snapshot = await feed.fetch_market_snapshot(session)
    whales = await feed.fetch_whale_bias(session)

    # Pehle BTC analyze karo (Feature #2: BTC Correlation Guard)
    btc_15m = await feed.fetch_candles(session, "BTC", PRIMARY_TF, 120)
    btc_1h = await feed.fetch_candles(session, "BTC", TREND_TF, 80)
    btc_q = analyze_coin("BTC", btc_15m, btc_1h, snapshot["BTC"], whales["BTC"], "NEUTRAL")
    btc_trend = btc_q["regime"]

    summary_lines = ["📊 <b>5-Coin Live Market Radar</b>\n"]

    for coin in WATCHLIST:
        c15 = btc_15m if coin == "BTC" else await feed.fetch_candles(session, coin, PRIMARY_TF, 120)
        c1h = btc_1h if coin == "BTC" else await feed.fetch_candles(session, coin, TREND_TF, 80)
        tv = await fetch_tv_consensus(session, coin)
        q = btc_q if coin == "BTC" else analyze_coin(coin, c15, c1h, snapshot[coin], whales[coin], btc_trend)

        last_scan_cache[coin] = {"quant": q, "tv": tv, "candles_15m": c15, "atr_15m": q["atr_15m"]}

        mood = "🟢 Up" if q["regime"] == "TRENDING_UP" else "🔴 Down" if q["regime"] == "TRENDING_DOWN" else "⚪ Sideways"
        summary_lines.append(
            f"<b>{coin}</b>: ${q['price']:,.4g} | {mood} | TV: <b>{tv['rating']}</b> | Whales: {whales[coin]['net_bias']}"
        )

        # High-Conviction Setup mila toh AI Council ko bulao
        if q["should_call_ai"]:
            allowed, _ = paper.can_open_trade(coin)
            if not allowed:
                continue

            ai_plan = await run_ai_council(session, q, tv, paper.state["lessons"], paper.state["balance"])
            if ai_plan.get("decision") in ("LONG", "SHORT") and int(ai_plan.get("score", 0)) >= 75:
                trade = paper.open_trade(ai_plan, q["price"])
                await paper.save(session)

                # TradingView-style Chart Screenshot + Simple Beginner-Friendly Plan
                chart_png = render_trade_chart(coin, c15, tv, signal=ai_plan, quant=q)
                dir_emoji = "🚀 BUY / LONG" if trade["side"] == "LONG" else "📉 SELL / SHORT"
                caption = (
                    f"<b>{dir_emoji}: {coin}/USDT</b>  (Confidence: {trade['score']}/100)\n\n"
                    f"📍 <b>Entry:</b> ${trade['entry']:,.4g}\n"
                    f"🛡 <b>Stop-Loss (Safety):</b> ${trade['stop_loss']:,.4g}\n"
                    f"🎯 <b>Targets:</b>\n"
                    f"  • TP1 (40% book): ${trade['tp1']:,.4g}\n"
                    f"  • TP2 (40% book): ${trade['tp2']:,.4g}\n"
                    f"  • TP3 (Final): ${trade['tp3']:,.4g}\n\n"
                    f"💼 <b>$1,000 Paper Plan:</b> Margin ${trade['margin']} ({trade['leverage']}x) | Max Risk: ${trade['risk_usd']}\n\n"
                    f"🧠 <b>Simple Reason:</b>\n{ai_plan['simple_summary']}"
                )
                await tg_send_photo(session, chart_png, caption, TELEGRAM_CHAT_ID)

    if force_report_chat:
        summary_lines.append("\n💡 Kisi bhi coin ka chart dekhne ke liye bhejo: <code>/chart BTC</code>")
        await tg_send_text(session, "\n".join(summary_lines), force_report_chat)


# ================= TELEGRAM COMMAND CENTER =================

async def handle_commands(session: aiohttp.ClientSession):
    global last_update_id
    if not TELEGRAM_BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    params = {"offset": last_update_id + 1, "timeout": 10}
    async with session.get(url, params=params, timeout=15) as resp:
        data = await resp.json()

    for upd in data.get("result", []):
        last_update_id = upd["update_id"]
        msg = upd.get("message", {})
        text = (msg.get("text") or "").strip()
        chat_id = str(msg.get("chat", {}).get("id", ""))
        if not text or not chat_id:
            continue

        cmd = text.split()[0].lower()

        if cmd in ("/start", "/help"):
            help_txt = (
                "🤖 <b>AI Sniper Bot Active Hai!</b>\n\n"
                "Yeh simple commands use karo:\n"
                "• /wallet — $1,000 demo account ka profit/loss report\n"
                "• /scan — 5 coins ka live TradingView + Whale scan\n"
                "• /chart BTC — Live indicator chart screenshot (BTC/ETH/SOL/BNB/XRP)\n"
                "• /journal — Bot ne purane trades se kya seekha\n"
                "• /test_alerts — Profit, Loss aur Error ki alag-alag tune test karo"
            )
            await tg_send_text(session, help_txt, chat_id)

        elif cmd in ("/wallet", "/status"):
            s = paper.get_stats()
            sign = "+" if s["total_pnl"] >= 0 else ""
            open_txt = "\n".join(
                f"  • {t['coin']} {t['side']} @ ${t['entry']:,.4g} (SL: ${t['stop_loss']:,.4g})"
                for t in paper.state["open_trades"]
            ) or "  Koi open trade nahi hai (sniper wait kar raha hai)"

            txt = (
                f"💼 <b>$1,000 Paper Wallet Scorecard</b>\n\n"
                f"💵 <b>Current Balance:</b> ${s['balance']:,.2f}\n"
                f"📈 <b>Total Profit/Loss:</b> {sign}${s['total_pnl']:.2f} ({sign}{s['total_pnl_pct']}%)\n"
                f"🏆 <b>Win Rate:</b> {s['win_rate']}% ({s['total_trades']} closed trades)\n"
                f"📉 <b>Max Drawdown:</b> {s['max_dd_pct']}%\n"
                f"🧾 <b>Total Fees Paid:</b> ${s['fees_paid']:.2f}\n\n"
                f"⚡ <b>Active Trades:</b>\n{open_txt}"
            )
            await tg_send_text(session, txt, chat_id)

        elif cmd == "/scan":
            await tg_send_text(session, "🔍 5 coins scan kar raha hoon, 5 second ruko...", chat_id)
            await run_full_scan(session, force_report_chat=chat_id)

        elif cmd == "/chart":
            parts = text.upper().split()
            coin = parts[1] if len(parts) > 1 and parts[1] in WATCHLIST else "BTC"
            c15 = await feed.fetch_candles(session, coin, PRIMARY_TF, 120)
            tv = await fetch_tv_consensus(session, coin)
            q = last_scan_cache.get(coin, {}).get("quant")
            png = render_trade_chart(coin, c15, tv, quant=q)
            await tg_send_photo(
                session,
                png,
                f"📊 <b>{coin}/USDT Live Chart</b>\nTradingView Signal: <b>{tv['rating']}</b>",
                chat_id,
            )

        elif cmd == "/journal":
            lessons = paper.state["lessons"][-6:]
            body = "\n".join(f"• {l}" for l in lessons) if lessons else "Abhi koi trade close nahi hua hai."
            await tg_send_text(session, f"🧠 <b>AI Self-Learning Journal</b>\n\n{body}", chat_id)

        elif cmd == "/test_alerts":
            await tg_send_text(session, "🔊 Teeno alag tunes + sample Profit Card bhej raha hoon...", chat_id)
            await tg_send_tune(session, "profit", "1. Profit Tune", PROFIT_CHAT_ID)
            await tg_send_tune(session, "loss", "2. Loss Tune", LOSS_CHAT_ID)
            await tg_send_tune(session, "error", "3. Error Tune", ERROR_CHAT_ID)
            sample = {"coin": "SOL", "side": "LONG", "leverage": 3, "entry": 142.5, "last_exit_price": 151.0, "margin": 200, "fees_paid": 0.60}
            await tg_send_photo(session, render_pnl_card(sample, 1035.20, "Sample Profit Card", 35.20), "✅ Sample Profit Screenshot", chat_id)


# ================= BACKGROUND LOOPS & RENDER HEALTH SERVER =================

async def bot_loop():
    async with aiohttp.ClientSession() as session:
        await paper.load(session)
        await tg_send_text(session, "🟢 <b>AI Hybrid Sniper Online!</b>\n$1,000 Paper Challenge shuru ho gaya hai. Commands ke liye /help bhejo.")

        tick = 0
        while True:
            try:
                await handle_commands(session)
            except Exception as e:
                await notify_error(session, "Telegram Commands", e)

            try:
                if tick % 3 == 0:  # ~Every 30s
                    await monitor_open_trades(session)
                if tick % 30 == 0:  # ~Every 5 min
                    await run_full_scan(session)
            except Exception as e:
                await notify_error(session, "Market Scanner / Paper Engine", e)

            tick += 1
            await asyncio.sleep(10)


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
    await bot_loop()


if __name__ == "__main__":
    asyncio.run(start_server())
