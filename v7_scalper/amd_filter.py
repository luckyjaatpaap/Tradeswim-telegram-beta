"""
Tradeswim v7 — Module 6: Engine D (AMD Confluence Filter)
HARD RULE: AMD operates STRICTLY as a confluence booster (+10 pts in Signal Scorer).
It MUST NEVER independently open positions.

Detects strict 3-phase sequence on closed 5m candles:
  Phase A (Accumulation): Frozen 8/12/16-bar consolidation box with >= 2 boundary reactions.
  Phase B (Manipulation): Sweep outside frozen boundary + confirmed close back inside.
  Phase C (Distribution): Opposing displacement break confirming direction
                          (invalidates if opposite boundary is swept first).
"""
import time
from v7_scalper.config_v7 import AMD_FILTER_CFG
from v7_scalper.market_data import TF_MS
from v7_scalper.mtf_analyzer import calc_atr_series


def _find_frozen_box(closed_5m: list, end_idx: int, atr_5m: list) -> dict:
    cfg = AMD_FILTER_CFG
    max_mult = float(cfg["max_box_atr_mult"])
    min_t = int(cfg["min_touches"])

    for length in cfg["box_lengths_5m"]:
        if end_idx < length + 4:
            continue
        start_idx = end_idx - length + 1
        seg = closed_5m[start_idx : end_idx + 1]
        r_hi = max(float(c["h"]) for c in seg)
        r_lo = min(float(c["l"]) for c in seg)
        r_h = r_hi - r_lo
        if r_h <= 0.0:
            continue
        ref_atr = atr_5m[end_idx] if atr_5m[end_idx] > 0 else (float(seg[-1]["c"]) * 0.002)
        if r_h > max_mult * ref_atr:
            continue
        net_drift = abs(float(seg[-1]["c"]) - float(seg[0]["o"]))
        if net_drift > 0.55 * r_h:
            continue

        band = 0.22 * r_h
        hi_t = sum(1 for c in seg if float(c["h"]) >= r_hi - band)
        lo_t = sum(1 for c in seg if float(c["l"]) <= r_lo + band)
        if hi_t >= min_t and lo_t >= min_t:
            return {
                "start_idx": start_idx,
                "end_idx": end_idx,
                "range_high": round(r_hi, 2),
                "range_low": round(r_lo, 2),
                "range_mid": round(0.5 * (r_hi + r_lo), 2),
            }
    return None


def run_amd_confluence_filter(closed_5m: list) -> dict:
    """
    Scans closed 5m candles for completed AMD sequences.
    Returns `boosters` ONLY (never tradeable standalone orders).
    """
    if not AMD_FILTER_CFG.get("confluence_only", True):
        raise RuntimeError("SAFETY RULE: Engine D (AMD) must remain confluence_only=True in v7.")

    cfg = AMD_FILTER_CFG
    n5 = len(closed_5m)
    if n5 < 30:
        return {"engine": "AMD_FILTER", "confluence_only": True, "boosters": [], "summary": "INSUFFICIENT_BARS"}

    atr_5m = calc_atr_series(closed_5m, 14)
    min_sweep = float(cfg["min_sweep_pct"])
    disp_mult = float(cfg["disp_atr_mult"])
    dist_wait = int(cfg["dist_wait_bars_5m"])

    boosters = []
    m_start = max(16, n5 - dist_wait - 2)

    for direction in ("LONG", "SHORT"):
        found = None
        for m_idx in range(n5 - 2, m_start - 1, -1):
            box = _find_frozen_box(closed_5m, m_idx - 1, atr_5m)
            if box is None:
                continue

            r_hi, r_lo, r_mid = box["range_high"], box["range_low"], box["range_mid"]
            mc = closed_5m[m_idx]
            mh, ml, mc_c = float(mc["h"]), float(mc["l"]), float(mc["c"])

            # Phase B: Manipulation sweep & close back inside frozen range
            if direction == "LONG":
                if not (ml < r_lo * (1.0 - min_sweep) and r_lo < mc_c < r_hi):
                    continue
                sweep_ext = ml
            else:
                if not (mh > r_hi * (1.0 + min_sweep) and r_lo < mc_c < r_hi):
                    continue
                sweep_ext = mh

            # Phase C: Distribution displacement break (invalidate if opposite boundary swept first)
            dist_idx = -1
            invalidated = False
            for d_idx in range(m_idx + 1, min(n5, m_idx + dist_wait + 1)):
                dc = closed_5m[d_idx]
                do, dh, dl, dc_c = float(dc["o"]), float(dc["h"]), float(dc["l"]), float(dc["c"])
                da = atr_5m[d_idx] if atr_5m[d_idx] > 0 else (dc_c * 0.002)

                if direction == "LONG":
                    if dl < sweep_ext:
                        sweep_ext = dl
                    if dh > r_hi * (1.0 + min_sweep) and dc_c <= r_hi:
                        invalidated = True
                        break
                    if dc_c > r_mid and (dc_c - do) >= disp_mult * da:
                        dist_idx = d_idx
                        break
                else:
                    if dh > sweep_ext:
                        sweep_ext = dh
                    if dl < r_lo * (1.0 - min_sweep) and dc_c >= r_lo:
                        invalidated = True
                        break
                    if dc_c < r_mid and (do - dc_c) >= disp_mult * da:
                        dist_idx = d_idx
                        break

            if invalidated or dist_idx < n5 - 3:
                continue

            found = {
                "direction": direction,
                "box": box,
                "sweep_extreme": round(sweep_ext, 2),
                "dist_price": round(float(closed_5m[dist_idx]["c"]), 2),
                "dist_ts": int(closed_5m[dist_idx]["t"]) + TF_MS["5m"],
                "note": f"AMD 5m [{r_lo:.1f}-{r_hi:.1f}] sweep {sweep_ext:.1f} -> distribution confirmed",
            }
            break

        if found is not None:
            boosters.append(found)

    summary = (
        f"ACTIVE BOOST: {', '.join(b['direction'] for b in boosters)}"
        if boosters
        else "STANDBY (Confluence-Only)"
    )
    result = {
        "engine": "AMD_FILTER",
        "confluence_only": True,
        "boosters": boosters,
        "checked_at": int(time.time()),
        "summary": summary,
    }
    return result
