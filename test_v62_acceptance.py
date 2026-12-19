"""
Tradeswim v6.3 (C2 Institutional) — Unit & Integration Acceptance Test Suite
Verifies all 11 core safety, engine, confluence, risk, AI, and Exit B requirements offline.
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
        "advisory_notes": [],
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


class TestTradeswimV63Acceptance(unittest.TestCase):

    # 1. Paper-trading-only hard lock & C2 Exit B parameters
    def test_01_paper_only_and_c2_config_locks(self):
        self.assertTrue(config.PAPER_TRADING_ONLY)
        self.assertFalse(config.LIVE_TRADING_ENABLED)
        self.assertTrue(config.AMD_CONFLUENCE_ONLY)
        self.assertAlmostEqual(config.TP1_R_MULTIPLE, 2.0, places=2)
        self.assertAlmostEqual(config.TP1_CLOSE_PCT, 0.30, places=2)
        engine = PaperTradingEngine()
        self.assertTrue(engine.state["paper_mode"])

    # 2. Unfinished candle filtering & stale data rejection
    def test_02_no_unfinished_candle_and_freshness_guard(self):
        now_ms = 1_750_000_000_000
        tf = "15m"
        step = TF_MS[tf]
        bars = [
            _make_bar(now_ms - 3 * step, 50000, 50100, 49900, 50050),
            _make_bar(now_ms - 2 * step, 50050, 50150, 50000, 50120),
            _make_bar(now_ms - int(0.4 * step), 50120, 50500, 50100, 50480),
        ]
        closed = get_closed_candles(bars, tf, now_ms=now_ms)
        self.assertEqual(len(closed), 2)
        self.assertNotEqual(closed[-1]["c"], 50480.0)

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
        c4h = []
        for i in range(60):
            p = 49000.0 + i * 40.0
            c4h.append(_make_bar(base_ts - (60 - i) * TF_MS["4h"], p, p + 120, p - 120, p + 35))

        c1h = []
        for i in range(80):
            ts = base_ts - (80 - i) * TF_MS["1h"]
            if i < 72:
                p = 50800.0 + (i % 5) * 40.0
                c1h.append(_make_bar(ts, p, p + 110, p - 110, p + 20))
            elif i == 72:
                c1h.append(_make_bar(ts, 51600, 51650, 51450, 51500))
            elif i == 73:
                c1h.append(_make_bar(ts, 51500, 51850, 51490, 51820))
            elif i == 74:
                c1h.append(_make_bar(ts, 51780, 52550, 51760, 52520))
            else:
                c1h.append(_make_bar(ts, 52100, 52250, 51950, 52150))

        ob_born_ts = c1h[74]["t"]
        c15m = []
        for i in range(60):
            ts = ob_born_ts + (i - 40) * TF_MS["15m"]
            if i == 52:
                c15m.append(_make_bar(ts, 51710, 51800, 51680, 51760))
            elif i in (50, 51, 53, 54, 55):
                c15m.append(_make_bar(ts, 51700, 51740, 51660, 51700))
            elif i == 56:
                c15m.append(_make_bar(ts, 51680, 51700, 51550, 51620))
            elif i == 57:
                c15m.append(_make_bar(ts, 51620, 51750, 51600, 51720))
            elif i == 58:
                c15m.append(_make_bar(ts, 51720, 52020, 51700, 51950))
            elif i == 59:
                c15m.append(_make_bar(ts, 51950, 52000, 51880, 51920))
            else:
                c15m.append(_make_bar(ts, 51850, 51920, 51780, 51860))

        tctx = _bull_trend_ctx(price=51920.0, atr_1h=300.0)
        res = run_smc_engine("BTC", c4h, c1h, c15m, tctx, data_freshness="FRESH")
        self.assertTrue(res["has_setup"], f"SMC failed: {res['summary_text']}")
        self.assertEqual(res["setup"]["strategy"], "SMC")
        self.assertGreaterEqual(res["setup"]["setup_score"], 2)

    # 4. Engine 2 (HTF TRAP): Requires 1H major swing sweep + confirmed close inside + 15m CHoCH
    def test_04_htf_trap_engine_requires_1h_sweep_reclaim_and_choch(self):
        base_ts = 1_750_000_000_000
        tctx = _bull_trend_ctx(price=50500.0, atr_1h=300.0)
        whale_bull = {"taker_1h_bias": "BULLISH", "oi_1h_delta_pct": 0.8, "net_bias": "BULLISH"}

        # 50 closed 1H bars with confirmed causal 1H swing low (k=4) at idx 30 (50000.0)
        c1h = []
        for i in range(50):
            ts = base_ts - (50 - i) * TF_MS["1h"]
            if i == 20:
                c1h.append(_make_bar(ts, 51900, 52200, 51800, 52000))
            elif i == 30:
                c1h.append(_make_bar(ts, 50400, 50450, 50000, 50350))
            else:
                c1h.append(_make_bar(ts, 50450, 50650, 50320, 50500))

        c5m_dummy = [_make_bar(base_ts - (40 - i) * TF_MS["5m"], 50400, 50480, 50320, 50450) for i in range(40)]

        def _build_15m(close_back_inside: bool):
            c15m = []
            for i in range(60):
                ts = base_ts - (60 - i) * TF_MS["15m"]
                if i == 51:
                    # Causal 15m swing high (k=2 -> confirmed at 53) at 50420
                    c15m.append(_make_bar(ts, 50340, 50420, 50300, 50360))
                elif i in (49, 50, 52, 53, 54):
                    c15m.append(_make_bar(ts, 50300, 50360, 50250, 50300))
                elif i == 55:
                    if close_back_inside:
                        # Sweeps below 1H support 50000 -> 49850 AND closes back ABOVE 50000
                        c15m.append(_make_bar(ts, 50150, 50350, 49850, 50250))
                    else:
                        # Closes BELOW 50000 -> NOT a valid trap
                        c15m.append(_make_bar(ts, 50150, 50200, 49850, 49920))
                elif i in (56, 57):
                    if close_back_inside:
                        c15m.append(_make_bar(ts, 50250, 50380, 50180, 50300))
                    else:
                        c15m.append(_make_bar(ts, 49920, 50020, 49880, 49960))
                elif i == 58:
                    if close_back_inside:
                        c15m.append(_make_bar(ts, 50300, 50600, 50280, 50550))  # 15m CHoCH
                    else:
                        c15m.append(_make_bar(ts, 49960, 50040, 49900, 49980))
                elif i == 59:
                    if close_back_inside:
                        c15m.append(_make_bar(ts, 50550, 50580, 50400, 50500))
                    else:
                        c15m.append(_make_bar(ts, 49980, 50020, 49920, 49950))
                else:
                    c15m.append(_make_bar(ts, 50320, 50380, 50260, 50330))
            return c15m

        res_bad = run_trap_engine("BTC", c1h, _build_15m(False), c5m_dummy, tctx, whale_bull, "FRESH")
        self.assertFalse(res_bad["has_setup"], "HTF Trap must reject sweeps that fail to close back inside!")

        res_ok = run_trap_engine("BTC", c1h, _build_15m(True), c5m_dummy, tctx, whale_bull, "FRESH")
        self.assertTrue(res_ok["has_setup"], f"HTF Trap failed on valid 1H sweep+CHoCH: {res_ok['summary_text']}")
        self.assertEqual(res_ok["setup"]["strategy"], "TRAP")
        self.assertGreaterEqual(res_ok["setup"]["setup_score"], 3)

    # 5. Engine 3 (AMD): Strict 3-phase sequence, invalidation & Confluence-Only gate
    def test_05_amd_strict_phases_and_confluence_only(self):
        base_ts = 1_750_000_000_000
        tctx = _bull_trend_ctx(price=50200.0, atr_1h=300.0)

        def _build_amd_series(sweep_opposite_before_dist: bool):
            c15m = []
            for i in range(50):
                ts = base_ts + i * TF_MS["15m"]
                if i < 36:
                    c15m.append(_make_bar(ts, 50100, 50220, 50000, 50120))
                elif 36 <= i <= 45:
                    # 10-bar frozen accumulation box [50005 - 50295]
                    if i in (36, 40):
                        c15m.append(_make_bar(ts, 50120, 50295, 50080, 50150))
                    elif i in (38, 42):
                        c15m.append(_make_bar(ts, 50150, 50190, 50005, 50130))
                    else:
                        c15m.append(_make_bar(ts, 50120, 50200, 50080, 50130))
                elif i == 46:
                    # Phase B: Sweep below 50005 -> 49780, close inside at 50120
                    c15m.append(_make_bar(ts, 50080, 50150, 49780, 50120))
                elif i == 47:
                    if sweep_opposite_before_dist:
                        c15m.append(_make_bar(ts, 50120, 50380, 50100, 50200))
                    else:
                        c15m.append(_make_bar(ts, 50120, 50180, 50040, 50060))
                elif i == 48:
                    # Phase C: Distribution displacement break above 50295 without sweeping 50325
                    c15m.append(_make_bar(ts, 50030, 50320, 50020, 50315))
                else:
                    c15m.append(_make_bar(ts, 50315, 50320, 50150, 50200))
            return c15m

        c5m_dummy = [_make_bar(base_ts + i * TF_MS["5m"], 50150, 50200, 50100, 50160) for i in range(40)]

        res_inv = amd_sub_engine.run("BTC", _build_amd_series(True), c5m_dummy, tctx, "FRESH")
        self.assertFalse(res_inv["has_setup"], "AMD must invalidate if opposite boundary swept before distribution!")

        res_ok = amd_sub_engine.run("BTC", _build_amd_series(False), c5m_dummy, tctx, "FRESH")
        self.assertTrue(res_ok["has_setup"], f"AMD failed on valid 3-phase sequence: {res_ok['summary_text']}")
        amd_setup = res_ok["setup"]
        self.assertAlmostEqual(amd_setup["entry_price"], (49780.0 + 50315.0) / 2.0, places=2)

        # In C2 Confluence-Only mode, standalone AMD must NOT generate a trade
        self.assertEqual(classify_and_merge_setups([amd_setup], amd_confluence_only=True), [])

        # When paired with an overlapping SMC setup, AMD must upgrade it to A+
        smc_peer = build_setup_signal(
            strategy="SMC", coin="BTC", direction="LONG", entry_price=50060.0, stop_loss=49550.0,
            targets={}, setup_score=3, max_score=5, timeframe="15m",
            supporting_evidence=["SMC OB"], evidence_tags=["SMC_OB"], invalidation_conditions=[],
            anchor_ts=amd_setup["anchor_ts"], signal_timestamp=amd_setup["signal_timestamp"], data_freshness="FRESH",
        )
        boosted = classify_and_merge_setups([smc_peer, amd_setup], amd_confluence_only=True)
        self.assertEqual(len(boosted), 1)
        self.assertEqual(boosted[0]["classification"], "A+")
        self.assertIn("AMD", boosted[0]["merged_strategies"])

    # 6. Engine 4 (HTF FIB OTE): Requires 1H major impulse + 0.618-0.786 OTE + 15m CHoCH
    def test_06_htf_fib_requires_1h_impulse_ote_and_15m_choch(self):
        base_ts = 1_750_000_000_000
        tctx = _bull_trend_ctx(price=50780.0, atr_1h=300.0)

        # 60 closed 1H bars: causal swing low (k=4) at idx 35 (50000) -> causal swing high at idx 45 (51500)
        c1h = []
        for i in range(60):
            ts = base_ts - (60 - i) * TF_MS["1h"]
            if i < 35:
                c1h.append(_make_bar(ts, 50250, 50350, 50150, 50260))
            elif i == 35:
                c1h.append(_make_bar(ts, 50200, 50250, 50000, 50220))
            elif 36 <= i <= 44:
                p = 50220 + (i - 35) * 130.0
                c1h.append(_make_bar(ts, p - 40, p + 60, p - 60, p + 40))
            elif i == 45:
                c1h.append(_make_bar(ts, 51320, 51500, 51280, 51420))
            else:
                c1h.append(_make_bar(ts, 50700, 50820, 50580, 50680))

        c5m_dummy = [_make_bar(base_ts - (40 - i) * TF_MS["5m"], 50650, 50700, 50600, 50680) for i in range(40)]

        def _build_15m(with_choch_conf: bool):
            c15m = []
            for i in range(60):
                ts = base_ts - (60 - i) * TF_MS["15m"]
                if i == 51:
                    c15m.append(_make_bar(ts, 50600, 50680, 50580, 50630))  # 15m swing high confirmed at 53
                elif i in (49, 50, 52, 53, 54):
                    c15m.append(_make_bar(ts, 50580, 50620, 50540, 50590))
                elif i == 55:
                    # Touches 0.618-0.786 OTE pocket [50321 - 50573] at 50460
                    c15m.append(_make_bar(ts, 50560, 50600, 50460, 50550))
                elif i in (56, 57):
                    c15m.append(_make_bar(ts, 50550, 50640, 50510, 50600))
                elif i == 58:
                    if with_choch_conf:
                        c15m.append(_make_bar(ts, 50600, 50880, 50580, 50820))  # Confirmed 15m CHoCH
                    else:
                        c15m.append(_make_bar(ts, 50600, 50620, 50500, 50520))  # No CHoCH
                elif i == 59:
                    if with_choch_conf:
                        c15m.append(_make_bar(ts, 50820, 50850, 50720, 50780))
                    else:
                        c15m.append(_make_bar(ts, 50520, 50560, 50480, 50500))
                else:
                    c15m.append(_make_bar(ts, 50620, 50660, 50580, 50630))
            return c15m

        res_no = run_fib_engine("BTC", c1h, _build_15m(False), c5m_dummy, tctx, [], "FRESH")
        self.assertFalse(res_no["has_setup"], "Fib OTE level alone must NEVER trigger without 15m CHoCH!")

        res_yes = run_fib_engine("BTC", c1h, _build_15m(True), c5m_dummy, tctx, [], "FRESH")
        self.assertTrue(res_yes["has_setup"], f"HTF Fib failed on valid OTE+CHoCH: {res_yes['summary_text']}")
        self.assertEqual(res_yes["setup"]["strategy"], "FIB")
        self.assertGreaterEqual(res_yes["setup"]["setup_score"], 3)

    # 7. Deduplication & non-double-counting merge
    def test_07_deduplication_and_no_double_counting(self):
        now_ms = 1_750_000_000_000
        s_smc = build_setup_signal(
            strategy="SMC", coin="BTC", direction="LONG", entry_price=50000.0, stop_loss=49400.0,
            targets={"structural_liquidity": 52500.0}, setup_score=4, max_score=5, timeframe="15m",
            supporting_evidence=["SMC OB", "Liquidity sweep"], evidence_tags=["SMC_OB", "LIQUIDITY_SWEEP"],
            invalidation_conditions=["SL hit"], anchor_ts=now_ms, signal_timestamp=now_ms, data_freshness="FRESH",
        )
        s_trap = build_setup_signal(
            strategy="TRAP", coin="BTC", direction="LONG", entry_price=50080.0, stop_loss=49420.0,
            targets={"reclaimed_1h_liquidity": 52400.0}, setup_score=4, max_score=5, timeframe="15m",
            supporting_evidence=["Liquidity sweep", "Orderflow conf"], evidence_tags=["LIQUIDITY_SWEEP", "ORDERFLOW_CONF"],
            invalidation_conditions=["SL hit"], anchor_ts=now_ms + 60_000, signal_timestamp=now_ms + 60_000, data_freshness="FRESH",
        )
        merged = classify_and_merge_setups([s_smc, s_trap])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["classification"], "A+")
        self.assertEqual(sorted(merged[0]["merged_strategies"]), ["SMC", "TRAP"])
        self.assertEqual(merged[0]["evidence_tags"].count("LIQUIDITY_SWEEP"), 1)

    # 8. Invalid stops rejected & 15x liquidation check enforced
    def test_08_invalid_stops_rejected(self):
        paper = PaperTradingEngine()
        now_ms = int(time.time() * 1000)

        s_tight = build_setup_signal(
            strategy="SMC", coin="BTC", direction="LONG", entry_price=50000.0, stop_loss=49900.0,
            targets={}, setup_score=4, max_score=5, timeframe="15m",
            supporting_evidence=["OB"], evidence_tags=["SMC_OB"], invalidation_conditions=[],
            anchor_ts=now_ms, signal_timestamp=now_ms, data_freshness="FRESH",
        )
        self.assertFalse(s_tight["structural_valid"])
        self.assertFalse(paper.validate_and_size_setup(s_tight, _valid_spread(now_ms))["approved"])

        s_wide = build_setup_signal(
            strategy="SMC", coin="BTC", direction="LONG", entry_price=50000.0, stop_loss=47800.0,
            targets={}, setup_score=4, max_score=5, timeframe="15m",
            supporting_evidence=["OB"], evidence_tags=["SMC_OB"], invalidation_conditions=[],
            anchor_ts=now_ms, signal_timestamp=now_ms, data_freshness="FRESH",
        )
        self.assertFalse(s_wide["structural_valid"])
        self.assertFalse(paper.validate_and_size_setup(s_wide, _valid_spread(now_ms))["approved"])

    # 9. Hard 3% aggregate daily planned risk budget
    def test_09_daily_3pct_aggregate_risk_budget(self):
        paper = PaperTradingEngine()
        now_ms = int(time.time() * 1000)

        paper.state["daily_planned_risk_used_usd"] = 30.0
        s_ok = build_setup_signal(
            strategy="SMC", coin="BTC", direction="LONG", entry_price=50000.0, stop_loss=49300.0,
            targets={"structural_liquidity": 53000.0}, setup_score=4, max_score=5, timeframe="15m",
            supporting_evidence=["OB"], evidence_tags=["SMC_OB"], invalidation_conditions=[],
            anchor_ts=now_ms, signal_timestamp=now_ms, data_freshness="FRESH",
        )
        r_block = paper.validate_and_size_setup(s_ok, _valid_spread(now_ms))
        self.assertFalse(r_block["approved"])
        self.assertIn("DAILY_RISK_BUDGET_EXHAUSTED", r_block["reason"])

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

        res_stale = asyncio.run(
            review_v62_setup(
                None, s, tctx, {}, {}, _valid_spread(now_ms), {}, [],
                {"approved": True, "risk_pct": 0.005, "risk_usd": 5.0, "projected_daily_risk_pct": 0.005},
                {"fresh": False, "status": "STALE_OR_INCOMPLETE", "issues": ["1m_STALE"]},
            )
        )
        self.assertEqual(res_stale["decision"], "INSUFFICIENT DATA")

        res_risk = asyncio.run(
            review_v62_setup(
                None, s, tctx, {}, {}, _valid_spread(now_ms), {}, [],
                {"approved": False, "reason": "DAILY_RISK_BUDGET_EXHAUSTED"},
                {"fresh": True, "status": "FRESH", "issues": []},
            )
        )
        self.assertEqual(res_risk["decision"], "REJECT")

    # 11. Full Exit B lifecycle: Partial fill -> Full fill -> Funding -> +2.0R (30%+BE) -> 1H Trail -> Journal
    def test_11_paper_order_lifecycle_exit_b_funding_1h_trail_and_journal(self):
        paper = PaperTradingEngine()
        now_ms = int(time.time() * 1000)
        tctx = _bull_trend_ctx(price=50200.0, atr_1h=250.0, last_1h_ts=1_750_000_000_000)

        setup = build_setup_signal(
            strategy="TRAP", coin="BTC", direction="LONG", entry_price=50000.0, stop_loss=49500.0,
            targets={"reclaimed_1h_liquidity": 52500.0}, setup_score=4, max_score=5, timeframe="15m",
            supporting_evidence=["1H Sweep & Reclaim"], evidence_tags=["LIQUIDITY_SWEEP", "HTF_RANGE_RECLAIM"],
            invalidation_conditions=["SL hit"], anchor_ts=now_ms, signal_timestamp=now_ms, data_freshness="FRESH",
        )
        risk = paper.validate_and_size_setup(setup, _valid_spread(now_ms))
        self.assertTrue(risk["approved"])

        ai_ok = {"decision": "APPROVE", "score": 84, "simple_summary": "Clean 1H trap reclaim."}
        order = paper.arm_limit_order(setup, risk, ai_ok, "TRENDING_BULL", "FRESH")
        paper.log_audit(
            setup_id=setup["setup_id"], strategy="TRAP", market_regime="TRENDING_BULL",
            direction="LONG", timeframe="15m", setup_score=4, deterministic_status="PASSED",
            ai_decision="APPROVE", ai_score=84,
        )

        # Step A: Touch-only 1m candle -> 50% PARTIAL FILL
        bar_touch = [_make_bar(int(order["created_ts"] * 1000) + 1000, 50080, 50100, 50000.0, 50060)]
        ev1 = paper.check_pending_orders(
            prices={"BTC": 50000.0},
            closed_1m_by_coin={"BTC": bar_touch},
            trend_ctx_by_coin={"BTC": tctx},
            freshness_by_coin={"BTC": {"fresh": True}},
        )
        self.assertEqual(ev1[0]["type"], "LIMIT_PARTIAL_FILLED")

        # Step B: Penetration >= 0.03% -> Remaining 50% FULL FILL
        bar_pen = [_make_bar(int(order["created_ts"] * 1000) + 61_000, 50040, 50050, 49970.0, 50020)]
        ev2 = paper.check_pending_orders(
            prices={"BTC": 49980.0},
            closed_1m_by_coin={"BTC": bar_pen},
            trend_ctx_by_coin={"BTC": tctx},
            freshness_by_coin={"BTC": {"fresh": True}},
        )
        self.assertEqual(ev2[0]["type"], "LIMIT_FILLED")
        self.assertEqual(len(paper.state["pending_orders"]), 0)

        # Step C: Accrue 8h funding & hit Exit B +2.0R (51000) -> 30% booked, 70% runner, Cost-Adj BE
        future_ts = time.time() + 9 * 3600
        ev3 = paper.update_positions(
            prices={"BTC": 51050.0},
            trend_ctx_by_coin={"BTC": tctx},
            funding_by_coin={"BTC": 0.00002},
            now_ts=future_ts,
        )
        self.assertTrue(any(e["type"] == "PARTIAL" for e in ev3))
        pos = paper.state["open_trades"][0]
        self.assertTrue(pos["tp1_hit"])
        self.assertAlmostEqual(pos["remaining_pct"], 0.70, places=2)
        self.assertGreater(pos["stop_loss"], pos["entry"])
        self.assertNotEqual(pos["funding_paid"], 0.0)

        # Step D: Same 1H timestamp MUST NOT move trailing stop intrabar
        sl_before = pos["stop_loss"]
        paper.update_positions(prices={"BTC": 51400.0}, trend_ctx_by_coin={"BTC": tctx}, now_ts=future_ts + 60)
        self.assertEqual(pos["stop_loss"], sl_before)

        # Step E: New confirmed closed 1H candle updates 2.5x ATR(1H) trail upward
        tctx_next = dict(tctx)
        tctx_next["last_1h_close_ts"] = tctx["last_1h_close_ts"] + TF_MS["1h"]
        tctx_next["last_1h_close"] = 51400.0  # 51400 - 2.5*250 = 50775 > BE
        paper.update_positions(prices={"BTC": 51400.0}, trend_ctx_by_coin={"BTC": tctx_next}, now_ts=future_ts + 3600)
        self.assertAlmostEqual(pos["stop_loss"], 50775.0, places=2)

        # Step F: Trailing stop hit -> closes with fees, slippage, funding, MFE >= 2R, Net R > 0
        ev_close = paper.update_positions(prices={"BTC": 50700.0}, trend_ctx_by_coin={"BTC": tctx_next}, now_ts=future_ts + 3700)
        self.assertEqual(ev_close[-1]["type"], "CLOSED")
        closed = paper.state["closed_trades"][-1]
        self.assertGreater(closed["fees_paid"], 0.0)
        self.assertGreater(closed["slippage_paid"], 0.0)
        self.assertGreaterEqual(closed["mfe_r"], 2.0)
        self.assertGreater(closed["net_r_multiple"], 0.0)
        self.assertEqual(paper.get_strategy_stats()["TRAP"]["trades"], 1)
        self.assertEqual(len(paper.state["audit_log"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
