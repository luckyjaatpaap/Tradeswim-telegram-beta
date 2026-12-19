"""
Tradeswim v6.2 — Strategy Engine 4: Fibonacci Retracement Trading
Strictly operates on closed 15m and 5m candles (zero lookahead).
Rules enforced:
  - Retracement levels: 0.382, 0.500, 0.618, 0.705, 0.786.
  - Entry requires retracement into 0.500-0.786 zone + HTF EMA alignment
    + MANDATORY price-action rejection AND lower-timeframe (5m) confirmation.
  - A Fibonacci level alone NEVER triggers a trade.
  - Checks OB/FVG confluence where available.
  - Max score 5, Min score 3/5.
  - Targets: prior swing (0.0) and validated Fibonacci extensions (1.272 / 1.618).
"""
import time
from config import FIB_CONFIG
from strategy_models import (
    calc_atr_series,
    find_causal_swings,
    build_setup_signal,
    TF_MS,
)


def _find_recent_impulse_leg(closed_15m: list, direction: str) -> dict:
    """
    Identifies the most recent confirmed causal impulse leg on closed 15m candles.
    Bullish: swing_low -> swing_high with height >= min_impulse_atr_mult * ATR(15m).
    Bearish: swing_high -> swing_low with height >= min_impulse_atr_mult * ATR(15m).
    """
    cfg = FIB_CONFIG
    n = len(closed_15m)
    k = int(cfg["swing_k_15m"])
    if n < 2 * k + 15:
        return None

    atr_15m = calc_atr_series(closed_15m, 14)
    sh_list, sl_list = find_causal_swings(closed_15m, k=k)
    min_mult = float(cfg["min_impulse_atr_mult"])

    if direction == "LONG":
        # Pick most recent confirmed swing high within last 45 bars
        recent_sh = [x for x in sh_list if x[0] >= n - 45 and x[1] <= n - 2]
        for sh_p, sh_c, sh_px in reversed(recent_sh):
            prior_sl = [x for x in sl_list if x[0] < sh_p and (sh_p - x[0]) <= 50]
            if not prior_sl:
                continue
            # Deepest swing low preceding the swing high
            sl_p, sl_c, sl_px = min(prior_sl, key=lambda x: x[2])
            height = sh_px - sl_px
            ref_atr = atr_15m[sh_p] if atr_15m[sh_p] > 0 else (sh_px * 0.004)
            if height >= min_mult * ref_atr:
                # Ensure impulse origin was never broken afterward
                broken = any(float(closed_15m[m]["c"]) < sl_px for m in range(sh_p + 1, n))
                if not broken:
                    return {
                        "direction": "LONG",
                        "origin_idx": sl_p,
                        "end_idx": sh_p,
                        "origin_ts": int(closed_15m[sl_p]["t"]),
                        "end_ts": int(closed_15m[sh_p]["t"]),
                        "origin_px": sl_px,
                        "end_px": sh_px,
                        "height": height,
                    }
    else:
        recent_sl = [x for x in sl_list if x[0] >= n - 45 and x[1] <= n - 2]
        for sl_p, sl_c, sl_px in reversed(recent_sl):
            prior_sh = [x for x in sh_list if x[0] < sl_p and (sl_p - x[0]) <= 50]
            if not prior_sh:
                continue
            sh_p, sh_c, sh_px = max(prior_sh, key=lambda x: x[2])
            height = sh_px - sl_px
            ref_atr = atr_15m[sl_p] if atr_15m[sl_p] > 0 else (sh_px * 0.004)
            if height >= min_mult * ref_atr:
                broken = any(float(closed_15m[m]["c"]) > sh_px for m in range(sl_p + 1, n))
                if not broken:
                    return {
                        "direction": "SHORT",
                        "origin_idx": sh_p,
                        "end_idx": sl_p,
                        "origin_ts": int(closed_15m[sh_p]["t"]),
                        "end_ts": int(closed_15m[sl_p]["t"]),
                        "origin_px": sh_px,
                        "end_px": sl_px,
                        "height": height,
                    }

    return None


def _compute_fib_levels(leg: dict) -> dict:
    """Computes exact retracement (0.382-0.786) and extension (1.272/1.618) levels."""
    cfg = FIB_CONFIG
    h = leg["height"]
    out = {}
    if leg["direction"] == "LONG":
        for lv in cfg["levels"]:
            out[lv] = round(leg["end_px"] - lv * h, 6)
        out["prior_swing"] = round(leg["end_px"], 6)
        out["ext_1272"] = round(leg["origin_px"] + float(cfg["ext_tp1"]) * h, 6)
        out["ext_1618"] = round(leg["origin_px"] + float(cfg["ext_tp2"]) * h, 6)
    else:
        for lv in cfg["levels"]:
            out[lv] = round(leg["end_px"] + lv * h, 6)
        out["prior_swing"] = round(leg["end_px"], 6)
        out["ext_1272"] = round(leg["origin_px"] - float(cfg["ext_tp1"]) * h, 6)
        out["ext_1618"] = round(leg["origin_px"] - float(cfg["ext_tp2"]) * h, 6)
    return out


def _has_ob_or_fvg_confluence(
    closed_15m: list, leg: dict, zone_min: float, zone_max: float, smc_obs: list
) -> tuple:
    """Checks if an active same-direction SMC OB or an impulse-leg 15m FVG overlaps the 0.500-0.786 zone."""
    target_dir = 1 if leg["direction"] == "LONG" else -1

    # 1. Check active HTF SMC OBs
    for ob in (smc_obs or []):
        if ob.get("dir") == target_dir:
            if float(ob["low"]) <= zone_max and float(ob["high"]) >= zone_min:
                return True, f"Overlaps {ob.get('tf', '1H')} OB"

    # 2. Check 15m FVG inside the impulse leg overlapping the golden zone
    start_i = max(2, leg["origin_idx"] + 2)
    end_i = min(len(closed_15m) - 1, leg["end_idx"])
    for i in range(start_i, end_i + 1):
        if target_dir == 1:
            gap_lo = float(closed_15m[i - 2]["h"])
            gap_hi = float(closed_15m[i]["l"])
            if gap_hi > gap_lo and gap_lo <= zone_max and gap_hi >= zone_min:
                return True, "Overlaps 15m impulse FVG"
        else:
            gap_hi = float(closed_15m[i - 2]["l"])
            gap_lo = float(closed_15m[i]["h"])
            if gap_hi > gap_lo and gap_lo <= zone_max and gap_hi >= zone_min:
                return True, "Overlaps 15m impulse FVG"

    return False, ""


def _confirm_rejection_and_5m_shift(
    closed_15m: list, closed_5m: list, direction: str, zone_min: float, zone_max: float, since_idx: int
) -> tuple:
    """
    Requires BOTH:
      1. Price touched/entered the 0.500-0.786 zone after impulse end AND showed rejection candle.
      2. Confirmed 5m directional structure shift after the zone touch.
    Returns (ok, touch_extreme, confirm_ts, shift_close).
    """
    n15 = len(closed_15m)
    touch_idx = -1
    touch_ext = None
    rejection_ok = False

    # Find recent retracement into 0.500-0.786 zone
    for i in range(max(since_idx + 1, n15 - 12), n15):
        c = closed_15m[i]
        co, ch, cl, cc = float(c["o"]), float(c["h"]), float(c["l"]), float(c["c"])
        rng = max(ch - cl, 1e-9)
        if direction == "LONG":
            in_zone = (cl <= zone_max) and (cl >= zone_min * 0.998)
            if in_zone:
                if touch_idx == -1:
                    touch_idx = i
                    touch_ext = cl
                else:
                    touch_ext = min(touch_ext, cl)
                lower_wick = min(co, cc) - cl
                if (lower_wick / rng >= 0.30 and cc >= co) or (cc > co and (cc - co) / rng >= 0.45):
                    rejection_ok = True
        else:
            in_zone = (ch >= zone_min) and (ch <= zone_max * 1.002)
            if in_zone:
                if touch_idx == -1:
                    touch_idx = i
                    touch_ext = ch
                else:
                    touch_ext = max(touch_ext, ch)
                upper_wick = ch - max(co, cc)
                if (upper_wick / rng >= 0.30 and cc <= co) or (cc < co and (co - cc) / rng >= 0.45):
                    rejection_ok = True

    if touch_idx == -1 or not rejection_ok:
        return False, 0.0, 0, 0.0

    # Confirm 5m directional structure shift AFTER zone touch
    touch_ts = int(closed_15m[touch_idx]["t"])
    sh_5m, sl_5m = find_causal_swings(closed_5m, k=2)
    n5 = len(closed_5m)
    start_5 = -1
    for i, c in enumerate(closed_5m):
        if int(c["t"]) >= touch_ts:
            start_5 = i
            break
    if start_5 == -1:
        return False, 0.0, 0, 0.0

    for j in range(max(start_5, n5 - 10), n5):
        cj = closed_5m[j]
        cc, co = float(cj["c"]), float(cj["o"])
        if direction == "LONG":
            prior_sh = [px for _, ci, px in sh_5m if ci <= j and ci >= max(0, j - 24)]
            if prior_sh and cc > prior_sh[-1] and cc > co:
                return True, touch_ext, int(cj["t"]) + TF_MS["5m"], cc
        else:
            prior_sl = [px for _, ci, px in sl_5m if ci <= j and ci >= max(0, j - 24)]
            if prior_sl and cc < prior_sl[-1] and cc < co:
                return True, touch_ext, int(cj["t"]) + TF_MS["5m"], cc

    return False, 0.0, 0, 0.0


def run_fib_engine(
    coin: str,
    closed_15m: list,
    closed_5m: list,
    trend_ctx: dict,
    smc_obs: list = None,
    data_freshness: str = "FRESH",
) -> dict:
    """
    Runs Strategy Engine 4 (Fibonacci Retracement) on strictly closed 15m & 5m candles.
    A Fibonacci level alone NEVER triggers a trade — requires impulse + 0.500-0.786 zone +
    EMA alignment + rejection & 5m directional confirmation (min score 3/5).
    """
    cfg = FIB_CONFIG
    if data_freshness != "FRESH" or len(closed_15m) < 35 or len(closed_5m) < 25:
        return {
            "strategy": "FIB",
            "coin": coin,
            "setups": [],
            "setup": None,
            "has_setup": False,
            "summary_text": f"BLOCKED ({data_freshness})" if data_freshness != "FRESH" else "INSUFFICIENT_BARS",
        }

    allow_long = bool(trend_ctx.get("allow_long", False))
    allow_short = bool(trend_ctx.get("allow_short", False))
    if not allow_long and not allow_short:
        return {
            "strategy": "FIB",
            "coin": coin,
            "setups": [],
            "setup": None,
            "has_setup": False,
            "summary_text": "FILTERED (Common Trend/Regime)",
        }

    latest_px = float(closed_5m[-1]["c"])
    atr_1h = float(trend_ctx.get("atr_1h") or (latest_px * 0.01))
    sl_mult = float(cfg["sl_atr_mult"])
    setups = []

    for direction in (("LONG" if allow_long else None), ("SHORT" if allow_short else None)):
        if direction is None:
            continue

        leg = _find_recent_impulse_leg(closed_15m, direction)
        if leg is None:
            continue

        levels = _compute_fib_levels(leg)
        z_a = levels[float(cfg["entry_zone_low"])]
        z_b = levels[float(cfg["entry_zone_high"])]
        zone_min = min(z_a, z_b)
        zone_max = max(z_a, z_b)

        # Mandatory rejection + 5m LTF confirmation (Fib level alone NEVER triggers)
        conf_ok, touch_ext, conf_ts, shift_close = _confirm_rejection_and_5m_shift(
            closed_15m, closed_5m, direction, zone_min, zone_max, leg["end_idx"]
        )
        if not conf_ok:
            continue

        ob_fvg_ok, ob_fvg_note = _has_ob_or_fvg_confluence(closed_15m, leg, zone_min, zone_max, smc_obs)
        ema_aligned = (
            (direction == "LONG" and trend_ctx.get("aligned_bias") == "BULLISH")
            or (direction == "SHORT" and trend_ctx.get("aligned_bias") == "BEARISH")
        )

        # Scoring (max 5, min 3/5)
        score = (
            1  # Confirmed impulse leg
            + 1  # Retracement in 0.500-0.786 zone
            + (1 if ema_aligned else 0)
            + (1 if ob_fvg_ok else 0)
            + 1  # Rejection & directional 5m confirmation
        )
        if score < int(cfg["min_score"]):
            continue

        # Select structurally valid resting maker limit inside 0.500-0.786 zone
        if direction == "LONG":
            # Prefer 0.618 if below current price, else 50% retest of confirmation move clamped to zone
            cand_limit = levels[0.618] if levels[0.618] <= latest_px else 0.5 * (touch_ext + shift_close)
            limit_px = min(latest_px * 0.9995, max(zone_min, min(zone_max, cand_limit)))
            # Structural SL beyond confirmed retracement swing / impulse origin
            struct_low = min(touch_ext, leg["origin_px"]) if (limit_px - leg["origin_px"]) / limit_px <= 0.028 else touch_ext
            sl_px = struct_low - sl_mult * atr_1h
        else:
            cand_limit = levels[0.618] if levels[0.618] >= latest_px else 0.5 * (touch_ext + shift_close)
            limit_px = max(latest_px * 1.0005, min(zone_max, max(zone_min, cand_limit)))
            struct_high = max(touch_ext, leg["origin_px"]) if (leg["origin_px"] - limit_px) / limit_px <= 0.028 else touch_ext
            sl_px = struct_high + sl_mult * atr_1h

        evidence = [
            f"15m impulse leg [{leg['origin_px']:.2f} -> {leg['end_px']:.2f}]",
            f"Retracement into 0.500-0.786 zone [{zone_min:.2f}-{zone_max:.2f}]",
            "Price-action rejection + 5m directional structure confirmation",
        ]
        tags = ["FIB_IMPULSE", "FIB_GOLDEN_ZONE", "REJECTION_WICK", "LTF_STRUCTURE_SHIFT"]
        if ema_aligned:
            evidence.append("HTF 1H/4H EMA trend aligned")
            tags.append("EMA_ALIGNMENT")
        if ob_fvg_ok:
            evidence.append(f"Confluence: {ob_fvg_note}")
            tags.append("FVG" if "FVG" in ob_fvg_note else "SMC_OB")

        setup = build_setup_signal(
            strategy="FIB",
            coin=coin,
            direction=direction,
            entry_price=limit_px,
            stop_loss=sl_px,
            targets={
                "prior_swing": levels["prior_swing"],
                "fib_ext_1272": levels["ext_1272"],
                "fib_ext_1618": levels["ext_1618"],
            },
            setup_score=score,
            max_score=int(cfg["max_score"]),
            timeframe="15m",
            supporting_evidence=evidence,
            evidence_tags=tags,
            invalidation_conditions=[
                f"Impulse origin broken at {leg['origin_px']:.2f}",
                f"Stop-loss breached at {sl_px:.2f}",
                "EMA trend reversal or spike guard triggered",
            ],
            anchor_ts=int(leg["end_ts"]),
            signal_timestamp=conf_ts,
            data_freshness=data_freshness,
            expiry_hours=float(cfg["limit_expiry_hours"]),
            runaway_cancel_r=float(cfg["runaway_cancel_r"]),
            structural_valid=True,
            metadata={
                "impulse_leg": leg,
                "fib_levels": levels,
                "ob_fvg_confluence": ob_fvg_ok,
                "trigger_label": f"FIB 0.500-0.786 Retrace + 5m Conf ({score}/5)",
            },
        )
        if setup["structural_valid"]:
            setups.append(setup)

    status_txt = f"SIGNAL: {setups[0]['metadata']['trigger_label']}" if setups else "NO CONFIRMED FIB RETRACEMENT"
    result = {
        "strategy": "FIB",
        "coin": coin,
        "setups": setups,
        "setup": setups[0] if setups else None,
        "has_setup": len(setups) > 0,
        "checked_at": int(time.time()),
        "summary_text": status_txt,
    }
    return result
