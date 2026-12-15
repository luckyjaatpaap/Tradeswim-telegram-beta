import io
import math
import struct
import wave
import aiohttp
from PIL import Image, ImageDraw, ImageFont
from config import TV_SCAN_URL, EMA_FAST, EMA_SLOW
from quant_engine import calc_ema, calc_rsi


def fmt_price(price) -> str:
    """Har coin ke liye exact clean price (zero scientific notation)."""
    if price is None:
        return "$0.00"
    p = float(price)
    ap = abs(p)
    if ap >= 10:
        return f"${p:,.2f}"
    elif ap >= 0.01:
        return f"${p:,.4f}"
    else:
        return f"${p:,.6f}"


def fmt_pnl(val: float) -> str:
    """Clean +$15.63 ya -$11.70 format (kabhi $-11.70 nahi aayega)."""
    v = float(val or 0.0)
    return f"+${v:,.2f}" if v >= 0 else f"-${abs(v):,.2f}"


def _get_font(size: int):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "arial.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


async def fetch_tv_consensus(
    session: aiohttp.ClientSession, coin: str, timeframe: str = "15m"
) -> dict:
    """TradingView ka exact timeframe Technical Rating laata hai."""
    tf_suffix = {
        "5m": "|5",
        "15m": "|15",
        "1h": "|60",
        "4h": "|240",
        "1d": "",
    }.get(timeframe, "|15")

    payload = {
        "symbols": {"tickers": [f"BINANCE:{coin}USDT"], "query": {"types": []}},
        "columns": [
            f"Recommend.All{tf_suffix}",
            f"Recommend.MA{tf_suffix}",
            f"Recommend.Other{tf_suffix}",
            f"RSI{tf_suffix}",
        ],
    }
    try:
        async with session.post(TV_SCAN_URL, json=payload, timeout=10) as resp:
            if resp.status != 200:
                return {"rating": "NEUTRAL", "score": 0.0, "ma": 0.0, "osc": 0.0}
            data = await resp.json()
            rows = data.get("data", [])
            if not rows:
                return {"rating": "NEUTRAL", "score": 0.0, "ma": 0.0, "osc": 0.0}

            vals = rows[0]["d"]
            score = float(vals[0] or 0.0)
            if score >= 0.5:
                label = "STRONG BUY"
            elif score >= 0.1:
                label = "BUY"
            elif score <= -0.5:
                label = "STRONG SELL"
            elif score <= -0.1:
                label = "SELL"
            else:
                label = "NEUTRAL"

            return {
                "rating": label,
                "score": round(score, 2),
                "ma": round(float(vals[1] or 0.0), 2),
                "osc": round(float(vals[2] or 0.0), 2),
                "tv_rsi": round(float(vals[3] or 50.0), 1),
            }
    except Exception:
        return {"rating": "UNAVAILABLE", "score": 0.0, "ma": 0.0, "osc": 0.0}


def render_trade_chart(
    coin: str,
    candles: list,
    tv_data: dict,
    signal: dict = None,
    quant: dict = None,
    timeframe: str = "15m",
) -> bytes:
    """HD TradingView Dark Chart + Volume + Fast/Slow EMA + Zero-Overlap Right Axis."""
    W, H = 1200, 720
    img = Image.new("RGB", (W, H), "#131722")
    draw = ImageDraw.Draw(img)

    f_title = _get_font(28)
    f_badge = _get_font(20)
    f_sub = _get_font(18)
    f_axis = _get_font(17)
    f_tag = _get_font(16)

    view = candles[-60:]
    closes_all = [c["c"] for c in candles]
    ema_fast_all = calc_ema(closes_all, EMA_FAST)
    ema_slow_all = calc_ema(closes_all, EMA_SLOW)
    live_rsi = quant["rsi_15m"] if quant else calc_rsi(closes_all, 14)

    highs = [c["h"] for c in view]
    lows = [c["l"] for c in view]
    if signal:
        for k in ("entry", "stop_loss", "tp1", "tp2", "tp3"):
            if signal.get(k):
                highs.append(float(signal[k]))
                lows.append(float(signal[k]))

    p_max = max(highs)
    p_min = min(lows)
    pad = (p_max - p_min) * 0.10 or (p_max * 0.01)
    p_max += pad
    p_min -= pad

    left, top, right, price_bottom = 28, 108, 1020, 560
    vol_top, vol_bottom = 572, 665
    chart_w = right - left
    chart_h = price_bottom - top

    def py(price: float) -> int:
        return int(top + (p_max - price) / (p_max - p_min) * chart_h)

    last_px = view[-1]["c"]
    cur_y = py(last_px)

    pill_ys = [cur_y]
    if signal:
        for k in ("entry", "stop_loss", "tp1", "tp2", "tp3"):
            if signal.get(k):
                pill_ys.append(py(float(signal[k])))

    for i in range(6):
        y = top + int(chart_h * i / 5)
        draw.line([(left, y), (right, y)], fill="#1e222d", width=1)
        if not any(abs(y - py_val) < 26 for py_val in pill_ys):
            p_val = p_max - (p_max - p_min) * i / 5
            draw.text((right + 12, y - 10), fmt_price(p_val), fill="#9598a1", font=f_axis)

    draw.line([(right, top), (right, vol_bottom)], fill="#2a2e39", width=2)
    draw.line([(left, vol_top - 6), (right, vol_top - 6)], fill="#1e222d", width=1)

    draw.rectangle([(0, 0), (W, 92)], fill="#1b202e")
    side_txt = signal["decision"] if signal else "LIVE SCAN"
    badge_col = "#26a69a" if side_txt == "LONG" else "#ef5350" if side_txt == "SHORT" else "#2962ff"
    draw.rounded_rectangle([(24, 22), (185, 68)], radius=8, fill=badge_col)
    draw.text((42, 33), side_txt, fill="#ffffff", font=f_badge)

    first_px = view[0]["o"]
    pct_chg = ((last_px - first_px) / first_px * 100.0) if first_px else 0.0
    chg_col = "#26a69a" if pct_chg >= 0 else "#ef5350"
    chg_sign = "+" if pct_chg >= 0 else ""

    draw.text((208, 16), f"{coin}/USDT ({timeframe.upper()})   {fmt_price(last_px)}", fill="#ffffff", font=f_title)
    draw.text((885, 22), f"{chg_sign}{pct_chg:.2f}%", fill=chg_col, font=f_title)

    tv_rating = tv_data.get("rating", "NEUTRAL")
    tv_col = "#26a69a" if "BUY" in tv_rating else "#ef5350" if "SELL" in tv_rating else "#d1d4dc"
    draw.text((208, 56), f"TradingView ({timeframe}): ", fill="#9598a1", font=f_sub)
    draw.text((420, 56), tv_rating, fill=tv_col, font=f_sub)
    draw.text((595, 56), f"|  RSI: {live_rsi}  |  ", fill="#9598a1", font=f_sub)
    draw.text((755, 56), f"EMA{EMA_FAST}", fill="#f2c94c", font=f_sub)
    draw.text((840, 56), f"EMA{EMA_SLOW}", fill="#2962ff", font=f_sub)

    max_vol = max((c["v"] for c in view), default=1.0) or 1.0
    step_x = chart_w / len(view)
    candle_w = max(6, int(step_x * 0.64))

    for i, c in enumerate(view):
        cx = int(left + i * step_x + step_x / 2)
        is_up = c["c"] >= c["o"]

        vh = max(2, int((c["v"] / max_vol) * (vol_bottom - vol_top)))
        vcol = "#1b4d47" if is_up else "#522327"
        draw.rectangle(
            [(cx - candle_w // 2, vol_bottom - vh), (cx + candle_w // 2, vol_bottom)],
            fill=vcol,
        )

        col = "#26a69a" if is_up else "#ef5350"
        draw.line([(cx, py(c["h"])), (cx, py(c["l"]))], fill=col, width=2)
        y1, y2 = py(c["o"]), py(c["c"])
        if abs(y2 - y1) < 2:
            y2 = y1 + 2
        draw.rectangle(
            [(cx - candle_w // 2, min(y1, y2)), (cx + candle_w // 2, max(y1, y2))],
            fill=col,
        )

    # Fast EMA (Yellow) & Slow EMA (Blue) right-aligned
    for series_all, col in ((ema_fast_all, "#f2c94c"), (ema_slow_all, "#2962ff")):
        if len(series_all) >= 2:
            n = min(len(series_all), len(view))
            seg = series_all[-n:]
            offset = len(view) - n
            pts = [
                (int(left + (offset + i) * step_x + step_x / 2), py(v))
                for i, v in enumerate(seg)
            ]
            draw.line(pts, fill=col, width=3)

    cur_col = "#26a69a" if view[-1]["c"] >= view[-1]["o"] else "#ef5350"
    for x in range(left, right, 12):
        draw.line([(x, cur_y), (min(x + 6, right), cur_y)], fill=cur_col, width=1)
    if not signal:
        draw.rounded_rectangle([(right + 4, cur_y - 14), (W - 8, cur_y + 14)], radius=5, fill=cur_col)
        draw.text((right + 12, cur_y - 10), fmt_price(last_px), fill="#ffffff", font=f_tag)

    if signal:
        levels = [
            ("ENTRY", signal.get("entry"), "#2962ff"),
            ("SL", signal.get("stop_loss"), "#ef5350"),
            ("TP1", signal.get("tp1"), "#26a69a"),
            ("TP2", signal.get("tp2"), "#00e676"),
            ("TP3", signal.get("tp3"), "#69f0ae"),
        ]
        for lbl, val, col in levels:
            if not val:
                continue
            y = py(float(val))
            for x in range(left, right, 16):
                draw.line([(x, y), (min(x + 9, right), y)], fill=col, width=2)
            draw.rounded_rectangle([(right + 4, y - 14), (W - 8, y + 14)], radius=5, fill=col)
            draw.text((right + 10, y - 10), f"{lbl} {fmt_price(val)}", fill="#0b0e14", font=f_tag)

    draw.text(
        (28, 682),
        "Tradeswim v2 (BTC & ETH)  •  $1,000 Paper Engine  •  Real-Time Market Feed",
        fill="#6b7280",
        font=f_tag,
    )

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_pnl_card(trade: dict, new_balance: float, reason: str, pnl_usd: float) -> bytes:
    """Crisp Profit ya Loss Flex Card (clean +$ / -$ sign)."""
    W, H = 960, 520
    is_profit = pnl_usd >= 0
    bg = "#0d1b16" if is_profit else "#1f1014"
    accent = "#00e676" if is_profit else "#ff5252"
    sub_bg = "#132921" if is_profit else "#2e161c"

    img = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)

    f_huge = _get_font(68)
    f_title = _get_font(28)
    f_med = _get_font(22)
    f_small = _get_font(17)

    draw.rectangle([(0, 0), (W, 12)], fill=accent)

    status_label = "PROFIT BOOKED" if is_profit else "LOSS / STOP HIT"
    draw.rounded_rectangle([(45, 42), (320, 88)], radius=8, fill=accent)
    draw.text((66, 53), status_label, fill="#0b0e14", font=f_med)

    draw.text(
        (345, 48),
        f"{trade['coin']}/USDT  •  {trade['side']} {trade['leverage']}x",
        fill="#ffffff",
        font=f_title,
    )

    margin = max(trade.get("margin", 1.0), 1.0)
    roi_pct = (pnl_usd / margin) * 100
    roi_sign = "+" if roi_pct >= 0 else ""

    draw.text((45, 125), fmt_pnl(pnl_usd), fill=accent, font=f_huge)
    draw.text(
        (45, 212),
        f"ROI on Margin: {roi_sign}{roi_pct:.1f}%   |   {reason}",
        fill="#cfd8dc",
        font=f_med,
    )

    draw.rounded_rectangle([(45, 272), (915, 445)], radius=14, fill=sub_bg)
    cols = [
        ("Entry Price", fmt_price(trade["entry"])),
        ("Exit Price", fmt_price(trade.get("last_exit_price", trade["entry"]))),
        ("Fees + Slippage", f"-${trade.get('fees_paid', 0.0):.2f}"),
        ("Updated Wallet", f"${new_balance:,.2f}"),
    ]
    for idx, (k, v) in enumerate(cols):
        cx = 75 + idx * 212
        draw.text((cx, 308), k, fill="#90a4ae", font=f_small)
        draw.text((cx, 346), v, fill="#ffffff", font=f_med)

    draw.text(
        (45, 472),
        "Tradeswim v2 (BTC & ETH)  •  30-Day Real-Market Paper Challenge",
        fill="#607d8b",
        font=f_small,
    )

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def generate_tone_wav(kind: str) -> bytes:
    """Profit, Loss aur Error ke liye 3 alag audio tunes."""
    sample_rate = 16000
    if kind == "profit":
        notes = [(523.25, 0.14), (659.25, 0.14), (783.99, 0.14), (1046.50, 0.30)]
    elif kind == "loss":
        notes = [(329.63, 0.25), (0, 0.05), (261.63, 0.38)]
    else:
        notes = [(880.0, 0.12), (0, 0.08), (880.0, 0.12), (0, 0.08), (880.0, 0.18)]

    frames = bytearray()
    for freq, dur in notes:
        n_samples = int(sample_rate * dur)
        for i in range(n_samples):
            if freq == 0:
                val = 0
            else:
                env = min(1.0, (n_samples - i) / (sample_rate * 0.03))
                val = int(16000 * env * math.sin(2 * math.pi * freq * i / sample_rate))
            frames.extend(struct.pack("<h", val))

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return buf.getvalue()
