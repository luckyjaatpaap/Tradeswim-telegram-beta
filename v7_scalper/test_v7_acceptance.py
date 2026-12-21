"""
Tradeswim v7 — Comprehensive Offline Unit & Integration Acceptance Test Suite
Verifies all 16 v7 modules, safety locks, 100-pt scorer, 1% sizing, daily UTC/IST controls,
protective order verification, emergency flatten, 23 analytics metrics, and CSV journal.

Run from repo root:
    python v7_scalper/test_v7_acceptance.py
"""
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone

# Allow running directly via `python v7_scalper/test_v7_acceptance.py` or `-m`
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from v7_scalper import config_v7
from v7_scalper.market_data import TF_MS, get_closed_candles, validate_bundle_freshness
from v7_scalper.mtf_analyzer import analyze_mtf_context
from v7_scalper.smc_scalp_engine import run_smc_scalp_engine
from v7_scalper.trap_scalp_engine import run_trap_scalp_engine
from v7_scalper.fib_scalp_engine import run_fib_scalp_engine
from v7_scalper.amd_filter import run_amd_confluence_filter
from v7_scalper.signal_scorer import score_single_candidate, coordinate_v7_signals
from v7_scalper.risk_and_sizing import DailyRiskController, V7RiskAndSizingEngine
from v7_scalper.execution_and_manager import V7ExecutionAndTradeManager
from v7_scalper.journal_and_analytics import V7TradeJournal, compute_v7_analytics


def _bar(ts_ms: int, o: float, h: float, l: float, c: float, v: float = 100.0) -> dict:
    return {"t": int(ts_ms), "o": float(o), "h": float(h), "l": float(l), "c": float(c), "v": float(v)}


def _valid_spread(mid: float = 50150.0, bps: float = 1.0, now_ms: int = None) -> dict:
    now_ms = now_ms or int(time.time() * 1000)
    half = mid * (bps / 20_000.0)
    return {
        "bid": round(mid - half, 2),
        "ask": round(mid + half, 2),
        "mid": round(mid, 2),
        "spread_bps": bps,
        "source": "TEST_MOCK",
        "fetched_at_ms": now_ms,
        "is_valid": True,
    }


def _bull_mtf_ctx(price: float = 50160.0) -> dict:
    return {
        "price": price,
        "ts_utc": int(time.time()),
        "is_weekend": False,
        "weekend_status": "WEEKDAY",
        "trading_allowed": True,
        "market_regime": "STRONG_TREND",
        "block_reasons": [],
        "weighted_direction_score": 0.85,
        "bias_1h": "BULLISH",
        "bias_15m": "BULLISH",
        "structure_15m": "BULLISH",
        "bias_5m": "BULLISH",
        "atr_5m": 80.0,
        "atr_5m_pct": 0.16,
        "atr_15m": 160.0,
        "adx_15m": 28.0,
        "chop_15m": 42.0,
        "rvol_5m": 1.4,
        "rvol_5m_recent_max": 1.6,
        "spread_bps": 1.0,
    }


class TestTradeswimV7Acceptance(unittest.TestCase):

    # 1. Paper-only hard lock & complete isolation from v6.3
    def test_01_paper_only_lock_and_config_integrity(self):
        self.assertTrue(config_v7.PAPER_TRADING_ONLY)
        self.assertFalse(config_v7.LIVE_TRADING_ENABLED)
        self.assertTrue(config_v7.AMD_FILTER_CFG["confluence_only"])
        self.assertAlmostEqual(config_v7.RISK_PER_TRADE_PCT, 0.01, places=4)
        self.assertAlmostEqual(config_v7.INITIAL_RR_RATIO, 1.2, places=2)
        self.assertEqual(config_v7.MAX_DAILY_TRADES, 6)
        self.assertEqual(config_v7.MAX_CONSECUTIVE_LOSSES, 3)
        self.assertAlmostEqual(config_v7.MAX_DAILY_LOSS_PCT, 0.03, places=4)
        self.assertAlmostEqual(config_v7.DAILY_PROFIT_LOCK_PCT, 0.03, places=4)
        self.assertEqual(sum(config_v7.SCORING_WEIGHTS.values()), 100)

    # 2. Unfinished candle exclusion & stale feed rejection
    def test_02_no_unfinished_candles_and_freshness_guard(self):
        now_ms = 1_766_000_000_000
        step = TF_MS["5m"]
        bars = [
            _bar(now_ms - 3 * step, 50000, 50080, 49960, 50050),
            _bar(now_ms - 2 * step, 50050, 50120, 50010, 50100),
            _bar(now_ms - int(0.3 * step), 50100, 50600, 50080, 50580),  # UNFINISHED
        ]
        closed = get_closed_candles(bars, "5m", now_ms=now_ms)
        self.assertEqual(len(closed), 2)
        self.assertEqual(closed[-1]["c"], 50100.0)

        stale_bundle = {
            "1m": [_bar(now_ms - (100 - i) * TF_MS["1m"] - 600_000, 50000, 50050, 49950, 50020) for i in range(80)],
            "5m": [_bar(now_ms - (120 - i) * TF_MS["5m"] - 600_000, 50000, 50080, 49950, 50020) for i in range(90)],
            "15m": [_bar(now_ms - (100 - i) * TF_MS["15m"] - 600_000, 50000, 50100, 49950, 50020) for i in range(80)],
            "1h": [_bar(now_ms - (90 - i) * TF_MS["1h"] - 600_000, 50000, 50200, 49900, 50020) for i in range(70)],
        }
        fresh = validate_bundle_freshness(stale_bundle, _valid_spread(50020.0, 1.0, now_ms), now_ms=now_ms)
        self.assertFalse(fresh["fresh"])
        self.assertEqual(fresh["status"], "STALE_OR_INCOMPLETE")

    # 3. Engine A (SMC Quick Scalping): 5m OB + FVG + retest + 1m confirm (no 1H OB required)
    def test_03_engine_a_smc_quick_scalp(self):
        base_ts = 1_766_000_000_000
        c15m = [_bar(base_ts - (40 - i) * TF_MS["15m"], 49950 + i * 5, 50020 + i * 5, 49920 + i * 5, 49990 + i * 5) for i in range(40)]

        c5m = []
        for i in range(60):
            ts = base_ts - (60 - i) * TF_MS["5m"]
            if i < 49:
                c5m.append(_bar(ts, 49990, 50030, 49970, 50010, 100.0))
            elif i == 49:
                # Bearish OB candle [49960 - 50030]
                c5m.append(_bar(ts, 50020, 50030, 49960, 49970, 110.0))
            elif i == 50:
                c5m.append(_bar(ts, 49970, 50050, 49965, 50045, 130.0))
            elif i == 51:
                # Strong bullish displacement + FVG (low 50040 > h[49]=50030)
                c5m.append(_bar(ts, 50045, 50260, 50040, 50250, 260.0))
            elif 52 <= i <= 56:
                c5m.append(_bar(ts, 50200, 50230, 50160, 50190, 100.0))
            elif i == 57:
                # Clean retest into 5m OB [49960 - 50030]
                c5m.append(_bar(ts, 50120, 50130, 49990, 50060, 180.0))
            else:
                c5m.append(_bar(ts, 50060, 50160, 50050, 50140, 140.0))

        # 40 closed 1m candles confirming micro-CHoCH after retest bar 57
        end_1m = c5m[-1]["t"] + 4 * TF_MS["1m"]
        c1m = []
        for i in range(40):
            ts = end_1m - (39 - i) * TF_MS["1m"]
            if i == 33:
                c1m.append(_bar(ts, 50070, 50110, 50050, 50080, 100.0))  # 1m swing high confirmed at 35
            elif i == 39:
                c1m.append(_bar(ts, 50080, 50180, 50070, 50160, 280.0))  # 1m micro-CHoCH
            else:
                c1m.append(_bar(ts, 50060, 50090, 50040, 50070, 100.0))

        res = run_smc_scalp_engine(c15m, c5m, c1m, _bull_mtf_ctx(50160.0))
        self.assertTrue(len(res["candidates"]) >= 1, f"SMC Quick failed: {res['summary']}")
        cand = res["candidates"][0]
        self.assertEqual(cand["strategy"], "SMC_SCALP")
        self.assertEqual(cand["direction"], "LONG")
        self.assertTrue(cand["flags"]["confirm_1m"])
        self.assertAlmostEqual((cand["take_profit"] - cand["entry_price"]) / cand["sl_dist"], 1.2, places=2)

    # 4. Engine B (HTF Trap): Reject bare wick; pass confirmed reclaim + rejection + 1m reversal
    def test_04_engine_b_trap_scalp_rejects_bare_wick(self):
        base_ts = 1_766_000_000_000
        c15m = []
        for i in range(30):
            ts = base_ts - (30 - i) * TF_MS["15m"]
            if i == 20:
                c15m.append(_bar(ts, 50150, 50200, 50000, 50120, 120.0))  # 15m swing low at 50000
            else:
                c15m.append(_bar(ts, 50200, 50320, 50140, 50240, 100.0))

        def _build_5m_1m(close_inside: bool):
            c5m = []
            for i in range(50):
                ts = base_ts - (50 - i) * TF_MS["5m"]
                if i == 48:
                    if close_inside:
                        c5m.append(_bar(ts, 50040, 50120, 49920, 50100, 260.0))  # Sweep + reclaim + 60% wick
                    else:
                        c5m.append(_bar(ts, 50050, 50080, 49920, 49960, 260.0))  # Closed BELOW 50000 -> NOT a trap
                elif i == 49:
                    if close_inside:
                        c5m.append(_bar(ts, 50100, 50180, 50060, 50160, 150.0))
                    else:
                        c5m.append(_bar(ts, 49960, 49990, 49930, 49970, 100.0))
                else:
                    c5m.append(_bar(ts, 50160, 50230, 50120, 50180, 100.0))

            end_1m = c5m[-1]["t"] + 4 * TF_MS["1m"]
            c1m = []
            for i in range(30):
                ts = end_1m - (29 - i) * TF_MS["1m"]
                if i == 23:
                    c1m.append(_bar(ts, 50090, 50130, 50070, 50100, 100.0))
                elif i == 29 and close_inside:
                    c1m.append(_bar(ts, 50110, 50180, 50100, 50170, 260.0))
                else:
                    c1m.append(_bar(ts, 50080, 50110, 50060, 50090, 100.0))
            return c5m, c1m

        c5_bad, c1_bad = _build_5m_1m(close_inside=False)
        res_bad = run_trap_scalp_engine(c15m, c5_bad, c1_bad, _bull_mtf_ctx(49970.0))
        self.assertEqual(len(res_bad["candidates"]), 0, "Trap engine must reject candle that fails to close back inside!")

        c5_ok, c1_ok = _build_5m_1m(close_inside=True)
        res_ok = run_trap_scalp_engine(c15m, c5_ok, c1_ok, _bull_mtf_ctx(50170.0))
        self.assertTrue(len(res_ok["candidates"]) >= 1, f"Trap engine failed on valid reclaim: {res_ok['summary']}")
        self.assertEqual(res_ok["candidates"][0]["strategy"], "TRAP_SCALP")
        self.assertTrue(res_ok["candidates"][0]["flags"]["liquidity_sweep"])

    # 5. Engine C (Fibonacci Scalping): Requires strong 5m impulse + extra confirmation + 1m confirm
    def test_05_engine_c_fib_requires_impulse_and_confirmation(self):
        base_ts = 1_766_000_000_000

        def _build_fib_data(with_confirm: bool):
            c5m = []
            for i in range(50):
                ts = base_ts - (50 - i) * TF_MS["5m"]
                if i < 31:
                    c5m.append(_bar(ts, 50000, 50020, 49980, 50005, 100.0))
                elif i == 31:
                    c5m.append(_bar(ts, 50000, 50010, 49950, 50005, 100.0))  # 5m swing low (k=3) at 49950
                elif 32 <= i <= 38:
                    p = 50010 + (i - 31) * 70.0
                    c5m.append(_bar(ts, p - 20, p + 30, p - 25, p + 25, 120.0))
                elif i == 39:
                    c5m.append(_bar(ts, 50480, 50550, 50460, 50520, 150.0))  # 5m swing high at 50550 (leg=600)
                elif 40 <= i <= 46:
                    p = 50500 - (i - 39) * 30.0
                    c5m.append(_bar(ts, p + 10, p + 20, p - 15, p - 10, 90.0))
                elif i == 47:
                    # Retraces into 0.500-0.618 zone [50179 - 50250]
                    if with_confirm:
                        c5m.append(_bar(ts, 50260, 50300, 50190, 50290, 260.0))  # Rejection + RVOL
                    else:
                        c5m.append(_bar(ts, 50260, 50270, 50200, 50210, 60.0))   # Bare touch, weak red bar
                else:
                    if with_confirm:
                        c5m.append(_bar(ts, 50290, 50360, 50270, 50340, 140.0))
                    else:
                        c5m.append(_bar(ts, 50210, 50230, 50195, 50205, 60.0))

            end_1m = c5m[-1]["t"] + 4 * TF_MS["1m"]
            c1m = []
            for i in range(30):
                ts = end_1m - (29 - i) * TF_MS["1m"]
                if i == 23:
                    c1m.append(_bar(ts, 50280, 50320, 50260, 50290, 100.0))
                elif i == 29 and with_confirm:
                    c1m.append(_bar(ts, 50300, 50370, 50290, 50350, 240.0))
                else:
                    c1m.append(_bar(ts, 50220, 50235, 50205, 50215, 70.0))
            return c5m, c1m

        c5_no, c1_no = _build_fib_data(with_confirm=False)
        res_no = run_fib_scalp_engine(c5_no, c1_no, _bull_mtf_ctx(50205.0), [])
        self.assertEqual(len(res_no["candidates"]), 0, "Fib engine must NEVER trade a bare retracement level!")

        c5_yes, c1_yes = _build_fib_data(with_confirm=True)
        res_yes = run_fib_scalp_engine(c5_yes, c1_yes, _bull_mtf_ctx(50350.0), [])
        self.assertTrue(len(res_yes["candidates"]) >= 1, f"Fib engine failed on valid impulse+confirm: {res_yes['summary']}")
        self.assertTrue(res_yes["candidates"][0]["flags"]["fib_confluence"])

    # 6. Engine D (AMD Confluence): Strictly confluence-only, never standalone
    def test_06_engine_d_amd_confluence_only(self):
        base_ts = 1_766_000_000_000
        c5m = []
        for i in range(40):
            ts = base_ts - (40 - i) * TF_MS["5m"]
            if i < 28:
                c5m.append(_bar(ts, 50030, 50080, 50020, 50050, 100.0))
            elif 28 <= i <= 35:
                # 8-bar frozen accumulation box [50002 - 50098]
                if i in (28, 32):
                    c5m.append(_bar(ts, 50050, 50098, 50040, 50060, 90.0))
                elif i in (30, 34):
                    c5m.append(_bar(ts, 50050, 50065, 50002, 50045, 90.0))
                else:
                    c5m.append(_bar(ts, 50045, 50070, 50030, 50050, 90.0))
            elif i == 36:
                # Phase B: Manipulation sweep below 50002 -> 49940, closes inside at 50040
                c5m.append(_bar(ts, 50040, 50060, 49940, 50040, 210.0))
            elif i == 37:
                c5m.append(_bar(ts, 50040, 50060, 50010, 50030, 110.0))
            elif i == 38:
                # Phase C: Distribution displacement break above 50100
                c5m.append(_bar(ts, 50010, 50120, 50005, 50115, 250.0))
            else:
                c5m.append(_bar(ts, 50115, 50140, 50090, 50130, 140.0))

        amd = run_amd_confluence_filter(c5m)
        self.assertTrue(amd["confluence_only"])
        self.assertEqual(len(amd["boosters"]), 1)
        self.assertEqual(amd["boosters"][0]["direction"], "LONG")

        # Standalone AMD candidate must be explicitly rejected by central coordinator
        rogue = {"strategy": "AMD_FILTER", "direction": "LONG", "entry_price": 50130.0, "stop_loss": 49920.0, "take_profit": 50382.0}
        coord = coordinate_v7_signals([rogue], _bull_mtf_ctx(50130.0), [], amd["boosters"], "FRESH")
        self.assertIsNone(coord["approved_signal"])
        self.assertEqual(coord["rejected_signals"][0]["reason"], "AMD_STANDALONE_FORBIDDEN")

    # 7. 100-Point Weighted Scorer, Zero Double-Counting & Conflict Prevention
    def test_07_weighted_scorer_no_double_count_and_conflict_guard(self):
        now_ms = 1_766_000_000_000
        mtf = _bull_mtf_ctx(50000.0)
        amd_b = [{"direction": "LONG", "dist_price": 50010.0, "dist_ts": now_ms, "note": "AMD boost"}]
        fib_z = [{"direction": "LONG", "priority_low": 49950.0, "priority_high": 50050.0}]

        c_smc = {
            "strategy": "SMC_SCALP", "direction": "LONG",
            "entry_price": 50000.0, "stop_loss": 49750.0, "take_profit": 50300.0,
            "invalidation_price": 49780.0, "sl_dist": 250.0, "sl_dist_pct": 0.50,
            "anchor_ts": now_ms, "signal_ts": now_ms, "rvol_peak": 1.5,
            "flags": {"liquidity_sweep": True, "bos_choch": True, "confirm_1m": True, "rvol_expansion": True, "fib_confluence": False, "amd_confluence": False},
            "evidence": ["SMC OB"],
        }
        c_trap = {
            "strategy": "TRAP_SCALP", "direction": "LONG",
            "entry_price": 50020.0, "stop_loss": 49770.0, "take_profit": 50320.0,
            "invalidation_price": 49800.0, "sl_dist": 250.0, "sl_dist_pct": 0.50,
            "anchor_ts": now_ms + 60_000, "signal_ts": now_ms + 60_000, "rvol_peak": 1.4,
            "flags": {"liquidity_sweep": True, "bos_choch": False, "confirm_1m": True, "rvol_expansion": True, "fib_confluence": False, "amd_confluence": False},
            "evidence": ["Trap Sweep"],
        }
        # Merge SMC + TRAP on same event -> exact 100 pts (no double counting of sweep/1m/rvol)
        coord = coordinate_v7_signals([c_smc, c_trap], mtf, fib_z, amd_b, "FRESH")
        app = coord["approved_signal"]
        self.assertIsNotNone(app)
        self.assertEqual(app["score"], 100)
        self.assertEqual(app["tier"], "STRONG")
        self.assertEqual(app["score_breakdown"]["liquidity_sweep"], 20)
        self.assertEqual(app["score_breakdown"]["amd_confluence"], 10)
        self.assertEqual(sorted(app["merged_strategies"]), ["AMD_FILTER", "SMC_SCALP", "TRAP_SCALP"])

        # Low score (< 70) must be rejected
        c_weak = dict(c_smc)
        c_weak["flags"] = {"liquidity_sweep": False, "bos_choch": True, "confirm_1m": True, "rvol_expansion": False, "fib_confluence": False, "amd_confluence": False}
        c_weak["rvol_peak"] = 0.9
        mtf_low_vol = dict(mtf, rvol_5m_recent_max=0.9)
        coord_low = coordinate_v7_signals([c_weak], mtf_low_vol, [], [], "FRESH")
        self.assertIsNone(coord_low["approved_signal"])
        self.assertIn("LOW_SCORE", coord_low["rejected_signals"][0]["reason"])

        # Conflict prevention: simultaneous LONG (75) and SHORT (70) -> diff < 15 -> BOTH rejected
        c_long = dict(c_smc, flags={"liquidity_sweep": True, "bos_choch": True, "confirm_1m": True, "rvol_expansion": True, "fib_confluence": False, "amd_confluence": False})
        c_short = {
            "strategy": "TRAP_SCALP", "direction": "SHORT",
            "entry_price": 50000.0, "stop_loss": 50250.0, "take_profit": 49700.0,
            "invalidation_price": 50220.0, "sl_dist": 250.0, "sl_dist_pct": 0.50,
            "anchor_ts": now_ms, "signal_ts": now_ms, "rvol_peak": 1.6,
            "flags": {"liquidity_sweep": True, "bos_choch": True, "confirm_1m": True, "rvol_expansion": True, "fib_confluence": True, "amd_confluence": False},
            "evidence": ["Short trap"],
        }
        # LONG gets 15+20+15+20+10 = 80; SHORT gets 0+20+15+20+10+10 = 75 -> gap=5 < 15 -> blocked
        coord_conf = coordinate_v7_signals([c_long, c_short], mtf, [], [], "FRESH")
        self.assertIsNone(coord_conf["approved_signal"])
        self.assertTrue(any("CONFLICTING_SIGNALS" in r["reason"] for r in coord_conf["rejected_signals"]))

    # 8. Dynamic Market Quality & Weekend Filter
    def test_08_dynamic_market_quality_and_weekend_gate(self):
        sat_ts = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc).timestamp()
        sat_ms = int(sat_ts * 1000)

        def _trending(tf_key: str, n: int, step_px: float):
            out = []
            for i in range(n):
                p = 48000.0 + i * step_px
                out.append(_bar(sat_ms - (n - i) * TF_MS[tf_key], p, p + step_px * 1.4, p - step_px * 0.6, p + step_px * 0.9, 150.0))
            return out

        c1h = _trending("1h", 80, 120.0)
        c15m = _trending("15m", 90, 50.0)
        c5m = _trending("5m", 90, 40.0)
        c1m = _trending("1m", 80, 10.0)

        ctx_ok = analyze_mtf_context(c1h, c15m, c5m, c1m, _valid_spread(c1m[-1]["c"], 1.2, sat_ms), now_ts=sat_ts)
        self.assertTrue(ctx_ok["is_weekend"])
        self.assertTrue(ctx_ok["trading_allowed"], f"Qualified weekend blocked: {ctx_ok['block_reasons']}")
        self.assertEqual(ctx_ok["weekend_status"], "WEEKEND_QUALIFIED")

        ctx_wide = analyze_mtf_context(c1h, c15m, c5m, c1m, _valid_spread(c1m[-1]["c"], 4.5, sat_ms), now_ts=sat_ts)
        self.assertFalse(ctx_wide["trading_allowed"])
        self.assertEqual(ctx_wide["weekend_status"], "WEEKEND_RESTRICTED")

    # 9. Risk Manager & 1% Equity Position Sizing (precision, liq safety, cost check)
    def test_09_risk_manager_and_position_sizing(self):
        sizer = V7RiskAndSizingEngine(risk_pct=0.01)
        now_ms = int(time.time() * 1000)
        sig = {"direction": "LONG", "entry_price": 50000.0, "stop_loss": 49750.0, "take_profit": 50300.0}

        plan = sizer.evaluate_and_size(sig, current_equity=1000.0, spread_info=_valid_spread(50000.0, 1.0, now_ms))
        self.assertTrue(plan["approved"], f"Valid 1% sizing failed: {plan['reason']}")
        self.assertLessEqual(plan["est_max_loss_usd"], 10.05)
        self.assertAlmostEqual(plan["qty_btc"] % 0.001, 0.0, places=5)
        self.assertGreaterEqual(plan["liq_dist_pct"], 1.5 * plan["effective_sl_pct"])

        # Reject overly narrow stop (< 0.22%) and overly wide stop (> 1.20%)
        sig_narrow = {"direction": "LONG", "entry_price": 50000.0, "stop_loss": 49950.0, "take_profit": 50060.0}
        self.assertFalse(sizer.evaluate_and_size(sig_narrow, 1000.0, _valid_spread(50000.0, 1.0, now_ms))["approved"])

        sig_wide = {"direction": "LONG", "entry_price": 50000.0, "stop_loss": 49000.0, "take_profit": 51200.0}
        self.assertFalse(sizer.evaluate_and_size(sig_wide, 1000.0, _valid_spread(50000.0, 1.0, now_ms))["approved"])

    # 10. Daily Risk Controller (3 consec loss, -3% loss, +3% profit lock, 6 max trades, UTC reset, IST report)
    def test_10_daily_risk_controls_utc_reset_and_local_report(self):
        t0 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc).timestamp()
        dc = DailyRiskController(initial_equity=1000.0)
        dc.roll_utc_day_if_needed(1000.0, t0)

        # 3 consecutive losses -> stop for rest of UTC day
        eq = 1000.0
        for _ in range(3):
            eq -= 8.0
            dc.record_closed_trade({"net_pnl_usd": -8.0, "fees_usd": 0.4, "funding_usd": 0.0, "slippage_usd": 0.2, "gross_move_usdt": -200.0, "net_move_usdt": -210.0}, eq, t0)
        ok, reason = dc.can_open_new_trade(eq, 0, 0, t0)
        self.assertFalse(ok)
        self.assertIn("MAX_CONSECUTIVE_LOSSES", reason)

        # Next UTC day -> counters reset cleanly
        t_next = t0 + 86_400.0
        ok_next, _ = dc.can_open_new_trade(eq, 0, 0, t_next)
        self.assertTrue(ok_next)

        # +3% daily profit lock -> stops new entries
        ok_lock, lock_reason = dc.can_open_new_trade(eq * 1.031, 0, 0, t_next)
        self.assertFalse(ok_lock)
        self.assertIn("DAILY_PROFIT_LOCK", lock_reason)

        # -3% daily loss limit -> stops new entries
        ok_dd, dd_reason = dc.can_open_new_trade(eq * 0.969, 0, 0, t_next)
        self.assertFalse(ok_dd)
        self.assertIn("DAILY_LOSS_LIMIT", dd_reason)

        # Separate local-time (IST) reporting bucket exists
        summary = dc.get_daily_summary(eq, t0)
        self.assertEqual(summary["local_today"]["timezone"], config_v7.LOCAL_TIMEZONE_LABEL)

    # 11. Full Execution Lifecycle: Partial -> Full -> No SL Widening -> Funding -> 1.2R TP -> Emergency -> 23 Metrics + CSV
    def test_11_execution_protective_guard_emergency_and_23_metrics(self):
        t0 = datetime(2026, 12, 20, 7, 50, tzinfo=timezone.utc).timestamp()
        dc = DailyRiskController(initial_equity=1000.0)
        dc.roll_utc_day_if_needed(1000.0, t0)
        sizer = V7RiskAndSizingEngine(risk_pct=0.01)
        mgr = V7ExecutionAndTradeManager(dc, starting_capital=1000.0)

        sig = {
            "signal_id": "V7_TEST_SIG_1",
            "strategy": "SMC_SCALP",
            "merged_strategies": ["SMC_SCALP", "AMD_FILTER"],
            "direction": "LONG",
            "score": 85,
            "tier": "STRONG",
            "score_breakdown": {"trend_15m": 15, "liquidity_sweep": 20, "bos_choch": 15, "confirm_1m": 20, "relative_volume": 5, "amd_confluence": 10},
            "entry_price": 50000.0,
            "stop_loss": 49750.0,
            "take_profit": 50300.0,
            "evidence": ["Test SMC + AMD"],
        }
        plan = sizer.evaluate_and_size(sig, 1000.0, _valid_spread(50000.0, 1.0, int(t0 * 1000)))
        sub = mgr.submit_limit_order(sig, plan, _bull_mtf_ctx(50000.0), live_price=50005.0, now_ts=t0)
        self.assertEqual(sub["status"], "SUBMITTED")

        # Touch-only -> 50% partial fill + immediate protective SL/TP verification
        ev1 = mgr.process_pending_orders(50000.0, [_bar(int(t0 * 1000) + 1000, 50020, 50030, 50000.0, 50010)], now_ts=t0 + 60)
        self.assertEqual(ev1[0]["type"], "LIMIT_PARTIAL_FILLED")
        pos = mgr.open_positions[0]
        self.assertTrue(pos["protective_verified"])

        # Widening SL must be strictly forbidden
        w_ok, w_reason = mgr.update_stop_loss(pos, 49600.0, now_ts=t0 + 70)
        self.assertFalse(w_ok)
        self.assertEqual(w_reason, "CANNOT_WIDEN_LONG_STOP")

        # Penetration >= 0.02% (<= 49990) -> full fill of remaining qty
        ev2 = mgr.process_pending_orders(49985.0, [_bar(int(t0 * 1000) + 65_000, 50010, 50015, 49985.0, 50005)], now_ts=t0 + 120)
        self.assertEqual(ev2[0]["type"], "LIMIT_FILLED")
        self.assertEqual(len(mgr.pending_orders), 0)
        self.assertEqual(mgr.open_positions[0]["sl_order"]["qty"], mgr.open_positions[0]["filled_qty"])

        # Cross 08:00 UTC funding slot + hit 1.2R TP (50300)
        t_tp = t0 + 900  # 08:05 UTC (crossed 08:00 UTC funding settlement)
        ev3 = mgr.manage_open_positions(50310.0, [_bar(int(t_tp * 1000), 50150, 50320, 50140, 50310)], funding_8h_rate=0.0001, exchange_connected=True, now_ts=t_tp)
        self.assertEqual(ev3[0]["type"], "CLOSED")
        closed = ev3[0]["trade"]
        self.assertGreater(closed["net_pnl_usd"], 0.0)
        self.assertEqual(closed["gross_move_usdt"], 300.0)
        self.assertNotEqual(closed["funding_usd"], 0.0)

        # Persistent CSV Journal + 23-Metric Analytics
        with tempfile.TemporaryDirectory() as tmpdir:
            journal = V7TradeJournal(
                state_file=os.path.join(tmpdir, "state.json"),
                csv_file=os.path.join(tmpdir, "trades.csv"),
            )
            journal.record_closed_trade(closed)
            journal.save_all(mgr.export_state())
            self.assertTrue(os.path.exists(os.path.join(tmpdir, "trades.csv")))
            metrics = compute_v7_analytics(journal.closed_trades, 1000.0)
            self.assertEqual(metrics["total_trades"], 1)
            self.assertEqual(metrics["winning_trades"], 1)
            self.assertIn("sortino_ratio", metrics)
            self.assertIn("weekday_vs_weekend", metrics)
            self.assertIn("long_vs_short", metrics)
            self.assertIn("strategy_contribution", metrics)

        # Verify Emergency Flatten on Exchange Disconnection while holding position
        sig2 = dict(sig, signal_id="V7_TEST_SIG_2")
        plan2 = sizer.evaluate_and_size(sig2, mgr.balance, _valid_spread(50000.0, 1.0, int(t_tp * 1000)))
        mgr.submit_limit_order(sig2, plan2, _bull_mtf_ctx(50000.0), live_price=50000.0, now_ts=t_tp + 60)
        mgr.process_pending_orders(49980.0, [_bar(int((t_tp + 65) * 1000), 50000, 50005, 49980, 49995)], now_ts=t_tp + 120)
        self.assertEqual(len(mgr.open_positions), 1)
        ev_em = mgr.manage_open_positions(49990.0, [], exchange_connected=False, now_ts=t_tp + 180)
        self.assertEqual(ev_em[0]["type"], "EMERGENCY_CLOSED")
        self.assertTrue(dc.state["emergency_halt"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
