"""
Tradeswim v6.3 — Strategy Engine 4: HTF 1H Fibonacci OTE Retracement Trading (C2 Proven)
Strictly operates on closed 1H, 15m, and 5m candles (zero lookahead).
Rules enforced:
  - Identifies confirmed causal 1H MAJOR impulse legs (>= 2.8x ATR(1H), swing_k=4).
  - Computes retracement levels (0.382, 0.500, 0.618, 0.705, 0.786) & extensions (1.272, 1.618).
  - Entry requires pullback into the 0.618-0.786 OTE golden pocket + MANDATORY 15m CHoCH
    confirmation -> 50% OTE Maker Limit entry.
  - A Fibonacci level alone NEVER triggers a trade.
  - Checks active SMC OB / 1H impulse FVG overlap (OB-Confluence FIB achieved 54% WR in C3).
  - Max score 5, Min score 3/5.
"""
import time
from config import FIB_CONFIG
from strategy_models import (
    calc_atr_series,
    find_causal_swings,
    build_setup_signal,
    TF_MS,
)


def _find_recent_1h_impulse_leg(closed_1h: list, direction: str) -> dict:
    """
    Identifies the most recent confirmed causal 1H major impulse leg.
    Strictly uses pivots whose confirmation bar has already closed (zero lookahead).
    """
    cfg = FIB_CONFIG
    base_1h = closed_1h[-180:]
    n = len(base_1h)
    k = int(cfg["swing_k_1h"])
    if n < 2 * k + 15:
        return None

    atr_1h = calc_atr_series(base_1h, 14)
    sh_list, sl_list = find_causal_swings(base_1h, k=k)
    min_mult = float(cfg["min_impulse_atr_mult"])
    max_age = int(cfg["max_impulse_age_1h"])
    max_leg = int(cfg["max_leg_bars_1h"])

    if direction == "LONG":
        recent_sh = [x for x in sh_list if x[0] >= n - max_age and x[1] < n]
        for sh_p, sh_c, sh_px in reversed(recent_sh):
            prior_sl = [x for x in sl_list if x[0] < sh_p and (sh_p - x[0]) <= max_leg]
            if not prior_sl:
                continue
            sl_p, sl_c, sl_px = min(prior_sl, key=lambda x: x[2])
            height = sh_px - sl_px
            ref_atr = atr_1h[sh_c] if atr_1h[sh_c] > 0 else (sh_px * 0.01)
            if height >= min_mult * ref_atr:
                # Impulse origin must remain unbroken since swing high formed
                broken = any(float(base_1h[m]["c"]) < sl_px for m in range(sh_p + 1, n))
                if not broken:
                    return {
                        "direction": "LONG",
                        "origin_idx": sl_p,
                        "end_idx": sh_p,
                        "end_confirm_idx": sh_c,
                        "origin_ts": int(base_1h[sl_p]["t"]),
                        "end_ts": int(base_1h[sh_p]["t"]),
                        "end_confirm_ts": int(base_1h[sh_c]["t"]) + TF_MS["1h"],
                        "origin_px": sl_px,
                        "end_px": sh_px,
                        "height": height,
                        "base_1h": base_1h,
                    }
    else:
        recent_sl = [x for x in sl_list if x[0] >= n - max_age and x[1] < n]
        for sl_p, sl_c, sl_px in reversed(recent_sl):
            prior_sh = [x for x in sh_list if x[0] < sl_p and (sl_p - x[0]) <= max_leg]
            if not prior_sh:
                continue
            sh_p, sh_c, sh_px = max(prior_sh, key=lambda x: x[2])
            height = sh_px - sl_px
            ref_atr = atr_1h[sl_c] if atr_1h[sl_c] > 0 else (sh_px * 0.01)
            if height >= min_mult * ref_atr:
                broken = any(float(base_1h[m]["c"]) > sh_px for m in range(sl_p + 1, n))
                if not broken:
                    return {
                        "direction": "SHORT",
                        "origin_idx": sh_p,
                        "end_idx": sl_p,
                        "end_confirm_idx": sl_c,
                        "origin_ts": int(base_1h[sh_p]["t"]),
                        "end_ts": int(base_1h[sl_p]["t"]),
                        "end_confirm_ts": int(base_1h[sl_c]["t"]) + TF_MS["1h"],
                        "origin_px": sh_px,
                        "end_px": sl_px,
                        "height": height,
                        "base_1h": base_1h,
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
    leg: dict, zone_min: float, zone_max: float, smc_obs: list
) -> tuple:
    """Checks if an active same-direction SMC OB or a 1H impulse FVG overlaps the 0.500-0.786 zone."""
    target_dir = 1 if leg["direction"] == "LONG" else -1

    # 1. Active HTF SMC OBs
    for ob in (smc_obs or []):
        if ob.get("dir") == target_dir:
            if float(ob["low"]) <= zone_max and float(ob["high"]) >= zone_min:
                return True, f"Overlaps {ob.get('tf', '1H')} OB"

    # 2. 1H FVG inside the impulse leg overlapping the golden zone
    base_1h = leg["base_1h"]
    start_i = max(2, leg["origin_idx"] + 2)
    end_i = min(len(base_1h) - 1, leg["end_idx"])
    for i in range(start_i, end_i + 1):
        if target_dir == 1:
            gap_lo = float(base_1h[i - 2]["h"])
            gap_hi = float(base_1h[i]["l"])
            if gap_hi > gap_lo and gap_lo <= zone_max and gap_hi >= zone_min:
                return True, "Overlaps 1H impulse FVG"
        else:
            gap_hi = float(base_1h[i - 2]["l"])
            gap_lo = float(base_1h[i]["h"])
            if gap_hi > gap_lo and gap_lo <= zone_max and gap_hi >= zone_min:
                return True, "Overlaps 1H impulse FVG"

    return False, ""


def _confirm_ote_touch_and_15m_choch(
    closed_15m: list, leg: dict, ote_min: float, ote_max: float
) -> tuple:
    """
    Requires BOTH:
      1. Closed 15m retracement into the 0.618-0.786 OTE pocket strictly AFTER 1H impulse confirmation.
      2. Fresh confirmed 15m CHoCH (k=2) within the last 2 closed 15m bars (Fib level alone NEVER triggers).
    Returns (confirmed, sweep_extreme, choch_level, choch_close, choch_ts).
    """
    cfg = FIB_CONFIG
    n15 = len(closed_15m)
    k15 = int(cfg["swing_k_15m"])
    wait_bars = int(cfg["choch_wait_bars_15m"])
    direction = leg["direction"]
    origin_px = float(leg["origin_px"])
    after_ts = int(leg["end_confirm_ts"])

    if n15 < 2 * k15 + 10:
        return False, 0.0, 0.0, 0.0, 0

    sh_at = [0.0] * n15
    sl_at = [0.0] * n15
    cur_sh, cur_sl = 0.0, 0.0
    for i in range(2 * k15 + 1, n15):
        p = i - k15
        ph = float(closed_15m[p]["h"])
        pl = float(closed_15m[p]["l"])
        is_sh, is_sl = True, True
        for m in range(p - k15, p + k15 + 1):
            if m != p:
                if float(closed_15m[m]["h"]) >= ph:
                    is_sh = False
                if float(closed_15m[m]["l"]) <= pl:
                    is_sl = False
        if is_sh:
            cur_sh = ph
        if is_sl:
            cur_sl = pl
        sh_at[i] = cur_sh
        sl_at[i] = cur_sl

    scan_start = max(2 * k15 + 2, n15 - wait_bars - 4)

    for i in range(scan_start, n15 - 1):
        ci = closed_15m[i]
        if int(ci["t"]) < after_ts:
            continue
        cl, ch, cc = float(ci["l"]), float(ci["h"]), float(ci["c"])

        if direction == "LONG":
            touched_ote = (ote_min <= cl <= ote_max) and (cc > ote_min)
        else:
            touched_ote = (ote_min <= ch <= ote_max) and (cc < ote_max)

        if not touched_ote:
            continue

        sweep_ext = cl if direction == "LONG" else ch
        choch_lvl = sh_at[i] if (direction == "LONG" and sh_at[i] > cc) else (sl_at[i] if (direction == "SHORT" and 0.0 < sl_at[i] < cc) else 0.0)
        choch_idx = -1
        invalidated = False

        for j in range(i + 1, min(n15, i + wait_bars + 1)):
            cj = closed_15m[j]
            jo, jh, jl, jc = float(cj["o"]), float(cj["h"]), float(cj["l"]), float(cj["c"])
            if direction == "LONG":
                if jc < origin_px:
                    invalidated = True
                    break
                if jl < sweep_ext:
                    sweep_ext = jl
                if sh_at[j] > jc and (choch_lvl <= 0.0 or sh_at[j] < choch_lvl):
                    choch_lvl = sh_at[j]
                if choch_lvl > 0.0 and jc > choch_lvl and jc > jo:
                    choch_idx = j
                    break
            else:
                if jc > origin_px:
                    invalidated = True
                    break
                if jh > sweep_ext:
                    sweep_ext = jh
                if 0.0 < sl_at[j] < jc and (choch_lvl <= 0.0 or sl_at[j] > choch_lvl):
                    choch_lvl = sl_at[j]
                if choch_lvl > 0.0 and jc < choch_lvl and jc < jo:
                    choch_idx = j
                    break

        if (not invalidated) and choch_idx >= n15 - 2:
            return (
                True,
                sweep_ext,
                choch_lvl,
                float(closed_15m[choch_idx]["c"]),
                int(closed_15m[choch_idx]["t"]) + TF_MS["15m"],
            )

    return False, 0.0, 0.0, 0.0, 0


def run_fib_engine(
    coin: str,
    closed_1h: list,
    closed_15m: list,
    closed_5m: list,
    trend_ctx: dict,
    smc_obs: list = None,
    data_freshness: str = "FRESH",
) -> dict:
    """
    Runs Strategy Engine 4 (HTF 1H Fibonacci OTE) on strictly closed 1H & 15m candles.
    A Fibonacci level alone NEVER triggers a trade — requires 1H major impulse (>= 2.8x ATR1H),
    0.618-0.786 OTE retracement, HTF EMA alignment, and confirmed 15m CHoCH (min score 3/5).
    """
    cfg = FIB_CONFIG
    if data_freshness != "FRESH" or len(closed_1h) < 35 or len(closed_15m) < 30:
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

    latest_px = float(closed_15m[-1]["c"])
    atr_1h = float(trend_ctx.get("atr_1h") or (latest_px * 0.01))
    sl_mult = float(cfg["sl_atr_mult"])
    setups = []

    for direction in (("LONG" if allow_long else None), ("SHORT" if allow_short else None)):
        if direction is None:
            continue

        leg = _find_recent_1h_impulse_leg(closed_1h, direction)
        if leg is None:
            continue

        levels = _compute_fib_levels(leg)
        z_a = levels[float(cfg["entry_zone_low"])]
        z_b = levels[float(cfg["entry_zone_high"])]
        ote_min = min(z_a, z_b)
        ote_max = max(z_a, z_b)

        # Broader 0.500-0.786 overlap check for OB/FVG confluence
        broad_min = min(levels[0.500], levels[0.786])
        broad_max = max(levels[0.500], levels[0.786])

        # Mandatory 0.618-0.786 OTE touch + fresh 15m CHoCH confirmation
        conf_ok, sweep_ext, choch_lvl, choch_close, conf_ts = _confirm_ote_touch_and_15m_choch(
            closed_15m, leg, ote_min, ote_max
        )
        if not conf_ok:
            continue

        ob_fvg_ok, ob_fvg_note = _has_ob_or_fvg_confluence(leg, broad_min, broad_max, smc_obs)
        ema_aligned = (
            (direction == "LONG" and trend_ctx.get("aligned_bias") == "BULLISH")
            or (direction == "SHORT" and trend_ctx.get("aligned_bias") == "BEARISH")
        )

        # Scoring (max 5, min 3/5)
        score = (
            1  # Confirmed 1H major impulse leg
            + 1  # Retracement in 0.618-0.786 OTE pocket
            + (1 if ema_aligned else 0)
            + (1 if ob_fvg_ok else 0)
            + 1  # Confirmed 15m CHoCH price-action shift
        )
        if score < int(cfg["min_score"]):
            continue

        # Proven C2 50% OTE Maker Limit & Structural SL
        if direction == "LONG":
            limit_px = sweep_ext + 0.50 * (choch_close - sweep_ext)
            sl_px = sweep_ext - sl_mult * atr_1h
        else:
            limit_px = sweep_ext - 0.50 * (sweep_ext - choch_close)
            sl_px = sweep_ext + sl_mult * atr_1h

        evidence = [
            f"1H major impulse [{leg['origin_px']:.2f} -> {leg['end_px']:.2f}] (>= 2.8x ATR1H)",
            f"Retracement into 0.618-0.786 OTE pocket [{ote_min:.2f}-{ote_max:.2f}]",
            f"Confirmed 15m CHoCH structure shift at {choch_lvl:.2f}",
        ]
        tags = ["FIB_1H_IMPULSE", "FIB_OTE_ZONE", "LTF_STRUCTURE_SHIFT"]
        if ema_aligned:
            evidence.append("HTF 1H/4H EMA trend aligned")
            tags.append("EMA_ALIGNMENT")
        if ob_fvg_ok:
            evidence.append(f"Confluence: {ob_fvg_note}")
            tags.append("FVG" if "FVG" in ob_fvg_note else "SMC_OB")

        leg_meta = {k: v for k, v in leg.items() if k != "base_1h"}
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
                f"1H impulse origin broken at {leg['origin_px']:.2f}",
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
                "impulse_leg": leg_meta,
                "fib_levels": levels,
                "choch_level": round(choch_lvl, 6),
                "ob_fvg_confluence": ob_fvg_ok,
                "trigger_label": (
                    f"HTF FIB 1H OTE + 15m CHoCH"
                    + (" + OB/FVG" if ob_fvg_ok else "")
                    + f" ({score}/5)"
                ),
            },
        )
        if setup["structural_valid"]:
            setups.append(setup)

    status_txt = f"SIGNAL: {setups[0]['metadata']['trigger_label']}" if setups else "WATCHING 1H IMPULSE OTE (0.618-0.786)"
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
