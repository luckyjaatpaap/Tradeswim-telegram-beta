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
    LTF_TF,
    PRIMARY_CANDLE_LIMIT,
    TREND_CANDLE_LIMIT,
    LTF_CANDLE_LIMIT,
    COIN_EMA_CONFIG,
    COIN_SMC_CONFIG,
    BASE_RISK_PCT,
    HIGH_CONV_RISK_PCT,
    TRADE_LEVERAGE,
    ENABLE_LOSS_LOCKS,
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
from smc_engine import analyze_smc
from tv_and_charts import (
    fmt_price,
    fmt_pnl,
    fetch_tv_consensus,
    render_trade_chart,
    render_pnl_card,
    generate_tone_wav,
)
from paper_engine import PaperTradingEngine
from ai_council import review_smc_setup, run_ai_council, generate_postmortem_lesson

feed = MarketDataFeed()
paper = PaperTradingEngine()
last_scan_cache = {}
last_update_id = 0
auto_scan_enabled = True


def safe_err_text(err) -> str:
    raw = str(err) or type(err).__name__
    masked = re.sub(r"key=[^&'\"\s]+", "key=***HIDDEN***", raw)
    return html.escape(masked[:220])


def _eth_status_badge() -> str:
    if paper.is_eth_enabled():
        return "🟢 ACTIVE"
    if paper.has_active_coin("ETH"):
        return "😴 SLEEP (Open Trade Managing)"
    return "😴 SLEEP MODE"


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
            form.add_field("performer", "Tradeswim v6")
            form.add_field("audio", wav_bytes, filename=f"{kind}_tune.wav", content_type="audio/wav")
            await session.post(url, data=form, timeout=20)
        except Exception as e:
            print(f"[tg_send_tune warning {cid}] {e}", flush=True)


async def register_bot_commands(session: aiohttp.ClientSession):
    commands = [
        {"command": "menu", "description": "🏠 Tradeswim v6 15x BTC Sniper"},
        {"command": "live", "description": "⚡ Live Trades P&L & Armed SMC Limits"},
        {"command": "scan", "description": "📊 BTC Virgin SMC + EMA42 Radar"},
        {"command": "wallet", "description": "💼 $1,000 Paper Wallet Scorecard"},
        {"command": "whales", "description": "🐋 1H Synced Futures & Whale Flow"},
    ]
    await tg_api(session, "setMyCommands", {"commands": commands})


async def notify_error(session: aiohttp.ClientSession, where: str, err: Exception):
    err_type = type(err).__name__
    reason = safe_err_text(err)

    hint = "API key / internet / rate limit check karo."
    if "429" in reason:
        hint = "Free API limit temporarily full hui hai, bot khud retry karega."
    elif "401" in reason or "403" in reason or "404" in reason:
        hint = "Render Environment Variables mein API keys check karo."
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


# ================= LIVE ACTIVE TRADES & ARMED LIMITS VIEW =================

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
    pending = live_data.get("pending", [])

    if not items and not pending:
        text = (
            "⚡ <b>LIVE TRADES &amp; ARMED SMC LIMITS</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Abhi koi active trade ya armed limit order nahi hai.\n\n"
            f"Bot har 5 minute mein <b>BTC v6 ({int(TRADE_LEVERAGE)}x • Virgin OB + 15m CHoCH + 1.5R Fast Lock)</b> "
            "scan kar raha hai — zero-lock paper mode ON hai."
        )
    else:
        blocks = ["⚡ <b>LIVE TRADES &amp; ARMED SMC LIMITS</b>"]

        for it in items:
            t = it["trade"]
            pnl_icon = "🟢" if it["net_trade_pnl"] >= 0 else "🔴"
            coin_icon = "🟠" if t["coin"] == "BTC" else "🔷"
            sleep_note = " (ETH Sleep — Managing to Close)" if (t["coin"] == "ETH" and not paper.is_eth_enabled()) else ""
            tier_tag = "⭐ A+" if t.get("is_a_plus") else "BASE"
            roi_sign = "+" if it["roi_pct"] >= 0 else ""
            move_sign = "+" if it["move_pct"] >= 0 else ""
            move_word = "favor mein" if it["move_pct"] >= 0 else "against"
            rem_pct_int = int(round(float(t.get("remaining_pct", 1.0)) * 100))

            sl_note = f"{it['dist_sl_pct']:.2f}% door" if it["dist_sl_pct"] >= 0 else "SL zone par!"
            if it["next_tp_px"] > 0:
                tp_line = f"🎯 <b>{it['next_tp_lbl']}:</b> <code>{fmt_price(it['next_tp_px'])}</code> ({it['dist_tp_pct']:.2f}% baaki)\n"
            else:
                tp_line = f"🚀 <b>Runner Mode:</b> UNCAPPED ({t.get('trail_atr_mult', 2.5)}x ATR Trail + 1H EMA Flip)\n"

            block = (
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"{coin_icon} <b>{t['coin']}/USDT — {t['side']} ({t['leverage']}x)</b> [{tier_tag} | Score {t['score']}]{sleep_note}\n"
                f"{pnl_icon} <b>Live Net P&amp;L: {fmt_pnl(it['net_trade_pnl'])} ({roi_sign}{it['roi_pct']}% ROI)</b>\n\n"
                f"📍 <b>Maker Entry:</b> <code>{fmt_price(t['entry'])}</code> ({t.get('ob_tf', '1H')} OB • POI {t.get('poi_score', 2)})\n"
                f"💵 <b>Live Price:</b>  <code>{fmt_price(it['live_price'])}</code> ({move_sign}{it['move_pct']}% {move_word})\n"
                f"🛡 <b>Stop-Loss:</b>   <code>{fmt_price(t['stop_loss'])}</code> ({sl_note})\n"
                f"{tp_line}\n"
                f"💼 <b>Trade Detail:</b>\n"
                f"  • Margin: <b>${t['margin']:.2f}</b> | Risk: <b>${t['risk_usd']:.2f}</b> | Active: <b>{rem_pct_int}%</b>\n"
                f"  • Floating: <b>{fmt_pnl(it['floating_pnl'])}</b> | Booked+Fees: <b>{fmt_pnl(it['booked_pnl'])}</b>\n"
                f"  • Stage: <i>{it['stage_txt']}</i>\n"
                f"  • Opened: {t.get('opened_at', '-')}"
            )
            blocks.append(block)

        for pv in pending:
            o = pv["order"]
            coin_icon = "🟠" if o["coin"] == "BTC" else "🔷"
            a_pct = round(HIGH_CONV_RISK_PCT * 100, 2)
            b_pct = round(BASE_RISK_PCT * 100, 2)
            tier_tag = f"⭐ A+ ({a_pct}%)" if o.get("is_a_plus") else f"BASE ({b_pct}%)"
            hunt_tag = " • 🎯 SL HUNT" if o.get("sl_hunt") else ""
            tp1_r = float(o.get("tp1_r", 1.5))
            block = (
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🎯 <b>ARMED LIMIT ({int(TRADE_LEVERAGE)}x) — {coin_icon} {o['coin']} {o['side']}</b> [{tier_tag}{hunt_tag}]\n"
                f"📦 <b>Zone:</b> {o['ob_tf']} OB [{fmt_price(o['ob_low'])} – {fmt_price(o['ob_high'])}] (POI {o['poi_score']})\n"
                f"📌 <b>Limit Price:</b> <code>{fmt_price(o['limit_price'])}</code> ({pv['dist_pct']:.2f}% door)\n"
                f"💵 <b>Live Price:</b>  <code>{fmt_price(pv['live_price'])}</code>\n"
                f"🛡 <b>Struct SL:</b>   <code>{fmt_price(o['stop_loss'])}</code>  |  🚀 <b>{tp1_r:.1f}R:</b> <code>{fmt_price(o['tp_2r'])}</code>\n"
                f"⏳ <b>Expires in:</b> {pv['mins_left']} min  |  Mode: <i>{o['entry_mode']}</i>"
            )
            blocks.append(block)

        if items:
            tot_icon = "🟢" if live_data["total_floating_pnl"] >= 0 else "🔴"
            eq_sign = "+" if live_data["live_total_pnl_pct"] >= 0 else ""
            blocks.append(
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"{tot_icon} <b>Total Live Floating P&amp;L:</b> <code>{fmt_pnl(live_data['total_floating_pnl'])}</code>\n"
                f"🏦 <b>Live Total Equity:</b> <code>${live_data['live_equity']:,.2f}</code> ({eq_sign}{live_data['live_total_pnl_pct']}%)"
            )

        blocks.append(f"🕒 Updated: {datetime.now(timezone.utc).strftime('%H:%M:%S UTC')}")
        text = "\n".join(blocks)

    rows = [
        [
            {"text": "🔄 Refresh Live P&L", "callback_data": "wallet:open"},
            {"text": "💼 Wallet Scorecard", "callback_data": "menu:wallet"},
        ]
    ]
    if pending:
        rows.append([{"text": "❌ Cancel All Pending Limits", "callback_data": "ctrl:cancel_limits"}])
    rows.append([{"text": "🏠 Main Menu", "callback_data": "menu:home"}])

    return text, {"inline_keyboard": rows}


def build_whales_text(whales: dict) -> str:
    lines = ["🐋 <b>1H SYNCED FUTURES &amp; WHALE FLOW</b>", "━━━━━━━━━━━━━━━━━━━━"]
    for c in WATCHLIST:
        w = whales[c]
        icon = "🟢" if w["net_bias"] == "BULLISH" else "🔴" if w["net_bias"] == "BEARISH" else "⚪"
        sleep_tag = " (😴 Sleep)" if (c == "ETH" and not paper.is_eth_enabled()) else ""

        t1h_pct = w.get("taker_1h_buy_pct")
        t1h_txt = f"{w.get('taker_1h_bias', 'N/A')} ({t1h_pct}% Buy)" if t1h_pct is not None else "N/A"
        oi_1h = w.get("oi_1h_delta_pct")
        oi_txt = f"{oi_1h:+.2f}%" if oi_1h is not None else "N/A"
        pro_txt = f"{w['top_trader_long_pct']}%" if w.get("top_trader_long_pct") is not None else "N/A"

        lines.append(
            f"{icon} <b>{c}</b>{sleep_tag}: <b>{w['net_bias']}</b>\n"
            f"   📊 1H Taker: <b>{t1h_txt}</b> | 1H OI: <b>{oi_txt}</b>\n"
            f"   🏛 1H Pro Long: <b>{pro_txt}</b> | Tape: <b>{w.get('tape_bias', 'NEUTRAL')}</b>\n"
            f"   💵 Spot Tape: Buy ${w['long_usd']:,.0f} | Sell ${w['short_usd']:,.0f} ({w['whale_count']})"
        )
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"🕒 Updated: {datetime.now(timezone.utc).strftime('%H:%M UTC')}")
    return "\n".join(lines)


# ================= INTERACTIVE MENU & KEYBOARD BUILDERS =================

def main_menu_view() -> tuple:
    s = paper.get_stats()
    pct_sign = "+" if s["total_pnl_pct"] >= 0 else ""
    mode = "🟢 AUTO-SNIPER ON" if auto_scan_enabled else "⏸ AUTO-SNIPER PAUSED"
    lock_txt = paper.get_lock_summary()
    cloud_txt = "☁️ Cloud Sync ON" if paper.cloud_connected else "💾 Local Only"

    btc_1h = COIN_EMA_CONFIG["BTC"]["1h"]
    total_active = s["open_count"] + s["pending_count"]
    badge = f" ({s['open_count']} Live • {s['pending_count']} Limit)" if total_active > 0 else ""

    text = (
        f"🤖 <b>TRADESWIM v6 — {int(TRADE_LEVERAGE)}x FAST-LOCK BTC SNIPER</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💵 <b>Paper Wallet:</b> <code>${s['balance']:,.2f}</code> ({pct_sign}{s['total_pnl_pct']}%)\n"
        f"⚡ <b>Live:</b> {s['open_count']}  |  🎯 <b>Limits:</b> {s['pending_count']}  |  🏆 <b>WR:</b> {s['win_rate']}%\n"
        f"🟠 <b>BTC ({int(TRADE_LEVERAGE)}x):</b> Virgin SMC + 1H {btc_1h[0]}/{btc_1h[1]} • 40%@1.5R+BE + 60% Runner\n"
        f"🔷 <b>ETH:</b> {_eth_status_badge()}\n"
        f"🛡 <b>Mode:</b> {lock_txt}\n"
        f"📡 <b>Status:</b> {mode} • {cloud_txt}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👇 Neeche kisi bhi button par tap karo:"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": f"⚡ Live Trades & Limits{badge}", "callback_data": "wallet:open"},
            ],
            [
                {"text": "📊 BTC v6 Radar", "callback_data": "menu:radar"},
                {"text": "📈 Charts & AI Sniper", "callback_data": "menu:coins"},
            ],
            [
                {"text": "💼 $1,000 Wallet", "callback_data": "menu:wallet"},
                {"text": "🐋 1H Whale & OI Flow", "callback_data": "menu:whales"},
            ],
            [
                {"text": "⚙️ Controls & ETH Mode", "callback_data": "menu:controls"},
                {"text": "🔄 Refresh Home", "callback_data": "menu:home"},
            ],
        ]
    }
    return text, kb


def coins_menu_view() -> tuple:
    eth_lbl = "🔷 ETH / USDT (Active)" if paper.is_eth_enabled() else "🔷 ETH / USDT (😴 Sleep)"
    text = (
        f"📈 <b>PROVEN SMC + EMA CHARTS &amp; AI SNIPER (v6 • {int(TRADE_LEVERAGE)}x)</b>\n\n"
        "Primary focus <b>BTC/USDT</b> par hai (ETH charts on-demand kabhi bhi dekh sakte ho).\n"
        "👇 Coin choose karo:"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": f"🟠 BTC / USDT ({int(TRADE_LEVERAGE)}x Sniper)", "callback_data": "coin:BTC"},
                {"text": eth_lbl, "callback_data": "coin:ETH"},
            ],
            [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
        ]
    }
    return text, kb


def single_coin_menu_view(coin: str) -> tuple:
    f1, s1 = get_coin_ema_pair(coin, "1h")
    f4, s4 = get_coin_ema_pair(coin, "4h")
    scfg = COIN_SMC_CONFIG.get(coin, {})
    cached = last_scan_cache.get(coin)
    sleep_banner = "😴 <i>ETH abhi Sleep Mode mein hai (koi naya auto-trade nahi lagega).</i>\n" if (coin == "ETH" and not paper.is_eth_enabled()) else ""

    if cached:
        q = cached["quant"]
        tv = cached["tv"]
        smc = cached.get("smc") or {}
        nob = smc.get("nearest_ob")
        if nob:
            v_lbl = "Virgin" if nob.get("virgin", True) else "Active-Tap"
            ob_line = f"📦 <b>Nearest OB:</b> {v_lbl} {nob['tf']} {nob['side']} [{fmt_price(nob['low'])}–{fmt_price(nob['high'])}] (POI {nob['poi']})\n"
        else:
            ob_line = "📦 <b>Nearest OB:</b> Koi fresh unmitigated OB nahi\n"
        wb = q.get("whale_bias") or {}
        t1h_pct = wb.get("taker_1h_buy_pct")
        flow_txt = f"{wb.get('net_bias', 'NEUTRAL')} (1H {t1h_pct}% Buy)" if t1h_pct is not None else wb.get("net_bias", "NEUTRAL")
        info = (
            f"{sleep_banner}"
            f"💵 <b>Price:</b> {fmt_price(q['price'])}  |  <b>RSI(1H):</b> {q['rsi_1h']}\n"
            f"📈 <b>1H EMA ({f1}/{s1}):</b> {q['ema_1h_trend']}  |  <b>4H ({f4}/{s4}):</b> {q['ema_4h_trend']}\n"
            f"🎯 <b>SMC Status:</b> {smc.get('summary_text', '-')}\n"
            f"🛡 <b>v6 Guard:</b> {smc.get('shield_reason', 'CLEAR')}\n"
            f"{ob_line}"
            f"📺 <b>TV (1H):</b> {tv['rating']}  |  🐋 <b>1H Flow:</b> {flow_txt}\n"
        )
    else:
        info = (
            f"{sleep_banner}"
            f"Proven EMAs: 1H ({f1}/{s1}) • 4H ({f4}/{s4})\n"
            f"SMC Mode: {scfg.get('entry_mode', 'CHOCH_LIMIT')} (Min POI {scfg.get('min_poi', 2)})\n"
            f"Live data button dabate hi fetch hoga.\n"
        )

    text = (
        f"🎯 <b>{coin}/USDT — v6 ({int(TRADE_LEVERAGE)}x) SMC HUB</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{info}"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👇 Action select karo:"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "📊 1H OB Chart", "callback_data": f"chart:{coin}:1h"},
                {"text": "📊 4H OB Chart", "callback_data": f"chart:{coin}:4h"},
                {"text": "📊 15m CHoCH", "callback_data": f"chart:{coin}:15m"},
            ],
            [
                {"text": f"🧠 Ask AI Council ({coin})", "callback_data": f"askai:{coin}"},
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
        f"💼 <b>$1,000 PAPER WALLET SCORECARD ({int(TRADE_LEVERAGE)}x)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💵 <b>Realized Balance:</b> <code>${s['balance']:,.2f}</code>\n"
        f"{live_block}"
        f"📈 <b>Booked Profit/Loss:</b> {fmt_pnl(s['total_pnl'])} ({pct_sign}{s['total_pnl_pct']}%)\n"
        f"🏆 <b>Win Rate:</b> {s['win_rate']}% ({s['total_trades']} closed)\n"
        f"📉 <b>Max Drawdown:</b> {s['max_dd_pct']}%\n"
        f"🧾 <b>Real Fees Paid:</b> ${s['fees_paid']:.2f}\n"
        f"🛡 <b>Mode:</b> {paper.get_lock_summary()}\n"
        f"⚡ <b>Active Trades:</b> {s['open_count']}  |  🎯 <b>Armed Limits:</b> {s['pending_count']}"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "⚡ Live Trades & Limits", "callback_data": "wallet:open"},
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
    eth_toggle_lbl = "😴 Put ETH to Sleep (BTC Only)" if paper.is_eth_enabled() else "🔷 Wake Up ETH (Enable Trading)"
    cloud_icon = "☁️ Connected" if paper.cloud_connected else "❌ Not Connected"
    status_safe = html.escape(str(paper.cloud_status))
    text = (
        f"⚙️ <b>TRADESWIM v6 CONTROLS</b>\n\n"
        f"🟠 <b>BTC Engine:</b> 🟢 {int(TRADE_LEVERAGE)}x Fast-Lock (40%@1.5R+BE + 60% Runner)\n"
        f"🔷 <b>ETH Engine:</b> {_eth_status_badge()}\n"
        f"🛡 <b>Testing Mode:</b> {paper.get_lock_summary()}\n"
        f"👥 <b>Authorized Users:</b> {len(ALLOWED_CHAT_IDS)}\n"
        f"☁️ <b>Supabase Sync:</b> {cloud_icon}\n"
        f"🧾 <b>Cloud Detail:</b> <code>{status_safe}</code>\n\n"
        f"Yahan se ETH toggle karo, tunes test karo, ya wallet manage karo:"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": eth_toggle_lbl, "callback_data": "ctrl:toggle_eth"},
            ],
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


# ================= CORE MARKET & SMC EXECUTION ENGINE =================

async def monitor_open_and_pending(session: aiohttp.ClientSession):
    has_open = bool(paper.state["open_trades"])
    has_pending = bool(paper.state.get("pending_orders"))
    if not has_open and not has_pending:
        return

    snapshot = await feed.fetch_market_snapshot(session)
    prices = {c: float(d["price"]) for c, d in snapshot.items()}
    atrs = {c: last_scan_cache.get(c, {}).get("atr_1h", prices[c] * 0.01) for c in prices}
    ema_1h_trends = {
        c: last_scan_cache.get(c, {}).get("quant", {}).get("ema_1h_trend")
        for c in prices
    }
    ema_4h_trends = {
        c: last_scan_cache.get(c, {}).get("quant", {}).get("ema_4h_trend")
        for c in prices
    }
    shield_info = {
        c: (
            last_scan_cache[c]["smc"].get("shield_clear", True),
            last_scan_cache[c]["smc"].get("shield_reason", "CLEAR"),
        )
        for c in last_scan_cache
        if last_scan_cache[c].get("smc")
    }

    changed = False

    # 1. Monitor Armed Pending SMC Limit Orders
    if has_pending:
        p_events = paper.check_pending_orders(
            prices, ema_1h_trends, ema_4h_trends, shield_info=shield_info
        )
        if p_events:
            changed = True
            for ev in p_events:
                if ev["type"] == "LIMIT_FILLED":
                    t = ev["trade"]
                    o = ev["order"]
                    a_pct = round(HIGH_CONV_RISK_PCT * 100, 2)
                    b_pct = round(BASE_RISK_PCT * 100, 2)
                    tier = f"⭐ A+ ({a_pct}% Risk)" if t.get("is_a_plus") else f"BASE ({b_pct}% Risk)"
                    emoji = "🚀 LONG FILLED" if t["side"] == "LONG" else "📉 SHORT FILLED"
                    tp1_r = float(t.get("tp1_r", 1.5))
                    pct_lbl = int(round(float(t.get("tp1_close_pct", 0.40)) * 100))
                    msg = (
                        f"✅ <b>SMC MAKER LIMIT {emoji}: {t['coin']}/USDT ({t['leverage']}x)</b>\n"
                        f"🎯 <b>Setup:</b> {t.get('trigger_label', o['entry_mode'])} ({tier})\n\n"
                        f"📍 <b>Exact Maker Fill:</b> <code>{fmt_price(t['entry'])}</code> (0.02% fee, 0% slip)\n"
                        f"🛡 <b>Structural SL:</b> <code>{fmt_price(t['stop_loss'])}</code>\n"
                        f"🚀 <b>{tp1_r:.1f}R Fast Lock:</b> <code>{fmt_price(t['tp1'])}</code> ({pct_lbl}% Book + BE + Uncapped Runner)\n"
                        f"💼 <b>Position:</b> Margin ${t['margin']} ({t['leverage']}x) | Notional ${t['notional']} | Risk: ${t['risk_usd']}"
                    )
                    kb = {"inline_keyboard": [[{"text": "⚡ Live P&L", "callback_data": "wallet:open"}, {"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
                    await tg_send_text(session, msg, ALLOWED_CHAT_IDS, reply_markup=kb)

                elif ev["type"] == "LIMIT_CANCELLED":
                    o = ev["order"]
                    msg = (
                        f"🚫 <b>SMC LIMIT CANCELLED — {o['coin']} {o['side']}</b>\n"
                        f"📌 Limit was: <code>{fmt_price(o['limit_price'])}</code>\n"
                        f"💬 <b>Reason:</b> {ev['reason']}"
                    )
                    await tg_send_text(session, msg, ALLOWED_CHAT_IDS)

    # 2. Monitor Active Open Positions
    if paper.state["open_trades"]:
        events = paper.update_positions(prices, atrs, ema_trends=ema_1h_trends)
        if events:
            changed = True
            for ev in events:
                t = ev["trade"]
                pnl = ev["pnl"]
                reason = ev["reason"]

                if ev["type"] == "MILESTONE":
                    msg = (
                        f"🚀 <b>{t['coin']} {t['side']} — {reason}</b>\n\n"
                        f"📍 Entry: <code>{fmt_price(t['entry'])}</code> | New Trail SL: <code>{fmt_price(t['stop_loss'])}</code>\n"
                        f"💡 100% position wide runner par chal rahi hai!"
                    )
                    kb = {"inline_keyboard": [[{"text": "⚡ Check Live P&L", "callback_data": "wallet:open"}]]}
                    await tg_send_text(session, msg, PROFIT_CHAT_IDS, reply_markup=kb)
                    continue

                is_profit = pnl >= 0
                target_chats = PROFIT_CHAT_IDS if is_profit else LOSS_CHAT_IDS
                tune_kind = "profit" if is_profit else "loss"
                tune_title = "Profit Booked Chime" if is_profit else "Stop-Loss Alert Tone"

                await tg_send_tune(session, tune_kind, tune_title, target_chats)

                card_png = render_pnl_card(t, paper.state["balance"], reason, pnl)
                emoji = "🟢" if is_profit else "🔴"
                caption = (
                    f"{emoji} <b>{t['coin']} {t['side']} ({t['leverage']}x) — {reason}</b>\n\n"
                    f"💰 <b>Net Result:</b> {fmt_pnl(pnl)}\n"
                    f"🏦 <b>Updated $1,000 Wallet:</b> ${paper.state['balance']:,.2f}\n"
                    f"🧾 <b>Fees + Slippage:</b> -${t['fees_paid']:.2f}"
                )

                if ev.get("lock_note"):
                    caption += f"\n\n🛡 <b>Safety Shield:</b>\n{ev['lock_note']}"

                if ev["type"] == "CLOSED":
                    lesson = await generate_postmortem_lesson(session, t, reason)
                    paper.state["lessons"].append(lesson)
                    paper.state["lessons"] = paper.state["lessons"][-20:]
                    caption += f"\n\n🧠 <b>Bot ne kya seekha:</b>\n{lesson}"
                    if t["coin"] == "ETH" and not paper.is_eth_enabled():
                        caption += "\n\n😴 <i>ETH trade complete — ab ETH poori tarah Sleep Mode mein hai (100% BTC Focus).</i>"

                kb = {"inline_keyboard": [[{"text": "💼 Open Wallet", "callback_data": "menu:wallet"}, {"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
                await tg_send_photo(session, card_png, caption, target_chats, reply_markup=kb)

    if changed:
        await paper.save(session)


async def run_full_scan(session: aiohttp.ClientSession, execute_trades: bool = True) -> str:
    can_trade_now = execute_trades and auto_scan_enabled and (not feed.is_danger_window())

    snapshot = await feed.fetch_market_snapshot(session)
    whales = await feed.fetch_whale_bias(session)

    btc_1h = await feed.fetch_candles(session, "BTC", PRIMARY_TF, PRIMARY_CANDLE_LIMIT)
    btc_4h = await feed.fetch_candles(session, "BTC", TREND_TF, TREND_CANDLE_LIMIT)
    btc_15m = await feed.fetch_candles(session, "BTC", LTF_TF, LTF_CANDLE_LIMIT)
    btc_q = analyze_coin("BTC", btc_1h, btc_4h, snapshot["BTC"], whales["BTC"], "MIXED")
    btc_bias = btc_q["aligned_bias"]

    eth_awake = paper.is_eth_enabled()
    eth_has_active = paper.has_active_coin("ETH")

    lines = [f"📊 <b>TRADESWIM v6 — {int(TRADE_LEVERAGE)}x FAST-LOCK BTC RADAR</b>", "━━━━━━━━━━━━━━━━━━━━"]

    for coin in WATCHLIST:
        if coin == "ETH" and not eth_awake and not eth_has_active:
            eth_px = snapshot.get("ETH", {}).get("price", 0.0)
            lines.append(
                f"<b>ETH</b>  <code>{fmt_price(eth_px)}</code>  —  <b>😴 SLEEP MODE</b>\n"
                f"   <i>(BTC 100% Focus active • Controls se kabhi bhi wake kar sakte ho)</i>"
            )
            continue

        if coin == "BTC":
            c1h, c4h, c15m, q = btc_1h, btc_4h, btc_15m, btc_q
        else:
            c1h = await feed.fetch_candles(session, coin, PRIMARY_TF, PRIMARY_CANDLE_LIMIT)
            c4h = await feed.fetch_candles(session, coin, TREND_TF, TREND_CANDLE_LIMIT)
            c15m = await feed.fetch_candles(session, coin, LTF_TF, LTF_CANDLE_LIMIT)
            q = analyze_coin(coin, c1h, c4h, snapshot[coin], whales[coin], btc_bias)

        tv = await fetch_tv_consensus(session, coin, PRIMARY_TF)
        smc = analyze_smc(coin, c4h, c1h, c15m, q)

        last_scan_cache[coin] = {
            "quant": q,
            "smc": smc,
            "tv": tv,
            "candles_1h": c1h,
            "candles_4h": c4h,
            "candles_15m": c15m,
            "atr_1h": q["atr_1h"],
        }

        align_icon = "🟢" if q["aligned_bias"] == "BULLISH" else "🔴" if q["aligned_bias"] == "BEARISH" else "⚪"
        nob = smc.get("nearest_ob")
        if nob:
            v_lbl = "Virgin" if nob.get("virgin", True) else "Tap"
            ob_tag = f"{v_lbl} {nob['tf']} {nob['side']} OB (POI {nob['poi']})"
        else:
            ob_tag = "No Fresh OB"

        w = whales[coin]
        t1h_pct = w.get("taker_1h_buy_pct")
        oi_1h = w.get("oi_1h_delta_pct")
        flow_tag = f"{w['net_bias']}" + (f" ({t1h_pct}% 1H" if t1h_pct is not None else "") + (f", OI {oi_1h:+.1f}%)" if (t1h_pct is not None and oi_1h is not None) else (")" if t1h_pct is not None else ""))
        eth_sleep_note = " [😴 SLEEP — Managing Open Trade]" if (coin == "ETH" and not eth_awake) else ""

        lines.append(
            f"<b>{coin}</b>  <code>{fmt_price(q['price'])}</code>{eth_sleep_note}\n"
            f"   {align_icon} 1H({q['ema_fast_1h_period']}/{q['ema_slow_1h_period']}): <b>{q['ema_1h_trend']}</b> • "
            f"4H({q['ema_fast_4h_period']}/{q['ema_slow_4h_period']}): <b>{q['ema_4h_trend']}</b> • RSI: {q['rsi_1h']}\n"
            f"   📦 SMC: <b>{ob_tag}</b> | {smc['summary_text']}\n"
            f"   🐋 1H Flow: <b>{flow_tag}</b> • 📺 TV: <b>{tv['rating']}</b> • ADX: {q['adx_1h']}"
        )

        if coin == "ETH" and not eth_awake:
            continue

        # --- AUTONOMOUS v6 15x FAST-LOCK SMC LIMIT ARMING ---
        if can_trade_now and smc["has_setup"]:
            setup = smc["setup"]
            if paper.has_seen_setup(setup["setup_key"]):
                continue

            if coin == "ETH":
                if setup["side"] == "LONG" and q["btc_guard"] == "BLOCK_ETH_LONGS_BTC_BEARISH":
                    continue
                if setup["side"] == "SHORT" and q["btc_guard"] == "BLOCK_ETH_SHORTS_BTC_BULLISH":
                    continue

            allowed, _ = paper.can_open_trade(coin, side=setup["side"])
            if not allowed:
                continue

            streak_ctx = paper.get_streak_context(setup["side"])
            ai_review = await review_smc_setup(
                session,
                q,
                smc,
                tv,
                paper.state["lessons"],
                paper.state["balance"],
                streak_ctx=streak_ctx,
            )
            min_score = 76 if not ENABLE_LOSS_LOCKS else (82 if streak_ctx["consecutive_losses"] >= 1 else 78)
            if ai_review.get("decision") != "APPROVE" or int(ai_review.get("score", 0)) < min_score:
                paper.mark_setup_seen(setup["setup_key"])
                await paper.save(session)
                continue

            order = paper.arm_limit_order(setup, ai_review)
            await paper.save(session)

            chart_png = render_trade_chart(
                coin,
                c1h,
                tv,
                quant=q,
                timeframe=PRIMARY_TF,
                smc_obs=smc["active_obs"],
                setup=setup,
            )
            dir_emoji = f"🎯 BUY LIMIT ARMED ({int(TRADE_LEVERAGE)}x)" if order["side"] == "LONG" else f"🎯 SELL LIMIT ARMED ({int(TRADE_LEVERAGE)}x)"
            a_pct = round(HIGH_CONV_RISK_PCT * 100, 2)
            b_pct = round(BASE_RISK_PCT * 100, 2)
            tier_lbl = f"⭐ A+ SNIPER ({a_pct}% Risk)" if order["is_a_plus"] else f"BASE VALID ({b_pct}% Risk)"
            tp1_r = float(order.get("tp1_r", 1.5))
            pct_lbl = int(round(float(order.get("tp1_close_pct", 0.40)) * 100))
            exit_lbl = (
                "No Early BE • 3.0x ATR Wide Trail @ 2R"
                if order["exit_mode"] == "NO_BE_WIDE_TRAIL"
                else f"{pct_lbl}% Fast Book @ {tp1_r:.1f}R + BE + {100-pct_lbl}% Uncapped Runner"
            )
            caption = (
                f"<b>{dir_emoji}: {coin}/USDT</b>  (Score: {order['score']}/100)\n"
                f"🏆 <b>Tier:</b> {tier_lbl}\n"
                f"📦 <b>Setup:</b> {order['trigger_label']}\n"
                f"🛡 <b>v6 Guard:</b> {smc['shield_reason']} | 🐋 <b>1H Flow:</b> {flow_tag}\n\n"
                f"📌 <b>Maker Limit Entry:</b> <code>{fmt_price(order['limit_price'])}</code> (0.02% fee)\n"
                f"🛡 <b>Structural SL (0.6x ATR1H):</b> <code>{fmt_price(order['stop_loss'])}</code> ({setup['sl_dist_pct']}%)\n"
                f"🚀 <b>{tp1_r:.1f}R Fast Lock:</b> <code>{fmt_price(order['tp_2r'])}</code>\n"
                f"⚙️ <b>Exit Engine:</b> {exit_lbl} + 1H EMA Flip\n"
                f"⏳ <b>Auto-Expiry:</b> {setup['expiry_hours']}h\n\n"
                f"🧠 <b>Council Verdict:</b>\n{order['summary']}"
            )
            kb = {
                "inline_keyboard": [
                    [
                        {"text": "⚡ Live Trades & Limits", "callback_data": "wallet:open"},
                        {"text": "💼 Wallet", "callback_data": "menu:wallet"},
                    ],
                    [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
                ]
            }
            await tg_send_photo(session, chart_png, caption, ALLOWED_CHAT_IDS, reply_markup=kb)

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"🛡 Mode: {paper.get_lock_summary()}")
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
        if paper.state["open_trades"] or paper.state.get("pending_orders"):
            prices = await fetch_live_prices_safe(session)
            live_data = paper.compute_live_positions(prices)
        txt, kb = wallet_menu_view(live_data)
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data == "menu:controls":
        txt, kb = controls_menu_view()
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data == "menu:radar":
        panel = await tg_show_panel(session, chat_id, msg, f"🔍 <b>BTC v6 ({int(TRADE_LEVERAGE)}x Virgin SMC + EMA42) scan ho raha hai...</b>")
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
        panel = await tg_show_panel(session, chat_id, msg, "🐋 <b>1H Synced Futures Taker, OI &amp; Whale Flow load ho raha hai...</b>")
        target_id = panel.get("result", {}).get("message_id") or msg_id
        whales = await feed.fetch_whale_bias(session)
        kb = {
            "inline_keyboard": [
                [
                    {"text": "🔄 Refresh 1H Flow", "callback_data": "menu:whales"},
                    {"text": "🏠 Main Menu", "callback_data": "menu:home"},
                ]
            ]
        }
        await tg_edit_text(session, chat_id, target_id, build_whales_text(whales), kb)

    elif data.startswith("coin:"):
        coin = data.split(":")[1]
        txt, kb = single_coin_menu_view(coin)
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data.startswith("chart:"):
        _, coin, tf = data.split(":")
        loading = await tg_send_text(session, f"📊 <b>{coin} ({tf.upper()})</b> HD Virgin SMC OB chart ban raha hai...", chat_id)
        loading_id = loading.get("result", {}).get("message_id")

        tf_low = tf.lower()
        lim = PRIMARY_CANDLE_LIMIT if tf_low == "1h" else (TREND_CANDLE_LIMIT if tf_low == "4h" else LTF_CANDLE_LIMIT)
        candles = await feed.fetch_candles(session, coin, tf_low, lim)
        tv = await fetch_tv_consensus(session, coin, tf_low)

        cached = last_scan_cache.get(coin)
        q = cached.get("quant") if cached else None
        smc_obs = (cached.get("smc") or {}).get("active_obs", []) if cached else []

        active_limit = next((o for o in paper.state.get("pending_orders", []) if o["coin"] == coin), None)
        setup_overlay = None
        if active_limit:
            setup_overlay = {
                "side": active_limit["side"],
                "limit_price": active_limit["limit_price"],
                "stop_loss": active_limit["stop_loss"],
                "tp_2r": active_limit["tp_2r"],
                "choch_level": active_limit.get("choch_level", 0.0),
                "ob": {
                    "tf": active_limit["ob_tf"],
                    "dir": 1 if active_limit["side"] == "LONG" else -1,
                    "low": active_limit["ob_low"],
                    "high": active_limit["ob_high"],
                    "poi": active_limit["poi_score"],
                },
            }

        png = render_trade_chart(
            coin, candles, tv, quant=q, timeframe=tf_low, smc_obs=smc_obs, setup=setup_overlay
        )

        if tf_low in ("1h", "4h"):
            fp, sp = get_coin_ema_pair(coin, tf_low)
            ema_lbl = f"Proven EMA {fp}/{sp}"
        else:
            ema_lbl = "15m CHoCH Execution View"

        kb = {
            "inline_keyboard": [
                [
                    {"text": "📊 1H", "callback_data": f"chart:{coin}:1h"},
                    {"text": "📊 4H", "callback_data": f"chart:{coin}:4h"},
                    {"text": "📊 15m", "callback_data": f"chart:{coin}:15m"},
                    {"text": "🧠 Ask AI", "callback_data": f"askai:{coin}"},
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
            f"📊 <b>{coin}/USDT ({tf.upper()}) — {ema_lbl} + Virgin SMC OBs</b>\n"
            f"💵 Price: <code>{fmt_price(candles[-1]['c'])}</code>  |  📺 TV ({tf.upper()}): <b>{tv['rating']}</b>",
            chat_id,
            reply_markup=kb,
        )
        await tg_delete_msg(session, chat_id, loading_id)

    elif data.startswith("askai:"):
        coin = data.split(":")[1]
        panel = await tg_show_panel(session, chat_id, msg, f"🧠 <b>AI Council v6 {coin}/USDT (Virgin SMC + 1H Flow) analyze kar raha hai...</b>")
        target_msg_id = panel.get("result", {}).get("message_id") or msg_id

        try:
            snapshot = await feed.fetch_market_snapshot(session)
            whales = await feed.fetch_whale_bias(session)
            c1h = await feed.fetch_candles(session, coin, PRIMARY_TF, PRIMARY_CANDLE_LIMIT)
            c4h = await feed.fetch_candles(session, coin, TREND_TF, TREND_CANDLE_LIMIT)
            c15m = await feed.fetch_candles(session, coin, LTF_TF, LTF_CANDLE_LIMIT)
            tv = await fetch_tv_consensus(session, coin, PRIMARY_TF)
            btc_bias = last_scan_cache.get("BTC", {}).get("quant", {}).get("aligned_bias", "MIXED")
            q = analyze_coin(coin, c1h, c4h, snapshot[coin], whales[coin], btc_bias)
            smc = analyze_smc(coin, c4h, c1h, c15m, q)
            last_scan_cache[coin] = {
                "quant": q, "smc": smc, "tv": tv,
                "candles_1h": c1h, "candles_4h": c4h, "candles_15m": c15m, "atr_1h": q["atr_1h"],
            }

            plan = await run_ai_council(session, q, tv, paper.state["lessons"], paper.state["balance"], smc=smc)
            dec = plan.get("decision", "SKIP")
            badge = "🚀 LONG" if dec == "LONG" else "📉 SHORT" if dec == "SHORT" else "⏳ WAIT / SKIP"
            txt = (
                f"🧠 <b>AI COUNCIL v6 VERDICT — {coin}/USDT</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"📌 <b>Advice:</b> {badge}  (Score: {plan.get('score', 0)}/100)\n"
                f"💵 <b>Price:</b> {fmt_price(q['price'])}  |  <b>RSI(1H):</b> {q['rsi_1h']}  |  📺 <b>TV:</b> {tv['rating']}\n"
                f"📈 <b>1H EMA ({q['ema_fast_1h_period']}/{q['ema_slow_1h_period']}):</b> {q['ema_1h_trend']}  |  "
                f"<b>4H ({q['ema_fast_4h_period']}/{q['ema_slow_4h_period']}):</b> {q['ema_4h_trend']}\n"
                f"📦 <b>SMC Engine:</b> {smc['summary_text']}\n"
                f"🛡 <b>v6 Guard:</b> {smc['shield_reason']}\n"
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
                    {"text": f"📊 {coin} 1H OB Chart", "callback_data": f"chart:{coin}:1h"},
                    {"text": "🔙 Back", "callback_data": f"coin:{coin}"},
                ],
                [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
            ]
        }
        await tg_edit_text(session, chat_id, target_msg_id, txt, kb)

    elif data == "wallet:open":
        if not paper.state["open_trades"] and not paper.state.get("pending_orders"):
            live_data = paper.compute_live_positions({})
            txt, kb = build_live_trades_view(live_data)
            await tg_show_panel(session, chat_id, msg, txt, kb)
        else:
            panel = await tg_show_panel(session, chat_id, msg, "⚡ <b>Live P&amp;L aur Armed SMC Limits refresh ho rahe hain...</b>")
            target_id = panel.get("result", {}).get("message_id") or msg_id
            prices = await fetch_live_prices_safe(session)
            live_data = paper.compute_live_positions(prices)
            txt, kb = build_live_trades_view(live_data)
            await tg_edit_text(session, chat_id, target_id, txt, kb)

    elif data == "ctrl:cancel_limits":
        cnt = len(paper.state.get("pending_orders", []))
        paper.state["pending_orders"] = []
        await paper.save(session)
        prices = await fetch_live_prices_safe(session) if paper.state["open_trades"] else {}
        live_data = paper.compute_live_positions(prices)
        txt, kb = build_live_trades_view(live_data)
        await tg_show_panel(session, chat_id, msg, f"✅ <b>{cnt} Pending Limit Order(s) cancelled.</b>\n\n" + txt, kb)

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
        lessons = paper.state["lessons"][-10:]
        body = "\n".join(f"• {l}" for l in reversed(lessons)) if lessons else "Pehla trade close hote hi bot yahan apna rule save karega."
        kb = {"inline_keyboard": [[{"text": "🔙 Wallet", "callback_data": "menu:wallet"}, {"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
        await tg_show_panel(session, chat_id, msg, f"🧠 <b>AI SELF-LEARNING JOURNAL ({len(paper.state['lessons'])} Rules)</b>\n\n{body}", kb)

    elif data == "test:profit":
        await tg_send_tune(session, "profit", "Profit Booked Tune", chat_id)
    elif data == "test:loss":
        await tg_send_tune(session, "loss", "Stop-Loss Tune", chat_id)
    elif data == "test:error":
        await tg_send_tune(session, "error", "Error Alert Tune", chat_id)
    elif data == "test:card":
        sample = {"coin": "BTC", "side": "LONG", "leverage": 15.0, "entry": 46500.00, "last_exit_price": 47450.00, "margin": 42.0, "fees_paid": 0.25}
        await tg_send_photo(session, render_pnl_card(sample, 1018.50, "1.5R Fast Lock Sample", 18.50), "✅ Sample 15x Profit Card", chat_id)

    elif data == "ctrl:test_cloud":
        await paper.save(session)
        txt, kb = controls_menu_view()
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data == "ctrl:toggle_eth":
        new_state = not paper.is_eth_enabled()
        paper.state["eth_enabled"] = new_state
        await paper.save(session)
        txt, kb = controls_menu_view()
        note = "🟢 <b>ETH Engine WAKE UP ho gaya!</b>" if new_state else "😴 <b>ETH ab SLEEP MODE par hai (100% BTC Focus).</b>"
        await tg_show_panel(session, chat_id, msg, note + "\n\n" + txt, kb)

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
            "⚠️ <b>Pakka $1,000 Paper Wallet fresh start karna hai?</b>\nSaare open trades, pending limits aur purani history zero ho jayegi (AI Self-Learning lessons safe rahenge).",
            kb,
        )

    elif data == "ctrl:reset_confirm":
        paper.state["balance"] = STARTING_CAPITAL
        paper.state["peak_balance"] = STARTING_CAPITAL
        paper.state["daily_start_balance"] = STARTING_CAPITAL
        paper.state["total_fees_paid"] = 0.0
        paper.state["open_trades"] = []
        paper.state["pending_orders"] = []
        paper.state["used_setup_keys"] = []
        paper.state["closed_trades"] = []
        paper.clear_all_locks()
        await paper.save(session)
        txt, kb = main_menu_view()
        await tg_show_panel(session, chat_id, msg, "✅ <b>Wallet $1,000.00 par fresh start ho gaya!</b>\n\n" + txt, kb)


async def handle_text_command(session: aiohttp.ClientSession, msg: dict):
    text = (msg.get("text") or "").strip()
    chat_id = str(msg.get("chat", {}).get("id", ""))
    if not text or not chat_id:
        return

    if not _is_authorized(chat_id):
        await tg_send_text(
            session,
            f"🔒 <b>Yeh private Tradeswim v6 Bot hai.</b>\n\n"
            f"Access ke liye apni yeh Chat ID bot owner ko bhejo:\n<code>{chat_id}</code>",
            chat_id,
        )
        return

    cmd = text.split()[0].lower()

    if cmd in ("/start", "/help", "/menu"):
        txt, kb = main_menu_view()
        await tg_send_text(session, txt, chat_id, kb)

    elif cmd in ("/live", "/trades"):
        prices = await fetch_live_prices_safe(session) if (paper.state["open_trades"] or paper.state.get("pending_orders")) else {}
        live_data = paper.compute_live_positions(prices)
        txt, kb = build_live_trades_view(live_data)
        await tg_send_text(session, txt, chat_id, kb)

    elif cmd in ("/wallet", "/status"):
        live_data = None
        if paper.state["open_trades"] or paper.state.get("pending_orders"):
            prices = await fetch_live_prices_safe(session)
            live_data = paper.compute_live_positions(prices)
        txt, kb = wallet_menu_view(live_data)
        await tg_send_text(session, txt, chat_id, kb)

    elif cmd == "/scan":
        loading = await tg_send_text(session, f"🔍 BTC v6 ({int(TRADE_LEVERAGE)}x Virgin SMC + EMA42) scan ho raha hai...", chat_id)
        radar_txt = await run_full_scan(session, execute_trades=False)
        kb = {"inline_keyboard": [[{"text": "📈 Charts & AI Sniper", "callback_data": "menu:coins"}, {"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
        await tg_send_text(session, radar_txt, chat_id, kb)
        await tg_delete_msg(session, chat_id, loading.get("result", {}).get("message_id"))

    elif cmd == "/whales":
        whales = await feed.fetch_whale_bias(session)
        kb = {"inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "menu:whales"}, {"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
        await tg_send_text(session, build_whales_text(whales), chat_id, kb)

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
            if tick % 10 == 0:
                await run_full_scan(session, execute_trades=True)
            await monitor_open_and_pending(session)
        except Exception as e:
            await notify_error(session, "Market Scanner / v6 SMC Engine", e)

        tick += 1
        await asyncio.sleep(30)


async def health_handler(request):
    s = paper.get_stats()
    return web.json_response(
        {
            "status": "alive",
            "version": "v6-15x-fast-lock-sniper",
            "leverage": TRADE_LEVERAGE,
            "zero_lock_paper_mode": not ENABLE_LOSS_LOCKS,
            "btc_focus": True,
            "eth_enabled": paper.is_eth_enabled(),
            "cloud_sync": paper.cloud_connected,
            "cloud_status": paper.cloud_status,
            "wallet_usd": s["balance"],
            "open_trades": s["open_count"],
            "pending_limits": s["pending_count"],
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
    print(f"[Server] Tradeswim v6 (15x Fast-Lock BTC Sniper) running on port {PORT}", flush=True)

    async with aiohttp.ClientSession() as session:
        await paper.load(session)
        await register_bot_commands(session)
        txt, kb = main_menu_view()
        await tg_send_text(
            session,
            f"🟢 <b>Tradeswim v6 ({int(TRADE_LEVERAGE)}x Fast-Lock + Uncapped Runner • Zero-Lock Mode) Online!</b>\n\n" + txt,
            ALLOWED_CHAT_IDS,
            reply_markup=kb,
        )

        await asyncio.gather(
            telegram_ui_loop(session),
            market_scanner_loop(session),
        )


if __name__ == "__main__":
    asyncio.run(start_server())
