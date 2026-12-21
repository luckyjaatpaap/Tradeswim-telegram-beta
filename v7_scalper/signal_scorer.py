"""
Tradeswim v7 — Module 7: Weighted Signal Scoring Engine & Central Coordinator
Exact 100-Point Scoring Matrix:
  - 15m trend alignment : 15 pts
  - Liquidity sweep     : 20 pts
  - BOS / CHoCH         : 15 pts
  - 1m confirmation     : 20 pts
  - Relative volume     : 10 pts
  - Fibonacci confluence: 10 pts
  - AMD confluence      : 10 pts
  TOTAL MAX             : 100 pts

Decision Thresholds:
  - < 70   : REJECT
  - 70-79  : QUALIFIED
  - 80-100 : STRONG

Central Coordinator Guarantees:
  - Zero double-counting when multiple engines fire on the same market event.
  - AMD NEVER opens a position independently; only awards +10 pts to matching setups.
  - Rejects invalid structural SL widths (< 0.22% or > 1.20%), stale feeds, or blocked market regimes.
  - Prevents conflicting simultaneous LONG vs SHORT entries.
"""
import hashlib
from v7_scalper.config_v7 import (
    SCORING_WEIGHTS,
    MIN_QUALIFIED_SCORE,
    MIN_STRONG_SCORE,
    MIN_SL_DIST_PCT,
    MAX_SL_DIST_PCT,
    MARKET_QUALITY_CFG,
    INITIAL_RR_RATIO,
)


def _make_v7_signal_id(strategy: str, direction: str, anchor_ts: int, entry_price: float) -> str:
    raw = f"V7|{strategy}|{direction}|{anchor_ts}|{round(entry_price, 1)}"
    h = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"V7_{strategy}_{direction[0]}_{h}"


def _check_15m_trend_alignment(direction: str, mtf_ctx: dict) -> tuple:
    """
    Evaluates weighted 15m directional alignment (15 pts max).
    Uses weighted MTF context so minor 1H counter-noise doesn't break a clear 15m trend,
    while directly opposing 15m EMA+structure receives 0 pts.
    """
    b15 = mtf_ctx.get("bias_15m", "NEUTRAL")
    s15 = mtf_ctx.get("structure_15m", "NEUTRAL")
    b1h = mtf_ctx.get("bias_1h", "NEUTRAL")
    w_dir = float(mtf_ctx.get("weighted_direction_score", 0.0))

    if direction == "LONG":
        if b15 == "BULLISH" and w_dir >= 0.25:
            return SCORING_WEIGHTS["trend_15m"], "15m EMA & weighted MTF bullish"
        if s15 == "BULLISH" and b15 != "BEARISH" and b1h == "BULLISH":
            return SCORING_WEIGHTS["trend_15m"], "15m structure + 1H bullish"
        return 0, f"15m not aligned LONG (15m={b15}, w={w_dir:+.2f})"
    else:
        if b15 == "BEARISH" and w_dir <= -0.25:
            return SCORING_WEIGHTS["trend_15m"], "15m EMA & weighted MTF bearish"
        if s15 == "BEARISH" and b15 != "BULLISH" and b1h == "BEARISH":
            return SCORING_WEIGHTS["trend_15m"], "15m structure + 1H bearish"
        return 0, f"15m not aligned SHORT (15m={b15}, w={w_dir:+.2f})"


def _check_fib_zone_overlap(direction: str, entry_price: float, inv_price: float, fib_zones: list) -> bool:
    """Checks if an SMC or TRAP candidate overlaps an active 5m 0.500-0.618 Fib priority zone."""
    for z in (fib_zones or []):
        if z.get("direction") != direction:
            continue
        p_lo, p_hi = float(z["priority_low"]), float(z["priority_high"])
        # Either entry or structural sweep/retest extreme touched the 0.500-0.618 golden pocket
        if (p_lo * 0.999 <= entry_price <= p_hi * 1.001) or (p_lo * 0.999 <= inv_price <= p_hi * 1.001):
            return True
    return False


def _check_amd_overlap(direction: str, entry_price: float, signal_ts: int, amd_boosters: list) -> tuple:
    """Checks if an AMD confluence event matches direction, price (~0.6%), and recency (35m)."""
    for b in (amd_boosters or []):
        if b.get("direction") != direction:
            continue
        px_gap = abs(entry_price - float(b["dist_price"])) / max(entry_price, 1e-9)
        ts_gap = abs(int(signal_ts) - int(b["dist_ts"]))
        if px_gap <= 0.006 and ts_gap <= 35 * 60_000:
            return True, b["note"]
    return False, ""


def score_single_candidate(
    cand: dict,
    mtf_ctx: dict,
    fib_zones: list = None,
    amd_boosters: list = None,
) -> dict:
    """Computes the exact 0-100 weighted score with per-component breakdown (zero double counting)."""
    direction = cand["direction"]
    flags = dict(cand.get("flags") or {})
    evidence = list(cand.get("evidence") or [])

    # 1. 15m trend alignment (15 pts)
    pts_trend, trend_note = _check_15m_trend_alignment(direction, mtf_ctx)

    # 2. Liquidity sweep (20 pts)
    pts_sweep = SCORING_WEIGHTS["liquidity_sweep"] if flags.get("liquidity_sweep") else 0

    # 3. BOS / CHoCH (15 pts)
    pts_bos = SCORING_WEIGHTS["bos_choch"] if flags.get("bos_choch") else 0

    # 4. 1m confirmation (20 pts)
    pts_1m = SCORING_WEIGHTS["confirm_1m"] if flags.get("confirm_1m") else 0

    # 5. Relative volume (10 pts)
    rvol_ok = bool(
        flags.get("rvol_expansion")
        or float(cand.get("rvol_peak", 0.0)) >= float(MARKET_QUALITY_CFG["strong_rvol_5m"])
        or float(mtf_ctx.get("rvol_5m_recent_max", 0.0)) >= float(MARKET_QUALITY_CFG["strong_rvol_5m"])
    )
    pts_rvol = SCORING_WEIGHTS["relative_volume"] if rvol_ok else 0

    # 6. Fibonacci confluence (10 pts)
    fib_ok = bool(flags.get("fib_confluence")) or _check_fib_zone_overlap(
        direction, float(cand["entry_price"]), float(cand["invalidation_price"]), fib_zones
    )
    if fib_ok and not flags.get("fib_confluence"):
        flags["fib_confluence"] = True
        evidence.append("0.500-0.618 Fibonacci retracement confluence")
    pts_fib = SCORING_WEIGHTS["fib_confluence"] if fib_ok else 0

    # 7. AMD confluence (10 pts)
    amd_ok, amd_note = _check_amd_overlap(
        direction, float(cand["entry_price"]), int(cand["signal_ts"]), amd_boosters
    )
    if amd_ok:
        flags["amd_confluence"] = True
        if amd_note not in evidence:
            evidence.append(amd_note)
    pts_amd = SCORING_WEIGHTS["amd_confluence"] if amd_ok else 0

    breakdown = {
        "trend_15m": pts_trend,
        "liquidity_sweep": pts_sweep,
        "bos_choch": pts_bos,
        "confirm_1m": pts_1m,
        "relative_volume": pts_rvol,
        "fib_confluence": pts_fib,
        "amd_confluence": pts_amd,
    }
    total_score = min(100, sum(breakdown.values()))

    if total_score >= MIN_STRONG_SCORE:
        tier = "STRONG"
    elif total_score >= MIN_QUALIFIED_SCORE:
        tier = "QUALIFIED"
    else:
        tier = "REJECTED"

    out = dict(cand)
    out["flags"] = flags
    out["evidence"] = evidence
    out["score_breakdown"] = breakdown
    out["score"] = int(total_score)
    out["tier"] = tier
    out["trend_note"] = trend_note
    out["merged_strategies"] = [cand["strategy"]]
    if amd_ok and "AMD_FILTER" not in out["merged_strategies"]:
        out["merged_strategies"].append("AMD_FILTER")
    out["signal_id"] = _make_v7_signal_id(cand["strategy"], direction, int(cand["anchor_ts"]), float(cand["entry_price"]))
    return out


def coordinate_v7_signals(
    raw_candidates: list,
    mtf_ctx: dict,
    fib_zones: list = None,
    amd_boosters: list = None,
    data_freshness: str = "FRESH",
) -> dict:
    """
    Central Signal Coordinator:
      1. Enforces freshness, market quality gate, and structural SL width bounds.
      2. Merges correlated same-direction signals WITHOUT double-counting any scoring category.
      3. Scores each deduplicated signal on the exact 100-point rubric.
      4. Prevents conflicting simultaneous LONG & SHORT positions.
      5. Returns at most 1 approved top signal + complete rejected_signals audit list.
    """
    rejected = []

    # Filter out any rogue standalone AMD signal defensively
    valid_raw = []
    for c in (raw_candidates or []):
        if c.get("strategy") == "AMD_FILTER":
            rejected.append({"signal": c, "reason": "AMD_STANDALONE_FORBIDDEN", "score": 0})
            continue
        valid_raw.append(c)

    if not valid_raw:
        return {"approved_signal": None, "qualified_signals": [], "rejected_signals": rejected}

    # Pre-score individuals first so we can merge highest-conviction events cleanly
    scored_items = [score_single_candidate(c, mtf_ctx, fib_zones, amd_boosters) for c in valid_raw]
    prio = {"SMC_SCALP": 3, "TRAP_SCALP": 2, "FIB_SCALP": 1}
    scored_items.sort(key=lambda x: (x["score"], prio.get(x["strategy"], 0)), reverse=True)

    # Deduplicate correlated same-direction events (zero double-counting: boolean OR per bucket)
    merged_list = []
    for item in scored_items:
        parent = None
        for p in merged_list:
            if p["direction"] != item["direction"]:
                continue
            px_gap = abs(float(p["entry_price"]) - float(item["entry_price"])) / max(float(p["entry_price"]), 1e-9)
            ts_gap = min(
                abs(int(p["signal_ts"]) - int(item["signal_ts"])),
                abs(int(p["anchor_ts"]) - int(item["anchor_ts"])),
            )
            if px_gap <= 0.0035 and ts_gap <= 25 * 60_000:
                parent = p
                break

        if parent is None:
            merged_list.append(item)
        else:
            # Merge strategy attribution & boolean flags (OR -> strictly NO double counting)
            for st in item["merged_strategies"]:
                if st not in parent["merged_strategies"]:
                    parent["merged_strategies"].append(st)
            for k, v in item["flags"].items():
                if v:
                    parent["flags"][k] = True
            parent["rvol_peak"] = max(float(parent.get("rvol_peak", 1.0)), float(item.get("rvol_peak", 1.0)))
            for ev in item["evidence"]:
                if ev not in parent["evidence"]:
                    parent["evidence"].append(ev)

            # Recompute exact 0-100 score from merged non-duplicated flags
            re_scored = score_single_candidate(parent, mtf_ctx, fib_zones, amd_boosters)
            parent["score_breakdown"] = re_scored["score_breakdown"]
            parent["score"] = re_scored["score"]
            parent["tier"] = re_scored["tier"]

    # Validate hard gates (Freshness, Market Quality, SL Band, Score >= 70)
    qualified = []
    for sig in merged_list:
        if data_freshness != "FRESH":
            rejected.append({"signal": sig, "reason": f"DATA_NOT_FRESH ({data_freshness})", "score": sig["score"]})
            continue
        if not mtf_ctx.get("trading_allowed", False):
            reasons = ", ".join(mtf_ctx.get("block_reasons") or ["MARKET_QUALITY_BLOCKED"])
            rejected.append({"signal": sig, "reason": f"MARKET_QUALITY_FILTER ({reasons})", "score": sig["score"]})
            continue

        sl_pct = float(sig["sl_dist_pct"]) / 100.0
        if sl_pct < MIN_SL_DIST_PCT or sl_pct > MAX_SL_DIST_PCT:
            rejected.append(
                {
                    "signal": sig,
                    "reason": f"SL_OUT_OF_BAND ({sig['sl_dist_pct']:.3f}% not in {MIN_SL_DIST_PCT*100:.2f}%-{MAX_SL_DIST_PCT*100:.2f}%)",
                    "score": sig["score"],
                }
            )
            continue

        # Verify exact 1:1.2 initial RR integrity
        r_dist = abs(float(sig["entry_price"]) - float(sig["stop_loss"]))
        tp_dist = abs(float(sig["take_profit"]) - float(sig["entry_price"]))
        if r_dist <= 0 or abs((tp_dist / r_dist) - INITIAL_RR_RATIO) > 0.05:
            rejected.append({"signal": sig, "reason": "INVALID_RR_GEOMETRY", "score": sig["score"]})
            continue

        if sig["score"] < MIN_QUALIFIED_SCORE:
            rejected.append(
                {
                    "signal": sig,
                    "reason": f"LOW_SCORE ({sig['score']}/100 < {MIN_QUALIFIED_SCORE})",
                    "score": sig["score"],
                }
            )
            continue

        qualified.append(sig)

    if not qualified:
        return {"approved_signal": None, "qualified_signals": [], "rejected_signals": rejected}

    # Conflict Prevention: if both LONG and SHORT qualified simultaneously, block close ties
    longs = [s for s in qualified if s["direction"] == "LONG"]
    shorts = [s for s in qualified if s["direction"] == "SHORT"]

    if longs and shorts:
        best_l = max(longs, key=lambda x: x["score"])
        best_s = max(shorts, key=lambda x: x["score"])
        if abs(best_l["score"] - best_s["score"]) < 15:
            for s in qualified:
                rejected.append(
                    {
                        "signal": s,
                        "reason": f"CONFLICTING_SIGNALS (LONG {best_l['score']} vs SHORT {best_s['score']})",
                        "score": s["score"],
                    }
                )
            return {"approved_signal": None, "qualified_signals": [], "rejected_signals": rejected}

    qualified.sort(key=lambda x: (x["score"], len(x["merged_strategies"])), reverse=True)
    approved = qualified[0]
    for extra in qualified[1:]:
        rejected.append({"signal": extra, "reason": "OUTRANKED_BY_HIGHER_SCORE_SIGNAL", "score": extra["score"]})

    return {"approved_signal": approved, "qualified_signals": qualified, "rejected_signals": rejected}
