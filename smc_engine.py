"""
Tradeswim v5 — Zero-Lookahead Smart Money Concepts (SMC) Swing Engine
Upgrades:
  1. True Virgin OB Mitigation (stale tapped OBs auto-removed -> matches Kaggle backtest)
  2. Anti-Squeeze Regime Guard (No SHORT above EMA42 / RSI >= 54 / 1H Higher-High rally)
  3. 15m/1H Momentum Spike Guard
"""
import time
from config import (
    COIN_EMA_CONFIG,
    COIN_SMC_CONFIG,
    MOMENTUM_15M_SPIKE_ATR,
    MOMENTUM_1H_SURGE_ATR,
)


def _ema_series(values: list, period: int) -> list:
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


def check_regime_guard(coin: str, closed_1h: list, target_dir: int, rsi_1h: float) -> tuple:
    """
    Fix #1 — Anti-Squeeze / Price-vs-Fast-EMA + RSI + 1H Structure Guard.
    Stops shorting into relief rallies above EMA42 (or longing into dumps below EMA42).
    """
    if target_dir == 0 or len(closed_1h) < 60:
        return True, "CLEAR"

    fast_p = COIN_EMA_CONFIG.get(coin, {}).get("1h", (42, 419))[0]
    closes_1h = [c["c"] for c in closed_1h]
    ema_fast_now = _ema_series(closes_1h, fast_p)[-1]
    last_c = closed_1h[-1]["c"]

    if target_dir == -1:
        # 1. Price actively trading above fast EMA (short-squeeze zone)
        if last_c > ema_fast_now * 1.001:
            return False, f"PRICE_ABOVE_EMA{fast_p} (No Counter-Rally Short)"
        # 2. Bullish RSI momentum wave
        if rsi_1h >= 54.0:
            return False, f"BULLISH_RSI ({rsi_1h:.1f} >= 54)"
        # 3. Active 1H Higher-High bullish stair-step
        c1, c2, c3 = closed_1h[-1], closed_1h[-2], closed_1h[-3]
        if c1["h"] > c2["h"] > c3["h"] and c1["c"] > c1["o"] and c2["c"] > c2["o"]:
            return False, "1H_HIGHER_HIGH_BOUNCE"

    elif target_dir == 1:
        # 1. Price actively trading below fast EMA (dump zone)
        if last_c < ema_fast_now * 0.999:
            return False, f"PRICE_BELOW_EMA{fast_p} (No Catching Falling Knife)"
        # 2. Bearish RSI momentum wave
        if rsi_1h <= 46.0:
            return False, f"BEARISH_RSI ({rsi_1h:.1f} <= 46)"
        # 3. Active 1H Lower-Low bearish stair-step
        c1, c2, c3 = closed_1h[-1], closed_1h[-2], closed_1h[-3]
        if c1["l"] < c2["l"] < c3["l"] and c1["c"] < c1["o"] and c2["c"] < c2["o"]:
            return False, "1H_LOWER_LOW_DUMP"

    return True, "CLEAR"


def check_momentum_guard(closed_15m: list, closed_1h: list, target_dir: int) -> tuple:
    """
    Momentum Exhaustion / Spike Guard.
    Blocks arming/filling a trade right into a runaway opposing pump/dump.
    """
    if target_dir == 0 or len(closed_15m) < 20 or len(closed_1h) < 20:
        return True, "CLEAR"

    atr15 = _atr_series(closed_15m, 14)[-1]
    atr1h = _atr_series(closed_1h, 14)[-1]

    last15 = closed_15m[-1]
    body15 = last15["c"] - last15["o"]
    rng15 = max(last15["h"] - last15["l"], 1e-9)

    if target_dir == -1 and body15 > 0 and atr15 > 0:
        upper_wick_ratio = (last15["h"] - last15["c"]) / rng15
        if body15 >= MOMENTUM_15M_SPIKE_ATR * atr15 and upper_wick_ratio < 0.25:
            return False, f"15M_PUMP_SPIKE ({body15/atr15:.1f}x ATR)"

    if target_dir == 1 and body15 < 0 and atr15 > 0:
        lower_wick_ratio = (last15["c"] - last15["l"]) / rng15
        if (-body15) >= MOMENTUM_15M_SPIKE_ATR * atr15 and lower_wick_ratio < 0.25:
            return False, f"15M_DUMP_SPIKE ({(-body15)/atr15:.1f}x ATR)"

    last1h = closed_1h[-1]
    body1h = last1h["c"] - last1h["o"]
    rng1h = max(last1h["h"] - last1h["l"], 1e-9)

    if target_dir == -1 and body1h > 0 and atr1h > 0:
        upper_wick_1h = (last1h["h"] - last1h["c"]) / rng1h
        if body1h >= MOMENTUM_1H_SURGE_ATR * atr1h and upper_wick_1h < 0.22:
            return False, f"1H_BULL_SURGE ({body1h/atr1h:.1f}x ATR)"

    if target_dir == 1 and body1h < 0 and atr1h > 0:
        lower_wick_1h = (last1h["c"] - last1h["l"]) / rng1h
        if (-body1h) >= MOMENTUM_1H_SURGE_ATR * atr1h and lower_wick_1h < 0.22:
            return False, f"1H_BEAR_SURGE ({(-body1h)/atr1h:.1f}x ATR)"

    return True, "CLEAR"


def detect_active_obs(
    candles: list,
    tf_label: str,
    swing_k: int = 3,
    max_age: int = 80,
    max_post_tap_bars: int = 6,
) -> list:
    """
    Fix #2 — Strictly causal Valid Order Block + True Virgin Mitigation Tracker.
    Once an OB is tapped, it stays alive ONLY for `max_post_tap_bars` (for active 15m CHoCH),
    after which it is permanently removed as mitigated/spent (zero stale OB stacking!).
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

        cj = candles[j]["c"]
        hj = candles[j]["h"]
        lj = candles[j]["l"]

        # Update mitigation & drop broken/stale OBs
        kept = []
        for ob in active:
            if (j - ob["born_idx"]) > max_age:
                continue
            # Full close through OB invalidates it
            if ob["dir"] == 1 and cj < ob["low"] * 0.996:
                continue
            if ob["dir"] == -1 and cj > ob["high"] * 1.004:
                continue

            # Track first tap into virgin OB
            if j > ob["born_idx"]:
                if ob["first_tap_idx"] == -1:
                    if ob["dir"] == 1 and lj <= ob["high"]:
                        ob["first_tap_idx"] = j
                    elif ob["dir"] == -1 and hj >= ob["low"]:
                        ob["first_tap_idx"] = j

                # Drop mitigated OB once its active CHoCH window has passed
                if ob["first_tap_idx"] != -1 and (j - ob["first_tap_idx"]) > max_post_tap_bars:
                    continue

            kept.append(ob)
        active = kept

        a = atr[j]
        if a <= 0.0:
            continue

        oj = candles[j]["o"]
        body = cj - oj

        bull_fvg = (lj > candles[j - 2]["h"]) and (body > 1.0 * a)
        bear_fvg = (hj < candles[j - 2]["l"]) and (-body > 1.0 * a)
        bull_bos = sh_valid and (cj > last_sh) and (candles[j - 1]["c"] <= last_sh)
        bear_bos = sl_valid and (cj < last_sl) and (candles[j - 1]["c"] >= last_sl)

        eq_50 = 0.5 * (last_sh + last_sl) if (sh_valid and sl_valid and last_sh > last_sl) else cj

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
                            "first_tap_idx": -1,
                            "virgin": True,
                        }
                    )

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
                            "first_tap_idx": -1,
                            "virgin": True,
                        }
                    )

        if len(active) > 8:
            active = active[-8:]

    # Annotate virgin status cleanly
    for ob in active:
        ob["virgin"] = ob["first_tap_idx"] == -1

    return active


def _build_refined_ob_pool(closed_4h: list, closed_1h: list, current_price: float) -> list:
    obs_4h = detect_active_obs(closed_4h, "4H", swing_k=3, max_age=80, max_post_tap_bars=2)
    obs_1h = detect_active_obs(closed_1h, "1H", swing_k=3, max_age=140, max_post_tap_bars=6)

    for ob1 in obs_1h:
        for ob4 in obs_4h:
            if ob1["dir"] == ob4["dir"]:
                if ob1["low"] <= ob4["high"] * 1.002 and ob1["high"] >= ob4["low"] * 0.998:
                    ob1["poi"] = min(5, ob1["poi"] + 1)
                    ob1["refined"] = True
                    ob1["tf"] = "4H→1H"
                    break

    pool = []
    for ob in obs_1h + obs_4h:
        if ob["dir"] == 1 and current_price < ob["low"] * 0.992:
            continue
        if ob["dir"] == -1 and current_price > ob["high"] * 1.008:
            continue
        pool.append(ob)

    pool.sort(
        key=lambda x: (
            1 if x["refined"] else 0,
            x["poi"],
            1 if x.get("virgin", True) else 0,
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
    n = len(closed_15m)
    if n < 30:
        return None, False

    min_poi = cfg["min_poi"]
    sl_mult = cfg["sl_atr_mult"]
    k = 2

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

        sweep_ext = closed_15m[tap_idx]["l"] if target_dir == 1 else closed_15m[tap_idx]["h"]
        sl_hunt = False
        choch_lvl = 0.0
        invalidated = False
        choch_idx = -1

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
                f"SMC {ob['tf']} Fresh OB (POI {ob['poi']}) + 15m CHoCH"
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
    min_poi = cfg["min_poi"]
    sl_mult = cfg["sl_atr_mult"]
    max_dist_pct = cfg["max_ob_dist_pct"]

    candidates = []
    for ob in pool:
        if ob["dir"] != target_dir or ob["poi"] < min_poi or not ob.get("virgin", True):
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
        "trigger_label": f"SMC {ob['tf']} Virgin High-POI ({ob['poi']}) Direct OB Limit",
    }


def analyze_smc(
    coin: str,
    candles_4h: list,
    candles_1h: list,
    candles_15m: list,
    quant: dict,
) -> dict:
    """Master Tradeswim v5 SMC Analyzer with Virgin OB Mitigation + Anti-Squeeze + Spike Shield."""
    cfg = COIN_SMC_CONFIG.get(coin, COIN_SMC_CONFIG["BTC"])
    closed_4h = candles_4h[:-1] if len(candles_4h) > 40 else candles_4h
    closed_1h = candles_1h[:-1] if len(candles_1h) > 60 else candles_1h
    closed_15m = candles_15m[:-1] if len(candles_15m) > 35 else candles_15m

    live_price = float(quant["price"])
    atr_1h = float(quant["atr_1h"]) or (live_price * 0.01)
    rsi_1h = float(quant.get("rsi_1h", 50.0))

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

    reg_clear, reg_status = check_regime_guard(coin, closed_1h, target_dir, rsi_1h)
    mom_clear, mom_status = check_momentum_guard(closed_15m, closed_1h, target_dir)

    shield_clear = reg_clear and mom_clear
    if not reg_clear:
        shield_reason = f"SQUEEZE GUARD: {reg_status}"
    elif not mom_clear:
        shield_reason = f"SPIKE GUARD: {mom_status}"
    else:
        shield_reason = "CLEAR"

    setup = None
    sl_hunt_seen = False

    if target_dir != 0 and shield_clear:
        if cfg["entry_mode"] == "CHOCH_LIMIT":
            setup, sl_hunt_seen = _detect_ltf_choch_setup(
                coin, target_dir, pool, closed_15m, atr_1h, cfg
            )
        else:
            setup = _detect_direct_ob_setup(
                coin, target_dir, pool, live_price, atr_1h, cfg
            )

    if not shield_clear:
        status_txt = f"🛡 {shield_reason}"
    elif setup:
        status_txt = f"ARM READY: {setup['trigger_label']}"
    elif target_dir == 0:
        status_txt = "WAIT (1H & 4H Proven EMAs Mixed)"
    elif aligned_obs:
        ob0 = aligned_obs[0]
        v_tag = "Virgin" if ob0.get("virgin", True) else "Active-Tap"
        status_txt = f"WATCHING {v_tag} {ob0['tf']} {ob0['side']} OB (POI {ob0['poi']})"
    else:
        status_txt = "NO FRESH ALIGNED OB NEARBY"

    return {
        "coin": coin,
        "entry_mode": cfg["entry_mode"],
        "exit_mode": cfg["exit_mode"],
        "min_poi": cfg["min_poi"],
        "aligned_dir": target_dir,
        "regime_clear": reg_clear,
        "regime_status": reg_status,
        "momentum_clear": mom_clear,
        "momentum_status": mom_status,
        "shield_clear": shield_clear,
        "shield_reason": shield_reason,
        "active_obs": pool[:3],          # Clean top 3 fresh OBs only
        "aligned_ob_count": len(aligned_obs),
        "nearest_ob": nearest_ob,
        "sl_hunt_seen": sl_hunt_seen,
        "setup": setup,
        "has_setup": setup is not None,
        "checked_at": int(time.time()),
        "summary_text": status_txt,
    }
