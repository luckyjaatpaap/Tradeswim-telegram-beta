"""
Tradeswim v7 — Module 2: Multi-Timeframe Analyzer & Dynamic Market Quality Filters
100% Pure Python, strictly causal (zero lookahead / zero repainting).
Provides:
  - Causal EMA, ATR, ADX, RSI, Relative Volume (RVOL), Choppiness Index (CHOP).
  - Causal swing highs/lows, Equal Highs/Lows (EQH/EQL), BOS/CHoCH state, and FVG detection.
  - 1H context, 15m trend alignment, 5m volatility/volume regime, and 1m microstructure.
  - Dynamic market-quality & weekend gate (never blindly disables weekends; verifies live quality).
"""
import math
import time
from datetime import datetime, timezone
from v7_scalper.config_v7 import MARKET_QUALITY_CFG


# =====================================================================
# CAUSAL TECHNICAL INDICATORS
# =====================================================================

def calc_ema_series(values: list, period: int) -> list:
    if not values:
        return []
    alpha = 2.0 / (period + 1.0)
    one_m = 1.0 - alpha
    out = [float(values[0])]
    v = float(values[0])
    for x in values[1:]:
        v = alpha * float(x) + one_m * v
        out.append(v)
    return out


def calc_atr_series(candles: list, period: int = 14) -> list:
    n = len(candles)
    if n == 0:
        return []
    out = [0.0] * n
    out[0] = max(float(candles[0]["h"]) - float(candles[0]["l"]), 1e-9)
    tr_sum = out[0]
    for i in range(1, n):
        h, l, pc = float(candles[i]["h"]), float(candles[i]["l"]), float(candles[i - 1]["c"])
        tr = max(h - l, abs(h - pc), abs(l - pc))
        if i <= period:
            tr_sum += tr
            out[i] = tr_sum / (i + 1)
        else:
            out[i] = (out[i - 1] * (period - 1) + tr) / period
    return out


def calc_adx_value(candles: list, period: int = 14) -> float:
    n = len(candles)
    if n < period * 2 + 2:
        return 20.0
    trs, pdms, mdms = [], [], []
    for i in range(1, n):
        h, l = float(candles[i]["h"]), float(candles[i]["l"])
        ph, pl, pc = float(candles[i - 1]["h"]), float(candles[i - 1]["l"]), float(candles[i - 1]["c"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        up = h - ph
        dn = pl - l
        pdms.append(up if (up > dn and up > 0) else 0.0)
        mdms.append(dn if (dn > up and dn > 0) else 0.0)

    tr_s = sum(trs[:period])
    p_s = sum(pdms[:period])
    m_s = sum(mdms[:period])
    dxs = []
    for i in range(period, len(trs)):
        tr_s = tr_s - (tr_s / period) + trs[i]
        p_s = p_s - (p_s / period) + pdms[i]
        m_s = m_s - (m_s / period) + mdms[i]
        if tr_s <= 1e-12:
            continue
        pdi = 100.0 * p_s / tr_s
        mdi = 100.0 * m_s / tr_s
        denom = pdi + mdi
        dxs.append(100.0 * abs(pdi - mdi) / denom if denom > 1e-12 else 0.0)

    if not dxs:
        return 20.0
    adx = sum(dxs[:period]) / max(len(dxs[:period]), 1)
    for dx in dxs[period:]:
        adx = (adx * (period - 1) + dx) / period
    return round(adx, 2)


def calc_choppiness_index(candles: list, period: int = 14) -> float:
    """
    Standard Choppiness Index (0-100):
      > 61.8 = sideways/choppy consolidation
      < 38.2 = strong directional trend
    """
    n = len(candles)
    if n < period + 2:
        return 50.0
    seg = candles[-period:]
    tr_sum = 0.0
    for idx in range(n - period, n):
        h, l = float(candles[idx]["h"]), float(candles[idx]["l"])
        pc = float(candles[idx - 1]["c"])
        tr_sum += max(h - l, abs(h - pc), abs(l - pc))
    hi = max(float(c["h"]) for c in seg)
    lo = min(float(c["l"]) for c in seg)
    span = hi - lo
    if span <= 1e-9 or tr_sum <= 1e-9:
        return 100.0
    chop = 100.0 * math.log10(tr_sum / span) / math.log10(float(period))
    return round(max(0.0, min(100.0, chop)), 2)


def calc_relative_volume_series(candles: list, lookback: int = 20) -> list:
    """Causal Relative Volume (RVOL) = bar_vol / SMA(prev `lookback` bars)."""
    n = len(candles)
    out = [1.0] * n
    vols = [float(c.get("v", 0.0)) for c in candles]
    for i in range(lookback, n):
        avg = sum(vols[i - lookback : i]) / float(lookback)
        out[i] = round(vols[i] / avg, 3) if avg > 1e-9 else 1.0
    return out


# =====================================================================
# CAUSAL MARKET STRUCTURE, LIQUIDITY POOLS & FVG HELPERS
# =====================================================================

def find_causal_swings(candles: list, k: int = 2) -> tuple:
    """
    Returns (swing_highs, swing_lows) as lists of (pivot_idx, confirm_idx, price).
    Pivot at `p` is strictly confirmed at bar `p + k` (zero lookahead).
    """
    n = len(candles)
    highs, lows = [], []
    if n < 2 * k + 1:
        return highs, lows

    for c_idx in range(2 * k, n):
        p = c_idx - k
        ph = float(candles[p]["h"])
        pl = float(candles[p]["l"])
        is_sh, is_sl = True, True
        for m in range(p - k, p + k + 1):
            if m == p:
                continue
            if float(candles[m]["h"]) >= ph:
                is_sh = False
            if float(candles[m]["l"]) <= pl:
                is_sl = False
        if is_sh:
            highs.append((p, c_idx, ph))
        if is_sl:
            lows.append((p, c_idx, pl))
    return highs, lows


def find_equal_levels(swings: list, tol_pct: float = 0.0008, lookback_swings: int = 12) -> list:
    """
    Identifies Equal Highs (EQH) or Equal Lows (EQL) liquidity pools from confirmed swings.
    Returns list of dicts: {"level": float, "touches": int, "confirm_idx": int}.
    """
    recent = swings[-lookback_swings:]
    clusters = []
    for p_idx, c_idx, px in recent:
        placed = False
        for cl in clusters:
            if abs(px - cl["level"]) / max(cl["level"], 1e-9) <= tol_pct:
                cl["prices"].append(px)
                cl["level"] = sum(cl["prices"]) / len(cl["prices"])
                cl["touches"] += 1
                cl["confirm_idx"] = max(cl["confirm_idx"], c_idx)
                placed = True
                break
        if not placed:
            clusters.append({"level": px, "prices": [px], "touches": 1, "confirm_idx": c_idx})

    return [
        {"level": round(c["level"], 2), "touches": c["touches"], "confirm_idx": c["confirm_idx"]}
        for c in clusters
        if c["touches"] >= 2
    ]


def detect_recent_fvgs(candles: list, lookback: int = 20) -> list:
    """Detects unmitigated 3-candle Fair Value Gaps on strictly closed candles."""
    n = len(candles)
    if n < 5:
        return []
    start = max(2, n - lookback)
    fvgs = []
    for i in range(start, n):
        # Bullish FVG: low[i] > high[i-2]
        if float(candles[i]["l"]) > float(candles[i - 2]["h"]):
            lo, hi = float(candles[i - 2]["h"]), float(candles[i]["l"])
            if (hi - lo) / max(lo, 1e-9) >= 0.0003:
                fvgs.append({"dir": "LONG", "low": round(lo, 2), "high": round(hi, 2), "idx": i, "ts": int(candles[i]["t"])})
        # Bearish FVG: high[i] < low[i-2]
        elif float(candles[i]["h"]) < float(candles[i - 2]["l"]):
            lo, hi = float(candles[i]["h"]), float(candles[i - 2]["l"])
            if (hi - lo) / max(lo, 1e-9) >= 0.0003:
                fvgs.append({"dir": "SHORT", "low": round(lo, 2), "high": round(hi, 2), "idx": i, "ts": int(candles[i]["t"])})
    return fvgs


def check_1m_entry_confirmation(
    closed_1m: list,
    direction: str,
    since_ts_ms: int,
    reference_level: float = 0.0,
) -> dict:
    """
    Confirms precise 1-minute entry timing using strictly closed 1m candles:
      - 1m micro-CHoCH / structure shift in trade direction, OR
      - Strong 1m rejection candle + directional follow-through close with volume support.
    """
    n = len(closed_1m)
    if n < 15:
        return {"confirmed": False, "reason": "INSUFFICIENT_1M", "confirm_ts": 0, "strength": 0.0}

    atr_1m = calc_atr_series(closed_1m, 14)
    rvol_1m = calc_relative_volume_series(closed_1m, 20)
    sh_1m, sl_1m = find_causal_swings(closed_1m, k=2)

    start_i = max(6, n - 12)
    for i, c in enumerate(closed_1m):
        if int(c["t"]) >= since_ts_ms:
            start_i = max(start_i, i)
            break

    # Check latest 3 closed 1m candles for fresh confirmation
    for j in range(max(start_i, n - 3), n):
        cj = closed_1m[j]
        o, h, l, c = float(cj["o"]), float(cj["h"]), float(cj["l"]), float(cj["c"])
        rng = max(h - l, 1e-9)
        a1 = atr_1m[j] if atr_1m[j] > 0 else (c * 0.0008)

        if direction == "LONG":
            prior_sh = [px for _, ci, px in sh_1m if ci <= j and ci >= max(0, j - 15)]
            micro_bos = bool(prior_sh and c > prior_sh[-1] and c > o)
            lower_wick = min(o, c) - l
            strong_rej = (lower_wick / rng >= 0.38 and c >= o) or ((c - o) >= 0.85 * a1)
            above_ref = (reference_level <= 0.0) or (c >= reference_level * 0.9992)

            if (micro_bos or (strong_rej and rvol_1m[j] >= 1.05)) and above_ref:
                return {
                    "confirmed": True,
                    "reason": "1M_MICRO_CHOCH" if micro_bos else "1M_REJECTION_DISPLACEMENT",
                    "confirm_price": round(c, 2),
                    "confirm_ts": int(cj["t"]) + 60_000,
                    "rvol_1m": rvol_1m[j],
                    "strength": 1.0 if micro_bos else 0.85,
                }
        else:
            prior_sl = [px for _, ci, px in sl_1m if ci <= j and ci >= max(0, j - 15)]
            micro_bos = bool(prior_sl and c < prior_sl[-1] and c < o)
            upper_wick = h - max(o, c)
            strong_rej = (upper_wick / rng >= 0.38 and c <= o) or ((o - c) >= 0.85 * a1)
            below_ref = (reference_level <= 0.0) or (c <= reference_level * 1.0008)

            if (micro_bos or (strong_rej and rvol_1m[j] >= 1.05)) and below_ref:
                return {
                    "confirmed": True,
                    "reason": "1M_MICRO_CHOCH" if micro_bos else "1M_REJECTION_DISPLACEMENT",
                    "confirm_price": round(c, 2),
                    "confirm_ts": int(cj["t"]) + 60_000,
                    "rvol_1m": rvol_1m[j],
                    "strength": 1.0 if micro_bos else 0.85,
                }

    return {"confirmed": False, "reason": "NO_1M_CONFIRMATION", "confirm_ts": 0, "strength": 0.0}


# =====================================================================
# MULTI-TIMEFRAME CONTEXT & DYNAMIC MARKET QUALITY GATE
# =====================================================================

def _evaluate_tf_bias(candles: list, fast_p: int = 20, slow_p: int = 50) -> dict:
    closes = [float(c["c"]) for c in candles]
    ef = calc_ema_series(closes, fast_p)
    es = calc_ema_series(closes, slow_p)
    last_c = closes[-1]
    e_f, e_s = ef[-1], es[-1]
    slope = (e_f - ef[-4]) / max(ef[-4], 1e-9) if len(ef) >= 5 else 0.0

    sh, sl = find_causal_swings(candles[-80:], k=2)
    struct_bias = "NEUTRAL"
    if len(sh) >= 2 and len(sl) >= 2:
        if sh[-1][2] > sh[-2][2] and sl[-1][2] > sl[-2][2]:
            struct_bias = "BULLISH"
        elif sh[-1][2] < sh[-2][2] and sl[-1][2] < sl[-2][2]:
            struct_bias = "BEARISH"

    if e_f > e_s and (last_c >= e_s):
        ema_bias = "BULLISH"
    elif e_f < e_s and (last_c <= e_s):
        ema_bias = "BEARISH"
    else:
        ema_bias = "NEUTRAL"

    return {
        "ema_fast": round(e_f, 2),
        "ema_slow": round(e_s, 2),
        "ema_bias": ema_bias,
        "structure_bias": struct_bias,
        "slope_pct": round(slope * 100.0, 4),
        "swing_highs": sh[-8:],
        "swing_lows": sl[-8:],
    }


def analyze_mtf_context(
    closed_1h: list,
    closed_15m: list,
    closed_5m: list,
    closed_1m: list,
    spread_info: dict = None,
    now_ts: float = None,
) -> dict:
    """
    Produces the complete weighted MTF directional context + dynamic Market Quality Gate.
    Applies dynamic weekend verification (never blindly blocks weekends).
    """
    cfg = MARKET_QUALITY_CFG
    now_ts = now_ts if now_ts is not None else time.time()
    dt_utc = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    is_weekend = dt_utc.weekday() >= 5  # Saturday=5, Sunday=6

    ctx_1h = _evaluate_tf_bias(closed_1h, fast_p=20, slow_p=50)
    ctx_15m = _evaluate_tf_bias(closed_15m, fast_p=20, slow_p=50)
    ctx_5m = _evaluate_tf_bias(closed_5m, fast_p=12, slow_p=34)

    last_px = float(closed_1m[-1]["c"])
    atr_5m_s = calc_atr_series(closed_5m, 14)
    atr_15m_s = calc_atr_series(closed_15m, 14)
    atr_5m = atr_5m_s[-1] if atr_5m_s else (last_px * 0.002)
    atr_15m = atr_15m_s[-1] if atr_15m_s else (last_px * 0.004)
    atr_5m_pct = atr_5m / max(last_px, 1e-9)

    adx_15m = calc_adx_value(closed_15m, 14)
    chop_15m = calc_choppiness_index(closed_15m, 14)
    rvol_5m_s = calc_relative_volume_series(closed_5m, 20)
    rvol_5m = rvol_5m_s[-1] if rvol_5m_s else 1.0
    rvol_5m_recent_max = max(rvol_5m_s[-3:]) if len(rvol_5m_s) >= 3 else rvol_5m

    spread_bps = float(spread_info.get("spread_bps", 999.0)) if (spread_info and spread_info.get("is_valid")) else 999.0

    # Dynamic Market Quality & Weekend Gate
    block_reasons = []
    max_sp = float(cfg["weekend_max_spread_bps"] if is_weekend else cfg["max_spread_bps"])
    min_rvol = float(cfg["weekend_min_rvol_5m"] if is_weekend else cfg["min_rvol_5m"])
    min_atr = float(cfg["weekend_min_atr_5m_pct"] if is_weekend else cfg["min_atr_5m_pct"])
    max_chop = float(cfg["weekend_max_choppiness_15m"] if is_weekend else cfg["max_choppiness_15m"])

    if spread_bps > max_sp:
        block_reasons.append(f"WIDE_SPREAD ({spread_bps:.2f}bps > {max_sp:.1f}bps)")
    if atr_5m_pct > float(cfg["max_atr_5m_pct"]):
        block_reasons.append(f"EXTREME_VOLATILITY (ATR5m {atr_5m_pct*100:.2f}%)")
    if atr_5m_pct < min_atr:
        block_reasons.append(f"DEAD_LOW_VOLATILITY (ATR5m {atr_5m_pct*100:.3f}%)")
    if rvol_5m_recent_max < min_rvol:
        block_reasons.append(f"LOW_VOLUME (RVOL5m {rvol_5m_recent_max:.2f}x < {min_rvol:.2f}x)")
    if chop_15m > max_chop and adx_15m < float(cfg["strong_adx_15m"]):
        block_reasons.append(f"SIDEWAYS_CHOP (CHOP {chop_15m:.1f}, ADX {adx_15m:.1f})")
    if adx_15m < float(cfg["min_adx_15m"]) and chop_15m > 55.0:
        block_reasons.append(f"WEAK_TREND_RANGE (ADX {adx_15m:.1f})")

    trading_allowed = len(block_reasons) == 0

    if not trading_allowed:
        if any("SPREAD" in r for r in block_reasons):
            regime = "WIDE_SPREAD"
        elif any("EXTREME" in r for r in block_reasons):
            regime = "EXTREME_VOLATILITY"
        elif any("VOLUME" in r for r in block_reasons):
            regime = "LOW_VOLUME"
        else:
            regime = "SIDEWAYS_CHOP"
    elif adx_15m >= float(cfg["strong_adx_15m"]) and rvol_5m_recent_max >= 1.0:
        regime = "STRONG_TREND"
    else:
        regime = "MODERATE_TREND"

    # Weighted directional bias (never requires every TF to show an identical pattern)
    # 15m EMA (40%) + 15m Structure (20%) + 1H EMA (25%) + 5m EMA (15%)
    def _dir_num(lbl: str) -> float:
        return 1.0 if lbl == "BULLISH" else (-1.0 if lbl == "BEARISH" else 0.0)

    weighted_dir = (
        0.40 * _dir_num(ctx_15m["ema_bias"])
        + 0.20 * _dir_num(ctx_15m["structure_bias"])
        + 0.25 * _dir_num(ctx_1h["ema_bias"])
        + 0.15 * _dir_num(ctx_5m["ema_bias"])
    )

    eqh_5m = find_equal_levels(ctx_5m["swing_highs"])
    eql_5m = find_equal_levels(ctx_5m["swing_lows"])
    eqh_15m = find_equal_levels(ctx_15m["swing_highs"])
    eql_15m = find_equal_levels(ctx_15m["swing_lows"])

    context = {
        "price": round(last_px, 2),
        "ts_utc": int(now_ts),
        "is_weekend": is_weekend,
        "weekend_status": (
            ("WEEKEND_QUALIFIED" if trading_allowed else "WEEKEND_RESTRICTED")
            if is_weekend
            else "WEEKDAY"
        ),
        "trading_allowed": trading_allowed,
        "market_regime": regime,
        "block_reasons": block_reasons,
        "weighted_direction_score": round(weighted_dir, 3),  # [-1.0 .. +1.0]
        "bias_1h": ctx_1h["ema_bias"],
        "bias_15m": ctx_15m["ema_bias"],
        "structure_15m": ctx_15m["structure_bias"],
        "bias_5m": ctx_5m["ema_bias"],
        "ctx_1h": ctx_1h,
        "ctx_15m": ctx_15m,
        "ctx_5m": ctx_5m,
        "atr_5m": round(atr_5m, 4),
        "atr_5m_pct": round(atr_5m_pct * 100.0, 4),
        "atr_15m": round(atr_15m, 4),
        "adx_15m": adx_15m,
        "chop_15m": chop_15m,
        "rvol_5m": round(rvol_5m, 3),
        "rvol_5m_recent_max": round(rvol_5m_recent_max, 3),
        "spread_bps": round(spread_bps, 3),
        "eqh_5m": eqh_5m,
        "eql_5m": eql_5m,
        "eqh_15m": eqh_15m,
        "eql_15m": eql_15m,
        "fvgs_5m": detect_recent_fvgs(closed_5m, lookback=18),
    }
    return context
