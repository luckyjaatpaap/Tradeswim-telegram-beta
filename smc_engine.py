"""
Tradeswim v4 — Zero-Lookahead Smart Money Concepts (SMC) Swing Engine
100% Pure Python (zero numpy/pandas needed on Render).
Matches our 9.3-year proven Numba SMC Swing v2 backtest logic:
  - BTC: V2-3/V2-4/V2-5 (4H->1H OB + 15m CHoCH + 50% OTE Limit + 0.6x ATR(1H) SL)
  - ETH: V2-8 (4H->1H High POI 3+ Direct OB Edge Limit + 0.6x ATR(1H) SL)
"""
import time
from config import COIN_SMC_CONFIG


def _atr_series(candles: list, period: int = 14) -> list:
    n = len(candles)
    if n == 0:
        return []
    out = [0.0] * n
    out[0] = max(candles[0]["h"] - candles[0]["l"], 1e-9)
    tr_sum = out[0]
    for i in range(1, n):
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        tr = max(h - l, abs(h - pc), abs(l - pc))
        if i <= period:
            tr_sum += tr
            out[i] = tr_sum / (i + 1)
        else:
            out[i] = (out[i - 1] * (period - 1) + tr) / period
    return out


def detect_active_obs(candles: list, tf_label: str, swing_k: int = 3, max_age: int = 80) -> list:
    """
    Strictly causal (closed-candle) Valid Order Block + POI Score (1..4) detector.
    Returns active unmitigated OBs sorted newest first.
    """
    n = len(candles)
    if n < swing_k * 2 + 10:
        return []

    atr = _atr_series(candles, 14)
    active = []
    last_sh = candles[0]["h"]
    last_sl = candles[0]["l"]
    sh_valid = False
    sl_valid = False

    start_idx = max(swing_k * 2 + 2, n - max_age - 30)

    for j in range(swing_k * 2 + 2, n):
        # 1. Causal swing pivot confirmed at j (pivot was at p = j - swing_k)
        p = j - swing_k
        ph = candles[p]["h"]
        pl = candles[p]["l"]
        is_sh = True
        is_sl = True
        for m in range(p - swing_k, p + swing_k + 1):
            if m == p:
                continue
            if candles[m]["h"] >= ph:
                is_sh = False
            if candles[m]["l"] <= pl:
                is_sl = False
        if is_sh:
            last_sh = ph
            sh_valid = True
        if is_sl:
            last_sl = pl
            sl_valid = True

        if j < start_idx:
            continue

        # 2. Invalidate broken or expired existing OBs using closed bar j
        cj = candles[j]["c"]
        kept = []
        for ob in active:
            if (j - ob["born_idx"]) > max_age:
                continue
            if ob["dir"] == 1 and cj < ob["low"] * 0.996:
                continue
            if ob["dir"] == -1 and cj > ob["high"] * 1.004:
                continue
            kept.append(ob)
        active = kept

        a = atr[j]
        if a <= 0.0:
            continue

        oj = candles[j]["o"]
        hj = candles[j]["h"]
        lj = candles[j]["l"]
        body = cj - oj

        bull_fvg = (lj > candles[j - 2]["h"]) and (body > 1.0 * a)
        bear_fvg = (hj < candles[j - 2]["l"]) and (-body > 1.0 * a)
        bull_bos = sh_valid and (cj > last_sh) and (candles[j - 1]["c"] <= last_sh)
        bear_bos = sl_valid and (cj < last_sl) and (candles[j - 1]["c"] >= last_sl)

        eq_50 = 0.5 * (last_sh + last_sl) if (sh_valid and sl_valid and last_sh > last_sl) else cj

        # 3. Valid Bullish OB
        if bull_bos or (bull_fvg and body > 1.3 * a):
            found = -1
            for b in range(j - 1, max(0, j - 9), -1):
                if candles[b]["c"] < candles[b]["o"]:
                    rng = candles[b]["h"] - candles[b]["l"]
                    if 0.0 < rng <= 3.5 * atr[b]:
                        found = b
                        break
            if found != -1:
                has_fvg = 1 if bull_fvg else 0
                if not has_fvg:
                    for m in range(found + 2, j + 1):
                        if candles[m]["l"] > candles[m - 2]["h"]:
                            has_fvg = 1
                            break
                if has_fvg or bull_bos:
                    ob_l = candles[found]["l"]
                    ob_h = candles[found]["h"]
                    in_disc = 1 if (sh_valid and sl_valid and 0.5 * (ob_l + ob_h) <= eq_50) else 0
                    poi = 1 + has_fvg + (1 if bull_bos else 0) + in_disc
                    active.append(
                        {
                            "tf": tf_label,
                            "dir": 1,
                            "side": "BULL",
                            "low": round(ob_l, 6),
                            "high": round(ob_h, 6),
                            "poi": poi,
                            "has_fvg": bool(has_fvg),
                            "has_bos": bool(bull_bos),
                            "in_zone": bool(in_disc),
                            "refined": False,
                            "born_idx": j,
                            "born_ts": int(candles[j]["t"]),
                        }
                    )

        # 4. Valid Bearish OB
        elif bear_bos or (bear_fvg and (-body) > 1.3 * a):
            found = -1
            for b in range(j - 1, max(0, j - 9), -1):
                if candles[b]["c"] > candles[b]["o"]:
                    rng = candles[b]["h"] - candles[b]["l"]
                    if 0.0 < rng <= 3.5 * atr[b]:
                        found = b
                        break
            if found != -1:
                has_fvg = 1 if bear_fvg else 0
                if not has_fvg:
                    for m in range(found + 2, j + 1):
                        if candles[m]["h"] < candles[m - 2]["l"]:
                            has_fvg = 1
                            break
                if has_fvg or bear_bos:
                    ob_l = candles[found]["l"]
                    ob_h = candles[found]["h"]
                    in_prem = 1 if (sh_valid and sl_valid and 0.5 * (ob_l + ob_h) >= eq_50) else 0
                    poi = 1 + has_fvg + (1 if bear_bos else 0) + in_prem
                    active.append(
                        {
                            "tf": tf_label,
                            "dir": -1,
                            "side": "BEAR",
                            "low": round(ob_l, 6),
                            "high": round(ob_h, 6),
                            "poi": poi,
                            "has_fvg": bool(has_fvg),
                            "has_bos": bool(bear_bos),
                            "in_zone": bool(in_prem),
                            "refined": False,
                            "born_idx": j,
                            "born_ts": int(candles[j]["t"]),
                        }
                    )

        if len(active) > 10:
            active = active[-10:]

    return active


def _build_refined_ob_pool(closed_4h: list, closed_1h: list, current_price: float) -> list:
    """Marks 4H Macro OBs first, then refines with 1H OBs (never below 15m)."""
    obs_4h = detect_active_obs(closed_4h, "4H", swing_k=3, max_age=80)
    obs_1h = detect_active_obs(closed_1h, "1H", swing_k=3, max_age=160)

    # Top-down refinement bonus: 1H OB inside a same-direction 4H OB gets +1 POI
    for ob1 in obs_1h:
        for ob4 in obs_4h:
            if ob1["dir"] == ob4["dir"]:
                if ob1["low"] <= ob4["high"] * 1.002 and ob1["high"] >= ob4["low"] * 0.998:
                    ob1["poi"] = min(5, ob1["poi"] + 1)
                    ob1["refined"] = True
                    ob1["tf"] = "4H→1H"
                    break

    # Final price sanity filter using latest 1H close
    pool = []
    for ob in obs_1h + obs_4h:
        if ob["dir"] == 1 and current_price < ob["low"] * 0.992:
            continue
        if ob["dir"] == -1 and current_price > ob["high"] * 1.008:
            continue
        pool.append(ob)

    # Sort: refined/higher POI first, then closer to current price
    pool.sort(
        key=lambda x: (
            1 if x["refined"] else 0,
            x["poi"],
            -abs(0.5 * (x["low"] + x["high"]) - current_price),
        ),
        reverse=True,
    )
    return pool


def _detect_ltf_choch_setup(
    coin: str,
    target_dir: int,
    pool: list,
    closed_15m: list,
    atr_1h: float,
    cfg: dict,
):
    """
    BTC V2-3 / V2-4 / V2-5 Engine:
    Checks if a valid 4H->1H OB was tapped in recent 15m candles, tracks SL Hunting,
    and triggers ONLY when a confirmed 15m CHoCH closes on the last 1-2 closed bars.
    Arms a 50% OTE Retest Limit Order with 0.6x ATR(1H) SL buffer.
    """
    n = len(closed_15m)
    if n < 30:
        return None, False

    min_poi = cfg["min_poi"]
    sl_mult = cfg["sl_atr_mult"]
    k = 2

    # Precompute causal 15m swing highs & lows at every bar
    sh_at = [0.0] * n
    sl_at = [0.0] * n
    liq_highs = []
    liq_lows = []
    cur_sh = 0.0
    cur_sl = 0.0

    for i in range(k * 2 + 1, n):
        p = i - k
        ph = closed_15m[p]["h"]
        pl = closed_15m[p]["l"]
        is_sh = True
        is_sl = True
        for m in range(p - k, p + k + 1):
            if m == p:
                continue
            if closed_15m[m]["h"] >= ph:
                is_sh = False
            if closed_15m[m]["l"] <= pl:
                is_sl = False
        if is_sh:
            cur_sh = ph
            liq_highs.append((i, ph))
        if is_sl:
            cur_sl = pl
            liq_lows.append((i, pl))
        sh_at[i] = cur_sh
        sl_at[i] = cur_sl

    eligible_obs = [ob for ob in pool if ob["dir"] == target_dir and ob["poi"] >= min_poi]
    if not eligible_obs:
        return None, False

    look_start = max(k * 2 + 2, n - 24)
    any_sl_hunt = False

    for ob in eligible_obs:
        ob_l, ob_h = ob["low"], ob["high"]

        # Find earliest tap inside [look_start .. n-2]
        tap_idx = -1
        for i in range(look_start, n - 1):
            c = closed_15m[i]
            if c["t"] < ob["born_ts"]:
                continue
            if target_dir == 1 and c["l"] <= ob_h and c["c"] >= ob_l:
                tap_idx = i
                break
            if target_dir == -1 and c["h"] >= ob_l and c["c"] <= ob_h:
                tap_idx = i
                break

        if tap_idx == -1:
            continue

        # Walk forward from tap_idx to check invalidation, SL Hunt, and 15m CHoCH
        sweep_ext = closed_15m[tap_idx]["l"] if target_dir == 1 else closed_15m[tap_idx]["h"]
        sl_hunt = False
        choch_lvl = 0.0
        invalidated = False
        choch_idx = -1

        # Check resting liquidity sweep at tap
        if target_dir == 1:
            if closed_15m[tap_idx]["l"] < ob_l and closed_15m[tap_idx]["c"] >= ob_l:
                sl_hunt = True
            for liq_i, lv in liq_lows[-10:]:
                if liq_i <= tap_idx and ob_l * 0.985 <= lv <= ob_h * 1.015:
                    if closed_15m[tap_idx]["l"] < lv and closed_15m[tap_idx]["c"] > lv:
                        sl_hunt = True
            if sh_at[tap_idx] > closed_15m[tap_idx]["c"]:
                choch_lvl = sh_at[tap_idx]
        else:
            if closed_15m[tap_idx]["h"] > ob_h and closed_15m[tap_idx]["c"] <= ob_h:
                sl_hunt = True
            for liq_i, hv in liq_highs[-10:]:
                if liq_i <= tap_idx and ob_l * 0.985 <= hv <= ob_h * 1.015:
                    if closed_15m[tap_idx]["h"] > hv and closed_15m[tap_idx]["c"] < hv:
                        sl_hunt = True
            if 0.0 < sl_at[tap_idx] < closed_15m[tap_idx]["c"]:
                choch_lvl = sl_at[tap_idx]

        for j in range(tap_idx + 1, n):
            cj = closed_15m[j]
            if target_dir == 1:
                if cj["c"] < ob_l - 0.5 * atr_1h:
                    invalidated = True
                    break
                if cj["l"] < sweep_ext:
                    sweep_ext = cj["l"]
                if cj["l"] < ob_l and cj["c"] >= ob_l:
                    sl_hunt = True
                if sh_at[j] > cj["c"] and (choch_lvl <= 0.0 or sh_at[j] < choch_lvl):
                    choch_lvl = sh_at[j]
                if choch_lvl > 0.0 and cj["c"] > choch_lvl and cj["c"] > cj["o"]:
                    choch_idx = j
                    break
            else:
                if cj["c"] > ob_h + 0.5 * atr_1h:
                    invalidated = True
                    break
                if cj["h"] > sweep_ext:
                    sweep_ext = cj["h"]
                if cj["h"] > ob_h and cj["c"] <= ob_h:
                    sl_hunt = True
                if 0.0 < sl_at[j] < cj["c"] and (choch_lvl <= 0.0 or sl_at[j] > choch_lvl):
                    choch_lvl = sl_at[j]
                if choch_lvl > 0.0 and cj["c"] < choch_lvl and cj["c"] < cj["o"]:
                    choch_idx = j
                    break

        if sl_hunt:
            any_sl_hunt = True

        # Only trigger if CHoCH confirmed freshly on the last 2 closed 15m candles
        if invalidated or choch_idx < n - 2:
            continue

        choch_close = closed_15m[choch_idx]["c"]
        if target_dir == 1:
            limit_px = sweep_ext + 0.50 * (choch_close - sweep_ext)
            sl_px = min(sweep_ext, ob_l) - sl_mult * atr_1h
            r_dist = limit_px - sl_px
            tp_2r = limit_px + 2.0 * r_dist
            cancel_px = limit_px + 2.5 * r_dist
        else:
            limit_px = sweep_ext - 0.50 * (sweep_ext - choch_close)
            sl_px = max(sweep_ext, ob_h) + sl_mult * atr_1h
            r_dist = sl_px - limit_px
            tp_2r = limit_px - 2.0 * r_dist
            cancel_px = limit_px - 2.5 * r_dist

        sl_pct = abs(limit_px - sl_px) / max(limit_px, 1e-9)
        if not (0.005 <= sl_pct <= 0.07):
            continue

        is_a_plus = (ob["poi"] >= 3) or sl_hunt
        setup = {
            "setup_key": f"{coin}_{'L' if target_dir == 1 else 'S'}_CHOCH_{ob['born_ts']}_{closed_15m[choch_idx]['t']}",
            "coin": coin,
            "side": "LONG" if target_dir == 1 else "SHORT",
            "entry_mode": "CHOCH_LIMIT",
            "exit_mode": cfg["exit_mode"],
            "trail_atr_mult": cfg["trail_atr_mult"],
            "ob": ob,
            "poi_score": ob["poi"],
            "sl_hunt": sl_hunt,
            "is_a_plus": is_a_plus,
            "choch_level": round(choch_lvl, 6),
            "limit_price": round(limit_px, 6),
            "stop_loss": round(sl_px, 6),
            "tp_2r": round(tp_2r, 6),
            "cancel_price": round(cancel_px, 6),
            "sl_dist_pct": round(sl_pct * 100.0, 2),
            "expiry_hours": cfg["limit_expiry_hours"],
            "trigger_label": (
                f"SMC {ob['tf']} OB (POI {ob['poi']}) + 15m CHoCH"
                + (" + SL HUNT" if sl_hunt else "")
            ),
        }
        return setup, any_sl_hunt

    return None, any_sl_hunt


def _detect_direct_ob_setup(
    coin: str,
    target_dir: int,
    pool: list,
    live_price: float,
    atr_1h: float,
    cfg: dict,
):
    """
    ETH V2-8 Engine:
    Selects the best unmitigated High-POI (3+) 4H->1H OB sitting outside current price
    and arms a Direct OB Edge Maker Limit Order with 0.6x ATR(1H) SL + No-BE Wide Trail.
    """
    min_poi = cfg["min_poi"]
    sl_mult = cfg["sl_atr_mult"]
    max_dist_pct = cfg["max_ob_dist_pct"]

    candidates = []
    for ob in pool:
        if ob["dir"] != target_dir or ob["poi"] < min_poi:
            continue
        if target_dir == 1:
            if live_price <= ob["high"]:
                continue
            dist_pct = ((live_price - ob["high"]) / max(live_price, 1e-9)) * 100.0
            limit_px = ob["high"]
            sl_px = ob["low"] - sl_mult * atr_1h
        else:
            if live_price >= ob["low"]:
                continue
            dist_pct = ((ob["low"] - live_price) / max(live_price, 1e-9)) * 100.0
            limit_px = ob["low"]
            sl_px = ob["high"] + sl_mult * atr_1h

        if dist_pct < 0.15 or dist_pct > max_dist_pct:
            continue

        sl_pct = abs(limit_px - sl_px) / max(limit_px, 1e-9)
        if not (0.005 <= sl_pct <= 0.07):
            continue

        candidates.append((dist_pct, ob, limit_px, sl_px, sl_pct))

    if not candidates:
        return None

    # Pick highest POI (and closest if tied)
    candidates.sort(key=lambda x: (-x[1]["poi"], x[0]))
    dist_pct, ob, limit_px, sl_px, sl_pct = candidates[0]

    r_dist = abs(limit_px - sl_px)
    if target_dir == 1:
        tp_2r = limit_px + 2.0 * r_dist
        cancel_px = limit_px + 3.0 * r_dist
    else:
        tp_2r = limit_px - 2.0 * r_dist
        cancel_px = limit_px - 3.0 * r_dist

    is_a_plus = (ob["poi"] >= 4) or ob["refined"]
    return {
        "setup_key": f"{coin}_{'L' if target_dir == 1 else 'S'}_OB_{ob['tf']}_{ob['born_ts']}",
        "coin": coin,
        "side": "LONG" if target_dir == 1 else "SHORT",
        "entry_mode": "DIRECT_OB_LIMIT",
        "exit_mode": cfg["exit_mode"],
        "trail_atr_mult": cfg["trail_atr_mult"],
        "ob": ob,
        "poi_score": ob["poi"],
        "sl_hunt": False,
        "is_a_plus": is_a_plus,
        "choch_level": 0.0,
        "limit_price": round(limit_px, 6),
        "stop_loss": round(sl_px, 6),
        "tp_2r": round(tp_2r, 6),
        "cancel_price": round(cancel_px, 6),
        "sl_dist_pct": round(sl_pct * 100.0, 2),
        "dist_to_ob_pct": round(dist_pct, 2),
        "expiry_hours": cfg["limit_expiry_hours"],
        "trigger_label": f"SMC {ob['tf']} High-POI ({ob['poi']}) Direct OB Limit",
    }


def analyze_smc(
    coin: str,
    candles_4h: list,
    candles_1h: list,
    candles_15m: list,
    quant: dict,
) -> dict:
    """
    Master Tradeswim v4 SMC Analyzer.
    Strictly evaluates closed 4H, 1H, 15m candles (zero look-ahead).
    """
    cfg = COIN_SMC_CONFIG.get(coin, COIN_SMC_CONFIG["BTC"])
    closed_4h = candles_4h[:-1] if len(candles_4h) > 40 else candles_4h
    closed_1h = candles_1h[:-1] if len(candles_1h) > 60 else candles_1h
    closed_15m = candles_15m[:-1] if len(candles_15m) > 35 else candles_15m

    live_price = float(quant["price"])
    atr_1h = float(quant["atr_1h"]) or (live_price * 0.01)

    pool = _build_refined_ob_pool(closed_4h, closed_1h, live_price)

    aligned = quant.get("aligned_bias", "MIXED")
    target_dir = 1 if aligned == "BULLISH" else (-1 if aligned == "BEARISH" else 0)

    aligned_obs = [ob for ob in pool if target_dir != 0 and ob["dir"] == target_dir]
    nearest_ob = None
    if aligned_obs:
        nearest_ob = min(
            aligned_obs,
            key=lambda x: abs(0.5 * (x["low"] + x["high"]) - live_price),
        )
    elif pool:
        nearest_ob = min(
            pool,
            key=lambda x: abs(0.5 * (x["low"] + x["high"]) - live_price),
        )

    setup = None
    sl_hunt_seen = False

    # Only generate actionable SMC setups when Proven Dual EMA (1H + 4H) is aligned
    if target_dir != 0:
        if cfg["entry_mode"] == "CHOCH_LIMIT":
            setup, sl_hunt_seen = _detect_ltf_choch_setup(
                coin, target_dir, pool, closed_15m, atr_1h, cfg
            )
        else:
            setup = _detect_direct_ob_setup(
                coin, target_dir, pool, live_price, atr_1h, cfg
            )

    if setup:
        status_txt = f"ARM READY: {setup['trigger_label']}"
    elif target_dir == 0:
        status_txt = "WAIT (1H & 4H Proven EMAs Mixed)"
    elif aligned_obs:
        ob0 = aligned_obs[0]
        status_txt = f"WATCHING {ob0['tf']} {ob0['side']} OB (POI {ob0['poi']})"
    else:
        status_txt = "NO VALID ALIGNED OB NEARBY"

    return {
        "coin": coin,
        "entry_mode": cfg["entry_mode"],
        "exit_mode": cfg["exit_mode"],
        "min_poi": cfg["min_poi"],
        "aligned_dir": target_dir,
        "active_obs": pool[:4],          # Top 4 OBs for HD chart plotting
        "aligned_ob_count": len(aligned_obs),
        "nearest_ob": nearest_ob,
        "sl_hunt_seen": sl_hunt_seen,
        "setup": setup,
        "has_setup": setup is not None,
        "checked_at": int(time.time()),
        "summary_text": status_txt,
    }
