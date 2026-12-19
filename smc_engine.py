"""
Tradeswim v6.2 — Strategy Engine 1: Smart Money Concepts (SMC)
Strictly uses closed 4H, 1H, and 15m candles (zero lookahead / no new OBs below 1H).
Rules enforced:
  - Valid OB: Confirmed BOS OR displacement > 1.3x ATR with FVG; last opposite candle in prior 8 bars;
    rejects abnormal OB candles > 3.5x ATR.
  - Structural invalidation (0.4% close beyond OB boundary) tracked separately from time expiry.
  - Post-tap expiry: 4H OB expires after 2 closed 4H bars; 1H OB expires after 6 closed 1H bars.
  - Non-double-counted POI Score (max 5, min 2).
  - Produces standardized Tradeswim v6.2 setup objects.
"""
import time
from config import SMC_CONFIG
from strategy_models import (
    calc_atr_series,
    find_causal_swings,
    build_setup_signal,
    TF_MS,
)


def detect_active_obs(
    candles: list,
    tf_label: str,
    swing_k: int = None,
    max_age: int = None,
    max_post_tap_bars: int = None,
) -> list:
    """
    Causal closed-candle Order Block detector for 4H and 1H ONLY.
    Permanently deletes structurally invalidated or time-expired OBs.
    """
    if tf_label not in ("4H", "1H"):
        raise ValueError("SMC Order Blocks must not be created below 1H timeframe.")

    cfg = SMC_CONFIG
    swing_k = int(swing_k if swing_k is not None else cfg["swing_k"])
    max_age = int(max_age if max_age is not None else (cfg["max_age_4h"] if tf_label == "4H" else cfg["max_age_1h"]))
    max_post_tap_bars = int(
        max_post_tap_bars
        if max_post_tap_bars is not None
        else (cfg["post_tap_expiry_4h"] if tf_label == "4H" else cfg["post_tap_expiry_1h"])
    )
    lookback = int(cfg["ob_lookback_bars"])
    disp_mult = float(cfg["disp_atr_mult"])
    max_ob_atr = float(cfg["max_ob_atr_mult"])
    inv_pct = float(cfg["invalidation_close_pct"])

    n = len(candles)
    if n < swing_k * 2 + 12:
        return []

    atr = calc_atr_series(candles, 14)
    active = []
    last_sh = float(candles[0]["h"])
    last_sl = float(candles[0]["l"])
    sh_valid = False
    sl_valid = False

    start_idx = max(swing_k * 2 + 2, n - max_age - 30)

    for j in range(swing_k * 2 + 2, n):
        # 1. Strictly causal swing pivot confirmed at bar j (pivot was at p = j - swing_k)
        p = j - swing_k
        ph = float(candles[p]["h"])
        pl = float(candles[p]["l"])
        is_sh = True
        is_sl = True
        for m in range(p - swing_k, p + swing_k + 1):
            if m == p:
                continue
            if float(candles[m]["h"]) >= ph:
                is_sh = False
            if float(candles[m]["l"]) <= pl:
                is_sl = False
        if is_sh:
            last_sh = ph
            sh_valid = True
        if is_sl:
            last_sl = pl
            sl_valid = True

        if j < start_idx:
            continue

        cj = float(candles[j]["c"])
        hj = float(candles[j]["h"])
        lj = float(candles[j]["l"])
        oj = float(candles[j]["o"])

        # 2. Permanent removal: Structural invalidation checked SEPARATELY from time expiry
        kept = []
        for ob in active:
            # (a) Structural invalidation: close beyond OB boundary by > 0.4%
            struct_broken = (
                (ob["dir"] == 1 and cj < ob["low"] * (1.0 - inv_pct))
                or (ob["dir"] == -1 and cj > ob["high"] * (1.0 + inv_pct))
            )
            if struct_broken:
                continue

            # (b) Maximum age expiry
            if (j - ob["born_idx"]) > max_age:
                continue

            # (c) Tap detection & post-tap time expiry (4H: 2 bars, 1H: 6 bars)
            if j > ob["born_idx"]:
                if ob["first_tap_idx"] == -1:
                    if ob["dir"] == 1 and lj <= ob["high"]:
                        ob["first_tap_idx"] = j
                    elif ob["dir"] == -1 and hj >= ob["low"]:
                        ob["first_tap_idx"] = j

                if ob["first_tap_idx"] != -1 and (j - ob["first_tap_idx"]) > max_post_tap_bars:
                    continue

            kept.append(ob)
        active = kept

        a = atr[j]
        if a <= 0.0:
            continue

        body = cj - oj
        # Meaningful displacement FVG
        bull_fvg_here = (lj > float(candles[j - 2]["h"])) and (body > disp_mult * a)
        bear_fvg_here = (hj < float(candles[j - 2]["l"])) and (-body > disp_mult * a)

        # Confirmed BOS (causal swing break)
        bull_bos = sh_valid and (cj > last_sh) and (float(candles[j - 1]["c"]) <= last_sh)
        bear_bos = sl_valid and (cj < last_sl) and (float(candles[j - 1]["c"]) >= last_sl)

        eq_50 = 0.5 * (last_sh + last_sl) if (sh_valid and sl_valid and last_sh > last_sl) else cj

        # 3. Bullish OB creation
        if bull_bos or bull_fvg_here:
            found = -1
            for b in range(j - 1, max(-1, j - 1 - lookback), -1):
                if float(candles[b]["c"]) < float(candles[b]["o"]):
                    rng = float(candles[b]["h"]) - float(candles[b]["l"])
                    if 0.0 < rng <= max_ob_atr * atr[b]:
                        found = b
                        break
            if found != -1:
                has_fvg = bool(bull_fvg_here)
                if not has_fvg:
                    for m in range(found + 2, j + 1):
                        m_body = float(candles[m]["c"]) - float(candles[m]["o"])
                        if float(candles[m]["l"]) > float(candles[m - 2]["h"]) and m_body > 0.8 * atr[m]:
                            has_fvg = True
                            break
                ob_l = float(candles[found]["l"])
                ob_h = float(candles[found]["h"])
                in_discount = bool(sh_valid and sl_valid and (0.5 * (ob_l + ob_h) <= eq_50))
                # Base POI components (max 4 here; +1 HTF overlap added during refinement -> max 5)
                poi = 1 + (1 if has_fvg else 0) + (1 if bull_bos else 0) + (1 if in_discount else 0)
                active.append(
                    {
                        "tf": tf_label,
                        "dir": 1,
                        "side": "BULL",
                        "low": round(ob_l, 6),
                        "high": round(ob_h, 6),
                        "poi": poi,
                        "has_fvg": has_fvg,
                        "has_bos": bool(bull_bos),
                        "in_zone": in_discount,
                        "refined": False,
                        "born_idx": j,
                        "born_ts": int(candles[j]["t"]),
                        "first_tap_idx": -1,
                        "virgin": True,
                    }
                )

        # 4. Bearish OB creation
        elif bear_bos or bear_fvg_here:
            found = -1
            for b in range(j - 1, max(-1, j - 1 - lookback), -1):
                if float(candles[b]["c"]) > float(candles[b]["o"]):
                    rng = float(candles[b]["h"]) - float(candles[b]["l"])
                    if 0.0 < rng <= max_ob_atr * atr[b]:
                        found = b
                        break
            if found != -1:
                has_fvg = bool(bear_fvg_here)
                if not has_fvg:
                    for m in range(found + 2, j + 1):
                        m_body = float(candles[m]["o"]) - float(candles[m]["c"])
                        if float(candles[m]["h"]) < float(candles[m - 2]["l"]) and m_body > 0.8 * atr[m]:
                            has_fvg = True
                            break
                ob_l = float(candles[found]["l"])
                ob_h = float(candles[found]["h"])
                in_premium = bool(sh_valid and sl_valid and (0.5 * (ob_l + ob_h) >= eq_50))
                poi = 1 + (1 if has_fvg else 0) + (1 if bear_bos else 0) + (1 if in_premium else 0)
                active.append(
                    {
                        "tf": tf_label,
                        "dir": -1,
                        "side": "BEAR",
                        "low": round(ob_l, 6),
                        "high": round(ob_h, 6),
                        "poi": poi,
                        "has_fvg": has_fvg,
                        "has_bos": bool(bear_bos),
                        "in_zone": in_premium,
                        "refined": False,
                        "born_idx": j,
                        "born_ts": int(candles[j]["t"]),
                        "first_tap_idx": -1,
                        "virgin": True,
                    }
                )

        if len(active) > 10:
            active = active[-10:]

    for ob in active:
        ob["virgin"] = ob["first_tap_idx"] == -1

    return active


def build_refined_ob_pool(closed_4h: list, closed_1h: list, ref_price: float) -> list:
    """Builds 4H + 1H OB pool with +1 overlap bonus (capped at max 5, zero double-counting)."""
    obs_4h = detect_active_obs(closed_4h, "4H")
    obs_1h = detect_active_obs(closed_1h, "1H")
    inv_pct = float(SMC_CONFIG["invalidation_close_pct"])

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
        if ob["dir"] == 1 and ref_price < ob["low"] * (1.0 - inv_pct):
            continue
        if ob["dir"] == -1 and ref_price > ob["high"] * (1.0 + inv_pct):
            continue
        pool.append(ob)

    pool.sort(
        key=lambda x: (
            1 if x["refined"] else 0,
            x["poi"],
            1 if x.get("virgin", True) else 0,
            -abs(0.5 * (x["low"] + x["high"]) - ref_price),
        ),
        reverse=True,
    )
    return pool


def _find_structural_liquidity_target(
    closed_1h: list, closed_4h: list, direction: str, entry_price: float, min_dist: float
) -> float:
    """Finds the nearest confirmed structural swing liquidity target in trade direction."""
    sh_1h, sl_1h = find_causal_swings(closed_1h[-120:], k=3)
    sh_4h, sl_4h = find_causal_swings(closed_4h[-80:], k=3)

    if direction == "LONG":
        cands = [p for _, _, p in (sh_1h + sh_4h) if p >= entry_price + min_dist]
        return round(min(cands), 6) if cands else round(entry_price + 2.5 * min_dist, 6)
    else:
        cands = [p for _, _, p in (sl_1h + sl_4h) if p <= entry_price - min_dist]
        return round(max(cands), 6) if cands else round(entry_price - 2.5 * min_dist, 6)


def _detect_smc_choch_setup(
    coin: str,
    target_dir: int,
    pool: list,
    closed_15m: list,
    closed_1h: list,
    closed_4h: list,
    atr_1h: float,
    data_freshness: str,
) -> tuple:
    cfg = SMC_CONFIG
    n = len(closed_15m)
    if n < 30:
        return None, False

    min_poi = int(cfg["min_score"])
    sl_mult = float(cfg["sl_atr_mult"])
    k = 2

    sh_at = [0.0] * n
    sl_at = [0.0] * n
    liq_highs = []
    liq_lows = []
    cur_sh = 0.0
    cur_sl = 0.0

    for i in range(k * 2 + 1, n):
        p = i - k
        ph = float(closed_15m[p]["h"])
        pl = float(closed_15m[p]["l"])
        is_sh = True
        is_sl = True
        for m in range(p - k, p + k + 1):
            if m == p:
                continue
            if float(closed_15m[m]["h"]) >= ph:
                is_sh = False
            if float(closed_15m[m]["l"]) <= pl:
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
            if int(c["t"]) < ob["born_ts"]:
                continue
            if target_dir == 1 and float(c["l"]) <= ob_h and float(c["c"]) >= ob_l:
                tap_idx = i
                break
            if target_dir == -1 and float(c["h"]) >= ob_l and float(c["c"]) <= ob_h:
                tap_idx = i
                break

        if tap_idx == -1:
            continue

        sweep_ext = float(closed_15m[tap_idx]["l"]) if target_dir == 1 else float(closed_15m[tap_idx]["h"])
        sl_hunt = False
        choch_lvl = 0.0
        invalidated = False
        choch_idx = -1

        if target_dir == 1:
            if float(closed_15m[tap_idx]["l"]) < ob_l and float(closed_15m[tap_idx]["c"]) >= ob_l:
                sl_hunt = True
            for liq_i, lv in liq_lows[-10:]:
                if liq_i <= tap_idx and ob_l * 0.985 <= lv <= ob_h * 1.015:
                    if float(closed_15m[tap_idx]["l"]) < lv and float(closed_15m[tap_idx]["c"]) > lv:
                        sl_hunt = True
            if sh_at[tap_idx] > float(closed_15m[tap_idx]["c"]):
                choch_lvl = sh_at[tap_idx]
        else:
            if float(closed_15m[tap_idx]["h"]) > ob_h and float(closed_15m[tap_idx]["c"]) <= ob_h:
                sl_hunt = True
            for liq_i, hv in liq_highs[-10:]:
                if liq_i <= tap_idx and ob_l * 0.985 <= hv <= ob_h * 1.015:
                    if float(closed_15m[tap_idx]["h"]) > hv and float(closed_15m[tap_idx]["c"]) < hv:
                        sl_hunt = True
            if 0.0 < sl_at[tap_idx] < float(closed_15m[tap_idx]["c"]):
                choch_lvl = sl_at[tap_idx]

        for j in range(tap_idx + 1, n):
            cj = closed_15m[j]
            cc, co, ch, cl = float(cj["c"]), float(cj["o"]), float(cj["h"]), float(cj["l"])
            if target_dir == 1:
                if cc < ob_l * (1.0 - float(cfg["invalidation_close_pct"])):
                    invalidated = True
                    break
                if cl < sweep_ext:
                    sweep_ext = cl
                if cl < ob_l and cc >= ob_l:
                    sl_hunt = True
                if sh_at[j] > cc and (choch_lvl <= 0.0 or sh_at[j] < choch_lvl):
                    choch_lvl = sh_at[j]
                if choch_lvl > 0.0 and cc > choch_lvl and cc > co:
                    choch_idx = j
                    break
            else:
                if cc > ob_h * (1.0 + float(cfg["invalidation_close_pct"])):
                    invalidated = True
                    break
                if ch > sweep_ext:
                    sweep_ext = ch
                if ch > ob_h and cc <= ob_h:
                    sl_hunt = True
                if 0.0 < sl_at[j] < cc and (choch_lvl <= 0.0 or sl_at[j] > choch_lvl):
                    choch_lvl = sl_at[j]
                if choch_lvl > 0.0 and cc < choch_lvl and cc < co:
                    choch_idx = j
                    break

        if sl_hunt:
            any_sl_hunt = True

        # Fresh confirmed CHoCH within last 2 closed 15m candles
        if invalidated or choch_idx < n - 2:
            continue

        choch_close = float(closed_15m[choch_idx]["c"])
        direction = "LONG" if target_dir == 1 else "SHORT"

        if target_dir == 1:
            limit_px = sweep_ext + 0.50 * (choch_close - sweep_ext)
            sl_px = min(sweep_ext, ob_l) - sl_mult * atr_1h
        else:
            limit_px = sweep_ext - 0.50 * (sweep_ext - choch_close)
            sl_px = max(sweep_ext, ob_h) + sl_mult * atr_1h

        r_dist = abs(limit_px - sl_px)
        struct_tp = _find_structural_liquidity_target(closed_1h, closed_4h, direction, limit_px, 1.5 * r_dist)

        evidence = [f"Valid {ob['tf']} {ob['side']} OB [{ob_l:.2f}-{ob_h:.2f}] (POI {ob['poi']}/5)"]
        tags = ["SMC_OB", "LTF_STRUCTURE_SHIFT"]
        if ob["has_fvg"]:
            evidence.append("Meaningful displacement FVG")
            tags.append("FVG")
        if ob["has_bos"]:
            evidence.append("Confirmed HTF BOS")
            tags.append("BOS")
        if ob["in_zone"]:
            evidence.append("Discount/Premium aligned")
            tags.append("PREMIUM_DISCOUNT")
        if ob["refined"]:
            evidence.append("4H->1H same-direction OB overlap")
            tags.append("HTF_OB_OVERLAP")
        if sl_hunt:
            evidence.append("Liquidity sweep / SL hunt at OB")
            tags.append("LIQUIDITY_SWEEP")
        evidence.append(f"Confirmed 15m CHoCH at {choch_lvl:.2f}")

        invalidations = [
            f"Close beyond OB boundary ({ob_l if target_dir == 1 else ob_h:.2f}) by > 0.4%",
            f"Stop-loss breached at {sl_px:.2f}",
            "1H/4H EMA trend reversal or spike shield triggered",
            f"Price runs {cfg['runaway_cancel_r']}R without retest",
        ]

        sig_ts = int(closed_15m[choch_idx]["t"]) + TF_MS["15m"]
        setup = build_setup_signal(
            strategy="SMC",
            coin=coin,
            direction=direction,
            entry_price=limit_px,
            stop_loss=sl_px,
            targets={"structural_liquidity": struct_tp},
            setup_score=int(ob["poi"]),
            max_score=int(cfg["max_score"]),
            timeframe="15m",
            supporting_evidence=evidence,
            evidence_tags=tags,
            invalidation_conditions=invalidations,
            anchor_ts=int(ob["born_ts"]),
            signal_timestamp=sig_ts,
            data_freshness=data_freshness,
            expiry_hours=float(cfg["limit_expiry_hours"]),
            runaway_cancel_r=float(cfg["runaway_cancel_r"]),
            structural_valid=True,
            metadata={
                "ob": ob,
                "poi_score": int(ob["poi"]),
                "sl_hunt": sl_hunt,
                "choch_level": round(choch_lvl, 6),
                "trigger_label": (
                    f"SMC {ob['tf']} OB (POI {ob['poi']}/5) + 15m CHoCH"
                    + (" + SL HUNT" if sl_hunt else "")
                ),
            },
        )
        if setup["structural_valid"]:
            return setup, any_sl_hunt

    return None, any_sl_hunt


def run_smc_engine(
    coin: str,
    closed_4h: list,
    closed_1h: list,
    closed_15m: list,
    trend_ctx: dict,
    data_freshness: str = "FRESH",
) -> dict:
    """
    Runs Strategy Engine 1 (SMC) on strictly closed 4H, 1H, and 15m candles.
    Respects common trend filters and returns standardized setup list + OB metadata for charts.
    """
    ref_price = float(closed_15m[-1]["c"]) if closed_15m else float(trend_ctx["last_1h_close"])
    atr_1h = float(trend_ctx.get("atr_1h") or (ref_price * 0.01))

    pool = build_refined_ob_pool(closed_4h, closed_1h, ref_price)

    allow_long = bool(trend_ctx.get("allow_long", False))
    allow_short = bool(trend_ctx.get("allow_short", False))
    target_dir = 1 if allow_long else (-1 if allow_short else 0)

    aligned_obs = [ob for ob in pool if target_dir != 0 and ob["dir"] == target_dir]
    nearest_ob = None
    if aligned_obs:
        nearest_ob = min(aligned_obs, key=lambda x: abs(0.5 * (x["low"] + x["high"]) - ref_price))
    elif pool:
        nearest_ob = min(pool, key=lambda x: abs(0.5 * (x["low"] + x["high"]) - ref_price))

    setups = []
    sl_hunt_seen = False

    if data_freshness == "FRESH" and target_dir != 0:
        setup, sl_hunt_seen = _detect_smc_choch_setup(
            coin, target_dir, pool, closed_15m, closed_1h, closed_4h, atr_1h, data_freshness
        )
        if setup is not None:
            setups.append(setup)

    if data_freshness != "FRESH":
        status_txt = f"BLOCKED ({data_freshness})"
    elif setups:
        status_txt = f"SIGNAL: {setups[0]['metadata']['trigger_label']}"
    elif target_dir == 0:
        reasons = trend_ctx.get("block_reasons_long") if trend_ctx.get("aligned_bias") == "BULLISH" else trend_ctx.get("block_reasons_short")
        first_r = reasons[0] if reasons else "TREND_MIXED"
        status_txt = f"FILTERED ({first_r})"
    elif aligned_obs:
        ob0 = aligned_obs[0]
        v_tag = "Virgin" if ob0.get("virgin", True) else "Active-Tap"
        status_txt = f"WATCHING {v_tag} {ob0['tf']} {ob0['side']} OB (POI {ob0['poi']}/5)"
    else:
        status_txt = "NO FRESH ALIGNED OB NEARBY"

    result = {
        "strategy": "SMC",
        "coin": coin,
        "active_obs": pool[:4],
        "aligned_ob_count": len(aligned_obs),
        "nearest_ob": nearest_ob,
        "sl_hunt_seen": sl_hunt_seen,
        "setups": setups,
        "setup": setups[0] if setups else None,
        "has_setup": len(setups) > 0,
        "checked_at": int(time.time()),
        "summary_text": status_txt,
    }
    return result
