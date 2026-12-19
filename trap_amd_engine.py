"""
Tradeswim v6.2 — Strategy Engine 2 (Trap Trading) & Strategy Engine 3 (AMD Sub-Engine)
Strictly operates on closed 15m and 5m candles (zero lookahead / zero repainting).

Engine 2 (TRAP):
  - Confirmed swing support/resistance sweep + MANDATORY close back inside range
    (a wick outside without close back inside is NEVER valid).
  - Rejection wick or directional displacement + 5m LTF structure shift + reclaimed level retest.
  - Max score 5, Min score 3/5.

Engine 3 (AMD — Separate Sub-Engine):
  - Strict 3-phase sequence:
      Phase A: Accumulation range on closed 5m/15m candles (FROZEN when manipulation begins).
      Phase B: Manipulation sweep outside frozen boundary + close back inside + rejection/displacement.
      Phase C: Distribution opposing CHoCH/BOS + directional displacement + valid (sweep + CHoCH)/2 limit.
  - Invalidates immediately if opposite range boundary is swept prior to distribution confirmation.
  - Max score 5, Strict Min score 4/5.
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


def _confirm_5m_structure_shift(closed_5m: list, since_ts: int, direction: str, k: int = 2) -> tuple:
    """
    Confirms a lower-timeframe (5m) structure shift AFTER the sweep/reclaim timestamp.
    Returns (confirmed: bool, shift_level: float, shift_close: float, shift_ts: int).
    """
    n = len(closed_5m)
    if n < 2 * k + 6:
        return False, 0.0, 0.0, 0

    sh_list, sl_list = find_causal_swings(closed_5m, k=k)
    start_idx = -1
    for i, c in enumerate(closed_5m):
        if int(c["t"]) >= since_ts:
            start_idx = i
            break
    if start_idx == -1:
        return False, 0.0, 0.0, 0

    # Look at the latest closed 5m bars from start_idx onward
    for j in range(max(start_idx, n - 12), n):
        cj = closed_5m[j]
        cc, co = float(cj["c"]), float(cj["o"])
        if direction == "LONG":
            # Most recent causal 5m swing high confirmed at or before bar j
            prior_sh = [px for _, c_idx, px in sh_list if c_idx <= j and c_idx >= max(0, j - 24)]
            if prior_sh:
                lvl = prior_sh[-1]
                if cc > lvl and cc > co:
                    return True, lvl, cc, int(cj["t"]) + TF_MS["5m"]
        else:
            prior_sl = [px for _, c_idx, px in sl_list if c_idx <= j and c_idx >= max(0, j - 24)]
            if prior_sl:
                lvl = prior_sl[-1]
                if cc < lvl and cc < co:
                    return True, lvl, cc, int(cj["t"]) + TF_MS["5m"]

    return False, 0.0, 0.0, 0


# =====================================================================
# ENGINE 2: TRAP TRADING / LIQUIDITY SWEEP ENGINE
# =====================================================================

def run_trap_engine(
    coin: str,
    closed_15m: list,
    closed_5m: list,
    trend_ctx: dict,
    whale_bias: dict = None,
    data_freshness: str = "FRESH",
) -> dict:
    """
    Independent false-breakout & liquidity-trap engine.
    Requires:
      1. Confirmed support/resistance swing level on 15m.
      2. Sweep beyond level + CONFIRMED CLOSE back inside.
      3. Rejection wick or directional displacement.
      4. Confirmed 5m lower-timeframe structure shift.
      5. Valid resting limit retest at reclaimed level (score >= 3/5).
    """
    cfg = TRAP_CONFIG
    n = len(closed_15m)
    if data_freshness != "FRESH" or n < 30 or len(closed_5m) < 25:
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
    sh_15m, sl_15m = find_causal_swings(closed_15m, k=int(cfg["swing_k_15m"]))

    min_sweep = float(cfg["min_sweep_pct"])
    min_wick = float(cfg["min_wick_ratio"])
    disp_mult = float(cfg["disp_atr_mult"])
    sl_mult = float(cfg["sl_atr_mult"])
    latest_px = float(closed_5m[-1]["c"])

    setups = []

    # Check recent closed 15m sweep candles (last 6 bars so retest & 5m shift have time to confirm)
    scan_start = max(10, n - 6)

    # --- BULLISH TRAP ---
    if allow_long:
        best_bull = None
        for i in range(n - 1, scan_start - 1, -1):
            ci = closed_15m[i]
            co, ch, cl, cc = float(ci["o"]), float(ci["h"]), float(ci["l"]), float(ci["c"])
            rng = max(ch - cl, 1e-9)
            a15 = atr_15m[i] if atr_15m[i] > 0 else (cc * 0.004)

            # Confirmed prior swing lows strictly confirmed BEFORE candle i
            prior_lows = [(p_idx, c_idx, px) for p_idx, c_idx, px in sl_15m if c_idx < i and (i - p_idx) <= 80]
            if not prior_lows:
                continue

            for p_idx, _, level in reversed(prior_lows[-6:]):
                # Rule 2 & 3: Must sweep below AND close back ABOVE the reclaimed level
                swept_below = cl < level * (1.0 - min_sweep)
                closed_above = cc > level
                if not (swept_below and closed_above):
                    continue

                # Ensure subsequent 15m candles did not invalidate the trap by closing below sweep low
                invalid_after = any(float(closed_15m[m]["c"]) < cl for m in range(i + 1, n))
                if invalid_after:
                    continue

                # Rule 4: Rejection wick or bullish displacement
                lower_wick = min(co, cc) - cl
                strong_wick = (lower_wick / rng) >= min_wick
                body = cc - co
                has_disp = body >= disp_mult * a15
                if not has_disp and i + 1 < n:
                    nxt = closed_15m[i + 1]
                    has_disp = (float(nxt["c"]) - float(nxt["o"])) >= disp_mult * atr_15m[i + 1]
                if not (strong_wick or has_disp):
                    continue

                # Rule 5: Confirmed 5m bullish structure shift after sweep bar open
                ltf_ok, shift_lvl, shift_close, shift_ts = _confirm_5m_structure_shift(
                    closed_5m, int(ci["t"]), "LONG", k=int(cfg["swing_k_5m"])
                )
                if not ltf_ok:
                    continue

                # Rule 6: Valid maker limit retest at reclaimed support (price must currently be >= limit)
                limit_px = level
                if latest_px < limit_px * (1.0 - float(cfg["retest_tolerance_pct"])):
                    continue
                # Ensure resting maker limit sits at/below latest price (do not chase above market)
                if limit_px > latest_px:
                    limit_px = min(latest_px * 0.9995, (cl + shift_close) * 0.5)

                sl_px = cl - sl_mult * atr_1h

                # Opposite side of reclaimed range / nearest confirmed 15m swing high
                opp_highs = [px for _, c_idx, px in sh_15m if c_idx <= i and px > limit_px]
                opp_target = max(opp_highs[-3:]) if opp_highs else (limit_px + 2.0 * abs(limit_px - sl_px))

                of_ok = _check_orderflow_confirmation("LONG", whale_bias)
                score = 1 + 1 + (1 if strong_wick else 0) + (1 if has_disp else 0) + (1 if of_ok else 0)
                if score < int(cfg["min_score"]):
                    continue

                evidence = [
                    f"15m liquidity sweep below support {level:.2f} (wick {cl:.2f})",
                    f"Confirmed close back above {level:.2f}",
                    f"5m bullish structure shift confirmed above {shift_lvl:.2f}",
                ]
                tags = ["LIQUIDITY_SWEEP", "RANGE_RECLAIM", "LTF_STRUCTURE_SHIFT"]
                if strong_wick:
                    evidence.append(f"Strong lower rejection wick ({(lower_wick/rng)*100:.0f}%)")
                    tags.append("REJECTION_WICK")
                if has_disp:
                    evidence.append("Bullish directional displacement")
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
                    targets={"reclaimed_range_opposite": round(opp_target, 6)},
                    setup_score=score,
                    max_score=int(cfg["max_score"]),
                    timeframe="15m",
                    supporting_evidence=evidence,
                    evidence_tags=tags,
                    invalidation_conditions=[
                        f"Close below sweep low {cl:.2f}",
                        f"Stop-loss breached at {sl_px:.2f}",
                        "EMA trend reversal or spike guard triggered",
                    ],
                    anchor_ts=int(ci["t"]),
                    signal_timestamp=shift_ts,
                    data_freshness=data_freshness,
                    expiry_hours=float(cfg["limit_expiry_hours"]),
                    runaway_cancel_r=float(cfg["runaway_cancel_r"]),
                    structural_valid=True,
                    metadata={
                        "swept_level": round(level, 6),
                        "sweep_extreme": round(cl, 6),
                        "shift_level": round(shift_lvl, 6),
                        "trigger_label": f"TRAP Bullish Sweep & Reclaim ({score}/5)",
                    },
                )
                if setup["structural_valid"]:
                    best_bull = setup
                    break
            if best_bull is not None:
                break
        if best_bull is not None:
            setups.append(best_bull)

    # --- BEARISH TRAP ---
    if allow_short:
        best_bear = None
        for i in range(n - 1, scan_start - 1, -1):
            ci = closed_15m[i]
            co, ch, cl, cc = float(ci["o"]), float(ci["h"]), float(ci["l"]), float(ci["c"])
            rng = max(ch - cl, 1e-9)
            a15 = atr_15m[i] if atr_15m[i] > 0 else (cc * 0.004)

            prior_highs = [(p_idx, c_idx, px) for p_idx, c_idx, px in sh_15m if c_idx < i and (i - p_idx) <= 80]
            if not prior_highs:
                continue

            for p_idx, _, level in reversed(prior_highs[-6:]):
                swept_above = ch > level * (1.0 + min_sweep)
                closed_below = cc < level
                if not (swept_above and closed_below):
                    continue

                invalid_after = any(float(closed_15m[m]["c"]) > ch for m in range(i + 1, n))
                if invalid_after:
                    continue

                upper_wick = ch - max(co, cc)
                strong_wick = (upper_wick / rng) >= min_wick
                body = co - cc
                has_disp = body >= disp_mult * a15
                if not has_disp and i + 1 < n:
                    nxt = closed_15m[i + 1]
                    has_disp = (float(nxt["o"]) - float(nxt["c"])) >= disp_mult * atr_15m[i + 1]
                if not (strong_wick or has_disp):
                    continue

                ltf_ok, shift_lvl, shift_close, shift_ts = _confirm_5m_structure_shift(
                    closed_5m, int(ci["t"]), "SHORT", k=int(cfg["swing_k_5m"])
                )
                if not ltf_ok:
                    continue

                limit_px = level
                if latest_px > limit_px * (1.0 + float(cfg["retest_tolerance_pct"])):
                    continue
                if limit_px < latest_px:
                    limit_px = max(latest_px * 1.0005, (ch + shift_close) * 0.5)

                sl_px = ch + sl_mult * atr_1h

                opp_lows = [px for _, c_idx, px in sl_15m if c_idx <= i and px < limit_px]
                opp_target = min(opp_lows[-3:]) if opp_lows else (limit_px - 2.0 * abs(sl_px - limit_px))

                of_ok = _check_orderflow_confirmation("SHORT", whale_bias)
                score = 1 + 1 + (1 if strong_wick else 0) + (1 if has_disp else 0) + (1 if of_ok else 0)
                if score < int(cfg["min_score"]):
                    continue

                evidence = [
                    f"15m liquidity sweep above resistance {level:.2f} (wick {ch:.2f})",
                    f"Confirmed close back below {level:.2f}",
                    f"5m bearish structure shift confirmed below {shift_lvl:.2f}",
                ]
                tags = ["LIQUIDITY_SWEEP", "RANGE_RECLAIM", "LTF_STRUCTURE_SHIFT"]
                if strong_wick:
                    evidence.append(f"Strong upper rejection wick ({(upper_wick/rng)*100:.0f}%)")
                    tags.append("REJECTION_WICK")
                if has_disp:
                    evidence.append("Bearish directional displacement")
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
                    targets={"reclaimed_range_opposite": round(opp_target, 6)},
                    setup_score=score,
                    max_score=int(cfg["max_score"]),
                    timeframe="15m",
                    supporting_evidence=evidence,
                    evidence_tags=tags,
                    invalidation_conditions=[
                        f"Close above sweep high {ch:.2f}",
                        f"Stop-loss breached at {sl_px:.2f}",
                        "EMA trend reversal or spike guard triggered",
                    ],
                    anchor_ts=int(ci["t"]),
                    signal_timestamp=shift_ts,
                    data_freshness=data_freshness,
                    expiry_hours=float(cfg["limit_expiry_hours"]),
                    runaway_cancel_r=float(cfg["runaway_cancel_r"]),
                    structural_valid=True,
                    metadata={
                        "swept_level": round(level, 6),
                        "sweep_extreme": round(ch, 6),
                        "shift_level": round(shift_lvl, 6),
                        "trigger_label": f"TRAP Bearish Sweep & Reclaim ({score}/5)",
                    },
                )
                if setup["structural_valid"]:
                    best_bear = setup
                    break
            if best_bear is not None:
                break
        if best_bear is not None:
            setups.append(best_bear)

    status_txt = f"SIGNAL: {setups[0]['metadata']['trigger_label']}" if setups else "NO CONFIRMED TRAP RECLAIM"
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
# ENGINE 3: AMD SUB-ENGINE (ACCUMULATION -> MANIPULATION -> DISTRIBUTION)
# =====================================================================

class AMDSubEngine:
    """
    Separate AMD sub-engine inside the Trap Trading module.
    Enforces strict sequential phases:
      Phase A: Valid Accumulation Range (boundaries FROZEN when manipulation starts).
      Phase B: Manipulation Sweep + Close Back Inside + Rejection/Displacement.
      Phase C: Distribution CHoCH/BOS + Displacement + Valid (sweep + CHoCH)/2 Limit.
    Strict minimum score: 4/5.
    """

    def _find_frozen_accumulation(self, candles: list, end_idx: int, atr_series: list) -> dict:
        """
        Searches backward from `end_idx` for a valid consolidation range of
        `min_accum_bars..max_accum_bars` candles with multiple reactions at high & low
        and reduced directional movement. Freezes high/low permanently at `end_idx`.
        """
        cfg = AMD_CONFIG
        min_b = int(cfg["min_accum_bars"])
        max_b = int(cfg["max_accum_bars"])
        max_mult = float(cfg["max_range_atr_mult"])
        min_touches = int(cfg["min_boundary_touches"])

        if end_idx < min_b + 5:
            return None

        best_box = None
        for length in range(min_b, min(max_b, end_idx - 2) + 1):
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

            # Reduced directional net drift: open-to-close drift <= 45% of range height
            net_drift = abs(float(seg[-1]["c"]) - float(seg[0]["o"]))
            if net_drift > 0.45 * r_height:
                continue

            # Multiple reactions near range boundaries (top/bottom 18% band)
            band = 0.18 * r_height
            hi_touches = sum(1 for c in seg if float(c["h"]) >= (r_high - band))
            lo_touches = sum(1 for c in seg if float(c["l"]) <= (r_low + band))
            if hi_touches >= min_touches and lo_touches >= min_touches:
                best_box = {
                    "start_idx": start_idx,
                    "end_idx": end_idx,
                    "start_ts": int(seg[0]["t"]),
                    "end_ts": int(seg[-1]["t"]),
                    "range_high": round(r_high, 6),  # FROZEN
                    "range_low": round(r_low, 6),    # FROZEN
                    "range_height": round(r_height, 6),
                    "hi_touches": hi_touches,
                    "lo_touches": lo_touches,
                }
                break  # Prefer cleanest tightest recent accumulation box before manipulation

        return best_box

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
        if n < int(cfg["min_accum_bars"]) + 15:
            return []

        atr = calc_atr_series(candles, 14)
        sh_list, sl_list = find_causal_swings(candles, k=2)
        min_sweep = float(cfg["min_sweep_pct"])
        disp_mult = float(cfg["disp_atr_mult"])
        sl_mult = float(cfg["sl_atr_mult"])
        tf_ms = TF_MS[tf_label]

        found_setups = []

        # Look for manipulation candle m_idx in recent window [n-14 .. n-2]
        m_start = max(int(cfg["min_accum_bars"]) + 4, n - 14)

        for direction in (("LONG" if allow_long else None), ("SHORT" if allow_short else None)):
            if direction is None:
                continue

            setup_for_dir = None
            for m_idx in range(n - 2, m_start - 1, -1):
                # Phase A: Freeze accumulation range strictly BEFORE manipulation candle m_idx
                box = self._find_frozen_accumulation(candles, m_idx - 1, atr)
                if box is None:
                    continue

                r_high = box["range_high"]
                r_low = box["range_low"]
                r_mid = 0.5 * (r_high + r_low)

                # Phase B: Manipulation sweep & confirmed close back inside frozen range
                mc = candles[m_idx]
                mo, mh, ml, mc_c = float(mc["o"]), float(mc["h"]), float(mc["l"]), float(mc["c"])
                m_rng = max(mh - ml, 1e-9)
                m_atr = atr[m_idx] if atr[m_idx] > 0 else (mc_c * 0.003)

                if direction == "LONG":
                    swept = ml < r_low * (1.0 - min_sweep)
                    closed_inside = (mc_c > r_low) and (mc_c < r_high)
                    if not (swept and closed_inside):
                        continue
                    sweep_ext = ml
                    rej_or_disp = ((min(mo, mc_c) - ml) / m_rng >= 0.30) or ((mc_c - mo) >= 0.9 * m_atr)
                else:
                    swept = mh > r_high * (1.0 + min_sweep)
                    closed_inside = (mc_c < r_high) and (mc_c > r_low)
                    if not (swept and closed_inside):
                        continue
                    sweep_ext = mh
                    rej_or_disp = ((mh - max(mo, mc_c)) / m_rng >= 0.30) or ((mo - mc_c) >= 0.9 * m_atr)

                if not rej_or_disp:
                    continue

                # Phase C: Walk forward to find Distribution CHoCH/BOS + Displacement
                invalidated = False
                dist_idx = -1
                dist_break_lvl = 0.0
                has_strong_disp = False

                for d_idx in range(m_idx + 1, n):
                    dc = candles[d_idx]
                    do, dh, dl, dc_c = float(dc["o"]), float(dc["h"]), float(dc["l"]), float(dc["c"])
                    d_atr = atr[d_idx] if atr[d_idx] > 0 else m_atr

                    # Invalidation 1: Opposite boundary swept BEFORE distribution confirmation
                    if direction == "LONG":
                        if dl < sweep_ext:
                            sweep_ext = dl
                        if dc_c < r_low - 0.5 * atr_1h:
                            invalidated = True
                            break
                        if dh > r_high * (1.0 + min_sweep) and dist_idx == -1:
                            # Opposite boundary swept before confirmed break -> invalid AMD
                            invalidated = True
                            break

                        # Relevant structural swing high confirmed <= d_idx
                        rel_sh = [px for _, c_i, px in sh_list if box["start_idx"] <= c_i <= d_idx]
                        struct_lvl = max(rel_sh[-2:]) if rel_sh else r_mid
                        disp_now = (dc_c - do) >= disp_mult * d_atr
                        if dc_c > struct_lvl and dc_c > do and disp_now:
                            dist_idx = d_idx
                            dist_break_lvl = struct_lvl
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
                        disp_now = (do - dc_c) >= disp_mult * d_atr
                        if dc_c < struct_lvl and dc_c < do and disp_now:
                            dist_idx = d_idx
                            dist_break_lvl = struct_lvl
                            has_strong_disp = True
                            break

                # Must be fresh distribution confirmation (within last 2 closed bars) and not invalidated
                if invalidated or dist_idx < n - 2 or not has_strong_disp:
                    continue

                choch_close = float(candles[dist_idx]["c"])
                latest_close = float(candles[-1]["c"])

                # Exact AMD Entry Reference Formula
                if direction == "LONG":
                    entry_ref = 0.5 * (sweep_ext + choch_close)
                    # Must remain inside valid retracement/structure zone and be a resting maker limit
                    if not (sweep_ext < entry_ref < choch_close and entry_ref <= latest_close):
                        continue
                    sl_px = sweep_ext - sl_mult * atr_1h
                    dist_target = max(r_high, entry_ref + 2.0 * (entry_ref - sl_px))
                else:
                    entry_ref = 0.5 * (sweep_ext + choch_close)
                    if not (choch_close < entry_ref < sweep_ext and entry_ref >= latest_close):
                        continue
                    sl_px = sweep_ext + sl_mult * atr_1h
                    dist_target = min(r_low, entry_ref - 2.0 * (sl_px - entry_ref))

                # AMD Scoring (max 5, strict min 4/5)
                score = 1 + 1 + 1 + (1 if has_strong_disp else 0) + (1 if dist_idx != -1 else 0)
                if score < int(cfg["min_score"]):
                    continue

                evidence = [
                    f"Phase A ({tf_label}): Frozen accumulation [{r_low:.2f}-{r_high:.2f}] ({box['lo_touches']}L/{box['hi_touches']}H touches)",
                    f"Phase B: Manipulation sweep to {sweep_ext:.2f} with close back inside range",
                    f"Phase C: Distribution break past {dist_break_lvl:.2f} with strong displacement",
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
                        "Range structure invalidated or data stale",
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
                        "trigger_label": f"AMD ({tf_label}) Acc→Man→Dist ({score}/5)",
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

        ref_px = float(closed_5m[-1]["c"]) if closed_5m else float(trend_ctx["last_1h_close"])
        atr_1h = float(trend_ctx.get("atr_1h") or (ref_px * 0.01))

        # Check 15m first (higher-weight structure), then 5m refinement
        setups = self._scan_timeframe(coin, closed_15m, "15m", atr_1h, allow_long, allow_short, data_freshness)
        if not setups:
            setups = self._scan_timeframe(coin, closed_5m, "5m", atr_1h, allow_long, allow_short, data_freshness)

        status_txt = f"SIGNAL: {setups[0]['metadata']['trigger_label']}" if setups else "NO COMPLETE 3-PHASE AMD"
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
    closed_15m: list,
    closed_5m: list,
    trend_ctx: dict,
    whale_bias: dict = None,
    data_freshness: str = "FRESH",
) -> dict:
    """Runs Engine 2 (Trap Trading) and Engine 3 (AMD Sub-Engine) independently."""
    trap_res = run_trap_engine(coin, closed_15m, closed_5m, trend_ctx, whale_bias, data_freshness)
    amd_res = amd_sub_engine.run(coin, closed_15m, closed_5m, trend_ctx, data_freshness)
    all_setups = list(trap_res["setups"]) + list(amd_res["setups"])
    return {"trap": trap_res, "amd": amd_res, "setups": all_setups}
