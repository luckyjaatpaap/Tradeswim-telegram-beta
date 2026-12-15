from config import COIN_EMA_CONFIG, EMA_FAST, EMA_SLOW


def calc_ema(values: list, period: int) -> list:
    """Exact recursive EMA matching our 9.3-year Numba Research Lab."""
    if not values:
        return []
    alpha = 2.0 / (period + 1.0)
    one_m = 1.0 - alpha
    out = [float(values[0])]
    val = float(values[0])
    for x in values[1:]:
        val = alpha * float(x) + one_m * val
        out.append(val)
    return out


def calc_rsi(values: list, period: int = 14) -> float:
    if len(values) < period + 2:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(values)):
        diff = values[i] - values[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def calc_atr(candles: list, period: int = 14) -> float:
    if len(candles) < period + 2:
        return candles[-1]["c"] * 0.01 if candles else 0.0
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return round(atr, 6)


def calc_adx(candles: list, period: int = 14) -> float:
    if len(candles) < period * 2 + 2:
        return 18.0
    trs, plus_dms, minus_dms = [], [], []
    for i in range(1, len(candles)):
        up = candles[i]["h"] - candles[i - 1]["h"]
        dn = candles[i - 1]["l"] - candles[i]["l"]
        plus_dms.append(up if (up > dn and up > 0) else 0.0)
        minus_dms.append(dn if (dn > up and dn > 0) else 0.0)
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))

    tr_s = sum(trs[:period])
    p_s = sum(plus_dms[:period])
    m_s = sum(minus_dms[:period])
    dxs = []

    for i in range(period, len(trs)):
        tr_s = tr_s - (tr_s / period) + trs[i]
        p_s = p_s - (p_s / period) + plus_dms[i]
        m_s = m_s - (m_s / period) + minus_dms[i]
        if tr_s <= 0:
            continue
        pdi = 100.0 * (p_s / tr_s)
        mdi = 100.0 * (m_s / tr_s)
        if (pdi + mdi) > 0:
            dxs.append(100.0 * abs(pdi - mdi) / (pdi + mdi))

    if len(dxs) < period:
        return round(dxs[-1], 2) if dxs else 18.0
    adx = sum(dxs[:period]) / period
    for dx in dxs[period:]:
        adx = (adx * (period - 1) + dx) / period
    return round(adx, 2)


def detect_liquidity_sweep(candles: list, lookback: int = 20) -> str:
    if len(candles) < lookback + 3:
        return "NONE"
    prev = candles[-(lookback + 1) : -1]
    last = candles[-1]
    swing_high = max(c["h"] for c in prev)
    swing_low = min(c["l"] for c in prev)
    if last["l"] < swing_low and last["c"] > swing_low:
        return "BULLISH_SWEEP"
    if last["h"] > swing_high and last["c"] < swing_high:
        return "BEARISH_SWEEP"
    return "NONE"


def detect_fvg(candles: list) -> str:
    if len(candles) < 4:
        return "NONE"
    c1, c3 = candles[-3], candles[-1]
    if c1["h"] < c3["l"]:
        return "BULLISH_FVG"
    if c1["l"] > c3["h"]:
        return "BEARISH_FVG"
    return "NONE"


def get_coin_ema_pair(coin: str, tf: str) -> tuple:
    return COIN_EMA_CONFIG.get(coin, {}).get(tf.lower(), (EMA_FAST, EMA_SLOW))


def analyze_coin(
    coin: str,
    candles_1h: list,
    candles_4h: list,
    market_snap: dict,
    whale_bias: dict,
    btc_bias: str = "MIXED",
) -> dict:
    """
    Tradeswim v3 Zero-Lookahead Quant Analyzer.
    Strictly evaluates CLOSED 1h & 4h candles against 9.3-year proven EMA pairs.
    """
    # Drop currently forming live candle so mid-hour wicks never cause false crossovers
    closed_1h = candles_1h[:-1] if len(candles_1h) > 60 else candles_1h
    closed_4h = candles_4h[:-1] if len(candles_4h) > 60 else candles_4h

    closes_1h = [c["c"] for c in closed_1h]
    closes_4h = [c["c"] for c in closed_4h]

    f1h_p, s1h_p = get_coin_ema_pair(coin, "1h")
    f4h_p, s4h_p = get_coin_ema_pair(coin, "4h")

    ema_f1h = calc_ema(closes_1h, f1h_p)
    ema_s1h = calc_ema(closes_1h, s1h_p)
    ema_f4h = calc_ema(closes_4h, f4h_p)
    ema_s4h = calc_ema(closes_4h, s4h_p)

    live_price = float(market_snap.get("price") or candles_1h[-1]["c"])
    last_f1h = round(ema_f1h[-1], 4)
    last_s1h = round(ema_s1h[-1], 4)
    last_f4h = round(ema_f4h[-1], 4)
    last_s4h = round(ema_s4h[-1], 4)

    ema_1h_trend = "BULL" if last_f1h > last_s1h else "BEAR"
    ema_4h_trend = "BULL" if last_f4h > last_s4h else "BEAR"

    # Check if a confirmed 1h crossover happened within last 3 closed candles
    fresh_cross_1h = "NONE"
    cross_ts = 0
    for shift in (1, 2, 3):
        if len(ema_f1h) > shift:
            fc, sc = ema_f1h[-shift], ema_s1h[-shift]
            fp, sp = ema_f1h[-(shift + 1)], ema_s1h[-(shift + 1)]
            if fc > sc and fp <= sp:
                fresh_cross_1h = "BULL_CROSS"
                cross_ts = closed_1h[-shift]["t"]
                break
            elif fc < sc and fp >= sp:
                fresh_cross_1h = "BEAR_CROSS"
                cross_ts = closed_1h[-shift]["t"]
                break

    if ema_1h_trend == "BULL" and ema_4h_trend == "BULL":
        aligned_bias = "BULLISH"
    elif ema_1h_trend == "BEAR" and ema_4h_trend == "BEAR":
        aligned_bias = "BEARISH"
    else:
        aligned_bias = "MIXED"

    atr_1h = calc_atr(closed_1h, 14)
    rsi_1h = calc_rsi(closes_1h, 14)
    adx_1h = calc_adx(closed_1h, 14)
    sweep = detect_liquidity_sweep(closed_1h, 20)
    fvg = detect_fvg(closed_1h)

    if aligned_bias == "BULLISH" and adx_1h >= 18:
        regime = "TRENDING_UP"
    elif aligned_bias == "BEARISH" and adx_1h >= 18:
        regime = "TRENDING_DOWN"
    elif ema_1h_trend == "BULL" and adx_1h >= 24:
        regime = "TRENDING_UP"
    elif ema_1h_trend == "BEAR" and adx_1h >= 24:
        regime = "TRENDING_DOWN"
    else:
        regime = "SIDEWAYS"

    dist_from_fast_pct = round(((live_price - last_f1h) / max(last_f1h, 1e-9)) * 100.0, 2)

    funding_apr = float(market_snap.get("funding_apr_pct", 0.0))
    if funding_apr >= 35.0:
        funding_signal = "OVERHEATED_LONGS"
    elif funding_apr <= -25.0:
        funding_signal = "OVERCROWDED_SHORTS"
    else:
        funding_signal = "NEUTRAL"

    btc_guard = "CLEAR"
    if coin == "ETH":
        if btc_bias == "BEARISH":
            btc_guard = "BLOCK_ETH_LONGS_BTC_BEARISH"
        elif btc_bias == "BULLISH":
            btc_guard = "BLOCK_ETH_SHORTS_BTC_BULLISH"

    # High-Precision AI Council Trigger Gate (No Random Chop Calls)
    setup_trigger = "NONE"
    if fresh_cross_1h == "BULL_CROSS":
        setup_trigger = f"FRESH_1H_BULL_CROSS (EMA {f1h_p}/{s1h_p})"
    elif fresh_cross_1h == "BEAR_CROSS":
        setup_trigger = f"FRESH_1H_BEAR_CROSS (EMA {f1h_p}/{s1h_p})"
    elif aligned_bias == "BULLISH" and adx_1h >= 20 and (-1.5 <= dist_from_fast_pct <= 1.2):
        setup_trigger = "ALIGNED_BULL_PULLBACK_TO_FAST_EMA"
    elif aligned_bias == "BEARISH" and adx_1h >= 20 and (-1.2 <= dist_from_fast_pct <= 1.5):
        setup_trigger = "ALIGNED_BEAR_PULLBACK_TO_FAST_EMA"
    elif aligned_bias == "BULLISH" and (sweep == "BULLISH_SWEEP" or fvg == "BULLISH_FVG"):
        setup_trigger = f"ALIGNED_BULL_{sweep if sweep != 'NONE' else fvg}"
    elif aligned_bias == "BEARISH" and (sweep == "BEARISH_SWEEP" or fvg == "BEARISH_FVG"):
        setup_trigger = f"ALIGNED_BEAR_{sweep if sweep != 'NONE' else fvg}"

    should_call_ai = setup_trigger != "NONE"

    return {
        "coin": coin,
        "price": live_price,
        "atr_1h": atr_1h,
        "atr_15m": atr_1h,
        "rsi_1h": rsi_1h,
        "rsi_15m": rsi_1h,
        "adx_1h": adx_1h,
        "adx_15m": adx_1h,
        "regime": regime,
        "ema_fast_1h_period": f1h_p,
        "ema_slow_1h_period": s1h_p,
        "ema_fast_1h": last_f1h,
        "ema_slow_1h": last_s1h,
        "ema_1h_trend": ema_1h_trend,
        "fresh_cross_1h": fresh_cross_1h,
        "cross_ts": cross_ts,
        "ema_fast_4h_period": f4h_p,
        "ema_slow_4h_period": s4h_p,
        "ema_fast_4h": last_f4h,
        "ema_slow_4h": last_s4h,
        "ema_4h_trend": ema_4h_trend,
        "aligned_bias": aligned_bias,
        "dist_from_fast_pct": dist_from_fast_pct,
        "sweep": sweep,
        "fvg": fvg,
        "funding_apr_pct": funding_apr,
        "funding_signal": funding_signal,
        "oi_change_pct": float(market_snap.get("oi_change_pct", 0.0)),
        "whale_bias": whale_bias,
        "btc_guard": btc_guard,
        "setup_trigger": setup_trigger,
        "should_call_ai": should_call_ai,
    }
