"""
Tradeswim v7 — Module 5: Engine C (Fibonacci Scalping)
Identifies strong 5m impulse movements and retracements to 0.382 / 0.500 / 0.618 / 0.705.
Prioritizes the 0.500-0.618 retracement zone.
Rules enforced:
  - NEVER trades a Fibonacci level without a valid 5m impulse (>= 2.4x ATR 5m).
  - Requires at least ONE additional confirmation:
      * Order-block or FVG overlap
      * Local liquidity sweep
      * BOS / CHoCH
      * Strong rejection candle
      * Volume confirmation (RVOL >= 1.15)
  - Requires 1m entry confirmation + structural SL + exact 1:1.2 RR TP.
  - Also exposes active 0.500-0.618 Fib zones so Signal Scorer can check Fib confluence for SMC/TRAP.
"""
import time
from v7_scalper.config_v7 import FIB_SCALP_CFG, INITIAL_RR_RATIO, CONTRACT_SPECS
from v7_scalper.market_data import TF_MS
from v7_scalper.mtf_analyzer import (
    calc_atr_series,
    calc_relative_volume_series,
    find_causal_swings,
    detect_recent_fvgs,
    check_1m_entry_confirmation,
)


def _round_tick(price: float) -> float:
    tick = float(CONTRACT_SPECS["tick_size"])
    return round(round(float(price) / tick) * tick, 2)


def _find_5m_impulse_leg(closed_5m: list, direction: str) -> dict:
    """Strictly causal 5m impulse leg finder (pivot confirmed before current bar)."""
    cfg = FIB_SCALP_CFG
    n = len(closed_5m)
    k = int(cfg["swing_k_5m"])
    if n < 2 * k + 15:
        return None

    atr_5m = calc_atr_series(closed_5m, 14)
    sh_list, sl_list = find_causal_swings(closed_5m, k=k)
    min_mult = float(cfg["min_impulse_atr_mult"])
    max_age = int(cfg["max_impulse_age_5m"])

    if direction == "LONG":
        recent_sh = [x for x in sh_list if x[0] >= n - max_age and x[1] < n]
        for sh_p, sh_c, sh_px in reversed(recent_sh):
            prior_sl = [x for x in sl_list if x[0] < sh_p and (sh_p - x[0]) <= 30]
            if not prior_sl:
                continue
            sl_p, _, sl_px = min(prior_sl, key=lambda x: x[2])
            height = sh_px - sl_px
            ref_atr = atr_5m[sh_c] if atr_5m[sh_c] > 0 else (sh_px * 0.002)
            if height >= min_mult * ref_atr:
                # Origin must not have been broken since impulse peak
                if not any(float(closed_5m[m]["c"]) < sl_px for m in range(sh_p + 1, n)):
                    return {
                        "direction": "LONG",
                        "origin_idx": sl_p,
                        "end_idx": sh_p,
                        "end_confirm_idx": sh_c,
                        "origin_ts": int(closed_5m[sl_p]["t"]),
                        "end_ts": int(closed_5m[sh_p]["t"]),
                        "origin_px": sl_px,
                        "end_px": sh_px,
                        "height": height,
                    }
    else:
        recent_sl = [x for x in sl_list if x[0] >= n - max_age and x[1] < n]
        for sl_p, sl_c, sl_px in reversed(recent_sl):
            prior_sh = [x for x in sh_list if x[0] < sl_p and (sl_p - x[0]) <= 30]
            if not prior_sh:
                continue
            sh_p, _, sh_px = max(prior_sh, key=lambda x: x[2])
            height = sh_px - sl_px
            ref_atr = atr_5m[sl_c] if atr_5m[sl_c] > 0 else (sh_px * 0.002)
            if height >= min_mult * ref_atr:
                if not any(float(closed_5m[m]["c"]) > sh_px for m in range(sl_p + 1, n)):
                    return {
                        "direction": "SHORT",
                        "origin_idx": sh_p,
                        "end_idx": sl_p,
                        "end_confirm_idx": sl_c,
                        "origin_ts": int(closed_5m[sh_p]["t"]),
                        "end_ts": int(closed_5m[sl_p]["t"]),
                        "origin_px": sh_px,
                        "end_px": sl_px,
                        "height": height,
                    }

    return None


def _compute_fib_levels(leg: dict) -> dict:
    h = leg["height"]
    levels = {}
    if leg["direction"] == "LONG":
        for lv in FIB_SCALP_CFG["levels"]:
            levels[lv] = _round_tick(leg["end_px"] - lv * h)
    else:
        for lv in FIB_SCALP_CFG["levels"]:
            levels[lv] = _round_tick(leg["end_px"] + lv * h)
    return levels


def run_fib_scalp_engine(
    closed_5m: list,
    closed_1m: list,
    mtf_ctx: dict,
    smc_obs: list = None,
) -> dict:
    """
    Runs Engine C (Fibonacci Scalping) on closed 5m and 1m candles.
    """
    cfg = FIB_SCALP_CFG
    n5 = len(closed_5m)
    if n5 < 40 or len(closed_1m) < 20:
        return {"engine": "FIB_SCALP", "active_fib_zones": [], "candidates": [], "summary": "INSUFFICIENT_BARS"}

    atr_5m = calc_atr_series(closed_5m, 14)
    rvol_5m = calc_relative_volume_series(closed_5m, 20)
    fvgs_5m = detect_recent_fvgs(closed_5m, lookback=24)
    sh5, sl5 = find_causal_swings(closed_5m, k=2)

    a5_now = atr_5m[-1] if atr_5m[-1] > 0 else float(closed_5m[-1]["c"]) * 0.002
    sl_buf = float(cfg["sl_atr_buffer_5m"]) * a5_now

    active_fib_zones = []
    candidates = []

    for direction in ("LONG", "SHORT"):
        leg = _find_5m_impulse_leg(closed_5m, direction)
        if leg is None:
            continue

        levels = _compute_fib_levels(leg)
        prio_lo = min(levels[0.500], levels[0.618])
        prio_hi = max(levels[0.500], levels[0.618])
        allow_lo = min(levels[0.382], levels[0.705])
        allow_hi = max(levels[0.382], levels[0.705])

        active_fib_zones.append(
            {
                "direction": direction,
                "priority_low": prio_lo,
                "priority_high": prio_hi,
                "allowed_low": allow_lo,
                "allowed_high": allow_hi,
                "levels": levels,
                "origin_px": leg["origin_px"],
                "end_px": leg["end_px"],
            }
        )

        # Look for recent retracement into 0.382-0.705 (prioritizing 0.500-0.618) after impulse confirmation
        touch_idx = -1
        touch_ext = None
        in_priority = False
        rejection_candle = False
        local_sweep = False

        scan_start = max(leg["end_confirm_idx"], n5 - 5)
        for i in range(scan_start, n5):
            ci = closed_5m[i]
            o, h, l, c = float(ci["o"]), float(ci["h"]), float(ci["l"]), float(ci["c"])
            rng = max(h - l, 1e-9)

            if direction == "LONG":
                touched = (allow_lo * 0.9995 <= l <= allow_hi) and (c >= allow_lo * 0.999)
                if touched:
                    touch_idx = i
                    touch_ext = l if touch_ext is None else min(touch_ext, l)
                    if prio_lo * 0.9995 <= l <= prio_hi * 1.0005:
                        in_priority = True
                    lw = min(o, c) - l
                    if (lw / rng >= 0.33 and c >= o) or (c > o and (c - o) / rng >= 0.50):
                        rejection_candle = True
                    # Local sweep of recent minor 5m low inside pullback
                    if any(ci_s < i and l < lv and c > lv for _, ci_s, lv in sl5[-6:]):
                        local_sweep = True
            else:
                touched = (allow_lo <= h <= allow_hi * 1.0005) and (c <= allow_hi * 1.001)
                if touched:
                    touch_idx = i
                    touch_ext = h if touch_ext is None else max(touch_ext, h)
                    if prio_lo * 0.9995 <= h <= prio_hi * 1.0005:
                        in_priority = True
                    uw = h - max(o, c)
                    if (uw / rng >= 0.33 and c <= o) or (c < o and (o - c) / rng >= 0.50):
                        rejection_candle = True
                    if any(ci_s < i and h > hv and c < hv for _, ci_s, hv in sh5[-6:]):
                        local_sweep = True

        if touch_idx == -1:
            continue

        # Check OB / FVG overlap with retracement zone
        ob_overlap = any(
            ob.get("dir") == direction and float(ob["low"]) <= allow_hi and float(ob["high"]) >= allow_lo
            for ob in (smc_obs or [])
        )
        fvg_overlap = any(
            f["dir"] == direction and f["low"] <= allow_hi and f["high"] >= allow_lo
            for f in fvgs_5m
        )

        # Mandatory 1-minute confirmation
        touch_ts = int(closed_5m[touch_idx]["t"])
        conf_1m = check_1m_entry_confirmation(closed_1m, direction, touch_ts)
        if not conf_1m["confirmed"]:
            continue

        has_bos_choch = conf_1m["reason"] == "1M_MICRO_CHOCH"
        rvol_peak = max(rvol_5m[touch_idx], conf_1m.get("rvol_1m", 1.0))
        vol_conf = rvol_peak >= 1.15

        # Require AT LEAST ONE additional confirmation beyond the Fibonacci level itself
        confirmations = []
        if ob_overlap:
            confirmations.append("5m Order-Block overlap")
        if fvg_overlap:
            confirmations.append("5m FVG overlap")
        if local_sweep:
            confirmations.append("Pullback liquidity sweep")
        if has_bos_choch:
            confirmations.append("1m BOS/CHoCH shift")
        if rejection_candle:
            confirmations.append("5m rejection candle")
        if vol_conf:
            confirmations.append(f"Relative volume ({rvol_peak:.2f}x)")

        if not confirmations:
            continue

        # Structural SL beyond confirmed pullback extreme
        entry_px = _round_tick(conf_1m["confirm_price"])
        if direction == "LONG":
            sl_px = _round_tick(touch_ext - sl_buf)
            sl_dist = entry_px - sl_px
            tp_px = _round_tick(entry_px + sl_dist * INITIAL_RR_RATIO)
        else:
            sl_px = _round_tick(touch_ext + sl_buf)
            sl_dist = sl_px - entry_px
            tp_px = _round_tick(entry_px - sl_dist * INITIAL_RR_RATIO)

        if sl_dist <= 0:
            continue

        zone_tag = "0.500-0.618 Golden Zone" if in_priority else "0.382-0.705 Fib Zone"
        evidence = [
            f"5m impulse [{leg['origin_px']:.1f} -> {leg['end_px']:.1f}] retraced to {zone_tag}",
            f"Additional confirmations: {', '.join(confirmations)}",
            f"1m entry confirmation ({conf_1m['reason']}) at {entry_px:.1f}",
        ]

        candidates.append(
            {
                "strategy": "FIB_SCALP",
                "direction": direction,
                "order_type": "LIMIT_RETEST",
                "entry_price": entry_px,
                "stop_loss": sl_px,
                "take_profit": tp_px,
                "invalidation_price": _round_tick(touch_ext),
                "sl_dist": round(sl_dist, 2),
                "sl_dist_pct": round((sl_dist / max(entry_px, 1e-9)) * 100.0, 4),
                "rr_ratio": INITIAL_RR_RATIO,
                "anchor_ts": int(leg["end_ts"]),
                "signal_ts": int(conf_1m["confirm_ts"]),
                "flags": {
                    "liquidity_sweep": bool(local_sweep),
                    "bos_choch": bool(has_bos_choch),
                    "confirm_1m": True,
                    "rvol_expansion": bool(vol_conf),
                    "fib_confluence": True,
                    "fib_in_priority_zone": bool(in_priority),
                    "amd_confluence": False,
                    "has_ob": bool(ob_overlap),
                    "has_fvg": bool(fvg_overlap),
                },
                "rvol_peak": round(rvol_peak, 3),
                "evidence": evidence,
                "metadata": {
                    "impulse_leg": leg,
                    "fib_levels": levels,
                    "in_priority_zone": in_priority,
                    "confirmations": confirmations,
                    "confirm_1m": conf_1m,
                },
            }
        )

    summary = (
        f"SIGNAL: {candidates[0]['direction']} @ {candidates[0]['entry_price']:.1f}"
        if candidates
        else f"WATCHING ({len(active_fib_zones)} active 5m Fib impulses)"
    )
    result = {
        "engine": "FIB_SCALP",
        "active_fib_zones": active_fib_zones,
        "candidates": candidates,
        "checked_at": int(time.time()),
        "summary": summary,
    }
    return result
