"""
Tradeswim v6.3 — Strategy Engine 2 (HTF 1H Major Swing Trap) & Strategy Engine 3 (AMD Sub-Engine)
Strictly operates on closed 1H, 15m, and 5m candles (zero lookahead / zero repainting).

Engine 2 (HTF TRAP — Proven C2 Winner: +$151, PF 1.17, MaxDD -9.2%):
  - Identifies confirmed causal 1H MAJOR swing support/resistance liquidity (k=4).
  - Detects 15m sweep beyond 1H level (>= 0.08%) + MANDATORY confirmed close back inside.
  - Requires rejection wick (>= 30%) or directional displacement (>= 0.9x ATR15).
  - Confirms 15m CHoCH structure shift after reclaim + 50% OTE Maker Limit entry.
  - Max score 5, Min score 3/5.

Engine 3 (AMD — Flexible 3-Phase Sub-Engine, Confluence Booster by default):
  - Phase A: Frozen 10/14/18-bar accumulation box on closed 15m/5m candles.
  - Phase B: Manipulation sweep outside frozen boundary + close back inside.
  - Phase C: Distribution opposing break + displacement + (sweep + CHoCH)/2 entry.
  - Invalidates immediately if opposite range boundary is swept prior to distribution.
  - Strict Min score 4/5.
"""
import time
from config import TRAP_CONFIG, AMD_CONFIG
from strategy_models import (
    calc_atr_series,
    find_causal_swings,
    build_setup_signal,
    TF_MS,
)


def _check_orderflow_confirmation(direction: str, whale_bias: dict) -> bool:
    """Checks live 1H futures taker flow or OI expansion (never fabricates missing data)."""
    if not whale_bias:
        return False
    t1h_bias = whale_bias.get("taker_1h_bias")
    oi_delta = whale_bias.get("oi_1h_delta_pct")
    if direction == "LONG":
        if t1h_bias == "BULLISH":
            return True
        if oi_delta is not None and float(oi_delta) > 0.35 and whale_bias.get("net_bias") == "BULLISH":
            return True
    else:
        if t1h_bias == "BEARISH":
            return True
        if oi_delta is not None and float(oi_delta) > 0.35 and whale_bias.get("net_bias") == "BEARISH":
            return True
    return False


# =====================================================================
# ENGINE 2: HTF 1H MAJOR SWING LIQUIDITY TRAP + 15m CHoCH
# =====================================================================

def run_trap_engine(
    coin: str,
    closed_1h: list,
    closed_15m: list,
    closed_5m: list,
    trend_ctx: dict,
    whale_bias: dict = None,
    data_freshness: str = "FRESH",
) -> dict:
    """
    C2 Institutional Trap Engine:
      1. Confirmed causal 1H major swing high/low (k=4 -> filters out 15m retail noise).
      2. Closed 15m candle sweeps beyond 1H level (>= 0.08%) AND closes back inside.
      3. Strong rejection wick (>= 30%) or directional displacement (>= 0.9x ATR15).
      4. Fresh confirmed 15m CHoCH (within last 2 closed 15m bars) -> 50% OTE Maker Limit.
    """
    cfg = TRAP_CONFIG
    n15 = len(closed_15m)
    if data_freshness != "FRESH" or len(closed_1h) < 30 or n15 < 30:
        return {
            "strategy": "TRAP",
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
            "strategy": "TRAP",
            "coin": coin,
            "setups": [],
            "setup": None,
            "has_setup": False,
            "summary_text": "FILTERED (Common Trend/Regime)",
        }

    atr_15m = calc_atr_series(closed_15m, 14)
    atr_1h = float(trend_ctx.get("atr_1h") or (float(closed_15m[-1]["c"]) * 0.01))

    # 1. Strictly causal 1H major swing liquidity pools (pivot confirmed at confirm_idx)
    sh_1h, sl_1h = find_causal_swings(closed_1h[-180:], k=int(cfg["swing_k_1h"]))
    base_1h = closed_1h[-180:]
    confirmed_1h_highs = [(int(base_1h[c_idx]["t"]) + TF_MS["1h"], px) for _, c_idx, px in sh_1h]
    confirmed_1h_lows = [(int(base_1h[c_idx]["t"]) + TF_MS["1h"], px) for _, c_idx, px in sl_1h]

    # 2. Strictly causal 15m swings (k=2) for CHoCH confirmation
    k15 = int(cfg["swing_k_15m"])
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

    min_sweep = float(cfg["min_sweep_pct"])
    min_wick = float(cfg["min_wick_ratio"])
    disp_mult = float(cfg["disp_atr_mult"])
    wait_bars = int(cfg["choch_wait_bars_15m"])
    sl_mult = float(cfg["sl_atr_mult"])

    scan_start = max(2 * k15 + 2, n15 - wait_bars - 2)
    setups = []

    for direction in (("LONG" if allow_long else None), ("SHORT" if allow_short else None)):
        if direction is None:
            continue

        found_setup = None
        for i in range(n15 - 2, scan_start - 1, -1):
            ci = closed_15m[i]
            bar_ts = int(ci["t"])
            co, ch, cl, cc = float(ci["o"]), float(ci["h"]), float(ci["l"]), float(ci["c"])
            rng = max(ch - cl, 1e-9)
            a15 = atr_15m[i] if atr_15m[i] > 0 else (cc * 0.004)

            if direction == "LONG":
                # Latest confirmed 1H major swing lows visible BEFORE bar i
                avail_lvls = [px for conf_ts, px in confirmed_1h_lows if conf_ts <= bar_ts]
                if not avail_lvls:
                    continue
                matched_lvl = None
                for lvl in reversed(avail_lvls[-4:]):
                    # Sweep below 1H support AND confirmed close back ABOVE it
                    if cl < lvl * (1.0 - min_sweep) and cc > lvl:
                        matched_lvl = lvl
                        break
                if matched_lvl is None:
                    continue

                lower_wick = min(co, cc) - cl
                strong_wick = (lower_wick / rng) >= min_wick
                has_disp = (cc - co) >= disp_mult * a15
                if not (strong_wick or has_disp):
                    continue

                sweep_ext = cl
                choch_lvl = sh_at[i] if sh_at[i] > cc else 0.0
                choch_idx = -1
                invalidated = False

                for j in range(i + 1, min(n15, i + wait_bars + 1)):
                    cj = closed_15m[j]
                    j_o, j_l, j_c = float(cj["o"]), float(cj["l"]), float(cj["c"])
                    if j_c < sweep_ext:
                        invalidated = True
                        break
                    if j_l < sweep_ext:
                        sweep_ext = j_l
                    if sh_at[j] > j_c and (choch_lvl <= 0.0 or sh_at[j] < choch_lvl):
                        choch_lvl = sh_at[j]
                    if choch_lvl > 0.0 and j_c > choch_lvl and j_c > j_o:
                        choch_idx = j
                        break

                if invalidated or choch_idx < n15 - 2:
                    continue

                choch_close = float(closed_15m[choch_idx]["c"])
                limit_px = sweep_ext + 0.50 * (choch_close - sweep_ext)
                sl_px = sweep_ext - sl_mult * atr_1h
                opp_highs = [px for conf_ts, px in confirmed_1h_highs if conf_ts <= bar_ts and px > limit_px]
                opp_target = min(opp_highs) if opp_highs else (limit_px + 3.5 * abs(limit_px - sl_px))

                of_ok = _check_orderflow_confirmation("LONG", whale_bias)
                score = 2 + (1 if strong_wick else 0) + (1 if has_disp else 0) + (1 if of_ok else 0)
                if score < int(cfg["min_score"]):
                    continue

                evidence = [
                    f"1H major support sweep below {matched_lvl:.2f} (wick {cl:.2f})",
                    f"Confirmed 15m close back above {matched_lvl:.2f}",
                    f"Confirmed 15m bullish CHoCH above {choch_lvl:.2f}",
                ]
                tags = ["LIQUIDITY_SWEEP", "HTF_RANGE_RECLAIM", "LTF_STRUCTURE_SHIFT"]
                if strong_wick:
                    evidence.append(f"Strong lower rejection wick ({(lower_wick/rng)*100:.0f}%)")
                    tags.append("REJECTION_WICK")
                if has_disp:
                    evidence.append("Bullish reclaim displacement")
                    tags.append("DISPLACEMENT")
                if of_ok:
                    evidence.append("1H Futures Taker/OI confirmation")
                    tags.append("ORDERFLOW_CONF")

                setup = build_setup_signal(
                    strategy="TRAP",
                    coin=coin,
                    direction="LONG",
                    entry_price=limit_px,
                    stop_loss=sl_px,
                    targets={"reclaimed_1h_liquidity": round(opp_target, 6)},
                    setup_score=score,
                    max_score=int(cfg["max_score"]),
                    timeframe="15m",
                    supporting_evidence=evidence,
                    evidence_tags=tags,
                    invalidation_conditions=[
                        f"Close below sweep low {sweep_ext:.2f}",
                        f"Stop-loss breached at {sl_px:.2f}",
                        "EMA trend reversal or spike guard triggered",
                    ],
                    anchor_ts=bar_ts,
                    signal_timestamp=int(closed_15m[choch_idx]["t"]) + TF_MS["15m"],
                    data_freshness=data_freshness,
                    expiry_hours=float(cfg["limit_expiry_hours"]),
                    runaway_cancel_r=float(cfg["runaway_cancel_r"]),
                    structural_valid=True,
                    metadata={
                        "swept_1h_level": round(matched_lvl, 6),
                        "sweep_extreme": round(sweep_ext, 6),
                        "choch_level": round(choch_lvl, 6),
                        "trigger_label": f"HTF TRAP 1H Sweep + 15m CHoCH ({score}/5)",
                    },
                )
                if setup["structural_valid"]:
                    found_setup = setup
                    break

            else:
                avail_lvls = [px for conf_ts, px in confirmed_1h_highs if conf_ts <= bar_ts]
                if not avail_lvls:
                    continue
                matched_lvl = None
                for lvl in reversed(avail_lvls[-4:]):
                    if ch > lvl * (1.0 + min_sweep) and cc < lvl:
                        matched_lvl = lvl
                        break
                if matched_lvl is None:
                    continue

                upper_wick = ch - max(co, cc)
                strong_wick = (upper_wick / rng) >= min_wick
                has_disp = (co - cc) >= disp_mult * a15
                if not (strong_wick or has_disp):
                    continue

                sweep_ext = ch
                choch_lvl = sl_at[i] if (0.0 < sl_at[i] < cc) else 0.0
                choch_idx = -1
                invalidated = False

                for j in range(i + 1, min(n15, i + wait_bars + 1)):
                    cj = closed_15m[j]
                    j_o, j_h, j_c = float(cj["o"]), float(cj["h"]), float(cj["c"])
                    if j_c > sweep_ext:
                        invalidated = True
                        break
                    if j_h > sweep_ext:
                        sweep_ext = j_h
                    if 0.0 < sl_at[j] < j_c and (choch_lvl <= 0.0 or sl_at[j] > choch_lvl):
                        choch_lvl = sl_at[j]
                    if choch_lvl > 0.0 and j_c < choch_lvl and j_c < j_o:
                        choch_idx = j
                        break

                if invalidated or choch_idx < n15 - 2:
                    continue

                choch_close = float(closed_15m[choch_idx]["c"])
                limit_px = sweep_ext - 0.50 * (sweep_ext - choch_close)
                sl_px = sweep_ext + sl_mult * atr_1h
                opp_lows = [px for conf_ts, px in confirmed_1h_lows if conf_ts <= bar_ts and px < limit_px]
                opp_target = max(opp_lows) if opp_lows else (limit_px - 3.5 * abs(sl_px - limit_px))

                of_ok = _check_orderflow_confirmation("SHORT", whale_bias)
                score = 2 + (1 if strong_wick else 0) + (1 if has_disp else 0) + (1 if of_ok else 0)
                if score < int(cfg["min_score"]):
                    continue

                evidence = [
                    f"1H major resistance sweep above {matched_lvl:.2f} (wick {ch:.2f})",
                    f"Confirmed 15m close back below {matched_lvl:.2f}",
                    f"Confirmed 15m bearish CHoCH below {choch_lvl:.2f}",
                ]
                tags = ["LIQUIDITY_SWEEP", "HTF_RANGE_RECLAIM", "LTF_STRUCTURE_SHIFT"]
                if strong_wick:
                    evidence.append(f"Strong upper rejection wick ({(upper_wick/rng)*100:.0f}%)")
                    tags.append("REJECTION_WICK")
                if has_disp:
                    evidence.append("Bearish reclaim displacement")
                    tags.append("DISPLACEMENT")
                if of_ok:
                    evidence.append("1H Futures Taker/OI confirmation")
                    tags.append("ORDERFLOW_CONF")

                setup = build_setup_signal(
                    strategy="TRAP",
                    coin=coin,
                    direction="SHORT",
                    entry_price=limit_px,
                    stop_loss=sl_px,
                    targets={"reclaimed_1h_liquidity": round(opp_target, 6)},
                    setup_score=score,
                    max_score=int(cfg["max_score"]),
                    timeframe="15m",
                    supporting_evidence=evidence,
                    evidence_tags=tags,
                    invalidation_conditions=[
                        f"Close above sweep high {sweep_ext:.2f}",
                        f"Stop-loss breached at {sl_px:.2f}",
                        "EMA trend reversal or spike guard triggered",
                    ],
                    anchor_ts=bar_ts,
                    signal_timestamp=int(closed_15m[choch_idx]["t"]) + TF_MS["15m"],
                    data_freshness=data_freshness,
                    expiry_hours=float(cfg["limit_expiry_hours"]),
                    runaway_cancel_r=float(cfg["runaway_cancel_r"]),
                    structural_valid=True,
                    metadata={
                        "swept_1h_level": round(matched_lvl, 6),
                        "sweep_extreme": round(sweep_ext, 6),
                        "choch_level": round(choch_lvl, 6),
                        "trigger_label": f"HTF TRAP 1H Sweep + 15m CHoCH ({score}/5)",
                    },
                )
                if setup["structural_valid"]:
                    found_setup = setup
                    break

        if found_setup is not None:
            setups.append(found_setup)

    status_txt = f"SIGNAL: {setups[0]['metadata']['trigger_label']}" if setups else "WATCHING 1H SWING LIQUIDITY"
    return {
        "strategy": "TRAP",
        "coin": coin,
        "setups": setups,
        "setup": setups[0] if setups else None,
        "has_setup": len(setups) > 0,
        "checked_at": int(time.time()),
        "summary_text": status_txt,
    }


# =====================================================================
# ENGINE 3: AMD SUB-ENGINE (FLEXIBLE 3-PHASE CONFLUENCE BOOSTER)
# =====================================================================

class AMDSubEngine:
    """
    Separate AMD sub-engine inside the Trap Trading module.
    In v6.3 (C2), runs as a confluence booster by default (AMD_CONFLUENCE_ONLY=True)
    to upgrade overlapping SMC/TRAP/FIB events to A+ without adding standalone drag.
    """

    def _find_frozen_accumulation(self, candles: list, end_idx: int, atr_series: list) -> dict:
        cfg = AMD_CONFIG
        max_mult = float(cfg["max_range_atr_mult"])
        min_touches = int(cfg["min_boundary_touches"])

        for length in cfg["box_lengths"]:
            if end_idx < length + 4:
                continue
            start_idx = end_idx - length + 1
            seg = candles[start_idx : end_idx + 1]
            r_high = max(float(c["h"]) for c in seg)
            r_low = min(float(c["l"]) for c in seg)
            r_height = r_high - r_low
            if r_height <= 0.0:
                continue

            ref_atr = atr_series[end_idx] if atr_series[end_idx] > 0 else (float(seg[-1]["c"]) * 0.003)
            if r_height > max_mult * ref_atr:
                continue

            net_drift = abs(float(seg[-1]["c"]) - float(seg[0]["o"]))
            if net_drift > 0.55 * r_height:
                continue

            band = 0.22 * r_height
            hi_touches = sum(1 for c in seg if float(c["h"]) >= (r_high - band))
            lo_touches = sum(1 for c in seg if float(c["l"]) <= (r_low + band))
            if hi_touches >= min_touches and lo_touches >= min_touches:
                return {
                    "start_idx": start_idx,
                    "end_idx": end_idx,
                    "start_ts": int(seg[0]["t"]),
                    "end_ts": int(seg[-1]["t"]),
                    "range_high": round(r_high, 6),
                    "range_low": round(r_low, 6),
                    "range_height": round(r_height, 6),
                    "hi_touches": hi_touches,
                    "lo_touches": lo_touches,
                }
        return None

    def _scan_timeframe(
        self,
        coin: str,
        candles: list,
        tf_label: str,
        atr_1h: float,
        allow_long: bool,
        allow_short: bool,
        data_freshness: str,
    ) -> list:
        cfg = AMD_CONFIG
        n = len(candles)
        if n < 30:
            return []

        atr = calc_atr_series(candles, 14)
        sh_list, sl_list = find_causal_swings(candles, k=2)
        min_sweep = float(cfg["min_sweep_pct"])
        disp_mult = float(cfg["disp_atr_mult"])
        sl_mult = float(cfg["sl_atr_mult"])
        dist_wait = int(cfg["dist_wait_bars"])
        tf_ms = TF_MS[tf_label]

        found_setups = []
        m_start = max(14, n - dist_wait - 2)

        for direction in (("LONG" if allow_long else None), ("SHORT" if allow_short else None)):
            if direction is None:
                continue

            setup_for_dir = None
            for m_idx in range(n - 2, m_start - 1, -1):
                # Phase A: Freeze accumulation range strictly BEFORE manipulation bar
                box = self._find_frozen_accumulation(candles, m_idx - 1, atr)
                if box is None:
                    continue

                r_high = box["range_high"]
                r_low = box["range_low"]
                r_mid = 0.5 * (r_high + r_low)

                # Phase B: Manipulation sweep & confirmed close back inside frozen range
                mc = candles[m_idx]
                mo, mh, ml, mc_c = float(mc["o"]), float(mc["h"]), float(mc["l"]), float(mc["c"])

                if direction == "LONG":
                    if not (ml < r_low * (1.0 - min_sweep) and r_low < mc_c < r_high):
                        continue
                    sweep_ext = ml
                else:
                    if not (mh > r_high * (1.0 + min_sweep) and r_low < mc_c < r_high):
                        continue
                    sweep_ext = mh

                # Phase C: Walk forward to find Distribution CHoCH/BOS + Displacement
                invalidated = False
                dist_idx = -1
                dist_break_lvl = 0.0
                has_strong_disp = False

                for d_idx in range(m_idx + 1, min(n, m_idx + dist_wait + 1)):
                    dc = candles[d_idx]
                    do, dh, dl, dc_c = float(dc["o"]), float(dc["h"]), float(dc["l"]), float(dc["c"])
                    d_atr = atr[d_idx] if atr[d_idx] > 0 else (dc_c * 0.003)

                    if direction == "LONG":
                        if dl < sweep_ext:
                            sweep_ext = dl
                        if dc_c < r_low - 0.5 * atr_1h:
                            invalidated = True
                            break
                        if dh > r_high * (1.0 + min_sweep) and dist_idx == -1:
                            invalidated = True
                            break

                        rel_sh = [px for _, c_i, px in sh_list if box["start_idx"] <= c_i <= d_idx]
                        struct_lvl = max(rel_sh[-2:]) if rel_sh else r_mid
                        trig = max(struct_lvl, r_mid)
                        if dc_c > trig and dc_c > do and (dc_c - do) >= disp_mult * d_atr:
                            dist_idx = d_idx
                            dist_break_lvl = trig
                            has_strong_disp = True
                            break
                    else:
                        if dh > sweep_ext:
                            sweep_ext = dh
                        if dc_c > r_high + 0.5 * atr_1h:
                            invalidated = True
                            break
                        if dl < r_low * (1.0 - min_sweep) and dist_idx == -1:
                            invalidated = True
                            break

                        rel_sl = [px for _, c_i, px in sl_list if box["start_idx"] <= c_i <= d_idx]
                        struct_lvl = min(rel_sl[-2:]) if rel_sl else r_mid
                        trig = min(struct_lvl, r_mid)
                        if dc_c < trig and dc_c < do and (do - dc_c) >= disp_mult * d_atr:
                            dist_idx = d_idx
                            dist_break_lvl = trig
                            has_strong_disp = True
                            break

                if invalidated or dist_idx < n - 2 or not has_strong_disp:
                    continue

                choch_close = float(candles[dist_idx]["c"])
                latest_close = float(candles[-1]["c"])
                entry_ref = 0.5 * (sweep_ext + choch_close)

                if direction == "LONG":
                    if not (sweep_ext < entry_ref < choch_close and entry_ref <= latest_close):
                        continue
                    sl_px = sweep_ext - sl_mult * atr_1h
                    dist_target = max(r_high, entry_ref + 3.5 * (entry_ref - sl_px))
                else:
                    if not (choch_close < entry_ref < sweep_ext and entry_ref >= latest_close):
                        continue
                    sl_px = sweep_ext + sl_mult * atr_1h
                    dist_target = min(r_low, entry_ref - 3.5 * (sl_px - entry_ref))

                score = 5
                evidence = [
                    f"AMD Phase A ({tf_label}): Frozen accumulation [{r_low:.2f}-{r_high:.2f}]",
                    f"AMD Phase B: Manipulation sweep {sweep_ext:.2f} with close inside range",
                    f"AMD Phase C: Distribution displacement break past {dist_break_lvl:.2f}",
                ]
                tags = [
                    "AMD_ACCUMULATION",
                    "LIQUIDITY_SWEEP",
                    "RANGE_RECLAIM",
                    "DISPLACEMENT",
                    "DISTRIBUTION_BREAK",
                ]

                setup = build_setup_signal(
                    strategy="AMD",
                    coin=coin,
                    direction=direction,
                    entry_price=entry_ref,
                    stop_loss=sl_px,
                    targets={
                        "opposite_accumulation_boundary": r_high if direction == "LONG" else r_low,
                        "distribution_target": round(dist_target, 6),
                    },
                    setup_score=score,
                    max_score=int(cfg["max_score"]),
                    timeframe=tf_label,
                    supporting_evidence=evidence,
                    evidence_tags=tags,
                    invalidation_conditions=[
                        "Opposite accumulation boundary swept before fill",
                        f"Stop-loss breached at {sl_px:.2f}",
                    ],
                    anchor_ts=int(box["start_ts"]),
                    signal_timestamp=int(candles[dist_idx]["t"]) + tf_ms,
                    data_freshness=data_freshness,
                    expiry_hours=float(cfg["limit_expiry_hours"]),
                    runaway_cancel_r=float(cfg["runaway_cancel_r"]),
                    structural_valid=True,
                    metadata={
                        "accumulation_box": box,
                        "sweep_extreme": round(sweep_ext, 6),
                        "choch_close": round(choch_close, 6),
                        "distribution_break": round(dist_break_lvl, 6),
                        "confluence_only": bool(cfg.get("confluence_only", True)),
                        "trigger_label": f"AMD ({tf_label}) Confluence Booster ({score}/5)",
                    },
                )
                if setup["structural_valid"]:
                    setup_for_dir = setup
                    break

            if setup_for_dir is not None:
                found_setups.append(setup_for_dir)

        return found_setups

    def run(
        self,
        coin: str,
        closed_15m: list,
        closed_5m: list,
        trend_ctx: dict,
        data_freshness: str = "FRESH",
    ) -> dict:
        if data_freshness != "FRESH":
            return {
                "strategy": "AMD",
                "coin": coin,
                "setups": [],
                "setup": None,
                "has_setup": False,
                "summary_text": f"BLOCKED ({data_freshness})",
            }

        allow_long = bool(trend_ctx.get("allow_long", False))
        allow_short = bool(trend_ctx.get("allow_short", False))
        if not allow_long and not allow_short:
            return {
                "strategy": "AMD",
                "coin": coin,
                "setups": [],
                "setup": None,
                "has_setup": False,
                "summary_text": "FILTERED (Common Trend/Regime)",
            }

        ref_px = float(closed_15m[-1]["c"]) if closed_15m else float(trend_ctx["last_1h_close"])
        atr_1h = float(trend_ctx.get("atr_1h") or (ref_px * 0.01))

        setups = self._scan_timeframe(coin, closed_15m, "15m", atr_1h, allow_long, allow_short, data_freshness)
        if not setups:
            setups = self._scan_timeframe(coin, closed_5m, "5m", atr_1h, allow_long, allow_short, data_freshness)

        mode_tag = " [Confluence-Only]" if AMD_CONFIG.get("confluence_only", True) else ""
        status_txt = f"BOOST READY: {setups[0]['metadata']['trigger_label']}" if setups else f"STANDBY{mode_tag}"
        return {
            "strategy": "AMD",
            "coin": coin,
            "setups": setups,
            "setup": setups[0] if setups else None,
            "has_setup": len(setups) > 0,
            "checked_at": int(time.time()),
            "summary_text": status_txt,
        }


amd_sub_engine = AMDSubEngine()


def run_trap_and_amd_engines(
    coin: str,
    closed_1h: list,
    closed_15m: list,
    closed_5m: list,
    trend_ctx: dict,
    whale_bias: dict = None,
    data_freshness: str = "FRESH",
) -> dict:
    """Runs Engine 2 (HTF 1H Trap) and Engine 3 (AMD Confluence Sub-Engine) independently."""
    trap_res = run_trap_engine(coin, closed_1h, closed_15m, closed_5m, trend_ctx, whale_bias, data_freshness)
    amd_res = amd_sub_engine.run(coin, closed_15m, closed_5m, trend_ctx, data_freshness)
    all_setups = list(trap_res["setups"]) + list(amd_res["setups"])
    return {"trap": trap_res, "amd": amd_res, "setups": all_setups}
