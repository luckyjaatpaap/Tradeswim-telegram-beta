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
    BOT_VERSION,
    PAPER_TRADING_ONLY,
    LIVE_TRADING_ENABLED,
    AMD_CONFLUENCE_ONLY,
    WATCHLIST,
    PRIMARY_TF,
    TREND_TF,
    LTF_TF,
    PRIMARY_CANDLE_LIMIT,
    TREND_CANDLE_LIMIT,
    LTF_CANDLE_LIMIT,
    TRADE_LEVERAGE,
    TP1_R_MULTIPLE,
    TP1_CLOSE_PCT,
    STARTING_CAPITAL,
    AI_MIN_APPROVAL_SCORE,
    TELEGRAM_BOT_TOKEN,
    ALLOWED_CHAT_IDS,
    PROFIT_CHAT_IDS,
    LOSS_CHAT_IDS,
    ERROR_CHAT_IDS,
    PORT,
)
from data_feed import MarketDataFeed
from quant_engine import analyze_coin, get_coin_ema_pair
from strategy_models import (
    validate_data_freshness,
    evaluate_common_trend_and_regime,
    classify_and_merge_setups,
    get_closed_candles,
)
from smc_engine import run_smc_engine
from trap_amd_engine import run_trap_and_amd_engines
from fib_engine import run_fib_engine
from tv_and_charts import (
    fmt_price,
    fmt_pnl,
    fetch_tv_consensus,
    render_trade_chart,
    render_pnl_card,
    generate_tone_wav,
)
from paper_engine import PaperTradingEngine
from ai_council import review_v62_setup, run_ai_council, generate_postmortem_lesson

if (not PAPER_TRADING_ONLY) or LIVE_TRADING_ENABLED:
    raise RuntimeError("Tradeswim v6.3 safety lock: PAPER_TRADING_ONLY must remain True.")

feed = MarketDataFeed()
paper = PaperTradingEngine()
last_scan_cache = {}
last_update_id = 0
auto_scan_enabled = True


def safe_err_text(err) -> str:
    raw = str(err) or type(err).__name__
    masked = re.sub(r"key=[^&'\"\s]+", "key=***HIDDEN***", raw)
    masked = re.sub(r"(AIza|AQ\.|sk-or-|gsk_)[A-Za-z0-9._-]+", "***KEY***", masked)
    return html.escape(masked[:220])


def _eth_status_badge() -> str:
    if paper.is_eth_enabled():
        return "🟢 ACTIVE"
    if paper.has_active_coin("ETH"):
        return "😴 SLEEP (Managing Open Trade)"
    return "😴 SLEEP MODE"


def _build_chart_setup_overlay(setup_or_order: dict) -> dict:
    if not setup_or_order:
        return None
    side = setup_or_order.get("direction") or setup_or_order.get("side") or "LONG"
    meta = setup_or_order.get("metadata") or {}
    ob = meta.get("ob")
    if not ob and float(setup_or_order.get("ob_high", 0.0)) > 0:
        ob = {
            "tf": setup_or_order.get("ob_tf", "15m"),
            "dir": 1 if side == "LONG" else -1,
            "low": float(setup_or_order.get("ob_low", 0.0)),
            "high": float(setup_or_order.get("ob_high", 0.0)),
            "poi": int(setup_or_order.get("poi_score", 2)),
        }
    return {
        "side": side,
        "limit_price": float(setup_or_order.get("entry_price") or setup_or_order.get("limit_price") or 0.0),
        "stop_loss": float(setup_or_order.get("stop_loss") or 0.0),
        "tp_2r": float(
            (setup_or_order.get("targets") or {}).get("tp1_target")
            or (setup_or_order.get("targets") or {}).get("tp1_15r")
            or setup_or_order.get("tp1_target")
            or setup_or_order.get("tp1_15r")
            or setup_or_order.get("tp_2r")
            or 0.0
        ),
        "choch_level": float(meta.get("choch_level") or setup_or_order.get("choch_level") or 0.0),
        "ob": ob,
    }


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


async def tg_send_text(session: aiohttp.ClientSession, text: str, chat_id=None, reply_markup: dict = None):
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


async def tg_edit_text(session: aiohttp.ClientSession, chat_id: str, message_id: int, text: str, reply_markup: dict = None):
    payload = {"chat_id": str(chat_id), "message_id": message_id, "text": text, "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    res = await tg_api(session, "editMessageText", payload)
    if not res.get("ok") and "message is not modified" not in str(res.get("description", "")).lower():
        await tg_send_text(session, text, chat_id, reply_markup)


async def tg_show_panel(session: aiohttp.ClientSession, chat_id: str, msg: dict, text: str, reply_markup: dict = None):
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


async def tg_send_photo(session: aiohttp.ClientSession, img_bytes: bytes, caption: str, chat_id=None, reply_markup: dict = None):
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
            form.add_field("performer", "Tradeswim v6.3")
            form.add_field("audio", wav_bytes, filename=f"{kind}_tune.wav", content_type="audio/wav")
            await session.post(url, data=form, timeout=20)
        except Exception as e:
            print(f"[tg_send_tune warning {cid}] {e}", flush=True)


async def register_bot_commands(session: aiohttp.ClientSession):
    commands = [
        {"command": "menu", "description": "🏠 Tradeswim v6.3 C2 Institutional Hub"},
        {"command": "live", "description": "⚡ Live Position & Armed Limit Orders"},
        {"command": "scan", "description": "📊 C2 BTC Radar (SMC/HTF Trap/HTF Fib)"},
        {"command": "wallet", "description": "💼 Paper Wallet & Daily 3% Risk Budget"},
        {"command": "whales", "description": "🐋 1H Synced Futures & Whale Flow"},
    ]
    await tg_api(session, "setMyCommands", {"commands": commands})


async def notify_error(session: aiohttp.ClientSession, where: str, err: Exception):
    err_type = type(err).__name__
    reason = safe_err_text(err)
    msg = (
        f"🚨 <b>BOT ERROR ALERT</b>\n\n"
        f"<b>Module:</b> {html.escape(where)}\n"
        f"<b>Type:</b> {html.escape(err_type)}\n"
        f"<b>Reason:</b> {reason}"
    )
    print(f"[ERROR in {where}] {traceback.format_exc()}", flush=True)
    try:
        await tg_send_tune(session, "error", "Error Alert Tune", ERROR_CHAT_IDS)
        await tg_send_text(session, msg, ERROR_CHAT_IDS)
    except Exception:
        pass


# ================= UI PANEL BUILDERS =================

async def fetch_live_prices_safe(session: aiohttp.ClientSession) -> dict:
    try:
        snapshot = await feed.fetch_market_snapshot(session)
        return {c: float(d["price"]) for c, d in snapshot.items()}
    except Exception:
        return {c: float(d["quant"]["price"]) for c, d in last_scan_cache.items() if d.get("quant")}


def build_live_trades_view(live_data: dict) -> tuple:
    items = live_data["items"]
    pending = live_data.get("pending", [])
    dr = paper.get_daily_risk_status()
    tp1_pct_int = int(round(TP1_CLOSE_PCT * 100))

    if not items and not pending:
        text = (
            "⚡ <b>LIVE POSITION &amp; ARMED LIMIT ORDERS</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Abhi koi open BTC position ya pending maker limit order nahi hai.\n\n"
            f"🛡 <b>Daily Risk Budget:</b> <code>{dr['used_pct']:.2f}% / {dr['max_daily_pct']:.2f}%</code>\n"
            f"📡 <b>C2 Engines:</b> SMC • HTF TRAP • HTF FIB (+AMD Boost) | Exit B: {tp1_pct_int}%@{TP1_R_MULTIPLE:.1f}R"
        )
    else:
        blocks = ["⚡ <b>LIVE POSITION &amp; ARMED LIMIT ORDERS</b>"]
        for it in items:
            t = it["trade"]
            pnl_icon = "🟢" if it["net_trade_pnl"] >= 0 else "🔴"
            roi_sign = "+" if it["roi_pct"] >= 0 else ""
            move_sign = "+" if it["move_pct"] >= 0 else ""
            rem_pct_int = int(round(float(t.get("remaining_pct", 1.0)) * 100))
            strat_tag = "+".join(t.get("merged_strategies", [t.get("strategy", "SMC")]))
            tp_line = (
                f"🎯 <b>{it['next_tp_lbl']}:</b> <code>{fmt_price(it['next_tp_px'])}</code> ({it['dist_tp_pct']:.2f}% baaki)\n"
                if it["next_tp_px"] > 0
                else "🚀 <b>Runner:</b> Confirmed 1H-Close 2.5x ATR Trail + 1H EMA Flip\n"
            )
            blocks.append(
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🟠 <b>{t['coin']}/USDT — {t['side']} ({t['leverage']}x)</b> [{strat_tag} | {t.get('classification', 'STD')}]\n"
                f"{pnl_icon} <b>Live Net P&amp;L: {fmt_pnl(it['net_trade_pnl'])} ({roi_sign}{it['roi_pct']}% ROI)</b>\n"
                f"📍 <b>Fill Entry:</b> <code>{fmt_price(t['entry'])}</code> (Qty: {t.get('filled_qty', 0)})\n"
                f"💵 <b>Live Price:</b> <code>{fmt_price(it['live_price'])}</code> ({move_sign}{it['move_pct']}%)\n"
                f"🛡 <b>Stop-Loss:</b>  <code>{fmt_price(t['stop_loss'])}</code> ({it['dist_sl_pct']:.2f}% door)\n"
                f"{tp_line}"
                f"📊 <b>MFE / MAE:</b> +{t.get('mfe_r', 0):.2f}R / {t.get('mae_r', 0):.2f}R | Active: <b>{rem_pct_int}%</b>\n"
                f"🧾 <b>Costs:</b> Fee -${t.get('fees_paid', 0):.2f} | Fund {fmt_pnl(t.get('funding_paid', 0))}\n"
                f"⚙️ <i>{it['stage_txt']}</i>"
            )

        for pv in pending:
            o = pv["order"]
            strat_tag = "+".join(o.get("merged_strategies", [o.get("strategy", "SMC")]))
            fill_pct = int(round((float(o.get("filled_notional", 0.0)) / max(float(o["planned_notional"]), 1.0)) * 100))
            fill_note = f" (Partial {fill_pct}% Filled)" if fill_pct > 0 else ""
            tp1_val = float(o.get("tp1_target") or o.get("tp1_15r") or 0.0)
            blocks.append(
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🎯 <b>ARMED MAKER LIMIT — {o['coin']} {o['side']}</b> [{strat_tag} • {o['classification']}]{fill_note}\n"
                f"📌 <b>Limit:</b> <code>{fmt_price(o['limit_price'])}</code> ({pv['dist_pct']:.2f}% door) | Live: <code>{fmt_price(pv['live_price'])}</code>\n"
                f"🛡 <b>SL:</b> <code>{fmt_price(o['stop_loss'])}</code> | 🚀 <b>+{TP1_R_MULTIPLE:.1f}R:</b> <code>{fmt_price(tp1_val)}</code>\n"
                f"🧠 <b>Scores:</b> Strat {o['strategy_score']}/5 • AI {o['ai_score']}/100 | ⏳ {pv['mins_left']}m left"
            )

        if items:
            eq_sign = "+" if live_data["live_total_pnl_pct"] >= 0 else ""
            blocks.append(
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🏦 <b>Live Equity:</b> <code>${live_data['live_equity']:,.2f}</code> ({eq_sign}{live_data['live_total_pnl_pct']}%)\n"
                f"🛡 <b>Daily Risk Used:</b> <code>{dr['used_pct']:.2f}% / {dr['max_daily_pct']:.2f}%</code>"
            )
        blocks.append(f"🕒 Updated: {datetime.now(timezone.utc).strftime('%H:%M:%S UTC')}")
        text = "\n".join(blocks)

    rows = [
        [
            {"text": "🔄 Refresh Live P&L", "callback_data": "wallet:open"},
            {"text": "💼 Wallet & Stats", "callback_data": "menu:wallet"},
        ]
    ]
    if pending:
        rows.append([{"text": "❌ Cancel Pending Limit", "callback_data": "ctrl:cancel_limits"}])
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
            f"   🏛 1H Pro Long: <b>{pro_txt}</b> | Tape: <b>{w.get('tape_bias', 'NEUTRAL')}</b>"
        )
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"🕒 Updated: {datetime.now(timezone.utc).strftime('%H:%M UTC')}")
    return "\n".join(lines)


def main_menu_view() -> tuple:
    s = paper.get_stats()
    dr = s["daily_risk"]
    pct_sign = "+" if s["total_pnl_pct"] >= 0 else ""
    mode = "🟢 PAPER AUTO-SCAN ON" if auto_scan_enabled else "⏸ PAPER AUTO-SCAN PAUSED"
    cloud_txt = "☁️ Cloud Sync ON" if paper.cloud_connected else "💾 Local Only"
    total_active = s["open_count"] + s["pending_count"]
    badge = f" ({s['open_count']} Live • {s['pending_count']} Limit)" if total_active > 0 else ""
    tp1_pct_int = int(round(TP1_CLOSE_PCT * 100))

    text = (
        f"🤖 <b>TRADESWIM v6.3 — C2 INSTITUTIONAL BTC ENGINE</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🧪 <b>Mode:</b> PAPER ONLY ({int(TRADE_LEVERAGE)}x • 0.50% Risk • Exit B: {tp1_pct_int}%@{TP1_R_MULTIPLE:.1f}R)\n"
        f"💵 <b>Paper Wallet:</b> <code>${s['balance']:,.2f}</code> ({pct_sign}{s['total_pnl_pct']}%)\n"
        f"🛡 <b>Daily Risk Budget:</b> <code>{dr['used_pct']:.2f}% / {dr['max_daily_pct']:.2f}%</code> (00:00 UTC)\n"
        f"⚙️ <b>C2 Engines:</b> SMC • HTF TRAP • HTF FIB (+AMD Boost)\n"
        f"🔷 <b>ETH:</b> {_eth_status_badge()}\n"
        f"📡 <b>Status:</b> {mode} • {cloud_txt}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👇 Select option:"
    )
    kb = {
        "inline_keyboard": [
            [{"text": f"⚡ Live Position & Limits{badge}", "callback_data": "wallet:open"}],
            [
                {"text": "📊 C2 BTC Radar", "callback_data": "menu:radar"},
                {"text": "📈 Charts & AI Sniper", "callback_data": "menu:coins"},
            ],
            [
                {"text": "💼 Wallet & Strategy Stats", "callback_data": "menu:wallet"},
                {"text": "🐋 1H Whale & OI Flow", "callback_data": "menu:whales"},
            ],
            [
                {"text": "⚙️ Controls & Audit", "callback_data": "menu:controls"},
                {"text": "🔄 Refresh Home", "callback_data": "menu:home"},
            ],
        ]
    }
    return text, kb


def coins_menu_view() -> tuple:
    eth_lbl = "🔷 ETH / USDT (Active)" if paper.is_eth_enabled() else "🔷 ETH / USDT (😴 Sleep)"
    text = (
        "📈 <b>CHARTS &amp; MULTI-STRATEGY AI CONSULTANT (v6.3 C2)</b>\n\n"
        "Primary focus is <b>BTC/USDT</b> across 4H/1H/15m/5m/1m.\n"
        "👇 Choose coin:"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "🟠 BTC / USDT (C2 Hub)", "callback_data": "coin:BTC"},
                {"text": eth_lbl, "callback_data": "coin:ETH"},
            ],
            [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
        ]
    }
    return text, kb


def single_coin_menu_view(coin: str) -> tuple:
    f1, s1 = get_coin_ema_pair(coin, "1h")
    f4, s4 = get_coin_ema_pair(coin, "4h")
    cached = last_scan_cache.get(coin)
    if cached and cached.get("trend_ctx"):
        tc = cached["trend_ctx"]
        eng = cached.get("engines") or {}
        info = (
            f"💵 <b>Price:</b> {fmt_price(cached['quant']['price'])} | <b>Spread:</b> {tc['spread_bps']} bps\n"
            f"📈 <b>1H ({f1}/{s1}):</b> {tc['ema_1h_trend']} | <b>4H ({f4}/{s4}):</b> {tc['ema_4h_trend']} | <b>Regime:</b> {tc['market_regime']}\n"
            f"📐 <b>Slope(3H):</b> {tc['ema42_slope_pct']:+.3f}% | <b>Vol:</b> {tc['vol_regime']} | <b>ADX:</b> {tc['adx_1h']}\n"
            f"1️⃣ SMC: {eng.get('smc', {}).get('summary_text', '-')}\n"
            f"2️⃣ TRAP: {eng.get('trap', {}).get('summary_text', '-')}\n"
            f"3️⃣ FIB: {eng.get('fib', {}).get('summary_text', '-')}\n"
            f"✨ AMD: {eng.get('amd', {}).get('summary_text', '-')}\n"
        )
    else:
        info = f"Proven EMAs: 1H ({f1}/{s1}) • 4H ({f4}/{s4})\nTap Radar or Chart to fetch fresh closed-candle snapshot.\n"

    text = f"🎯 <b>{coin}/USDT — v6.3 C2 ENGINE HUB</b>\n━━━━━━━━━━━━━━━━━━━━\n{info}━━━━━━━━━━━━━━━━━━━━"
    kb = {
        "inline_keyboard": [
            [
                {"text": "📊 1H", "callback_data": f"chart:{coin}:1h"},
                {"text": "📊 4H", "callback_data": f"chart:{coin}:4h"},
                {"text": "📊 15m", "callback_data": f"chart:{coin}:15m"},
                {"text": "📊 5m", "callback_data": f"chart:{coin}:5m"},
            ],
            [{"text": f"🧠 Ask AI Council ({coin})", "callback_data": f"askai:{coin}"}],
            [{"text": "🔙 Coins", "callback_data": "menu:coins"}, {"text": "🏠 Main Menu", "callback_data": "menu:home"}],
        ]
    }
    return text, kb


def wallet_menu_view(live_data: dict = None) -> tuple:
    s = paper.get_stats()
    dr = s["daily_risk"]
    pct_sign = "+" if s["total_pnl_pct"] >= 0 else ""

    live_block = ""
    if live_data and s["open_count"] > 0:
        eq_sign = "+" if live_data["live_total_pnl_pct"] >= 0 else ""
        live_block = (
            f"⚡ <b>Live Floating P&amp;L:</b> {fmt_pnl(live_data['total_floating_pnl'])}\n"
            f"🏦 <b>Live Equity:</b> <code>${live_data['live_equity']:,.2f}</code> ({eq_sign}{live_data['live_total_pnl_pct']}%)\n"
        )

    text = (
        f"💼 <b>$1,000 PAPER WALLET SCORECARD (v6.3 C2)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💵 <b>Realized Balance:</b> <code>${s['balance']:,.2f}</code>\n"
        f"{live_block}"
        f"📈 <b>Net P&amp;L:</b> {fmt_pnl(s['total_pnl'])} ({pct_sign}{s['total_pnl_pct']}%)\n"
        f"🏆 <b>Win Rate:</b> {s['win_rate']}% ({s['total_trades']} closed) | 📉 <b>DD:</b> {s['max_dd_pct']}%\n"
        f"🛡 <b>Daily Risk Used:</b> <code>{dr['used_pct']:.2f}% / {dr['max_daily_pct']:.2f}%</code> (Rem: {dr['remaining_pct']:.2f}%)\n"
        f"🧾 <b>Costs:</b> Fee -${s['fees_paid']:.2f} | Slip -${s['slippage_paid']:.2f} | Fund {fmt_pnl(s['funding_net'])}\n"
        f"📊 <b>Exec Stats:</b> Partial Fills: {s['partial_fills']} | Missed Limits: {s['missed_fills']} | Breaches: {s['risk_breaches']}"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": "📊 Strategy Stats", "callback_data": "wallet:strats"},
                {"text": "⚡ Live & Limits", "callback_data": "wallet:open"},
            ],
            [
                {"text": "📜 Closed History", "callback_data": "wallet:history"},
                {"text": "🧠 Learning Journal", "callback_data": "wallet:journal"},
            ],
            [
                {"text": "🔄 Refresh", "callback_data": "menu:wallet"},
                {"text": "🏠 Main Menu", "callback_data": "menu:home"},
            ],
        ]
    }
    return text, kb


def strategy_stats_view() -> tuple:
    st = paper.get_strategy_stats()
    lines = ["📊 <b>PER-STRATEGY PERFORMANCE (v6.3 C2)</b>", "━━━━━━━━━━━━━━━━━━━━"]
    for name in ("SMC", "TRAP", "FIB", "AMD"):
        d = st[name]
        tag = " (Booster)" if (name == "AMD" and AMD_CONFLUENCE_ONLY) else ""
        lines.append(
            f"<b>{name}{tag}</b>: {d['trades']} trades | WR <b>{d['win_rate']}%</b> | PF <b>{d['profit_factor']}</b>\n"
            f"   Net: <b>{fmt_pnl(d['net_pnl'])}</b> | AvgR: <b>{d['avg_r']:+.2f}R</b> | MFE/MAE: +{d['avg_mfe_r']:.2f}R/{d['avg_mae_r']:.2f}R"
        )
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    kb = {"inline_keyboard": [[{"text": "🔙 Wallet", "callback_data": "menu:wallet"}, {"text": "🏠 Main Menu", "callback_data": "menu:home"}]]}
    return "\n".join(lines), kb


def controls_menu_view() -> tuple:
    toggle_lbl = "⏸ Pause Paper Auto-Scan" if auto_scan_enabled else "▶️ Resume Paper Auto-Scan"
    eth_toggle_lbl = "😴 Put ETH to Sleep" if paper.is_eth_enabled() else "🔷 Wake Up ETH"
    cloud_icon = "☁️ Connected" if paper.cloud_connected else "❌ Local Only"
    status_safe = html.escape(str(paper.cloud_status))
    amd_lbl = "Confluence-Only Booster" if AMD_CONFLUENCE_ONLY else "Standalone + Booster"
    text = (
        f"⚙️ <b>TRADESWIM v6.3 C2 CONTROLS</b>\n\n"
        f"🧪 <b>Execution Mode:</b> PAPER ONLY (Live Locked OFF)\n"
        f"🟠 <b>BTC Primary:</b> SMC + HTF TRAP + HTF FIB\n"
        f"✨ <b>AMD Mode:</b> {amd_lbl}\n"
        f"🎯 <b>Exit Engine:</b> Exit B ({int(round(TP1_CLOSE_PCT*100))}%@{TP1_R_MULTIPLE:.1f}R + Cost-Adj BE + 1H Trail)\n"
        f"🔷 <b>ETH Engine:</b> {_eth_status_badge()}\n"
        f"☁️ <b>Supabase Sync:</b> {cloud_icon}\n"
        f"🧾 <b>Detail:</b> <code>{status_safe}</code>"
    )
    kb = {
        "inline_keyboard": [
            [{"text": "📋 Recent Audit Log", "callback_data": "ctrl:audit"}],
            [{"text": eth_toggle_lbl, "callback_data": "ctrl:toggle_eth"}],
            [
                {"text": "🔊 Profit Tune", "callback_data": "test:profit"},
                {"text": "🔻 Loss Tune", "callback_data": "test:loss"},
                {"text": "🚨 Error Tune", "callback_data": "test:error"},
            ],
            [
                {"text": "☁️ Sync Supabase", "callback_data": "ctrl:test_cloud"},
                {"text": toggle_lbl, "callback_data": "ctrl:toggle_auto"},
            ],
            [
                {"text": "🔄 Reset $1,000 Paper Wallet", "callback_data": "ctrl:reset_ask"},
                {"text": "🏠 Main Menu", "callback_data": "menu:home"},
            ],
        ]
    }
    return text, kb


# ================= CORE MULTI-STRATEGY SCANNER & 30s MONITOR =================

async def monitor_open_and_pending(session: aiohttp.ClientSession):
    has_open = bool(paper.state["open_trades"])
    has_pending = bool(paper.state.get("pending_orders"))
    if not has_open and not has_pending:
        return

    snapshot = await feed.fetch_market_snapshot(session)
    prices = {c: float(d["price"]) for c, d in snapshot.items()}
    funding_map = {c: float(d.get("funding_hourly", 0.0)) for c, d in snapshot.items()}

    active_coins = sorted(
        set(t["coin"] for t in paper.state["open_trades"])
        | set(o["coin"] for o in paper.state.get("pending_orders", []))
    )
    closed_1m_map = {}
    trend_ctx_map = {}
    fresh_map = {}

    for coin in active_coins:
        c1m_raw = await feed.fetch_candles(session, coin, "1m", 30)
        closed_1m_map[coin] = get_closed_candles(c1m_raw, "1m")
        cached = last_scan_cache.get(coin) or {}
        trend_ctx_map[coin] = cached.get("trend_ctx") or {}
        fresh_map[coin] = cached.get("freshness") or {"fresh": True}

    changed = False
    tp1_pct_int = int(round(TP1_CLOSE_PCT * 100))

    if has_pending:
        p_events = paper.check_pending_orders(
            prices=prices,
            closed_1m_by_coin=closed_1m_map,
            trend_ctx_by_coin=trend_ctx_map,
            freshness_by_coin=fresh_map,
        )
        if p_events:
            changed = True
            for ev in p_events:
                if ev["type"] in ("LIMIT_FILLED", "LIMIT_PARTIAL_FILLED"):
                    t = ev["trade"]
                    strat_tag = "+".join(t.get("merged_strategies", [t["strategy"]]))
                    tag_fill = "PARTIAL FILL (50%)" if ev["partial"] else "MAKER LIMIT FILLED"
                    msg = (
                        f"✅ <b>{tag_fill}: {t['coin']}/USDT {t['side']} ({t['leverage']}x)</b>\n"
                        f"⚙️ <b>Engine:</b> {strat_tag} ({t['classification']})\n\n"
                        f"📍 <b>Fill Price:</b> <code>{fmt_price(t['entry'])}</code> (Maker 0.02%)\n"
                        f"🛡 <b>Structural SL:</b> <code>{fmt_price(t['stop_loss'])}</code>\n"
                        f"🚀 <b>+{TP1_R_MULTIPLE:.1f}R Runner Lock:</b> <code>{fmt_price(t['tp1'])}</code> ({tp1_pct_int}% + Cost-Adj BE)\n"
                        f"💼 <b>Margin:</b> ${t['margin']} | Notional: ${t['notional']} | Qty: {t['filled_qty']}"
                    )
                    kb = {"inline_keyboard": [[{"text": "⚡ Live P&L", "callback_data": "wallet:open"}, {"text": "🏠 Menu", "callback_data": "menu:home"}]]}
                    await tg_send_text(session, msg, ALLOWED_CHAT_IDS, reply_markup=kb)

                elif ev["type"] == "LIMIT_CANCELLED":
                    o = ev["order"]
                    msg = (
                        f"🚫 <b>LIMIT CANCELLED — {o['coin']} {o['side']} ({o['strategy']})</b>\n"
                        f"📌 Limit: <code>{fmt_price(o['limit_price'])}</code>\n"
                        f"💬 <b>Reason:</b> {ev['reason']}"
                    )
                    await tg_send_text(session, msg, ALLOWED_CHAT_IDS)

    if paper.state["open_trades"]:
        events = paper.update_positions(
            prices=prices,
            trend_ctx_by_coin=trend_ctx_map,
            funding_by_coin=funding_map,
        )
        if events:
            changed = True
            for ev in events:
                t = ev["trade"]
                pnl = ev["pnl"]
                reason = ev["reason"]
                is_profit = pnl >= 0
                target_chats = PROFIT_CHAT_IDS if is_profit else LOSS_CHAT_IDS
                await tg_send_tune(session, "profit" if is_profit else "loss", "Profit Chime" if is_profit else "SL Alert", target_chats)

                card_png = render_pnl_card(t, paper.state["balance"], reason, pnl)
                emoji = "🟢" if is_profit else "🔴"
                caption = (
                    f"{emoji} <b>[{t.get('strategy', 'SMC')}] {t['coin']} {t['side']} ({t['leverage']}x) — {reason}</b>\n\n"
                    f"💰 <b>Net Result:</b> {fmt_pnl(pnl)} ({t.get('net_r_multiple', 0):+.2f}R)\n"
                    f"📊 <b>MFE / MAE:</b> +{t.get('mfe_r', 0):.2f}R / {t.get('mae_r', 0):.2f}R\n"
                    f"🏦 <b>Paper Wallet:</b> ${paper.state['balance']:,.2f}\n"
                    f"🧾 <b>Fees/Slip/Fund:</b> -${t.get('fees_paid', 0):.2f} / -${t.get('slippage_paid', 0):.2f} / {fmt_pnl(t.get('funding_paid', 0))}"
                )

                if ev["type"] == "CLOSED":
                    lesson = await generate_postmortem_lesson(session, t, reason)
                    paper.state["lessons"].append(lesson)
                    paper.state["lessons"] = paper.state["lessons"][-25:]
                    caption += f"\n\n🧠 <b>Postmortem Lesson:</b>\n{lesson}"
                    await paper.sync_journal_row(session, t)

                kb = {"inline_keyboard": [[{"text": "💼 Wallet & Stats", "callback_data": "menu:wallet"}, {"text": "🏠 Menu", "callback_data": "menu:home"}]]}
                await tg_send_photo(session, card_png, caption, target_chats, reply_markup=kb)

    if changed:
        await paper.save(session)


async def run_full_scan(session: aiohttp.ClientSession, execute_trades: bool = True) -> str:
    can_trade_now = execute_trades and auto_scan_enabled and PAPER_TRADING_ONLY and (not feed.is_danger_window())

    snapshot = await feed.fetch_market_snapshot(session)
    whales = await feed.fetch_whale_bias(session)

    # Synchronized multi-timeframe closed-candle bundle for BTC (4H/1H/15m/5m/1m + live spread)
    btc_bundle = await feed.fetch_mtf_bundle(session, "BTC")
    btc_fresh = validate_data_freshness(btc_bundle["candles"], btc_bundle["spread"])
    closed = btc_fresh["closed_candles"]

    btc_q = analyze_coin("BTC", btc_bundle["candles"]["1h"], btc_bundle["candles"]["4h"], snapshot["BTC"], whales["BTC"], "MIXED")
    btc_tv = await fetch_tv_consensus(session, "BTC", PRIMARY_TF)

    if btc_fresh["fresh"]:
        trend_ctx = evaluate_common_trend_and_regime(
            closed["4h"], closed["1h"], closed["15m"], btc_bundle["spread"], coin="BTC"
        )
        smc_res = run_smc_engine("BTC", closed["4h"], closed["1h"], closed["15m"], trend_ctx, btc_fresh["status"])
        trap_amd_res = run_trap_and_amd_engines(
            "BTC", closed["1h"], closed["15m"], closed["5m"], trend_ctx, whales["BTC"], btc_fresh["status"]
        )
        fib_res = run_fib_engine(
            "BTC", closed["1h"], closed["15m"], closed["5m"], trend_ctx, smc_res["active_obs"], btc_fresh["status"]
        )

        raw_setups = list(smc_res["setups"]) + list(trap_amd_res["setups"]) + list(fib_res["setups"])
        merged_setups = classify_and_merge_setups(raw_setups, amd_confluence_only=AMD_CONFLUENCE_ONLY)
    else:
        trend_ctx = {
            "market_regime": "DATA_STALE",
            "vol_regime": "UNAVAILABLE",
            "ema_1h_trend": btc_q["ema_1h_trend"],
            "ema_4h_trend": btc_q["ema_4h_trend"],
            "aligned_bias": btc_q["aligned_bias"],
            "ema42_slope_pct": 0.0,
            "advisory_notes": [],
            "atr_1h": btc_q["atr_1h"],
            "atr_1h_pct": 0.0,
            "rsi_1h": btc_q["rsi_1h"],
            "adx_1h": btc_q["adx_1h"],
            "spread_bps": btc_bundle["spread"]["spread_bps"],
            "allow_long": False,
            "allow_short": False,
            "block_reasons_long": btc_fresh["issues"],
            "block_reasons_short": btc_fresh["issues"],
            "last_1h_close": btc_q["price"],
            "last_1h_close_ts": 0,
        }
        smc_res = {"summary_text": f"STALE ({','.join(btc_fresh['issues'][:2])})", "active_obs": [], "setups": []}
        trap_amd_res = {"trap": {"summary_text": "STALE"}, "amd": {"summary_text": "STALE"}, "setups": []}
        fib_res = {"summary_text": "STALE", "setups": []}
        merged_setups = []

    last_scan_cache["BTC"] = {
        "quant": btc_q,
        "tv": btc_tv,
        "spread": btc_bundle["spread"],
        "freshness": btc_fresh,
        "trend_ctx": trend_ctx,
        "engines": {
            "smc": smc_res,
            "trap": trap_amd_res["trap"],
            "amd": trap_amd_res["amd"],
            "fib": fib_res,
        },
        "merged_setups": merged_setups,
        "atr_1h": trend_ctx["atr_1h"],
    }

    # --- AUTONOMOUS PAPER EXECUTION PIPELINE (C2 TOP DEDUPLICATED CANDIDATE) ---
    if can_trade_now and btc_fresh["fresh"] and merged_setups:
        tp1_pct_int = int(round(TP1_CLOSE_PCT * 100))
        for cand in merged_setups:
            if paper.has_seen_setup(cand["setup_id"], cand.get("event_key")):
                continue

            risk_plan = paper.validate_and_size_setup(cand, btc_bundle["spread"])
            if not risk_plan["approved"]:
                a_row = paper.log_audit(
                    setup_id=cand["setup_id"],
                    strategy=cand["strategy"],
                    market_regime=trend_ctx["market_regime"],
                    direction=cand["direction"],
                    timeframe=cand["timeframe"],
                    setup_score=cand["setup_score"],
                    deterministic_status=f"RISK_REJECTED:{risk_plan['reason']}",
                    data_freshness=btc_fresh["status"],
                    details={"entry": cand["entry_price"], "sl": cand["stop_loss"]},
                )
                await paper.sync_audit_row(session, a_row)
                await paper.save(session)
                continue

            ai_review = await review_v62_setup(
                session=session,
                setup=cand,
                trend_ctx=trend_ctx,
                whale_bias=whales["BTC"],
                tv_data=btc_tv,
                spread_info=btc_bundle["spread"],
                strategy_perf=paper.get_strategy_stats(),
                past_lessons=paper.state["lessons"],
                risk_preview=risk_plan,
                data_freshness=btc_fresh,
            )

            approved_by_ai = (
                ai_review.get("decision") == "APPROVE"
                and int(ai_review.get("score", 0)) >= AI_MIN_APPROVAL_SCORE
            )

            a_row = paper.log_audit(
                setup_id=cand["setup_id"],
                strategy=cand["strategy"],
                market_regime=trend_ctx["market_regime"],
                direction=cand["direction"],
                timeframe=cand["timeframe"],
                setup_score=cand["setup_score"],
                deterministic_status="PASSED",
                ai_decision=ai_review.get("decision"),
                ai_score=ai_review.get("score"),
                data_freshness=btc_fresh["status"],
                details={
                    "merged_strategies": cand["merged_strategies"],
                    "classification": cand["classification"],
                    "risk_flags": ai_review.get("risk_flags", []),
                    "entry": cand["entry_price"],
                    "sl": cand["stop_loss"],
                },
            )
            await paper.sync_audit_row(session, a_row)

            if not approved_by_ai:
                paper.mark_setup_seen(cand["setup_id"], cand.get("event_key"))
                await paper.save(session)
                continue

            order = paper.arm_limit_order(
                setup=cand,
                risk_plan=risk_plan,
                ai_review=ai_review,
                market_regime=trend_ctx["market_regime"],
                data_quality_status=btc_fresh["status"],
            )
            await paper.save(session)

            chart_png = render_trade_chart(
                "BTC",
                btc_bundle["candles"]["1h"],
                btc_tv,
                quant=btc_q,
                timeframe=PRIMARY_TF,
                smc_obs=smc_res["active_obs"],
                setup=_build_chart_setup_overlay(cand),
            )
            strat_tag = "+".join(order["merged_strategies"])
            dir_emoji = "🎯 BUY LIMIT ARMED" if order["side"] == "LONG" else "🎯 SELL LIMIT ARMED"
            tp2_line = (
                f"🎯 <b>Struct Target:</b> <code>{fmt_price(order['approved_tp2'])}</code> ({order['approved_tp2_label']})\n"
                if order["approved_tp2"] > 0
                else ""
            )
            caption = (
                f"<b>{dir_emoji} (PAPER {int(TRADE_LEVERAGE)}x • v6.3 C2): BTC/USDT</b>\n"
                f"⚙️ <b>Engine:</b> {strat_tag} | <b>Tier:</b> {order['classification']} ({order['strategy_score']}/5)\n"
                f"🧠 <b>AI Council:</b> APPROVE ({order['ai_score']}/100) | <b>Regime:</b> {trend_ctx['market_regime']}\n\n"
                f"📌 <b>Maker Limit:</b> <code>{fmt_price(order['limit_price'])}</code> (Spread {btc_bundle['spread']['spread_bps']}bps)\n"
                f"🛡 <b>Struct SL:</b>   <code>{fmt_price(order['stop_loss'])}</code> ({risk_plan['sl_dist_pct']}% | Liq {risk_plan['liq_dist_pct']}%)\n"
                f"🚀 <b>+{TP1_R_MULTIPLE:.1f}R Lock:</b>  <code>{fmt_price(order['tp1_target'])}</code> ({tp1_pct_int}% + Cost-Adj BE)\n"
                f"{tp2_line}"
                f"💼 <b>Risk:</b> 0.50% (${risk_plan['risk_usd']}) | Daily Budget: {risk_plan['projected_daily_risk_pct']*100:.2f}%/3.00%\n\n"
                f"💬 <b>Council Audit:</b>\n{order['summary']}"
            )
            kb = {
                "inline_keyboard": [
                    [{"text": "⚡ Live & Limits", "callback_data": "wallet:open"}, {"text": "💼 Wallet", "callback_data": "menu:wallet"}],
                    [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
                ]
            }
            await tg_send_photo(session, chart_png, caption, ALLOWED_CHAT_IDS, reply_markup=kb)
            break

    dr = paper.get_daily_risk_status()
    align_icon = "🟢" if trend_ctx["aligned_bias"] == "BULLISH" else "🔴" if trend_ctx["aligned_bias"] == "BEARISH" else "⚪"
    w = whales["BTC"]
    t1h_pct = w.get("taker_1h_buy_pct")
    oi_1h = w.get("oi_1h_delta_pct")
    flow_tag = f"{w['net_bias']}" + (f" ({t1h_pct}% 1H" if t1h_pct is not None else "") + (f", OI {oi_1h:+.1f}%)" if (t1h_pct is not None and oi_1h is not None) else (")" if t1h_pct is not None else ""))

    if trend_ctx["allow_long"]:
        gate_txt = "🟢 LONG GATE OPEN"
    elif trend_ctx["allow_short"]:
        gate_txt = "🔴 SHORT GATE OPEN"
    else:
        reasons = trend_ctx["block_reasons_long"] if trend_ctx["aligned_bias"] == "BULLISH" else trend_ctx["block_reasons_short"]
        gate_txt = f"🛡 FILTERED ({', '.join(reasons[:2])})"

    adv_notes = trend_ctx.get("advisory_notes") or []
    adv_line = f"   ℹ️ <b>Advisory:</b> {', '.join(adv_notes)}\n" if adv_notes else ""

    eth_px = snapshot.get("ETH", {}).get("price", 0.0)
    lines = [
        "📊 <b>TRADESWIM v6.3 — C2 INSTITUTIONAL BTC RADAR</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🟠 <b>BTC/USDT</b>  <code>{fmt_price(btc_q['price'])}</code>  |  Spread: <b>{btc_bundle['spread']['spread_bps']} bps</b>",
        f"   {align_icon} 1H(42/419): <b>{trend_ctx['ema_1h_trend']}</b> • 4H(11/102): <b>{trend_ctx['ema_4h_trend']}</b> • Slope: <b>{trend_ctx['ema42_slope_pct']:+.3f}%</b>",
        f"   🧭 Regime: <b>{trend_ctx['market_regime']}</b> • Vol: <b>{trend_ctx['vol_regime']}</b> • ADX: {trend_ctx['adx_1h']}",
        f"   🚦 Common Gate: <b>{gate_txt}</b>",
        adv_line.rstrip("\n") if adv_line else None,
        f"   1️⃣ <b>SMC (4H→1H):</b> {smc_res['summary_text']}",
        f"   2️⃣ <b>HTF TRAP (1H):</b> {trap_amd_res['trap']['summary_text']}",
        f"   3️⃣ <b>HTF FIB (1H):</b> {fib_res['summary_text']}",
        f"   ✨ <b>AMD Booster:</b> {trap_amd_res['amd']['summary_text']}",
        f"   🐋 <b>1H Flow:</b> {flow_tag} • 📺 TV: <b>{btc_tv['rating']}</b> • Feed: <b>{btc_fresh['status']}</b>",
        f"🔷 <b>ETH</b>  <code>{fmt_price(eth_px)}</code>  —  <b>{_eth_status_badge()}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🛡 Daily Risk: <b>{dr['used_pct']:.2f}% / {dr['max_daily_pct']:.2f}%</b>  •  Exit B ({int(round(TP1_CLOSE_PCT*100))}%@{TP1_R_MULTIPLE:.1f}R)",
        f"🕒 Updated: {datetime.now(timezone.utc).strftime('%H:%M UTC')}",
    ]
    return "\n".join(x for x in lines if x is not None)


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
        await tg_answer_cb(session, cb_id, "🔒 Private bot.")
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

    elif data == "wallet:strats":
        txt, kb = strategy_stats_view()
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data == "menu:controls":
        txt, kb = controls_menu_view()
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data == "ctrl:audit":
        logs = paper.state.get("audit_log", [])[-8:]
        if not logs:
            body = "Abhi koi audit entry record nahi hui hai."
        else:
            body = "\n".join(
                f"• <b>{x['strategy']} {x['direction']}</b> ({x['setup_score']}/5) | Det: <code>{x['deterministic_status']}</code> | AI: <b>{x.get('ai_decision') or '-'}</b> ({x.get('ai_score') if x.get('ai_score') is not None else '-'})"
                for x in reversed(logs)
            )
        kb = {"inline_keyboard": [[{"text": "🔙 Controls", "callback_data": "menu:controls"}, {"text": "🏠 Menu", "callback_data": "menu:home"}]]}
        await tg_show_panel(session, chat_id, msg, f"📋 <b>RECENT DECISION AUDIT LOG</b>\n\n{body}", kb)

    elif data == "menu:radar":
        panel = await tg_show_panel(session, chat_id, msg, "🔍 <b>Scanning C2 Institutional Engines (SMC • HTF TRAP • HTF FIB + AMD Boost)...</b>")
        target_id = panel.get("result", {}).get("message_id") or msg_id
        radar_txt = await run_full_scan(session, execute_trades=False)
        kb = {
            "inline_keyboard": [
                [{"text": "📈 Charts & AI", "callback_data": "menu:coins"}, {"text": "🔄 Refresh Radar", "callback_data": "menu:radar"}],
                [{"text": "🏠 Main Menu", "callback_data": "menu:home"}],
            ]
        }
        await tg_edit_text(session, chat_id, target_id, radar_txt, kb)

    elif data == "menu:whales":
        panel = await tg_show_panel(session, chat_id, msg, "🐋 <b>Loading 1H Futures Taker &amp; OI Flow...</b>")
        target_id = panel.get("result", {}).get("message_id") or msg_id
        whales = await feed.fetch_whale_bias(session)
        kb = {"inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "menu:whales"}, {"text": "🏠 Menu", "callback_data": "menu:home"}]]}
        await tg_edit_text(session, chat_id, target_id, build_whales_text(whales), kb)

    elif data.startswith("coin:"):
        coin = data.split(":")[1]
        txt, kb = single_coin_menu_view(coin)
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data.startswith("chart:"):
        _, coin, tf = data.split(":")
        loading = await tg_send_text(session, f"📊 Building <b>{coin} ({tf.upper()})</b> HD chart...", chat_id)
        loading_id = loading.get("result", {}).get("message_id")

        tf_low = tf.lower()
        lim = PRIMARY_CANDLE_LIMIT if tf_low == "1h" else (TREND_CANDLE_LIMIT if tf_low == "4h" else LTF_CANDLE_LIMIT)
        candles = await feed.fetch_candles(session, coin, tf_low, lim)
        tv = await fetch_tv_consensus(session, coin, tf_low)

        cached = last_scan_cache.get(coin) or {}
        q = cached.get("quant")
        smc_obs = ((cached.get("engines") or {}).get("smc") or {}).get("active_obs", [])
        active_limit = next((o for o in paper.state.get("pending_orders", []) if o["coin"] == coin), None)
        png = render_trade_chart(
            coin, candles, tv, quant=q, timeframe=tf_low, smc_obs=smc_obs, setup=_build_chart_setup_overlay(active_limit)
        )
        kb = {
            "inline_keyboard": [
                [
                    {"text": "📊 1H", "callback_data": f"chart:{coin}:1h"},
                    {"text": "📊 4H", "callback_data": f"chart:{coin}:4h"},
                    {"text": "📊 15m", "callback_data": f"chart:{coin}:15m"},
                    {"text": "📊 5m", "callback_data": f"chart:{coin}:5m"},
                ],
                [{"text": "🧠 Ask AI", "callback_data": f"askai:{coin}"}, {"text": "🏠 Menu", "callback_data": "menu:home"}],
            ]
        }
        await tg_send_photo(
            session,
            png,
            f"📊 <b>{coin}/USDT ({tf.upper()}) — v6.3 C2 Institutional View</b>\n💵 Price: <code>{fmt_price(candles[-1]['c'])}</code> | 📺 TV: <b>{tv['rating']}</b>",
            chat_id,
            reply_markup=kb,
        )
        await tg_delete_msg(session, chat_id, loading_id)

    elif data.startswith("askai:"):
        coin = data.split(":")[1]
        panel = await tg_show_panel(session, chat_id, msg, f"🧠 <b>AI Council v6.3 analyzing {coin}/USDT across C2 engines...</b>")
        target_msg_id = panel.get("result", {}).get("message_id") or msg_id
        try:
            if coin == "BTC":
                await run_full_scan(session, execute_trades=False)
                cached = last_scan_cache["BTC"]
                q, tv = cached["quant"], cached["tv"]
                eng = cached["engines"]
                ms = {k: v.get("summary_text") for k, v in eng.items()}
            else:
                snapshot = await feed.fetch_market_snapshot(session)
                whales = await feed.fetch_whale_bias(session)
                c1h = await feed.fetch_candles(session, coin, PRIMARY_TF, PRIMARY_CANDLE_LIMIT)
                c4h = await feed.fetch_candles(session, coin, TREND_TF, TREND_CANDLE_LIMIT)
                tv = await fetch_tv_consensus(session, coin, PRIMARY_TF)
                q = analyze_coin(coin, c1h, c4h, snapshot[coin], whales[coin], "MIXED")
                ms = {"status": "ETH Sleep Mode advisory"}

            plan = await run_ai_council(session, q, tv, paper.state["lessons"], paper.state["balance"], multi_summary=ms)
            dec = plan.get("decision", "SKIP")
            badge = "🚀 LONG" if dec == "LONG" else "📉 SHORT" if dec == "SHORT" else "⏳ WAIT / SKIP"
            txt = (
                f"🧠 <b>AI COUNCIL v6.3 — {coin}/USDT</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"📌 <b>Advice:</b> {badge} (Score: {plan.get('score', 0)}/100)\n"
                f"💵 <b>Price:</b> {fmt_price(q['price'])} | 📺 TV(1H): <b>{tv['rating']}</b>\n"
                f"💬 <b>Reason:</b>\n{plan.get('simple_summary', 'Market unclear.')}"
            )
        except Exception as e:
            txt = f"⚠️ <b>AI Error:</b> {safe_err_text(e)}"

        kb = {"inline_keyboard": [[{"text": f"📊 {coin} 1H Chart", "callback_data": f"chart:{coin}:1h"}, {"text": "🏠 Menu", "callback_data": "menu:home"}]]}
        await tg_edit_text(session, chat_id, target_msg_id, txt, kb)

    elif data == "wallet:open":
        prices = await fetch_live_prices_safe(session) if (paper.state["open_trades"] or paper.state.get("pending_orders")) else {}
        live_data = paper.compute_live_positions(prices)
        txt, kb = build_live_trades_view(live_data)
        await tg_show_panel(session, chat_id, msg, txt, kb)

    elif data == "ctrl:cancel_limits":
        cnt = len(paper.state.get("pending_orders", []))
        for o in paper.state.get("pending_orders", []):
            unfilled = max(0.0, 1.0 - (float(o.get("filled_notional", 0.0)) / max(float(o["planned_notional"]), 1e-9)))
            paper.state["daily_planned_risk_used_usd"] = round(
                max(0.0, float(paper.state.get("daily_planned_risk_used_usd", 0.0)) - float(o["planned_risk_usd"]) * unfilled), 4
            )
        paper.state["pending_orders"] = []
        await paper.save(session)
        prices = await fetch_live_prices_safe(session) if paper.state["open_trades"] else {}
        txt, kb = build_live_trades_view(paper.compute_live_positions(prices))
        await tg_show_panel(session, chat_id, msg, f"✅ <b>{cnt} Pending Limit(s) cancelled.</b>\n\n" + txt, kb)

    elif data == "wallet:history":
        closed = paper.state["closed_trades"][-8:]
        body = (
            "\n".join(
                f"{'🟢' if t['realized_pnl'] >= 0 else '🔴'} <b>[{t.get('strategy', 'SMC')}] {t['coin']} {t['side']}</b>: "
                f"{fmt_pnl(t['realized_pnl'])} ({t.get('net_r_multiple', 0):+.2f}R)"
                for t in reversed(closed)
            )
            if closed
            else "Abhi tak koi paper trade close nahi hua hai."
        )
        kb = {"inline_keyboard": [[{"text": "🔙 Wallet", "callback_data": "menu:wallet"}, {"text": "🏠 Menu", "callback_data": "menu:home"}]]}
        await tg_show_panel(session, chat_id, msg, f"📜 <b>RECENT CLOSED PAPER TRADES</b>\n\n{body}", kb)

    elif data == "wallet:journal":
        lessons = paper.state["lessons"][-10:]
        body = "\n".join(f"• {l}" for l in reversed(lessons)) if lessons else "No postmortem lessons yet."
        kb = {"inline_keyboard": [[{"text": "🔙 Wallet", "callback_data": "menu:wallet"}, {"text": "🏠 Menu", "callback_data": "menu:home"}]]}
        await tg_show_panel(session, chat_id, msg, f"🧠 <b>LEARNING JOURNAL ({len(paper.state['lessons'])})</b>\n\n{body}", kb)

    elif data == "test:profit":
        await tg_send_tune(session, "profit", "Profit Tune", chat_id)
    elif data == "test:loss":
        await tg_send_tune(session, "loss", "Loss Tune", chat_id)
    elif data == "test:error":
        await tg_send_tune(session, "error", "Error Tune", chat_id)
    elif data == "ctrl:test_cloud":
        await paper.save(session)
        txt, kb = controls_menu_view()
        await tg_show_panel(session, chat_id, msg, txt, kb)
    elif data == "ctrl:toggle_eth":
        paper.state["eth_enabled"] = not paper.is_eth_enabled()
        await paper.save(session)
        txt, kb = controls_menu_view()
        await tg_show_panel(session, chat_id, msg, txt, kb)
    elif data == "ctrl:toggle_auto":
        auto_scan_enabled = not auto_scan_enabled
        txt, kb = controls_menu_view()
        await tg_show_panel(session, chat_id, msg, txt, kb)
    elif data == "ctrl:reset_ask":
        kb = {"inline_keyboard": [[{"text": "✅ Yes, Reset $1,000 Paper Wallet", "callback_data": "ctrl:reset_confirm"}, {"text": "❌ Cancel", "callback_data": "menu:controls"}]]}
        await tg_show_panel(session, chat_id, msg, "⚠️ <b>Reset $1,000 Paper Wallet?</b>\nOpen trades, pending limits, daily ledger, and history reset ho jayenge (Learning Journal safe rahega).", kb)
    elif data == "ctrl:reset_confirm":
        paper.state["balance"] = STARTING_CAPITAL
        paper.state["peak_balance"] = STARTING_CAPITAL
        paper.state["daily_start_balance"] = STARTING_CAPITAL
        paper.state["daily_planned_risk_used_usd"] = 0.0
        paper.state["daily_realized_pnl_usd"] = 0.0
        paper.state["consecutive_losses"] = 0
        paper.state["total_fees_paid"] = 0.0
        paper.state["total_slippage_paid"] = 0.0
        paper.state["total_funding_net"] = 0.0
        paper.state["missed_limit_fills"] = 0
        paper.state["partial_fill_events"] = 0
        paper.state["open_trades"] = []
        paper.state["pending_orders"] = []
        paper.state["used_setup_ids"] = []
        paper.state["used_event_keys"] = []
        paper.state["closed_trades"] = []
        paper.state["risk_breaches"] = []
        await paper.save(session)
        txt, kb = main_menu_view()
        await tg_show_panel(session, chat_id, msg, "✅ <b>Paper Wallet reset to $1,000.00!</b>\n\n" + txt, kb)


async def handle_text_command(session: aiohttp.ClientSession, msg: dict):
    text = (msg.get("text") or "").strip()
    chat_id = str(msg.get("chat", {}).get("id", ""))
    if not text or not chat_id:
        return
    if not _is_authorized(chat_id):
        await tg_send_text(session, f"🔒 Private Tradeswim v6.3 Bot. Your Chat ID: <code>{chat_id}</code>", chat_id)
        return

    cmd = text.split()[0].lower()
    if cmd in ("/start", "/help", "/menu"):
        txt, kb = main_menu_view()
        await tg_send_text(session, txt, chat_id, kb)
    elif cmd in ("/live", "/trades"):
        prices = await fetch_live_prices_safe(session) if (paper.state["open_trades"] or paper.state.get("pending_orders")) else {}
        txt, kb = build_live_trades_view(paper.compute_live_positions(prices))
        await tg_send_text(session, txt, chat_id, kb)
    elif cmd in ("/wallet", "/status"):
        live_data = None
        if paper.state["open_trades"] or paper.state.get("pending_orders"):
            live_data = paper.compute_live_positions(await fetch_live_prices_safe(session))
        txt, kb = wallet_menu_view(live_data)
        await tg_send_text(session, txt, chat_id, kb)
    elif cmd == "/scan":
        loading = await tg_send_text(session, "🔍 Running C2 Institutional BTC Radar...", chat_id)
        radar_txt = await run_full_scan(session, execute_trades=False)
        kb = {"inline_keyboard": [[{"text": "📈 Charts & AI", "callback_data": "menu:coins"}, {"text": "🏠 Menu", "callback_data": "menu:home"}]]}
        await tg_send_text(session, radar_txt, chat_id, kb)
        await tg_delete_msg(session, chat_id, loading.get("result", {}).get("message_id"))
    elif cmd == "/whales":
        whales = await feed.fetch_whale_bias(session)
        kb = {"inline_keyboard": [[{"text": "🔄 Refresh", "callback_data": "menu:whales"}, {"text": "🏠 Menu", "callback_data": "menu:home"}]]}
        await tg_send_text(session, build_whales_text(whales), chat_id, kb)
    else:
        txt, kb = main_menu_view()
        await tg_send_text(session, txt, chat_id, kb)


# ================= CONCURRENT EVENT LOOPS & HEALTH SERVER =================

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
            if tick % 10 == 0:  # Every 5 minutes (10 x 30s)
                await run_full_scan(session, execute_trades=True)
            await monitor_open_and_pending(session)
        except Exception as e:
            await notify_error(session, "Market Scanner / v6.3 C2 Engine", e)
        tick += 1
        await asyncio.sleep(30)


async def health_handler(request):
    s = paper.get_stats()
    return web.json_response(
        {
            "status": "alive",
            "version": BOT_VERSION,
            "paper_trading_only": PAPER_TRADING_ONLY,
            "live_trading_enabled": LIVE_TRADING_ENABLED,
            "primary_engines": ["SMC", "TRAP", "FIB"],
            "amd_mode": "CONFLUENCE_ONLY" if AMD_CONFLUENCE_ONLY else "STANDALONE",
            "exit_mode": f"EXIT_B_{int(round(TP1_CLOSE_PCT*100))}pct_at_{TP1_R_MULTIPLE}R_1H_TRAIL",
            "cloud_sync": paper.cloud_connected,
            "wallet_usd": s["balance"],
            "daily_risk_used_pct": s["daily_risk"]["used_pct"],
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
    print(f"[Server] Tradeswim {BOT_VERSION} running on port {PORT} (PAPER ONLY)", flush=True)

    async with aiohttp.ClientSession() as session:
        await paper.load(session)
        await register_bot_commands(session)
        txt, kb = main_menu_view()
        await tg_send_text(
            session,
            f"🟢 <b>Tradeswim v6.3 (C2 Winner • Exit B {int(round(TP1_CLOSE_PCT*100))}%@{TP1_R_MULTIPLE:.1f}R • PAPER ONLY) Online!</b>\n\n" + txt,
            ALLOWED_CHAT_IDS,
            reply_markup=kb,
        )
        await asyncio.gather(
            telegram_ui_loop(session),
            market_scanner_loop(session),
        )


if __name__ == "__main__":
    asyncio.run(start_server())
