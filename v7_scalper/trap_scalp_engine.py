"""
Tradeswim v7 — Module 4: Engine B (HTF Trap Scalping)
False-breakout and liquidity-trap detection on closed 5m, 15m, and 1m candles.
Rules enforced:
  - Identifies previous 5m & 15m swing levels and Equal Highs / Equal Lows.
  - Detects sweep beyond level (>= 0.04%) + MANDATORY close back inside previous range.
  - Requires rejection wick (>= 35%) + failed continuation + relative volume expansion check.
  - Requires 1-minute reversal confirmation (NEVER enters solely because a wick crosses a level).
  - Structural SL beyond sweep extreme + exact 1:1.2 initial RR TP.
"""
import time
from v7_scalper.config_v7 import TRAP_SCALP_CFG, INITIAL_RR_RATIO, CONTRACT_SPECS
from v7_scalper.market_data import TF_MS
from v7_scalper.mtf_analyzer import (
    calc_atr_series,
    calc_relative_volume_series,
    find_causal_swings,
    find_equal_levels,
    check_1m_entry_confirmation,
)


def _round_tick(price: float) -> float:
    tick = float(CONTRACT_SPECS["tick_size"])
    return round(round(float(price) / tick) * tick, 2)


def _collect_key_levels(closed_5m: list, closed_15m: list) -> tuple:
    """
    Collects strictly causal confirmed 5m/15m swing levels and EQH/EQL pools.
    Returns (resistance_levels, support_levels) as lists of (confirm_ts_ms, level_px, label).
    """
    cfg = TRAP_SCALP_CFG
    tol = float(cfg["eq_tolerance_pct"])

    sh5, sl5 = find_causal_swings(closed_5m, k=int(cfg["swing_k_5m"]))
    sh15, sl15 = find_causal_swings(closed_15m, k=int(cfg["swing_k_15m"]))

    eqh5 = find_equal_levels(sh5, tol_pct=tol)
    eql5 = find_equal_levels(sl5, tol_pct=tol)
    eqh15 = find_equal_levels(sh15, tol_pct=tol)
    eql15 = find_equal_levels(sl15, tol_pct=tol)

    res_lvls = []
    sup_lvls = []

    for _, c_idx, px in sh15[-10:]:
        res_lvls.append((int(closed_15m[c_idx]["t"]) + TF_MS["15m"], px, "15m Swing High"))
    for eq in eqh15:
        res_lvls.append((int(closed_15m[eq["confirm_idx"]]["t"]) + TF_MS["15m"], eq["level"], "15m EQH"))
    for _, c_idx, px in sh5[-10:]:
        res_lvls.append((int(closed_5m[c_idx]["t"]) + TF_MS["5m"], px, "5m Swing High"))
    for eq in eqh5:
        res_lvls.append((int(closed_5m[eq["confirm_idx"]]["t"]) + TF_MS["5m"], eq["level"], "5m EQH"))

    for _, c_idx, px in sl15[-10:]:
        sup_lvls.append((int(closed_15m[c_idx]["t"]) + TF_MS["15m"], px, "15m Swing Low"))
    for eq in eql15:
        sup_lvls.append((int(closed_15m[eq["confirm_idx"]]["t"]) + TF_MS["15m"], eq["level"], "15m EQL"))
    for _, c_idx, px in sl5[-10:]:
        sup_lvls.append((int(closed_5m[c_idx]["t"]) + TF_MS["5m"], px, "5m Swing Low"))
    for eq in eql5:
        sup_lvls.append((int(closed_5m[eq["confirm_idx"]]["t"]) + TF_MS["5m"], eq["level"], "5m EQL"))

    return res_lvls, sup_lvls


def run_trap_scalp_engine(
    closed_15m: list,
    closed_5m: list,
    closed_1m: list,
    mtf_ctx: dict,
) -> dict:
    """
    Runs Engine B (HTF Trap Scalping) on closed 15m, 5m, and 1m candles.
    """
    cfg = TRAP_SCALP_CFG
    n5 = len(closed_5m)
    if n5 < 40 or len(closed_15m) < 25 or len(closed_1m) < 20:
        return {"engine": "TRAP_SCALP", "candidates": [], "summary": "INSUFFICIENT_BARS"}

    atr_5m = calc_atr_series(closed_5m, 14)
    rvol_5m = calc_relative_volume_series(closed_5m, 20)
    res_lvls, sup_lvls = _collect_key_levels(closed_5m, closed_15m)

    min_sweep = float(cfg["min_sweep_pct"])
    min_wick = float(cfg["min_wick_ratio"])
    min_rvol = float(cfg["min_rvol_sweep"])
    a5_now = atr_5m[-1] if atr_5m[-1] > 0 else float(closed_5m[-1]["c"]) * 0.002
    sl_buf = float(cfg["sl_atr_buffer_5m"]) * a5_now

    candidates = []
    scan_start = max(10, n5 - 4)  # Recent trap candles within last 20 mins

    for direction in ("LONG", "SHORT"):
        pool = sup_lvls if direction == "LONG" else res_lvls
        best_cand = None

        for i in range(n5 - 1, scan_start - 1, -1):
            ci = closed_5m[i]
            bar_ts = int(ci["t"])
            o, h, l, c = float(ci["o"]), float(ci["h"]), float(ci["l"]), float(ci["c"])
            rng = max(h - l, 1e-9)

            # Only levels strictly confirmed BEFORE candle i opened
            avail = [(lvl, lbl) for conf_ts, lvl, lbl in pool if conf_ts <= bar_ts]
            if not avail:
                continue

            matched = None
            for lvl, lbl in avail:
                if direction == "LONG":
                    # Sweep below support + MANDATORY close back ABOVE level
                    if l < lvl * (1.0 - min_sweep) and c > lvl:
                        matched = (lvl, lbl)
                        break
                else:
                    # Sweep above resistance + MANDATORY close back BELOW level
                    if h > lvl * (1.0 + min_sweep) and c < lvl:
                        matched = (lvl, lbl)
                        break

            if matched is None:
                continue

            lvl, lbl = matched

            # Rejection wick check (never enter solely on a bare wick crossing without strong rejection)
            if direction == "LONG":
                wick_ratio = (min(o, c) - l) / rng
                bullish_rev = c >= o or wick_ratio >= 0.48
                # Failed continuation check: no subsequent 5m bar broke below sweep low
                failed_cont_ok = not any(float(closed_5m[m]["l"]) < l for m in range(i + 1, n5))
                if not (wick_ratio >= min_wick and bullish_rev and failed_cont_ok):
                    continue
                sweep_ext = l
            else:
                wick_ratio = (h - max(o, c)) / rng
                bearish_rev = c <= o or wick_ratio >= 0.48
                failed_cont_ok = not any(float(closed_5m[m]["h"]) > h for m in range(i + 1, n5))
                if not (wick_ratio >= min_wick and bearish_rev and failed_cont_ok):
                    continue
                sweep_ext = h

            # Relative volume expansion check on sweep bar or immediate reversal bar
            rvol_here = rvol_5m[i]
            if i + 1 < n5:
                rvol_here = max(rvol_here, rvol_5m[i + 1])

            # Mandatory 1-minute reversal confirmation
            conf_1m = check_1m_entry_confirmation(closed_1m, direction, bar_ts, reference_level=lvl)
            if not conf_1m["confirmed"]:
                continue

            # Require either volume expansion OR 1m micro-CHoCH so weak random wicks cannot pass
            has_rvol = rvol_here >= min_rvol or conf_1m.get("rvol_1m", 1.0) >= min_rvol
            has_bos_choch = conf_1m["reason"] == "1M_MICRO_CHOCH"
            if not (has_rvol or has_bos_choch):
                continue

            entry_px = _round_tick(conf_1m["confirm_price"])
            if direction == "LONG":
                sl_px = _round_tick(sweep_ext - sl_buf)
                sl_dist = entry_px - sl_px
                tp_px = _round_tick(entry_px + sl_dist * INITIAL_RR_RATIO)
            else:
                sl_px = _round_tick(sweep_ext + sl_buf)
                sl_dist = sl_px - entry_px
                tp_px = _round_tick(entry_px - sl_dist * INITIAL_RR_RATIO)

            if sl_dist <= 0:
                continue

            evidence = [
                f"Liquidity trap sweep of {lbl} ({lvl:.1f}) -> extreme {sweep_ext:.1f}",
                f"Closed back inside range with {wick_ratio*100:.0f}% rejection wick (failed continuation)",
                f"1m reversal confirmed ({conf_1m['reason']}) at {entry_px:.1f}",
            ]
            if has_rvol:
                evidence.append(f"Relative volume expansion ({max(rvol_here, conf_1m.get('rvol_1m', 1.0)):.2f}x)")

            best_cand = {
                "strategy": "TRAP_SCALP",
                "direction": direction,
                "order_type": "LIMIT_RETEST",
                "entry_price": entry_px,
                "stop_loss": sl_px,
                "take_profit": tp_px,
                "invalidation_price": _round_tick(sweep_ext),
                "sl_dist": round(sl_dist, 2),
                "sl_dist_pct": round((sl_dist / max(entry_px, 1e-9)) * 100.0, 4),
                "rr_ratio": INITIAL_RR_RATIO,
                "anchor_ts": bar_ts,
                "signal_ts": int(conf_1m["confirm_ts"]),
                "flags": {
                    "liquidity_sweep": True,
                    "bos_choch": bool(has_bos_choch),
                    "confirm_1m": True,
                    "rvol_expansion": bool(has_rvol),
                    "fib_confluence": False,
                    "amd_confluence": False,
                    "has_ob": False,
                    "has_fvg": False,
                },
                "rvol_peak": round(max(rvol_here, conf_1m.get("rvol_1m", 1.0)), 3),
                "evidence": evidence,
                "metadata": {
                    "swept_level": round(lvl, 2),
                    "level_label": lbl,
                    "sweep_extreme": round(sweep_ext, 2),
                    "wick_ratio": round(wick_ratio, 3),
                    "confirm_1m": conf_1m,
                },
            }
            break

        if best_cand is not None:
            candidates.append(best_cand)

    summary = (
        f"SIGNAL: {candidates[0]['direction']} @ {candidates[0]['entry_price']:.1f}"
        if candidates
        else "WATCHING 5m/15m SWING & EQH/EQL TRAPS"
    )
    result = {
        "engine": "TRAP_SCALP",
        "candidates": candidates,
        "checked_at": int(time.time()),
        "summary": summary,
    }
    return result
