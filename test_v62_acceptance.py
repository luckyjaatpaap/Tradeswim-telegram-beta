"""
Tradeswim v6.2 — Comprehensive Unit & Integration Acceptance Test Suite
Covers every Section 19 acceptance criterion deterministically without external API calls.
Run with: python test_v62_acceptance.py
"""
import asyncio
import time
import unittest

import config
from strategy_models import (
    TF_MS,
    get_closed_candles,
    validate_data_freshness,
    build_setup_signal,
    classify_and_merge_setups,
)
from smc_engine import detect_active_obs, run_smc_engine
from trap_amd_engine import run_trap_engine, amd_sub_engine
from fib_engine import run_fib_engine
from ai_council import review_v62_setup
from paper_engine import PaperTradingEngine


def _make_bar(ts_ms: int, o: float, h: float, l: float, c: float, v: float = 100.0) -> dict:
    return {"t": int(ts_ms), "o": float(o), "h": float(h), "l": float(l), "c": float(c), "v": float(v)}


def _bull_trend_ctx(price: float = 51800.0, atr_1h: float = 300.0, last_1h_ts: int = 1_700_000_000_000) -> dict:
    return {
        "coin": "BTC",
        "last_1h_close": price,
        "last_1h_close_ts": last_1h_ts,
        "ema_1h_fast": price - 200.0,
        "ema_1h_slow": price - 1200.0,
        "ema_4h_fast": price - 150.0,
        "ema_4h_slow": price - 1500.0,
        "ema_1h_trend": "BULL",
        "ema_4h_trend": "BULL",
        "aligned_bias": "BULLISH",
        "ema42_slope_pct": 0.12,
        "ema_sep_pct": 2.3,
        "in_ema_squeeze": False,
        "atr_1h": atr_1h,
        "atr_1h_pct": round((atr_1h / price) * 100.0, 3),
        "atr_15m": atr_1h * 0.45,
        "rsi_1h": 58.0,
        "adx_1h": 26.0,
        "vol_regime": "NORMAL",
        "spread_bps": 1.2,
        "spread_ok": True,
        "spike_blocks_long": False,
        "spike_blocks_short": False,
        "market_regime": "TRENDING_BULL",
        "allow_long": True,
        "allow_short": False,
        "block_reasons_long": [],
        "block_reasons_short": ["EMA_NOT_BEAR"],
    }


def _valid_spread(now_ms: int = None) -> dict:
    now_ms = now_ms or int(time.time() * 1000)
    return {
        "bid": 51798.0,
        "ask": 51802.0,
        "mid": 51800.0,
        "spread_bps": 0.77,
        "source": "TEST_MOCK",
        "fetched_at_ms": now_ms,
        "is_valid": True,
    }


class TestTradeswimV62Acceptance(unittest.TestCase):

    # 1. Paper-trading-only hard lock
    def test_01_paper_only_lock(self):
        self.assertTrue(config.PAPER_TRADING_ONLY)
        self.assertFalse(config.LIVE_TRADING_ENABLED)
        engine = PaperTradingEngine()
        self.assertTrue(engine.state["paper_mode"])

    # 2. Unfinished candle filtering & stale data rejection
    def test_02_no_unfinished_candle_and_freshness_guard(self):
        now_ms = 1_750_000_000_000
        tf = "15m"
        step = TF_MS[tf]
        # 2 closed bars + 1 currently open unfinished bar
        bars = [
            _make_bar(now_ms - 3 * step, 50000, 50100, 49900, 50050),
            _make_bar(now_ms - 2 * step, 50050, 50150, 50000, 50120),
            _make_bar(now_ms - int(0.4 * step), 50120, 50500, 50100, 50480),  # UNFINISHED
        ]
        closed = get_closed_candles(bars, tf, now_ms=now_ms)
        self.assertEqual(len(closed), 2)
        self.assertNotEqual(closed[-1]["c"], 50480.0)

        # Stale feed check
        stale_candles = {
            "4h": [_make_bar(now_ms - (200 - i) * TF_MS["4h"] - 900_000_000, 50000, 50100, 49900, 50050) for i in range(120)],
            "1h": [_make_bar(now_ms - (500 - i) * TF_MS["1h"] - 900_000_000, 50000, 50100, 49900, 50050) for i in range(440)],
            "15m": [_make_bar(now_ms - (80 - i) * TF_MS["15m"] - 900_000_000, 50000, 50100, 49900, 50050) for i in range(70)],
            "5m": [_make_bar(now_ms - (80 - i) * TF_MS["5m"] - 900_000_000, 50000, 50100, 49900, 50050) for i in range(70)],
            "1m": [_make_bar(now_ms - (30 - i) * TF_MS["1m"] - 900_000_000, 50000, 50100, 49900, 50050) for i in range(25)],
        }
        fresh = validate_data_freshness(stale_candles, _valid_spread(now_ms), now_ms=now_ms)
        self.assertFalse(fresh["fresh"])
        self.assertEqual(fresh["status"], "STALE_OR_INCOMPLETE")

    # 3. Engine 1 (SMC): No OB below 1H, OB detection, independent setup generation
    def test_03_smc_engine_independent_and_ob_guards(self):
        with self.assertRaises(ValueError):
            detect_active_obs([], "15m")

        base_ts = 1_750_000_000_000
        # Build 4H closed candles (gentle uptrend)
        c4h = []
        for i in range(60):
            p = 49000.0 + i * 40.0
            c4h.append(_make_bar(base_ts - (60 - i) * TF_MS["4h"], p, p + 120, p - 120, p + 35))

        # Build 1H closed candles with clean Bullish OB at idx 72 + FVG/displacement at idx 74
        c1h = []
        for i in range(80):
            ts = base_ts - (80 - i) * TF_MS["1h"]
            if i < 72:
                p = 50800.0 + (i % 5) * 40.0
                c1h.append(_make_bar(ts, p, p + 110, p - 110, p + 20))
            elif i == 72:
                # Bearish OB candle [51450 - 51650]
                c1h.append(_make_bar(ts, 51600, 51650, 51450, 51500))
            elif i == 73:
                c1h.append(_make_bar(ts, 51500, 51850, 51490, 51820))
            elif i == 74:
                # Strong displacement + FVG (low 51760 > h[72]=51650, body=740 > 1.3*atr)
                c1h.append(_make_bar(ts, 51780, 52550, 51760, 52520))
            else:
                c1h.append(_make_bar(ts, 52100, 52250, 51950, 52150))

        # Build 15m closed candles after OB born_ts: swing high at idx 52 (51800), OB tap at 56, CHoCH at 58
        ob_born_ts = c1h[74]["t"]
        c15m = []
        for i in range(60):
            ts = ob_born_ts + (i - 40) * TF_MS["15m"]
            if i == 52:
                c15m.append(_make_bar(ts, 51710, 51800, 51680, 51760))
            elif i in (50, 51, 53, 54, 55):
                c15m.append(_make_bar(ts, 51700, 51740, 51660, 51700))
            elif i == 56:
                # Tap into OB [51450-51650]
                c15m.append(_make_bar(ts, 51680, 51700, 51550, 51620))
            elif i == 57:
                c15m.append(_make_bar(ts, 51620, 51750, 51600, 51720))
            elif i == 58:
                # Confirmed bullish 15m CHoCH closing above 51800
                c15m.append(_make_bar(ts, 51720, 52020, 51700, 51950))
            elif i == 59:
                c15m.append(_make_bar(ts, 51950, 52000, 51880, 51920))
            else:
                c15m.append(_make_bar(ts, 51850, 51920, 51780, 51860))

        tctx = _bull_trend_ctx(price=51920.0, atr_1h=300.0)
        res = run_smc_engine("BTC", c4h, c1h, c15m, tctx, data_freshness="FRESH")
        self.assertTrue(res["has_setup"], f"SMC failed to detect setup: {res['summary_text']}")
        setup = res["setup"]
        self.assertEqual(setup["strategy"], "SMC")
        self.assertEqual(setup["direction"], "LONG")
        self.assertGreaterEqual(setup["setup_score"], 2)
        self.assertTrue(setup["structural_valid"])

    # 4. Engine 2 (TRAP): Must require confirmed close back inside range
    def test_04_trap_engine_requires_close_back_inside(self):
        base_ts = 1_750_000_000_000
        tctx = _bull_trend_ctx(price=50560.0, atr_1h=300.0)
        whale_bull = {"taker_1h_bias": "BULLISH", "oi_1h_delta_pct": 0.8, "net_bias": "BULLISH"}

        def _build_trap_series(close_back_inside: bool):
            c15m = []
            for i in range(60):
                ts = base_ts + i * TF_MS["15m"]
                if i == 35:
                    c15m.append(_make_bar(ts, 50900, 51200, 50850, 51000))
                elif i == 45:
                    # Confirmed causal swing low at 50000 (k=3 -> confirmed at 48)
                    c15m.append(_make_bar(ts, 50250, 50300, 50000, 50220))
                elif i == 58:
                    if close_back_inside:
                        # Sweeps below 50000 to 49800 AND closes back ABOVE 50000 with strong wick
                        c15m.append(_make_bar(ts, 50150, 50350, 49800, 50300))
                    else:
                        # Wick below 50000 AND closes BELOW 50000 -> NOT a valid trap!
                        c15m.append(_make_bar(ts, 50150, 50200, 49800, 49900))
                elif i == 59:
                    if close_back_inside:
                        c15m.append(_make_bar(ts, 50300, 50620, 50260, 50580))
                    else:
                        c15m.append(_make_bar(ts, 49900, 50050, 49850, 49950))
                else:
                    c15m.append(_make_bar(ts, 50350, 50480, 50250, 50380))

            # 5m candles confirming LTF bullish shift after bar 58
            c5m = []
            start_5m = c15m[58]["t"] - 30 * TF_MS["5m"]
            for i in range(40):
                ts = start_5m + i * TF_MS["5m"]
                if i == 33:
                    # Causal 5m swing high at 50420 (k=2 -> confirmed at 35)
                    c5m.append(_make_bar(ts, 50350, 50420, 50300, 50380))
                elif i == 38:
                    c5m.append(_make_bar(ts, 50390, 50580, 50370, 50560))
                elif i == 39:
                    c5m.append(_make_bar(ts, 50560, 50600, 50500, 50560))
                else:
                    c5m.append(_make_bar(ts, 50320, 50360, 50280, 50330))
            return c15m, c5m

        c15_bad, c5_bad = _build_trap_series(close_back_inside=False)
        res_bad = run_trap_engine("BTC", c15_bad, c5_bad, tctx, whale_bull, "FRESH")
        self.assertFalse(res_bad["has_setup"], "Trap must reject candle that fails to close back inside!")

        c15_ok, c5_ok = _build_trap_series(close_back_inside=True)
        res_ok = run_trap_engine("BTC", c15_ok, c5_ok, tctx, whale_bull, "FRESH")
        self.assertTrue(res_ok["has_setup"], f"Trap failed on valid reclaim: {res_ok['summary_text']}")
        self.assertEqual(res_ok["setup"]["strategy"], "TRAP")
        self.assertGreaterEqual(res_ok["setup"]["setup_score"], 3)

    # 5. Engine 3 (AMD): Strict 3-phase sequence & opposite-boundary sweep invalidation
    def test_05_amd_strict_phases_and_invalidation(self):
        base_ts = 1_750_000_000_000
        tctx = _bull_trend_ctx(price=50220.0, atr_1h=300.0)

        def _build_amd_series(sweep_opposite_before_dist: bool):
            c15m = []
            for i in range(50):
                ts = base_ts + i * TF_MS["15m"]
                if i < 34:
                    # Pre-context establishing ATR ~ 200
                    c15m.append(_make_bar(ts, 50100, 50220, 50000, 50120))
                elif 34 <= i <= 45:
                    # Phase A: Frozen accumulation box [50000 - 50300] with multiple boundary touches
                    if i % 4 == 0:
                        c15m.append(_make_bar(ts, 50120, 50295, 50080, 50150))
                    elif i % 4 == 2:
                        c15m.append(_make_bar(ts, 50150, 50190, 50005, 50130))
                    else:
                        c15m.append(_make_bar(ts, 50130, 50210, 50070, 50120))
                elif i == 46:
                    # Phase B: Bullish Manipulation sweep below 50000 -> 49780, closes inside at 50120
                    c15m.append(_make_bar(ts, 50080, 50150, 49780, 50120))
                elif i == 47:
                    if sweep_opposite_before_dist:
                        # Sweeps opposite boundary 50300 BEFORE distribution confirmation -> INVALID
                        c15m.append(_make_bar(ts, 50120, 50380, 50100, 50200))
                    else:
                        c15m.append(_make_bar(ts, 50120, 50180, 50040, 50060))
                elif i == 48:
                    # Phase C: Distribution displacement break above internal structural swing
                    c15m.append(_make_bar(ts, 50030, 50298, 50020, 50296))
                else:
                    c15m.append(_make_bar(ts, 50290, 50295, 50180, 50220))
            return c15m

        c5m_dummy = [_make_bar(base_ts + i * TF_MS["5m"], 50150, 50200, 50100, 50160) for i in range(40)]

        res_inv = amd_sub_engine.run("BTC", _build_amd_series(True), c5m_dummy, tctx, "FRESH")
        self.assertFalse(res_inv["has_setup"], "AMD must invalidate if opposite boundary swept before distribution!")

        res_ok = amd_sub_engine.run("BTC", _build_amd_series(False), c5m_dummy, tctx, "FRESH")
        self.assertTrue(res_ok["has_setup"], f"AMD failed on valid 3-phase sequence: {res_ok['summary_text']}")
        setup = res_ok["setup"]
        self.assertEqual(setup["strategy"], "AMD")
        self.assertGreaterEqual(setup["setup_score"], 4)
        # Verify exact AMD entry reference = (sweep_low + choch_close) / 2
        self.assertAlmostEqual(setup["entry_price"], (49780.0 + 50296.0) / 2.0, places=2)

    # 6. Engine 4 (FIB): Retracement level alone MUST NOT trigger without rejection & 5m confirmation
    def test_06_fib_requires_impulse_and_pa_confirmation(self):
        base_ts = 1_750_000_000_000
        tctx = _bull_trend_ctx(price=50760.0, atr_1h=300.0)

        def _build_fib_series(with_pa_and_5m_conf: bool):
            c15m = []
            for i in range(60):
                ts = base_ts + i * TF_MS["15m"]
                if i < 36:
                    c15m.append(_make_bar(ts, 50250, 50350, 50150, 50260))
                elif i == 36:
                    # Causal swing low (k=4) at 50000
                    c15m.append(_make_bar(ts, 50200, 50250, 50000, 50220))
                elif 37 <= i <= 45:
                    p = 50220 + (i - 36) * 125.0
                    c15m.append(_make_bar(ts, p - 40, p + 60, p - 60, p + 40))
                elif i == 46:
                    # Causal swing high (k=4 -> confirmed at 50) at 51500 -> leg height = 1500
                    c15m.append(_make_bar(ts, 51300, 51500, 51250, 51420))
                elif 47 <= i <= 56:
                    p = 51400 - (i - 46) * 70.0
                    c15m.append(_make_bar(ts, p + 30, p + 50, p - 50, p - 30))
                elif i == 57:
                    # Retraces into 0.500-0.786 zone [50321 - 50750]
                    if with_pa_and_5m_conf:
                        c15m.append(_make_bar(ts, 50600, 50710, 50520, 50690))  # Bullish rejection wick
                    else:
                        c15m.append(_make_bar(ts, 50620, 50630, 50520, 50540))  # Weak red bar, no rejection
                else:
                    if with_pa_and_5m_conf:
                        c15m.append(_make_bar(ts, 50690, 50780, 50650, 50760))
                    else:
                        c15m.append(_make_bar(ts, 50540, 50560, 50500, 50520))

            c5m = []
            start_5m = c15m[57]["t"] - 25 * TF_MS["5m"]
            for i in range(36):
                ts = start_5m + i * TF_MS["5m"]
                if i == 29:
                    c5m.append(_make_bar(ts, 50620, 50680, 50590, 50650))  # 5m swing high confirmed at 31
                elif i == 34 and with_pa_and_5m_conf:
                    c5m.append(_make_bar(ts, 50660, 50780, 50640, 50760))  # Confirmed 5m shift
                elif i == 35 and with_pa_and_5m_conf:
                    c5m.append(_make_bar(ts, 50760, 50790, 50710, 50760))
                else:
                    c5m.append(_make_bar(ts, 50560, 50600, 50520, 50550))
            return c15m, c5m

        c15_no, c5_no = _build_fib_series(False)
        res_no = run_fib_engine("BTC", c15_no, c5_no, tctx, [], "FRESH")
        self.assertFalse(res_no["has_setup"], "Fib level alone must NEVER trigger a trade!")

        c15_yes, c5_yes = _build_fib_series(True)
        res_yes = run_fib_engine("BTC", c15_yes, c5_yes, tctx, [], "FRESH")
        self.assertTrue(res_yes["has_setup"], f"Fib failed on valid confirmed setup: {res_yes['summary_text']}")
        self.assertEqual(res_yes["setup"]["strategy"], "FIB")
        self.assertGreaterEqual(res_yes["setup"]["setup_score"], 3)

    # 7. Deduplication & non-double-counting merge
    def test_07_deduplication_and_no_double_counting(self):
        now_ms = 1_750_000_000_000
        s_smc = build_setup_signal(
            strategy="SMC", coin="BTC", direction="LONG", entry_price=50000.0, stop_loss=49400.0,
            targets={"structural_liquidity": 51500.0}, setup_score=4, max_score=5, timeframe="15m",
            supporting_evidence=["SMC OB", "Liquidity sweep"], evidence_tags=["SMC_OB", "LIQUIDITY_SWEEP"],
            invalidation_conditions=["SL hit"], anchor_ts=now_ms, signal_timestamp=now_ms, data_freshness="FRESH",
        )
        s_trap = build_setup_signal(
            strategy="TRAP", coin="BTC", direction="LONG", entry_price=50080.0, stop_loss=49420.0,
            targets={"reclaimed_range_opposite": 51400.0}, setup_score=4, max_score=5, timeframe="15m",
            supporting_evidence=["Liquidity sweep", "Orderflow conf"], evidence_tags=["LIQUIDITY_SWEEP", "ORDERFLOW_CONF"],
            invalidation_conditions=["SL hit"], anchor_ts=now_ms + 60_000, signal_timestamp=now_ms + 60_000, data_freshness="FRESH",
        )
        merged = classify_and_merge_setups([s_smc, s_trap])
        self.assertEqual(len(merged), 1, "Same market event must merge into ONE setup!")
        self.assertEqual(merged[0]["classification"], "A+")
        self.assertEqual(sorted(merged[0]["merged_strategies"]), ["SMC", "TRAP"])
        # Shared LIQUIDITY_SWEEP tag must appear only ONCE (no double counting)
        self.assertEqual(merged[0]["evidence_tags"].count("LIQUIDITY_SWEEP"), 1)

    # 8. Invalid stops rejected & 15x liquidation check enforced
    def test_08_invalid_stops_rejected(self):
        paper = PaperTradingEngine()
        now_ms = int(time.time() * 1000)

        # Too tight (< 0.5%)
        s_tight = build_setup_signal(
            strategy="SMC", coin="BTC", direction="LONG", entry_price=50000.0, stop_loss=49900.0,
            targets={}, setup_score=4, max_score=5, timeframe="15m",
            supporting_evidence=["OB"], evidence_tags=["SMC_OB"], invalidation_conditions=[],
            anchor_ts=now_ms, signal_timestamp=now_ms, data_freshness="FRESH",
        )
        self.assertFalse(s_tight["structural_valid"])
        r_tight = paper.validate_and_size_setup(s_tight, _valid_spread(now_ms))
        self.assertFalse(r_tight["approved"])

        # Too wide (> 3.5%)
        s_wide = build_setup_signal(
            strategy="SMC", coin="BTC", direction="LONG", entry_price=50000.0, stop_loss=47800.0,
            targets={}, setup_score=4, max_score=5, timeframe="15m",
            supporting_evidence=["OB"], evidence_tags=["SMC_OB"], invalidation_conditions=[],
            anchor_ts=now_ms, signal_timestamp=now_ms, data_freshness="FRESH",
        )
        self.assertFalse(s_wide["structural_valid"])
        r_wide = paper.validate_and_size_setup(s_wide, _valid_spread(now_ms))
        self.assertFalse(r_wide["approved"])

    # 9. Hard 3% aggregate daily planned risk budget (6 x 0.50% max, 7th blocked)
    def test_09_daily_3pct_aggregate_risk_budget(self):
        paper = PaperTradingEngine()
        now_ms = int(time.time() * 1000)

        # Simulate 6 prior trades today consuming 3.0% planned risk ($30 on $1000)
        paper.state["daily_planned_risk_used_usd"] = 30.0
        s_ok = build_setup_signal(
            strategy="SMC", coin="BTC", direction="LONG", entry_price=50000.0, stop_loss=49300.0,
            targets={"structural_liquidity": 52000.0}, setup_score=4, max_score=5, timeframe="15m",
            supporting_evidence=["OB"], evidence_tags=["SMC_OB"], invalidation_conditions=[],
            anchor_ts=now_ms, signal_timestamp=now_ms, data_freshness="FRESH",
        )
        r_block = paper.validate_and_size_setup(s_ok, _valid_spread(now_ms))
        self.assertFalse(r_block["approved"])
        self.assertIn("DAILY_RISK_BUDGET_EXHAUSTED", r_block["reason"])

        # Reset to 2.5% used -> 6th trade (0.50%) allowed -> total exactly 3.00%
        paper.state["daily_planned_risk_used_usd"] = 25.0
        r_allow = paper.validate_and_size_setup(s_ok, _valid_spread(now_ms))
        self.assertTrue(r_allow["approved"])
        self.assertAlmostEqual(r_allow["projected_daily_risk_pct"], 0.03, places=4)

    # 10. AI Council cannot override risk controls & fails closed on stale data
    def test_10_ai_council_cannot_override_risk_controls(self):
        now_ms = int(time.time() * 1000)
        s = build_setup_signal(
            strategy="SMC", coin="BTC", direction="LONG", entry_price=50000.0, stop_loss=49300.0,
            targets={}, setup_score=4, max_score=5, timeframe="15m",
            supporting_evidence=["OB"], evidence_tags=["SMC_OB"], invalidation_conditions=[],
            anchor_ts=now_ms, signal_timestamp=now_ms, data_freshness="FRESH",
        )
        tctx = _bull_trend_ctx()

        # Stale data -> INSUFFICIENT DATA
        res_stale = asyncio.run(
            review_v62_setup(
                None, s, tctx, {}, {}, _valid_spread(now_ms), {}, [],
                {"approved": True, "risk_pct": 0.005, "risk_usd": 5.0, "projected_daily_risk_pct": 0.005},
                {"fresh": False, "status": "STALE_OR_INCOMPLETE", "issues": ["1m_STALE"]},
            )
        )
        self.assertEqual(res_stale["decision"], "INSUFFICIENT DATA")

        # Failed risk gate -> REJECT
        res_risk = asyncio.run(
            review_v62_setup(
                None, s, tctx, {}, {}, _valid_spread(now_ms), {}, [],
                {"approved": False, "reason": "DAILY_RISK_BUDGET_EXHAUSTED"},
                {"fresh": True, "status": "FRESH", "issues": []},
            )
        )
        self.assertEqual(res_risk["decision"], "REJECT")

    # 11. Full paper lifecycle: Partial fill -> Full fill -> Funding -> +1.5R BE -> Confirmed 1H trail -> Journal
    def test_11_paper_order_lifecycle_costs_funding_1h_trail_and_journal(self):
        paper = PaperTradingEngine()
        now_ms = int(time.time() * 1000)
        tctx = _bull_trend_ctx(price=50200.0, atr_1h=250.0, last_1h_ts=1_750_000_000_000)

        setup = build_setup_signal(
            strategy="TRAP", coin="BTC", direction="LONG", entry_price=50000.0, stop_loss=49500.0,
            targets={"reclaimed_range_opposite": 51200.0}, setup_score=4, max_score=5, timeframe="15m",
            supporting_evidence=["Sweep & Reclaim"], evidence_tags=["LIQUIDITY_SWEEP", "RANGE_RECLAIM"],
            invalidation_conditions=["SL hit"], anchor_ts=now_ms, signal_timestamp=now_ms, data_freshness="FRESH",
        )
        risk = paper.validate_and_size_setup(setup, _valid_spread(now_ms))
        self.assertTrue(risk["approved"])

        ai_ok = {"decision": "APPROVE", "score": 84, "simple_summary": "Clean trap reclaim."}
        order = paper.arm_limit_order(setup, risk, ai_ok, "TRENDING_BULL", "FRESH")
        paper.log_audit(
            setup_id=setup["setup_id"], strategy="TRAP", market_regime="TRENDING_BULL",
            direction="LONG", timeframe="15m", setup_score=4, deterministic_status="PASSED",
            ai_decision="APPROVE", ai_score=84,
        )
        self.assertEqual(len(paper.state["pending_orders"]), 1)

        # Step A: Touch-only 1m candle -> 50% PARTIAL FILL
        bar_touch = [_make_bar(int(order["created_ts"] * 1000) + 1000, 50080, 50100, 50000.0, 50060)]
        ev1 = paper.check_pending_orders(
            prices={"BTC": 50000.0},
            closed_1m_by_coin={"BTC": bar_touch},
            trend_ctx_by_coin={"BTC": tctx},
            freshness_by_coin={"BTC": {"fresh": True}},
        )
        self.assertEqual(ev1[0]["type"], "LIMIT_PARTIAL_FILLED")
        self.assertEqual(len(paper.state["open_trades"]), 1)
        self.assertEqual(len(paper.state["pending_orders"]), 1)

        # Step B: Penetration >= 0.03% (<= 49985) -> Remaining 50% FULL FILL
        bar_pen = [_make_bar(int(order["created_ts"] * 1000) + 61_000, 50040, 50050, 49970.0, 50020)]
        ev2 = paper.check_pending_orders(
            prices={"BTC": 49980.0},
            closed_1m_by_coin={"BTC": bar_pen},
            trend_ctx_by_coin={"BTC": tctx},
            freshness_by_coin={"BTC": {"fresh": True}},
        )
        self.assertEqual(ev2[0]["type"], "LIMIT_FILLED")
        self.assertEqual(len(paper.state["pending_orders"]), 0)
        self.assertEqual(len(paper.state["open_trades"][0]["partial_fills"]), 2)

        # Step C: Accrue 8-hour funding (+9 hours simulated) & hit +1.5R (50750)
        future_ts = time.time() + 9 * 3600
        ev3 = paper.update_positions(
            prices={"BTC": 50800.0},
            trend_ctx_by_coin={"BTC": tctx},
            funding_by_coin={"BTC": 0.00002},
            now_ts=future_ts,
        )
        self.assertTrue(any(e["type"] == "PARTIAL" for e in ev3))
        pos = paper.state["open_trades"][0]
        self.assertTrue(pos["tp1_hit"])
        self.assertAlmostEqual(pos["remaining_pct"], 0.60, places=2)
        self.assertGreater(pos["stop_loss"], pos["entry"])  # Cost-adjusted BE
        self.assertNotEqual(pos["funding_paid"], 0.0)       # Funding accrued

        # Step D: Same 1H timestamp MUST NOT move trailing stop intrabar
        sl_before = pos["stop_loss"]
        paper.update_positions(prices={"BTC": 51100.0}, trend_ctx_by_coin={"BTC": tctx}, now_ts=future_ts + 60)
        self.assertEqual(pos["stop_loss"], sl_before)

        # Step E: New confirmed closed 1H candle updates 2.5x ATR(1H) trail upward
        tctx_next = dict(tctx)
        tctx_next["last_1h_close_ts"] = tctx["last_1h_close_ts"] + TF_MS["1h"]
        tctx_next["last_1h_close"] = 51100.0  # 51100 - 2.5*250 = 50475 > BE
        paper.update_positions(prices={"BTC": 51100.0}, trend_ctx_by_coin={"BTC": tctx_next}, now_ts=future_ts + 3600)
        self.assertAlmostEqual(pos["stop_loss"], 50475.0, places=2)

        # Step F: Stop hit -> trade closes with fees, slippage, funding, MFE/MAE, strategy stats & audit log
        ev_close = paper.update_positions(prices={"BTC": 50400.0}, trend_ctx_by_coin={"BTC": tctx_next}, now_ts=future_ts + 3700)
        self.assertEqual(ev_close[-1]["type"], "CLOSED")
        closed = paper.state["closed_trades"][-1]
        self.assertGreater(closed["fees_paid"], 0.0)
        self.assertGreater(closed["slippage_paid"], 0.0)
        self.assertGreater(closed["mfe_r"], 1.5)
        self.assertGreater(closed["net_r_multiple"], 0.0)
        self.assertEqual(paper.get_strategy_stats()["TRAP"]["trades"], 1)
        self.assertEqual(len(paper.state["audit_log"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
