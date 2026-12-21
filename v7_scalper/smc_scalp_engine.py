"""
Tradeswim v7 — Module 3: Engine A (SMC Quick Scalping)
Strictly operates on closed 15m, 5m, and 1m candles (zero lookahead).
Does NOT require a fresh 1H order block for every trade.
Entry sequence:
  1. Identify relevant liquidity (5m/15m swings + EQH/EQL + BSL/SSL).
  2. Detect liquidity sweep or valid structural breakout (BOS/CHoCH).
  3. Confirm displacement (>= 1.15x ATR 5m).
  4. Identify valid refined 5m order block (+ FVG overlap where relevant).
  5. Detect clean retest of OB/FVG zone without structural invalidation.
  6. Confirm entry on closed 1m candles.
  7. Calculate structural SL and exact 1:1.2 initial RR TP.
"""
import time
from v7_scalper.config_v7 import SMC_SCALP_CFG, INITIAL_RR_RATIO, CONTRACT_SPECS
from v7_scalper.market_data import TF_MS
from v7_scalper.mtf_analyzer import (
    calc_atr_series,
    calc_relative_volume_series,
    find_causal_swings,
    find_equal_levels,
    detect_recent_fvgs,
    check_1m_entry_confirmation,
)


def _round_tick(price: float) -> float:
    tick = float(CONTRACT_SPECS["tick_size"])
    return round(round(float(price) / tick) * tick, 2)


def detect_5m_refined_obs(closed_5m: list) -> list:
    """
    Causal closed-candle 5m Order Block detector.
    Detects valid bullish/bearish OBs created by BOS/CHoCH or displacement + FVG.
    Removes structurally invalidated or expired OBs.
    """
    cfg = SMC_SCALP_CFG
    n = len(closed_5m)
    k = int(cfg["swing_k_5m"])
    if n < 2 * k + 15:
        return []

    atr = calc_atr_series(closed_5m, 14)
    disp_mult = float(cfg["disp_atr_mult"])
    lookback = int(cfg["ob_lookback_bars"])
    max_ob_atr = float(cfg["max_ob_atr_mult"])
    max_age = int(cfg["ob_max_age_5m"])

    active = []
    last_sh = float(closed_5m[0]["h"])
    last_sl = float(closed_5m[0]["l"])
    sh_v, sl_v = False, False
    start_idx = max(2 * k + 2, n - max_age - 20)

    for j in range(2 * k + 2, n):
        p = j - k
        ph = float(closed_5m[p]["h"])
        pl = float(closed_5m[p]["l"])
        is_sh, is_sl = True, True
        for m in range(p - k, p + k + 1):
            if m == p:
                continue
            if float(closed_5m[m]["h"]) >= ph:
                is_sh = False
            if float(closed_5m[m]["l"]) <= pl:
                is_sl = False
        if is_sh:
            last_sh, sh_v = ph, True
        if is_sl:
            last_sl, sl_v = pl, True

        if j < start_idx:
            continue

        o, h, l, c = float(closed_5m[j]["o"]), float(closed_5m[j]["h"]), float(closed_5m[j]["l"]), float(closed_5m[j]["c"])

        # Remove invalidated or expired OBs
        kept = []
        for ob in active:
            if (j - ob["born_idx"]) > max_age:
                continue
            if ob["dir"] == "LONG" and c < ob["low"] * 0.9985:
                continue
            if ob["dir"] == "SHORT" and c > ob["high"] * 1.0015:
                continue
            kept.append(ob)
        active = kept

        a = atr[j]
        if a <= 0.0:
            continue

        body = c - o
        bull_disp = body >= disp_mult * a
        bear_disp = (-body) >= disp_mult * a
        bull_fvg = (l > float(closed_5m[j - 2]["h"])) and bull_disp
        bear_fvg = (h < float(closed_5m[j - 2]["l"])) and bear_disp
        bull_bos = sh_v and (c > last_sh) and (float(closed_5m[j - 1]["c"]) <= last_sh)
        bear_bos = sl_v and (c < last_sl) and (float(closed_5m[j - 1]["c"]) >= last_sl)

        if (bull_bos and body > 0.7 * a) or bull_fvg:
            found = -1
            for b in range(j - 1, max(-1, j - 1 - lookback), -1):
                if float(closed_5m[b]["c"]) < float(closed_5m[b]["o"]):
                    rng = float(closed_5m[b]["h"]) - float(closed_5m[b]["l"])
                    if 0.0 < rng <= max_ob_atr * atr[b]:
                        found = b
                        break
            if found != -1:
                active.append(
                    {
                        "dir": "LONG",
                        "low": _round_tick(closed_5m[found]["l"]),
                        "high": _round_tick(closed_5m[found]["h"]),
                        "born_idx": j,
                        "born_ts": int(closed_5m[j]["t"]),
                        "has_fvg": bool(bull_fvg),
                        "has_bos": bool(bull_bos),
                        "has_disp": bool(bull_disp),
                        "broken_level": round(last_sh, 2) if bull_bos else 0.0,
                    }
                )
        elif (bear_bos and (-body) > 0.7 * a) or bear_fvg:
            found = -1
            for b in range(j - 1, max(-1, j - 1 - lookback), -1):
                if float(closed_5m[b]["c"]) > float(closed_5m[b]["o"]):
                    rng = float(closed_5m[b]["h"]) - float(closed_5m[b]["l"])
                    if 0.0 < rng <= max_ob_atr * atr[b]:
                        found = b
                        break
            if found != -1:
                active.append(
                    {
                        "dir": "SHORT",
                        "low": _round_tick(closed_5m[found]["l"]),
                        "high": _round_tick(closed_5m[found]["h"]),
                        "born_idx": j,
                        "born_ts": int(closed_5m[j]["t"]),
                        "has_fvg": bool(bear_fvg),
                        "has_bos": bool(bear_bos),
                        "has_disp": bool(bear_disp),
                        "broken_level": round(last_sl, 2) if bear_bos else 0.0,
                    }
                )

        if len(active) > 10:
            active = active[-10:]

    return active


def _detect_prior_liquidity_sweep(
    closed_5m: list,
    swings_5m: list,
    eq_levels: list,
    direction: str,
    window_start: int,
    window_end: int,
) -> tuple:
    """Checks if BSL/SSL or EQH/EQL liquidity was swept during setup formation or retest."""
    for i in range(max(2, window_start), min(len(closed_5m), window_end + 1)):
        ci = closed_5m[i]
        ch, cl, cc = float(ci["h"]), float(ci["l"]), float(ci["c"])

        if direction == "LONG":
            # Sell-side liquidity sweep (swing lows or EQL)
            for eq in eq_levels:
                if eq["confirm_idx"] < i and cl < eq["level"] * 0.9997 and cc > eq["level"] * 0.9995:
                    return True, f"EQL sell-side liquidity sweep at {eq['level']:.1f}"
            for _, c_idx, lv in swings_5m:
                if c_idx < i and (i - c_idx) <= 40 and cl < lv * 0.9997 and cc > lv:
                    return True, f"5m SSL sweep below {lv:.1f}"
        else:
            # Buy-side liquidity sweep (swing highs or EQH)
            for eq in eq_levels:
                if eq["confirm_idx"] < i and ch > eq["level"] * 1.0003 and cc < eq["level"] * 1.0005:
                    return True, f"EQH buy-side liquidity sweep at {eq['level']:.1f}"
            for _, c_idx, hv in swings_5m:
                if c_idx < i and (i - c_idx) <= 40 and ch > hv * 1.0003 and cc < hv:
                    return True, f"5m BSL sweep above {hv:.1f}"

    return False, ""


def run_smc_scalp_engine(
    closed_15m: list,
    closed_5m: list,
    closed_1m: list,
    mtf_ctx: dict,
) -> dict:
    """
    Runs Engine A (SMC Quick Scalping) on closed 15m, 5m, and 1m candles.
    Produces independent LONG/SHORT candidates with explicit evidence flags for the 100-pt scorer.
    """
    cfg = SMC_SCALP_CFG
    n5 = len(closed_5m)
    if n5 < 40 or len(closed_1m) < 20:
        return {"engine": "SMC_SCALP", "active_obs": [], "candidates": [], "summary": "INSUFFICIENT_BARS"}

    active_obs = detect_5m_refined_obs(closed_5m)
    atr_5m = calc_atr_series(closed_5m, 14)
    rvol_5m = calc_relative_volume_series(closed_5m, 20)
    sh_5m, sl_5m = find_causal_swings(closed_5m, k=int(cfg["swing_k_5m"]))
    eqh_5m = find_equal_levels(sh_5m, tol_pct=float(cfg["eq_tolerance_pct"]))
    eql_5m = find_equal_levels(sl_5m, tol_pct=float(cfg["eq_tolerance_pct"]))
    fvgs_5m = detect_recent_fvgs(closed_5m, lookback=20)

    a5_now = atr_5m[-1] if atr_5m[-1] > 0 else float(closed_5m[-1]["c"]) * 0.002
    sl_buf = float(cfg["sl_atr_buffer_5m"]) * a5_now

    candidates = []

    for direction in ("LONG", "SHORT"):
        dir_obs = [ob for ob in reversed(active_obs) if ob["dir"] == direction]
        if not dir_obs:
            continue

        best_cand = None
        for ob in dir_obs[:4]:
            ob_l, ob_h = ob["low"], ob["high"]

            # Step 5: Detect recent retest into OB (or adjacent FVG) within last 4 closed 5m bars
            retest_idx = -1
            retest_ext = None
            for i in range(max(ob["born_idx"] + 1, n5 - 4), n5):
                ci = closed_5m[i]
                cl, ch, cc = float(ci["l"]), float(ci["h"]), float(ci["c"])
                if direction == "LONG":
                    if cl <= ob_h * 1.0004 and cc >= ob_l * 0.9992:
                        retest_idx = i
                        retest_ext = cl if retest_ext is None else min(retest_ext, cl)
                else:
                    if ch >= ob_l * 0.9996 and cc <= ob_h * 1.0008:
                        retest_idx = i
                        retest_ext = ch if retest_ext is None else max(retest_ext, ch)

            if retest_idx == -1:
                continue

            # Step 6: Mandatory 1-minute entry confirmation after OB retest bar opened
            retest_ts = int(closed_5m[retest_idx]["t"])
            ref_lvl = ob_l if direction == "LONG" else ob_h
            conf_1m = check_1m_entry_confirmation(closed_1m, direction, retest_ts, reference_level=ref_lvl)
            if not conf_1m["confirmed"]:
                continue

            # Check liquidity sweep (during OB formation or during retest)
            sw_pool = sl_5m if direction == "LONG" else sh_5m
            eq_pool = eql_5m if direction == "LONG" else eqh_5m
            swept, sweep_note = _detect_prior_liquidity_sweep(
                closed_5m, sw_pool, eq_pool, direction, max(2, ob["born_idx"] - 6), retest_idx
            )

            # Check FVG overlap with OB
            fvg_overlap = any(
                f["dir"] == direction and f["low"] <= ob_h * 1.001 and f["high"] >= ob_l * 0.999
                for f in fvgs_5m
            )

            # Step 7: Entry price, structural SL & exact 1.2R TP
            entry_px = _round_tick(conf_1m["confirm_price"])
            if direction == "LONG":
                invalidation = min(ob_l, retest_ext)
                sl_px = _round_tick(invalidation - sl_buf)
                sl_dist = entry_px - sl_px
                tp_px = _round_tick(entry_px + sl_dist * INITIAL_RR_RATIO)
            else:
                invalidation = max(ob_h, retest_ext)
                sl_px = _round_tick(invalidation + sl_buf)
                sl_dist = sl_px - entry_px
                tp_px = _round_tick(entry_px - sl_dist * INITIAL_RR_RATIO)

            if sl_dist <= 0:
                continue

            rvol_peak = max(rvol_5m[ob["born_idx"]], rvol_5m[retest_idx], conf_1m.get("rvol_1m", 1.0))

            evidence = [
                f"5m {direction} OB [{ob_l:.1f}-{ob_h:.1f}] retested",
                f"1m confirmation: {conf_1m['reason']} at {entry_px:.1f}",
            ]
            if ob["has_bos"]:
                evidence.append(f"5m BOS/CHoCH confirmed past {ob['broken_level']:.1f}")
            if ob["has_disp"]:
                evidence.append("Displacement candle confirmed")
            if ob["has_fvg"] or fvg_overlap:
                evidence.append("Fair Value Gap confluence")
            if swept:
                evidence.append(sweep_note)

            best_cand = {
                "strategy": "SMC_SCALP",
                "direction": direction,
                "order_type": "LIMIT_RETEST",
                "entry_price": entry_px,
                "stop_loss": sl_px,
                "take_profit": tp_px,
                "invalidation_price": _round_tick(invalidation),
                "sl_dist": round(sl_dist, 2),
                "sl_dist_pct": round((sl_dist / max(entry_px, 1e-9)) * 100.0, 4),
                "rr_ratio": INITIAL_RR_RATIO,
                "anchor_ts": int(ob["born_ts"]),
                "signal_ts": int(conf_1m["confirm_ts"]),
                "flags": {
                    "liquidity_sweep": bool(swept),
                    "bos_choch": bool(ob["has_bos"] or conf_1m["reason"] == "1M_MICRO_CHOCH"),
                    "confirm_1m": True,
                    "rvol_expansion": bool(rvol_peak >= 1.15),
                    "fib_confluence": False,
                    "amd_confluence": False,
                    "has_ob": True,
                    "has_fvg": bool(ob["has_fvg"] or fvg_overlap),
                },
                "rvol_peak": round(rvol_peak, 3),
                "evidence": evidence,
                "metadata": {
                    "ob": ob,
                    "confirm_1m": conf_1m,
                    "sweep_note": sweep_note,
                },
            }
            break

        if best_cand is not None:
            candidates.append(best_cand)

    summary = (
        f"SIGNAL: {candidates[0]['direction']} @ {candidates[0]['entry_price']:.1f}"
        if candidates
        else f"WATCHING ({len(active_obs)} active 5m OBs)"
    )
    result = {
        "engine": "SMC_SCALP",
        "active_obs": active_obs[-6:],
        "candidates": candidates,
        "checked_at": int(time.time()),
        "summary": summary,
    }
    return result
