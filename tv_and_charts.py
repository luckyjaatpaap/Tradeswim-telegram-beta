import io
import math
import struct
import wave
import aiohttp
from PIL import Image, ImageDraw, ImageFont
from config import TV_SCAN_URL
from quant_engine import calc_ema


def _get_font(size: int):
    """Render Linux / local OS par clean font load karta hai, bina crash hue."""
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


async def fetch_tv_consensus(session: aiohttp.ClientSession, coin: str) -> dict:
    """TradingView ka official live Technical Rating (Buy/Sell/Neutral) laata hai."""
    payload = {
        "symbols": {"tickers": [f"BINANCE:{coin}USDT"], "query": {"types": []}},
        "columns": [
            "Recommend.All",
            "Recommend.MA",
            "Recommend.Other",
            "RSI",
            "MACD.macd",
            "MACD.signal",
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
) -> bytes:
    """TradingView Dark Theme candlestick chart + EMA20/50 + Entry/SL/TP levels."""
    W, H = 1000, 600
    img = Image.new("RGB", (W, H), "#131722")
    draw = ImageDraw.Draw(img)

    f_title = _get_font(22)
    f_sub = _get_font(15)
    f_small = _get_font(13)

    view = candles[-60:]
    closes_all = [c["c"] for c in candles]
    ema20_all = calc_ema(closes_all, 20)
    ema50_all = calc_ema(closes_all, 50)
    ema20 = ema20_all[-len(view):] if len(ema20_all) >= len(view) else []
    ema50 = ema50_all[-len(view):] if len(ema50_all) >= len(view) else []

    # Price bounds (include SL & TP levels if active trade)
    highs = [c["h"] for c in view]
    lows = [c["l"] for c in view]
    if signal:
        for k in ("entry", "stop_loss", "tp1", "tp2", "tp3"):
            if signal.get(k):
                highs.append(float(signal[k]))
                lows.append(float(signal[k]))

    p_max = max(highs)
    p_min = min(lows)
    pad = (p_max - p_min) * 0.08 or (p_max * 0.01)
    p_max += pad
    p_min -= pad

    left, top, right, bottom = 30, 85, 875, 540
    chart_w = right - left
    chart_h = bottom - top

    def py(price: float) -> int:
        return int(top + (p_max - price) / (p_max - p_min) * chart_h)

    # Background grid & right price axis
    for i in range(6):
        y = top + int(chart_h * i / 5)
        draw.line([(left, y), (right, y)], fill="#1e222d", width=1)
        p_val = p_max - (p_max - p_min) * i / 5
        draw.text((right + 10, y - 7), f"${p_val:,.4g}", fill="#787b86", font=f_small)

    # Header bar
    draw.rectangle([(0, 0), (W, 70)], fill="#1b202e")
    side_txt = signal["decision"] if signal else "LIVE SCAN"
    badge_col = "#26a69a" if side_txt == "LONG" else "#ef5350" if side_txt == "SHORT" else "#2962ff"
    draw.rounded_rectangle([(24, 18), (155, 52)], radius=6, fill=badge_col)
    draw.text((38, 26), side_txt, fill="#ffffff", font=f_sub)

    last_px = view[-1]["c"]
    draw.text((175, 16), f"{coin}/USDT  15m  ${last_px:,.4g}", fill="#d1d4dc", font=f_title)
    tv_rating = tv_data.get("rating", "NEUTRAL")
    rsi_txt = f"RSI: {quant['rsi_15m']}" if quant else ""
    draw.text(
        (175, 44),
        f"TradingView: {tv_rating}  |  {rsi_txt}  |  EMA20 (Yellow)  EMA50 (Blue)",
        fill="#9598a1",
        font=f_small,
    )

    # Draw Candles
    step_x = chart_w / len(view)
    candle_w = max(4, int(step_x * 0.62))
    for i, c in enumerate(view):
        cx = int(left + i * step_x + step_x / 2)
        col = "#26a69a" if c["c"] >= c["o"] else "#ef5350"
        draw.line([(cx, py(c["h"])), (cx, py(c["l"]))], fill=col, width=2)
        y1, y2 = py(c["o"]), py(c["c"])
        if abs(y2 - y1) < 2:
            y2 = y1 + 2
        draw.rectangle(
            [(cx - candle_w // 2, min(y1, y2)), (cx + candle_w // 2, max(y1, y2))],
            fill=col,
        )

    # Draw EMA 20 & EMA 50
    for series, col in ((ema20, "#f2c94c"), (ema50, "#2962ff")):
        if len(series) == len(view):
            pts = [
                (int(left + i * step_x + step_x / 2), py(v))
                for i, v in enumerate(series)
            ]
            draw.line(pts, fill=col, width=2)

    # Draw Entry / SL / TP Lines if trade signal present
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
            # Dashed line
            for x in range(left, right, 14):
                draw.line([(x, y), (min(x + 8, right), y)], fill=col, width=2)
            draw.rounded_rectangle([(right + 4, y - 11), (W - 6, y + 11)], radius=4, fill=col)
            draw.text((right + 10, y - 8), f"{lbl} {float(val):,.4g}", fill="#0b0e14", font=f_small)

    # Footer watermark
    draw.text(
        (30, 562),
        "AI Sniper Paper Engine ($1,000 Test)  •  Real-Time Market Prices",
        fill="#5d606b",
        font=f_small,
    )

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_pnl_card(trade: dict, new_balance: float, reason: str, pnl_usd: float) -> bytes:
    """Binance/Bybit style Profit ya Loss screenshot card."""
    W, H = 900, 500
    is_profit = pnl_usd >= 0
    bg = "#0d1b16" if is_profit else "#1f1014"
    accent = "#00e676" if is_profit else "#ff5252"
    sub_bg = "#132921" if is_profit else "#2e161c"

    img = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)

    f_huge = _get_font(64)
    f_title = _get_font(28)
    f_med = _get_font(20)
    f_small = _get_font(16)

    # Top accent bar
    draw.rectangle([(0, 0), (W, 10)], fill=accent)

    status_label = "PROFIT BOOKED" if is_profit else "LOSS / STOP HIT"
    draw.rounded_rectangle([(45, 40), (310, 82)], radius=8, fill=accent)
    draw.text((65, 50), status_label, fill="#0b0e14", font=f_med)

    draw.text(
        (335, 45),
        f"{trade['coin']}/USDT  •  {trade['side']} {trade['leverage']}x",
        fill="#ffffff",
        font=f_title,
    )

    # Giant PnL number
    sign = "+" if pnl_usd >= 0 else ""
    margin = max(trade.get("margin", 1.0), 1.0)
    roi_pct = (pnl_usd / margin) * 100
    draw.text((45, 125), f"{sign}${pnl_usd:.2f}", fill=accent, font=f_huge)
    draw.text((45, 208), f"ROI on Margin: {sign}{roi_pct:.1f}%   |   Reason: {reason}", fill="#cfd8dc", font=f_med)

    # Details Box
    draw.rounded_rectangle([(45, 265), (855, 435)], radius=12, fill=sub_bg)
    cols = [
        ("Entry Price", f"${trade['entry']:,.4g}"),
        ("Exit Price", f"${trade.get('last_exit_price', trade['entry']):,.4g}"),
        ("Fees + Slippage", f"-${trade.get('fees_paid', 0.0):.2f}"),
        ("New $1,000 Wallet", f"${new_balance:,.2f}"),
    ]
    for idx, (k, v) in enumerate(cols):
        cx = 75 + idx * 195
        draw.text((cx, 300), k, fill="#90a4ae", font=f_small)
        draw.text((cx, 335), v, fill="#ffffff", font=f_med)

    draw.text((45, 458), "AI Hybrid Sniper  •  30-Day Real-Market Paper Challenge", fill="#607d8b", font=f_small)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def generate_tone_wav(kind: str) -> bytes:
    """
    Profit, Loss aur Error ke liye 3 alag audio tunes synthesize karta hai.
    Zero external audio files needed.
    """
    sample_rate = 16000
    if kind == "profit":
        # Happy ascending chime (C5 -> E5 -> G5 -> C6)
        notes = [(523.25, 0.14), (659.25, 0.14), (783.99, 0.14), (1046.50, 0.30)]
    elif kind == "loss":
        # Soft descending double tone (E4 -> C4)
        notes = [(329.63, 0.25), (0, 0.05), (261.63, 0.38)]
    else:
        # Urgent 3-beep error alarm
        notes = [(880.0, 0.12), (0, 0.08), (880.0, 0.12), (0, 0.08), (880.0, 0.18)]

    frames = bytearray()
    for freq, dur in notes:
        n_samples = int(sample_rate * dur)
        for i in range(n_samples):
            if freq == 0:
                val = 0
            else:
                # Smooth fade-out envelope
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
