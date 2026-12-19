"""
Tradeswim v6.3 — Shared Quantitative Models, Closed-Candle Guards,
C2 Common MTF Trend/Regime Filter, Standardized Setup Schema,
and Non-Double-Counting Confluence & Deduplication Evaluator.
100% Pure Python (zero numpy/pandas required on Render).
"""
import hashlib
import time
from config import (
    COIN_EMA_CONFIG,
    COMMON_FILTER_CONFIG,
    AMD_CONFLUENCE_ONLY,
    MIN_SL_DIST_PCT,
    MAX_SL_DIST_PCT,
    TP1_R_MULTIPLE,
)

TF_MS = {
    "1m": 60_000,
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "30m": 30 * 60_000,
    "1h": 60 * 60_000,
    "4h": 4 * 60 * 60_000,
    "1d": 24 * 60 * 60_000,
}


# =====================================================================
# 1. CLOSED-CANDLE ENFORCEMENT & DATA FRESHNESS VALIDATOR
# =====================================================================

def get_closed_candles(candles: list, tf: str, now_ms: int = None) -> list:
    """
    Strictly returns ONLY confirmed closed candles (zero unfinished candle leakage).
    A candle with open timestamp `t` is closed iff `t + tf_ms <= now_ms - 1000`.
    """
    if not candles:
        return []
    tf_ms = TF_MS.get(tf.lower(), 60_000)
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    cutoff = now_ms - 1000
    return [c for c in candles if int(c["t"]) + tf_ms <= cutoff]


def validate_data_freshness(
    candles_by_tf: dict,
    spread_info: dict = None,
    now_ms: int = None,
) -> dict:
    """Checks closed-bar counts, timestamp freshness, and cross-TF price consistency."""
    if now_ms is None:
        now_ms = int(time.time() * 1000)

    max_stale_ms = int(COMMON_FILTER_CONFIG["max_data_stale_sec"]) * 1000
    min_bars = {"4h": 110, "1h": 430, "15m": 60, "5m": 60, "1m": 20}
    issues = []
    closed_map = {}

    for tf, req_n in min_bars.items():
        raw = candles_by_tf.get(tf) or []
        closed = get_closed_candles(raw, tf, now_ms)
        closed_map[tf] = closed
        if len(closed) < req_n:
            issues.append(f"{tf}_INSUFFICIENT_BARS ({len(closed)}/{req_n})")
            continue
        last_close_ts = int(closed[-1]["t"]) + TF_MS[tf]
        lag_ms = now_ms - last_close_ts
        allowed_lag = TF_MS[tf] + max_stale_ms
        if lag_ms > allowed_lag:
            issues.append(f"{tf}_STALE ({int(lag_ms / 1000)}s lag)")

    if closed_map.get("1m") and closed_map.get("15m"):
        p1 = float(closed_map["1m"][-1]["c"])
        p15 = float(closed_map["15m"][-1]["c"])
        if p1 <= 0 or p15 <= 0 or abs(p1 - p15) / max(p15, 1e-9) > 0.06:
            issues.append("CROSS_TF_PRICE_CONTRADICTION")

    if spread_info is not None:
        if not spread_info.get("is_valid"):
            issues.append("SPREAD_FEED_UNAVAILABLE")
        else:
            sp_age = now_ms - int(spread_info.get("fetched_at_ms", 0))
            if sp_age > max_stale_ms:
                issues.append(f"SPREAD_STALE ({int(sp_age / 1000)}s)")

    fresh = len(issues) == 0
    return {
        "fresh": fresh,
        "status": "FRESH" if fresh else "STALE_OR_INCOMPLETE",
        "issues": issues,
        "closed_candles": closed_map,
        "checked_at_ms": now_ms,
    }


# =====================================================================
# 2. PURE PYTHON CAUSAL INDICATORS (ZERO LOOKAHEAD)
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
        h = float(candles[i]["h"])
        l = float(candles[i]["l"])
        pc = float(candles[i - 1]["c"])
        tr = max(h - l, abs(h - pc), abs(l - pc))
        if i <= period:
            tr_sum += tr
            out[i] = tr_sum / (i + 1)
        else:
            out[i] = (out[i - 1] * (period - 1) + tr) / period
    return out


def calc_rsi_value(closes: list, period: int = 14) -> float:
    if len(closes) <= period:
        return 50.0
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        if d > 0:
            gains += d
        else:
            losses -= d
    avg_g = gains / period
    avg_l = losses / period
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        g = d if d > 0 else 0.0
        l = -d if d < 0 else 0.0
        avg_g = (avg_g * (period - 1) + g) / period
        avg_l = (avg_l * (period - 1) + l) / period
    if avg_l < 1e-12:
        return 100.0
    return round(100.0 - (100.0 / (1.0 + avg_g / avg_l)), 2)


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


def find_causal_swings(candles: list, k: int = 3) -> tuple:
    """
    Returns (swing_highs, swing_lows) as lists of (pivot_idx, confirm_idx, price).
    Pivot at `p` is ONLY confirmed at bar `p + k` (strictly zero lookahead).
    """
    n = len(candles)
    highs = []
    lows = []
    if n < 2 * k + 1:
        return highs, lows

    for confirm_idx in range(2 * k, n):
        p = confirm_idx - k
        ph = float(candles[p]["h"])
        pl = float(candles[p]["l"])
        is_sh = True
        is_sl = True
        for m in range(p - k, p + k + 1):
            if m == p:
                continue
            if float(candles[m]["h"]) >= ph:
                is_sh = False
            if float(candles[m]["l"]) <= pl:
                is_sl = False
        if is_sh:
            highs.append((p, confirm_idx, ph))
        if is_sl:
            lows.append((p, confirm_idx, pl))
    return highs, lows


# =====================================================================
# 3. COMMON TREND, REGIME, VOLATILITY, SPREAD & SPIKE EVALUATOR (C2)
# =====================================================================

def evaluate_common_trend_and_regime(
    closed_4h: list,
    closed_1h: list,
    closed_15m: list,
    spread_info: dict = None,
    coin: str = "BTC",
) -> dict:
    """
    C2 Proven Common Gate using strictly CLOSED candles:
      Hard Gates:
        - 1H EMA (42/419) & 4H EMA (11/102) directional alignment
        - ATR-normalized volatility regime bounds (0.20%-4.50%)
        - Live Bid/Ask Spread Guard (<= 8 bps)
        - Opposing 15m/1H Vertical Spike Guard
      Advisory Context (passed to AI Council without blocking healthy TRAP/FIB pullbacks):
        - 1H Close vs EMA 42, 3-bar EMA 42 slope, EMA separation/squeeze, ADX, RSI
    """
    cfg = COMMON_FILTER_CONFIG
    f1, s1 = COIN_EMA_CONFIG.get(coin, COIN_EMA_CONFIG["BTC"])["1h"]
    f4, s4 = COIN_EMA_CONFIG.get(coin, COIN_EMA_CONFIG["BTC"])["4h"]

    c1h = [float(c["c"]) for c in closed_1h]
    c4h = [float(c["c"]) for c in closed_4h]

    ema1h_fast_s = calc_ema_series(c1h, f1)
    ema1h_slow_s = calc_ema_series(c1h, s1)
    ema4h_fast_s = calc_ema_series(c4h, f4)
    ema4h_slow_s = calc_ema_series(c4h, s4)

    last_1h_close = c1h[-1]
    e1_fast = ema1h_fast_s[-1]
    e1_slow = ema1h_slow_s[-1]
    e4_fast = ema4h_fast_s[-1]
    e4_slow = ema4h_slow_s[-1]

    ema_1h_trend = "BULL" if e1_fast > e1_slow else "BEAR"
    ema_4h_trend = "BULL" if e4_fast > e4_slow else "BEAR"
    aligned_bias = (
        "BULLISH"
        if (ema_1h_trend == "BULL" and ema_4h_trend == "BULL")
        else ("BEARISH" if (ema_1h_trend == "BEAR" and ema_4h_trend == "BEAR") else "MIXED")
    )

    slope_bars = int(cfg["ema42_slope_bars"])
    if len(ema1h_fast_s) > slope_bars:
        prev_e42 = ema1h_fast_s[-1 - slope_bars]
        ema42_slope_pct = (e1_fast - prev_e42) / max(prev_e42, 1e-9)
    else:
        ema42_slope_pct = 0.0

    ema_sep_pct = abs(e1_fast - e1_slow) / max(e1_slow, 1e-9)
    in_ema_squeeze = ema_sep_pct < float(cfg["min_ema_separation_pct"])

    atr_1h_series = calc_atr_series(closed_1h, 14)
    atr_1h = atr_1h_series[-1] if atr_1h_series else (last_1h_close * 0.01)
    atr_1h_pct = atr_1h / max(last_1h_close, 1e-9)
    rsi_1h = calc_rsi_value(c1h, 14)
    adx_1h = calc_adx_value(closed_1h, 14)

    if atr_1h_pct < float(cfg["min_atr1h_pct"]):
        vol_regime = "LOW_VOL_DEAD"
    elif atr_1h_pct > float(cfg["max_atr1h_pct"]):
        vol_regime = "EXTREME_VOL"
    elif atr_1h_pct > 0.022:
        vol_regime = "HIGH_VOL"
    else:
        vol_regime = "NORMAL"

    vol_ok = vol_regime in ("NORMAL", "HIGH_VOL")

    spread_bps = float(spread_info.get("spread_bps", 999.0)) if (spread_info and spread_info.get("is_valid")) else 999.0
    spread_ok = spread_bps <= float(cfg["max_spread_bps"])

    atr_15m = calc_atr_series(closed_15m, 14)[-1] if closed_15m else (last_1h_close * 0.004)
    l15 = closed_15m[-1]
    l1h = closed_1h[-1]
    b15 = float(l15["c"]) - float(l15["o"])
    r15 = max(float(l15["h"]) - float(l15["l"]), 1e-9)
    b1h = float(l1h["c"]) - float(l1h["o"])
    r1h = max(float(l1h["h"]) - float(l1h["l"]), 1e-9)

    spike_blocks_short = (
        (b15 > 0 and b15 >= cfg["spike_15m_atr_mult"] * atr_15m and (float(l15["h"]) - float(l15["c"])) / r15 < 0.22)
        or (b1h > 0 and b1h >= cfg["spike_1h_atr_mult"] * atr_1h and (float(l1h["h"]) - float(l1h["c"])) / r1h < 0.20)
    )
    spike_blocks_long = (
        (b15 < 0 and (-b15) >= cfg["spike_15m_atr_mult"] * atr_15m and (float(l15["c"]) - float(l15["l"])) / r15 < 0.22)
        or (b1h < 0 and (-b1h) >= cfg["spike_1h_atr_mult"] * atr_1h and (float(l1h["c"]) - float(l1h["l"])) / r1h < 0.20)
    )

    block_long = []
    block_short = []
    advisory_notes = []

    if aligned_bias != "BULLISH":
        block_long.append(f"EMA_NOT_BULL ({ema_1h_trend}/{ema_4h_trend})")
    if cfg.get("require_price_vs_ema42") and last_1h_close <= e1_fast:
        block_long.append("1H_CLOSE_BELOW_EMA42")
    elif aligned_bias == "BULLISH" and last_1h_close <= e1_fast:
        advisory_notes.append("PULLBACK_BELOW_EMA42")

    if cfg.get("require_ema42_slope") and ema42_slope_pct < float(cfg["min_ema42_slope_pct"]):
        block_long.append(f"EMA42_SLOPE_WEAK ({ema42_slope_pct*100:+.3f}%)")
    if spike_blocks_long:
        block_long.append("OPPOSING_DUMP_SPIKE")

    if aligned_bias != "BEARISH":
        block_short.append(f"EMA_NOT_BEAR ({ema_1h_trend}/{ema_4h_trend})")
    if cfg.get("require_price_vs_ema42") and last_1h_close >= e1_fast:
        block_short.append("1H_CLOSE_ABOVE_EMA42")
    elif aligned_bias == "BEARISH" and last_1h_close >= e1_fast:
        advisory_notes.append("PULLBACK_ABOVE_EMA42")

    if cfg.get("require_ema42_slope") and ema42_slope_pct > -float(cfg["min_ema42_slope_pct"]):
        block_short.append(f"EMA42_SLOPE_WEAK ({ema42_slope_pct*100:+.3f}%)")
    if spike_blocks_short:
        block_short.append("OPPOSING_PUMP_SPIKE")

    if in_ema_squeeze:
        advisory_notes.append(f"EMA_SQUEEZE ({ema_sep_pct*100:.2f}%)")

    for bl in (block_long, block_short):
        if cfg.get("require_no_squeeze") and in_ema_squeeze:
            bl.append(f"EMA_SQUEEZE ({ema_sep_pct*100:.2f}%)")
        if not vol_ok:
            bl.append(f"VOL_REGIME_{vol_regime} ({atr_1h_pct*100:.2f}%)")
        if not spread_ok:
            bl.append(f"SPREAD_WIDE ({spread_bps:.1f}bps)")

    if vol_regime in ("HIGH_VOL", "EXTREME_VOL"):
        market_regime = "HIGH_VOL_CHOP"
    elif in_ema_squeeze or adx_1h < float(cfg["min_adx_trend"]):
        market_regime = "SIDEWAYS_SQUEEZE"
    elif aligned_bias == "BULLISH":
        market_regime = "TRENDING_BULL"
    elif aligned_bias == "BEARISH":
        market_regime = "TRENDING_BEAR"
    else:
        market_regime = "MIXED_TRANSITION"

    return {
        "coin": coin,
        "last_1h_close": round(last_1h_close, 6),
        "last_1h_close_ts": int(closed_1h[-1]["t"]) + TF_MS["1h"],
        "ema_1h_fast": round(e1_fast, 6),
        "ema_1h_slow": round(e1_slow, 6),
        "ema_4h_fast": round(e4_fast, 6),
        "ema_4h_slow": round(e4_slow, 6),
        "ema_1h_trend": ema_1h_trend,
        "ema_4h_trend": ema_4h_trend,
        "aligned_bias": aligned_bias,
        "ema42_slope_pct": round(ema42_slope_pct * 100.0, 4),
        "ema_sep_pct": round(ema_sep_pct * 100.0, 3),
        "in_ema_squeeze": in_ema_squeeze,
        "advisory_notes": advisory_notes,
        "atr_1h": round(atr_1h, 6),
        "atr_1h_pct": round(atr_1h_pct * 100.0, 3),
        "atr_15m": round(atr_15m, 6),
        "rsi_1h": rsi_1h,
        "adx_1h": adx_1h,
        "vol_regime": vol_regime,
        "spread_bps": round(spread_bps, 2),
        "spread_ok": spread_ok,
        "spike_blocks_long": spike_blocks_long,
        "spike_blocks_short": spike_blocks_short,
        "market_regime": market_regime,
        "allow_long": len(block_long) == 0,
        "allow_short": len(block_short) == 0,
        "block_reasons_long": block_long,
        "block_reasons_short": block_short,
    }


# =====================================================================
# 4. STANDARDIZED SETUP OBJECT & CONFLUENCE / DEDUPLICATION EVALUATOR
# =====================================================================

def make_setup_id(strategy: str, coin: str, direction: str, timeframe: str, anchor_ts: int, entry_price: float) -> str:
    raw = f"{strategy}|{coin}|{direction}|{timeframe}|{anchor_ts}|{round(entry_price, 2)}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"{strategy}_{coin}_{direction[0]}_{digest}"


def build_setup_signal(
    *,
    strategy: str,
    coin: str,
    direction: str,
    entry_price: float,
    stop_loss: float,
    targets: dict,
    setup_score: int,
    max_score: int,
    timeframe: str,
    supporting_evidence: list,
    evidence_tags: list,
    invalidation_conditions: list,
    anchor_ts: int,
    signal_timestamp: int,
    data_freshness: str,
    expiry_hours: float = 4.0,
    runaway_cancel_r: float = 2.5,
    structural_valid: bool = True,
    metadata: dict = None,
) -> dict:
    """
    Constructs and structurally validates the standardized Tradeswim v6.3 Setup object.
    Rejects any stop outside the permitted 0.5%-3.5% band (never forces an invalid stop).
    """
    entry_price = round(float(entry_price), 6)
    stop_loss = round(float(stop_loss), 6)
    r_dist = (entry_price - stop_loss) if direction == "LONG" else (stop_loss - entry_price)
    sl_dist_pct = (r_dist / max(entry_price, 1e-9)) if r_dist > 0 else 0.0

    sl_band_ok = (r_dist > 0) and (MIN_SL_DIST_PCT <= sl_dist_pct <= MAX_SL_DIST_PCT)
    is_valid = bool(structural_valid) and sl_band_ok and (data_freshness == "FRESH")

    tp1_px = round(entry_price + TP1_R_MULTIPLE * r_dist, 6) if direction == "LONG" else round(entry_price - TP1_R_MULTIPLE * r_dist, 6)
    cancel_px = round(entry_price + runaway_cancel_r * r_dist, 6) if direction == "LONG" else round(entry_price - runaway_cancel_r * r_dist, 6)

    norm_targets = dict(targets or {})
    norm_targets["tp1_target"] = tp1_px
    norm_targets["tp1_15r"] = tp1_px  # Backwards-compatible alias for chart overlay & state schema

    event_bucket_ts = int(anchor_ts // (2 * 3600_000))
    price_bucket = int(round(entry_price / max(entry_price * 0.004, 1.0)))
    event_key = f"{coin}_{direction}_{event_bucket_ts}_{price_bucket}"
    setup_id = make_setup_id(strategy, coin, direction, timeframe, anchor_ts, entry_price)

    return {
        "strategy": strategy,
        "merged_strategies": [strategy],
        "setup_id": setup_id,
        "event_key": event_key,
        "coin": coin,
        "direction": direction,
        "side": direction,
        "entry_price": entry_price,
        "limit_price": entry_price,
        "stop_loss": stop_loss,
        "sl_dist_pct": round(sl_dist_pct * 100.0, 3),
        "targets": norm_targets,
        "tp_2r": tp1_px,
        "cancel_price": cancel_px,
        "setup_score": int(setup_score),
        "max_score": int(max_score),
        "classification": "REJECTED",
        "timeframe": timeframe,
        "supporting_evidence": list(supporting_evidence),
        "evidence_tags": sorted(set(evidence_tags)),
        "invalidation_conditions": list(invalidation_conditions),
        "anchor_ts": int(anchor_ts),
        "signal_timestamp": int(signal_timestamp),
        "data_freshness": data_freshness,
        "expiry_hours": float(expiry_hours),
        "structural_valid": is_valid,
        "sl_band_ok": sl_band_ok,
        "metadata": dict(metadata or {}),
    }


def _classify_single(setup: dict) -> str:
    if not setup.get("structural_valid"):
        return "REJECTED"

    strat = setup["strategy"]
    score = int(setup["setup_score"])

    if strat == "AMD" and score < 4:
        return "REJECTED"
    if strat in ("TRAP", "FIB") and score < 3:
        return "REJECTED"
    if strat == "SMC" and score < 2:
        return "REJECTED"

    if score >= 4:
        return "STRONG"
    return "STANDARD"


def classify_and_merge_setups(raw_setups: list, amd_confluence_only: bool = None) -> list:
    """
    C2 Confluence & Deduplication Evaluator:
      - Evaluates each strategy independently, rejecting structurally invalid setups.
      - Priority order: SMC > TRAP > FIB > AMD.
      - When `amd_confluence_only=True` (v6.3 default), AMD never fires standalone trades;
        instead it boosts matching SMC/TRAP/FIB events to A+ without double-counting tags.
      - OB-overlap FIB setups (metadata.ob_fvg_confluence=True with score >= 4) also qualify for A+.
    """
    if amd_confluence_only is None:
        amd_confluence_only = bool(AMD_CONFLUENCE_ONLY)

    primary_valid = []
    amd_boosters = []

    for s in raw_setups:
        cls = _classify_single(s)
        if cls == "REJECTED":
            continue
        item = dict(s)
        item["classification"] = cls
        if item["strategy"] == "AMD" and amd_confluence_only:
            amd_boosters.append(item)
        else:
            primary_valid.append(item)

    if not primary_valid:
        return []

    prio = {"SMC": 4, "TRAP": 3, "FIB": 2, "AMD": 1}
    primary_valid.sort(key=lambda x: (prio.get(x["strategy"], 0), x["setup_score"]), reverse=True)

    merged = []
    for cand in primary_valid:
        matched_parent = None
        for parent in merged:
            if parent["coin"] != cand["coin"] or parent["direction"] != cand["direction"]:
                continue
            price_gap = abs(parent["entry_price"] - cand["entry_price"]) / max(parent["entry_price"], 1e-9)
            time_gap_ms = abs(parent["anchor_ts"] - cand["anchor_ts"])
            if parent["event_key"] == cand["event_key"] or (price_gap <= 0.006 and time_gap_ms <= 2 * 3600_000):
                matched_parent = parent
                break

        if matched_parent is None:
            # OB-Confluence FIB (54% WR in C3 backtest) qualifies as A+ if score >= 4
            if cand["strategy"] == "FIB" and cand["setup_score"] >= 4 and cand.get("metadata", {}).get("ob_fvg_confluence"):
                cand["classification"] = "A+"
            merged.append(cand)
        else:
            if cand["strategy"] not in matched_parent["merged_strategies"]:
                matched_parent["merged_strategies"].append(cand["strategy"])

            existing_tags = set(matched_parent["evidence_tags"])
            new_unique_tags = [t for t in cand["evidence_tags"] if t not in existing_tags]
            matched_parent["evidence_tags"] = sorted(existing_tags.union(new_unique_tags))

            for ev in cand["supporting_evidence"]:
                if ev not in matched_parent["supporting_evidence"]:
                    matched_parent["supporting_evidence"].append(ev)
            for inv in cand["invalidation_conditions"]:
                if inv not in matched_parent["invalidation_conditions"]:
                    matched_parent["invalidation_conditions"].append(inv)

            has_independent_confluence = (len(matched_parent["merged_strategies"]) >= 2) and (len(new_unique_tags) >= 1)
            best_score = max(matched_parent["setup_score"], cand["setup_score"])
            matched_parent["setup_score"] = best_score

            if best_score >= 4 and has_independent_confluence:
                matched_parent["classification"] = "A+"
            elif best_score >= 4 and matched_parent["classification"] != "A+":
                matched_parent["classification"] = "STRONG"

    # Attach AMD confluence boosters to matching SMC/TRAP/FIB events (never standalone)
    for amd in amd_boosters:
        for parent in merged:
            if parent["coin"] != amd["coin"] or parent["direction"] != amd["direction"]:
                continue
            price_gap = abs(parent["entry_price"] - amd["entry_price"]) / max(parent["entry_price"], 1e-9)
            time_gap_ms = abs(parent["signal_timestamp"] - amd["signal_timestamp"])
            if price_gap <= 0.008 and time_gap_ms <= 2 * 3600_000:
                if "AMD" not in parent["merged_strategies"]:
                    parent["merged_strategies"].append("AMD")
                existing_tags = set(parent["evidence_tags"])
                new_tags = [t for t in amd["evidence_tags"] if t not in existing_tags]
                parent["evidence_tags"] = sorted(existing_tags.union(new_tags))
                for ev in amd["supporting_evidence"]:
                    if ev not in parent["supporting_evidence"]:
                        parent["supporting_evidence"].append(ev)
                if parent["setup_score"] >= 3 and len(new_tags) >= 1:
                    parent["classification"] = "A+"
                break

    cls_rank = {"A+": 3, "STRONG": 2, "STANDARD": 1}
    merged.sort(key=lambda x: (cls_rank.get(x["classification"], 0), x["setup_score"]), reverse=True)
    return merged
