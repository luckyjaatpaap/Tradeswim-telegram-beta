import math
import statistics


def calc_ema(values: list, period: int) -> list:
    if len(values) < period:
        return []
    k = 2 / (period + 1)
    ema = [sum(values[:period]) / period]
    for price in values[period:]:
        ema.append(price * k + ema[-1] * (1 - k))
    return ema


def calc_rsi(closes: list, period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    gains, losses = [], []
    for i in range(-period, 0):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(abs(min(diff, 0.0)))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100 - (100 / (1 + rs)), 2)


def calc_atr(candles: list, period: int = 14) -> float:
    if len(candles) < period + 1:
        return 0.0
    trs = []
    for i in range(-period, 0):
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / period


def calc_adx(candles: list, period: int = 14) -> float:
    """Feature #1: ADX for Trending vs Choppy Market Regime Filter."""
    if len(candles) < period * 2 + 1:
        return 15.0
    plus_dm, minus_dm, trs = [], [], []
    for i in range(1, len(candles)):
        up = candles[i]["h"] - candles[i - 1]["h"]
        down = candles[i - 1]["l"] - candles[i]["l"]
        plus_dm.append(up if (up > down and up > 0) else 0.0)
        minus_dm.append(down if (down > up and down > 0) else 0.0)
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))

    dx_list = []
    for i in range(period, len(trs)):
        tr_sum = sum(trs[i - period : i])
        if tr_sum == 0:
            continue
        pdi = 100 * (sum(plus_dm[i - period : i]) / tr_sum)
        mdi = 100 * (sum(minus_dm[i - period : i]) / tr_sum)
        if (pdi + mdi) > 0:
            dx_list.append(100 * abs(pdi - mdi) / (pdi + mdi))

    if len(dx_list) < period:
        return 15.0
    return round(sum(dx_list[-period:]) / period, 2)


def detect_liquidity_sweep(candles: list, lookback: int = 20) -> str:
    """Feature #6: Stop-Hunt / Liquidity Sweep Detector."""
    if len(candles) < lookback + 3:
        return "NONE"
    prev_slice = candles[-(lookback + 2) : -2]
    swing_high = max(c["h"] for c in prev_slice)
    swing_low = min(c["l"] for c in prev_slice)

    last = candles[-2]  # Last closed candle
    # Bullish sweep: wick went below swing low, candle closed back above it
    if last["l"] < swing_low and last["c"] > swing_low:
        return "BULLISH_SWEEP"
    # Bearish sweep: wick went above swing high, candle closed back below it
    if last["h"] > swing_high and last["c"] < swing_high:
        return "BEARISH_SWEEP"
    return "NONE"


def detect_fvg(candles: list) -> str:
    """Fair Value Gap (3-candle imbalance) on recent closed candles."""
    if len(candles) < 5:
        return "NONE"
    c1, c3 = candles[-4], candles[-2]
    if c3["l"] > c1["h"]:
        return "BULLISH_FVG"
    if c3["h"] < c1["l"]:
        return "BEARISH_FVG"
    return "NONE"


def analyze_coin(
    coin: str,
    candles_15m: list,
    candles_1h: list,
    snapshot: dict,
    whale_data: dict,
    btc_trend: str = "NEUTRAL",
) -> dict:
    closes_15m = [c["c"] for c in candles_15m]
    closes_1h = [c["c"] for c in candles_1h]

    price = snapshot["price"]
    ema20_15m = calc_ema(closes_15m, 20)[-1]
    ema50_15m = calc_ema(closes_15m, 50)[-1]
    ema50_1h = calc_ema(closes_1h, 50)[-1]
    rsi_15m = calc_rsi(closes_15m, 14)
    atr_15m = calc_atr(candles_15m, 14)
    adx_15m = calc_adx(candles_15m, 14)

    # Bollinger Band Width for Choppy Filter
    std20 = statistics.pstdev(closes_15m[-20:])
    bb_width_pct = round((4 * std20 / price) * 100, 3) if price > 0 else 0.0

    # Feature #1: Market Regime
    if adx_15m < 20 or bb_width_pct < 0.7:
        regime = "CHOPPY"
    elif price > ema50_1h and ema20_15m > ema50_15m:
        regime = "TRENDING_UP"
    elif price < ema50_1h and ema20_15m < ema50_15m:
        regime = "TRENDING_DOWN"
    else:
        regime = "TRANSITION"

    # Feature #6: SMC Signals
    sweep = detect_liquidity_sweep(candles_15m)
    fvg = detect_fvg(candles_15m)

    # Feature #7: Funding & Squeeze Detector
    apr = snapshot["funding_apr_pct"]
    if apr > 45:
        funding_signal = "OVERCROWDED_LONG_RISK"
    elif apr < -20:
        funding_signal = "SHORT_SQUEEZE_POTENTIAL"
    else:
        funding_signal = "HEALTHY"

    # Pre-filter score (AI Council sirf tab trigger hoga jab real setup banega)
    trigger_reason = []
    if sweep != "NONE":
        trigger_reason.append(sweep)
    if regime in ("TRENDING_UP", "TRENDING_DOWN") and fvg != "NONE":
        trigger_reason.append(f"{regime}+{fvg}")
    if funding_signal == "SHORT_SQUEEZE_POTENTIAL" and snapshot["oi_change_pct"] > 0.5:
        trigger_reason.append("SQUEEZE_BUILDUP")
    if whale_data["net_bias"] != "NEUTRAL" and regime != "CHOPPY":
        trigger_reason.append(f"WHALE_{whale_data['net_bias']}")

    # Feature #2: BTC Correlation Guard
    btc_guard_warning = "OK"
    if coin != "BTC" and btc_trend == "TRENDING_DOWN":
        btc_guard_warning = "BLOCK_ALT_LONGS_BTC_BEARISH"
    elif coin != "BTC" and btc_trend == "TRENDING_UP":
        btc_guard_warning = "CAUTION_ALT_SHORTS_BTC_BULLISH"

    return {
        "coin": coin,
        "price": price,
        "regime": regime,
        "adx_15m": adx_15m,
        "bb_width_pct": bb_width_pct,
        "rsi_15m": rsi_15m,
        "atr_15m": round(atr_15m, 5),
        "ema20_15m": round(ema20_15m, 4),
        "ema50_15m": round(ema50_15m, 4),
        "ema50_1h": round(ema50_1h, 4),
        "sweep": sweep,
        "fvg": fvg,
        "funding_apr_pct": apr,
        "funding_signal": funding_signal,
        "oi_usd": snapshot["oi_usd"],
        "oi_change_pct": snapshot["oi_change_pct"],
        "whale_bias": whale_data,
        "btc_guard": btc_guard_warning,
        "triggers": trigger_reason,
        "should_call_ai": len(trigger_reason) >= 2 and regime != "CHOPPY",
    }
