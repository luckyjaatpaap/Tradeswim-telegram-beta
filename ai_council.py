import json
import os
import re
import aiohttp
from config import GEMINI_API_KEY, GROQ_API_KEY, AI_MIN_APPROVAL_SCORE

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()

FALLBACK_MODELS = [
    "gemini-flash-latest",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-pro-latest",
]

ALLOWED_DECISIONS = {"APPROVE", "REJECT", "INSUFFICIENT DATA"}

_cached_working_model = None
_discovered_models = []


def _mask_secret(text: str) -> str:
    s = re.sub(r"key=[^&'\"\s]+", "key=***HIDDEN***", str(text))
    s = re.sub(r"(AIza|AQ\.|sk-or-|gsk_)[A-Za-z0-9._-]+", "***KEY***", s)
    return s


def _extract_json(text: str) -> dict:
    cleaned = re.sub(r"```(?:json)?|```", "", text).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def _model_priority(name: str) -> tuple:
    low = name.lower()
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", low)
    ver = float(m.group(1)) if m else 0.0
    is_flash = 1 if "flash" in low else 0
    is_latest = 1 if "latest" in low else 0
    not_lite = 1 if "lite" not in low else 0
    not_preview = 1 if ("preview" not in low and "exp" not in low) else 0
    return (is_flash, ver, not_lite, not_preview, is_latest)


def _format_whale_summary(wb: dict) -> str:
    if not wb:
        return "Unavailable"
    t1h_pct = wb.get("taker_1h_buy_pct")
    oi_1h = wb.get("oi_1h_delta_pct")
    pro_1h = wb.get("top_trader_long_pct")
    return (
        f"Net={wb.get('net_bias', 'NEUTRAL')} | "
        f"1H Futures Taker={wb.get('taker_1h_bias', 'UNAVAILABLE')} ({t1h_pct}% Buy) | "
        f"1H OI Delta={oi_1h}% | 1H Pro Long={pro_1h}% | "
        f"Spot Tape={wb.get('tape_bias', 'NEUTRAL')} (Buy ${wb.get('long_usd', 0):,.0f} vs Sell ${wb.get('short_usd', 0):,.0f})"
    )


async def _discover_models(session: aiohttp.ClientSession) -> list:
    global _discovered_models
    if _discovered_models:
        return _discovered_models

    url = "https://generativelanguage.googleapis.com/v1beta/models"
    headers = {"x-goog-api-key": GEMINI_API_KEY}
    skip_words = (
        "embedding", "tts", "image", "audio", "veo", "imagen",
        "robotics", "aqa", "learnlm", "computer-use", "deep-research",
    )
    try:
        async with session.get(url, headers=headers, timeout=15) as resp:
            if resp.status == 200:
                data = await resp.json()
                valid = []
                for m in data.get("models", []):
                    if "generateContent" not in m.get("supportedGenerationMethods", []):
                        continue
                    short_name = m.get("name", "").replace("models/", "")
                    low = short_name.lower()
                    if "gemini" in low and not any(w in low for w in skip_words):
                        valid.append(short_name)
                if valid:
                    valid.sort(key=_model_priority, reverse=True)
                    _discovered_models = valid[:10]
                    print(f"[Gemini Active Models] {_discovered_models}", flush=True)
                    return _discovered_models
    except Exception as e:
        print(f"[Gemini Discovery Warning] {_mask_secret(e)}", flush=True)
    return []


async def _call_gemini(session: aiohttp.ClientSession, prompt: str) -> str:
    global _cached_working_model

    headers = {
        "x-goog-api-key": GEMINI_API_KEY,
        "Content-Type": "application/json",
    }
    payload_json = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.15,
            "responseMimeType": "application/json",
        },
    }
    payload_plain = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.15},
    }

    candidates = []
    if _cached_working_model:
        candidates.append(_cached_working_model)

    discovered = await _discover_models(session)
    for m in discovered + FALLBACK_MODELS:
        if m not in candidates:
            candidates.append(m)

    first_err = None
    last_err = "No active Gemini model responded"

    for model in candidates:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for payload in (payload_json, payload_plain):
            try:
                async with session.post(url, headers=headers, json=payload, timeout=25) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        _cached_working_model = model
                        return data["candidates"][0]["content"]["parts"][0]["text"]
                    body = await resp.text()
                    err_txt = f"{model} HTTP {resp.status}: {body[:140]}"
                    if not first_err:
                        first_err = err_txt
                    last_err = err_txt
                    if resp.status != 400:
                        break
            except Exception as e:
                last_err = _mask_secret(e)
                break

    _cached_working_model = None
    raise RuntimeError(f"Gemini failed -> {_mask_secret(first_err or last_err)}")


async def _call_openrouter(session: aiohttp.ClientSession, prompt: str) -> str:
    url = "https://openrouter.ai/api/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
    }
    free_models = [
        "meta-llama/llama-3.3-70b-instruct:free",
        "google/gemma-3-27b-it:free",
        "deepseek/deepseek-r1-0528:free",
    ]
    last_err = "OpenRouter failed"
    for model in free_models:
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.15,
        }
        async with session.post(url, headers=headers, json=payload, timeout=25) as resp:
            if resp.status == 200:
                data = await resp.json()
                return data["choices"][0]["message"]["content"]
            last_err = f"{model} HTTP {resp.status}"
    raise RuntimeError(last_err)


async def _call_groq(session: aiohttp.ClientSession, prompt: str) -> str:
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}
    payload = {
        "model": "llama-3.3-70b-versatile",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.15,
        "response_format": {"type": "json_object"},
    }
    async with session.post(url, headers=headers, json=payload, timeout=25) as resp:
        resp.raise_for_status()
        data = await resp.json()
        return data["choices"][0]["message"]["content"]


async def ask_ai_json(session: aiohttp.ClientSession, prompt: str) -> dict:
    errors = []
    if GEMINI_API_KEY:
        try:
            return _extract_json(await _call_gemini(session, prompt))
        except Exception as e:
            errors.append(_mask_secret(e))

    if OPENROUTER_API_KEY:
        try:
            return _extract_json(await _call_openrouter(session, prompt))
        except Exception as e:
            errors.append(_mask_secret(e))

    if GROQ_API_KEY:
        try:
            return _extract_json(await _call_groq(session, prompt))
        except Exception as e:
            errors.append(_mask_secret(e))

    raise RuntimeError(" | ".join(errors) or "AI API key not configured")


def _normalize_decision(raw_dec: str) -> str:
    d = str(raw_dec or "").strip().upper()
    if d == "APPROVE":
        return "APPROVE"
    if d in ("INSUFFICIENT DATA", "INSUFFICIENT_DATA"):
        return "INSUFFICIENT DATA"
    return "REJECT"


async def review_v62_setup(
    session: aiohttp.ClientSession,
    setup: dict,
    trend_ctx: dict,
    whale_bias: dict,
    tv_data: dict,
    spread_info: dict,
    strategy_perf: dict,
    past_lessons: list,
    risk_preview: dict,
    data_freshness: dict,
) -> dict:
    """
    Tradeswim v6.2 Institutional AI Council:
      - Allowed outputs ONLY: APPROVE | REJECT | INSUFFICIENT DATA
      - Strictly READ-ONLY on entry, SL, targets, and position size.
      - Never fabricates missing data; fails closed to INSUFFICIENT DATA if data/API missing.
    """
    # 1. Deterministic Pre-Check: Refuse stale/invalid/contradictory inputs immediately
    if not data_freshness or not data_freshness.get("fresh"):
        issues = ", ".join((data_freshness or {}).get("issues", ["STALE_DATA"]))
        return {
            "decision": "INSUFFICIENT DATA",
            "score": 0,
            "simple_summary": f"Data fresh/complete nahi hai ({issues}). AI Council ne entry block kar di.",
            "risk_flags": ["STALE_OR_INCOMPLETE_DATA"],
        }

    if not setup.get("structural_valid") or not risk_preview.get("approved"):
        return {
            "decision": "REJECT",
            "score": 0,
            "simple_summary": f"Deterministic structural/risk check fail hua: {risk_preview.get('reason', 'Invalid setup')}",
            "risk_flags": ["STRUCTURAL_OR_RISK_REJECT"],
        }

    if not spread_info or not spread_info.get("is_valid"):
        return {
            "decision": "INSUFFICIENT DATA",
            "score": 0,
            "simple_summary": "Live orderbook spread data unavailable hai — trade approve nahi kiya jayega.",
            "risk_flags": ["MISSING_SPREAD"],
        }

    strat_name = setup["strategy"]
    merged_str = "+".join(setup.get("merged_strategies", [strat_name]))
    perf = (strategy_perf or {}).get(strat_name, {"trades": 0, "win_rate": 0.0, "avg_r": 0.0, "net_pnl": 0.0})
    lessons_text = "\n".join(f"- {x}" for x in (past_lessons or [])[-10:]) or "- No prior lessons yet."
    whale_str = _format_whale_summary(whale_bias)
    tv_rating = (tv_data or {}).get("rating", "UNAVAILABLE")

    prompt = f"""
Tum Tradeswim v6.2 (Multi-Strategy BTC/USDT Paper-Trading Risk Council) ho.
Tumhara role STRICTLY READ-ONLY AUDIT hai: tum entry price, stop-loss, ya position size BADAL NAHI SAKTE.
Sirf "APPROVE", "REJECT", ya "INSUFFICIENT DATA" return karo.

PROPOSED DETERMINISTIC SETUP (READ-ONLY LEVELS):
- Setup ID: {setup['setup_id']}
- Strategy Engine(s): {merged_str} | Classification: {setup['classification']} | Score: {setup['setup_score']}/{setup['max_score']}
- Direction: {setup['direction']} | Timeframe: {setup['timeframe']}
- Limit Entry: {setup['entry_price']} | Structural SL: {setup['stop_loss']} ({setup['sl_dist_pct']}% dist)
- Targets: {setup['targets']}
- Supporting Evidence: {setup['supporting_evidence']}
- Invalidation Conditions: {setup['invalidation_conditions']}

MARKET REGIME & COMMON TREND FILTERS (CLOSED CANDLES):
- Market Regime: {trend_ctx['market_regime']} | Volatility Regime: {trend_ctx['vol_regime']}
- 1H EMA (42/419): {trend_ctx['ema_1h_trend']} | 4H EMA (11/102): {trend_ctx['ema_4h_trend']} | Aligned: {trend_ctx['aligned_bias']}
- 1H Close: {trend_ctx['last_1h_close']} vs EMA42: {trend_ctx['ema_1h_fast']} (3-bar Slope: {trend_ctx['ema42_slope_pct']}%)
- ATR(1H): {trend_ctx['atr_1h']} ({trend_ctx['atr_1h_pct']}%) | ADX(1H): {trend_ctx['adx_1h']} | RSI(1H): {trend_ctx['rsi_1h']}
- Bid/Ask Spread: {spread_info['spread_bps']} bps ({spread_info['source']})
- 1H Futures Taker & OI Flow: {whale_str}
- TradingView 1H Rating: {tv_rating}
- Data Freshness Status: {data_freshness['status']}

RISK BUDGET & HISTORICAL PERFORMANCE OF {strat_name}:
- Planned Trade Risk: {risk_preview['risk_pct']*100:.2f}% (${risk_preview['risk_usd']:.2f}) | Daily Risk Used After Trade: {risk_preview['projected_daily_risk_pct']*100:.2f}% / 3.00%
- Strategy Historical Stats ({strat_name}): Trades={perf.get('trades', 0)}, WR={perf.get('win_rate', 0)}%, AvgR={perf.get('avg_r', 0)}, NetPnL=${perf.get('net_pnl', 0)}

LEARNING JOURNAL (DO NOT REPEAT MISTAKES):
{lessons_text}

STRICT GOVERNANCE RULES:
1. Allowed "decision" values ONLY: "APPROVE", "REJECT", "INSUFFICIENT DATA".
2. Return "INSUFFICIENT DATA" (score 0) if required data is contradictory or missing.
3. Return "REJECT" (score < {AI_MIN_APPROVAL_SCORE}) if:
   - 1H Futures Taker Flow strongly opposes setup (>57% opposite side) with opposing OI expansion.
   - Volatility/spread/chop conditions contradict the setup or repeat a recent Learning Journal mistake.
   - Strategy confluence is weak relative to current regime.
4. Return "APPROVE" with score {AI_MIN_APPROVAL_SCORE}-95 ONLY when trend, structure, volatility, orderflow, and journal rules align cleanly.
5. NEVER suggest changing entry, SL, or increasing size to recover losses.
6. Write "simple_summary" in 2-3 clear Hinglish/English lines.

Return ONLY valid JSON:
{{
  "decision": "APPROVE" | "REJECT" | "INSUFFICIENT DATA",
  "score": 0-100,
  "risk_flags": ["optional short tags"],
  "simple_summary": "2-3 concise lines explaining verdict"
}}
"""
    try:
        res = await ask_ai_json(session, prompt)
        dec = _normalize_decision(res.get("decision"))
        score = max(0, min(100, int(res.get("score", 0) or 0)))
        flags = res.get("risk_flags") if isinstance(res.get("risk_flags"), list) else []
        summary = str(res.get("simple_summary") or "AI Council audit completed.")

        # Enforce threshold consistency
        if dec == "APPROVE" and score < AI_MIN_APPROVAL_SCORE:
            dec = "REJECT"
            flags.append("BELOW_MIN_SCORE")

        return {
            "decision": dec,
            "score": score,
            "risk_flags": [str(f) for f in flags[:6]],
            "simple_summary": summary,
        }
    except Exception as e:
        # Fail CLOSED: never auto-approve when AI Council cannot verify
        return {
            "decision": "INSUFFICIENT DATA",
            "score": 0,
            "risk_flags": ["AI_PROVIDER_UNAVAILABLE"],
            "simple_summary": f"AI Council unavailable ({_mask_secret(e)[:55]}) — safety rule ke tahat trade approve nahi hua.",
        }


async def run_ai_council(
    session: aiohttp.ClientSession,
    quant: dict,
    tv_data: dict,
    past_lessons: list,
    balance: float,
    multi_summary: dict = None,
) -> dict:
    """Manual on-demand 'Ask AI Council' panel showing all 4 strategy engines."""
    lessons_text = "\n".join(f"- {x}" for x in (past_lessons or [])[-8:]) or "- No prior lessons yet."
    whale_str = _format_whale_summary(quant.get("whale_bias"))
    ms = multi_summary or {}

    prompt = f"""
Tum Tradeswim v6.2 ke Multi-Strategy AI Consultant ho (SMC + Trap + AMD + Fibonacci | Paper Trading Only).

LIVE DATA ({quant['coin']}/USDT):
- Price: {quant['price']} | ATR(1h): {quant['atr_1h']} | RSI(1h): {quant['rsi_1h']} | ADX(1h): {quant['adx_1h']}
- 1H EMA ({quant['ema_fast_1h_period']}/{quant['ema_slow_1h_period']}): {quant['ema_1h_trend']} | 4H EMA: {quant['ema_4h_trend']} | Bias: {quant['aligned_bias']}
- 4-Engine Summary: {ms}
- 1H Futures & Whale Flow: {whale_str}
- TradingView (1H): {tv_data} | Paper Wallet: ${balance}

LEARNING JOURNAL:
{lessons_text}

RULES:
1. Advisory only — never suggest chasing market price or violating EMA/risk rules.
2. If no engine has a valid confirmed setup, return "SKIP".
3. Write "simple_summary" in 2-3 clear Hinglish/English lines.

Return ONLY valid JSON:
{{
  "decision": "LONG" | "SHORT" | "SKIP",
  "score": 0-100,
  "entry": {quant['price']},
  "stop_loss": 0.0,
  "tp1": 0.0,
  "tp2": 0.0,
  "tp3": 0.0,
  "simple_summary": "2-3 concise lines"
}}
"""
    result = await ask_ai_json(session, prompt)
    result["coin"] = quant["coin"]
    return result


async def generate_postmortem_lesson(session: aiohttp.ClientSession, trade: dict, reason: str) -> str:
    outcome = "WIN" if float(trade.get("realized_pnl", 0)) > 0 else "LOSS"
    strat = trade.get("strategy", "SMC")
    prompt = f"""
Tradeswim v6.2 paper trade closed — extract ONE sharp actionable lesson (max 24 words, simple Hinglish):
Strategy: {strat} ({trade.get('classification', 'STANDARD')}) | Regime: {trade.get('market_regime', 'UNKNOWN')}
Coin: {trade['coin']} | Side: {trade['side']} | Outcome: {outcome} | Net R: {trade.get('net_r_multiple', 0)}R
MFE: {trade.get('mfe_r', 0)}R | MAE: {trade.get('mae_r', 0)}R | Net PnL: ${trade['realized_pnl']}
Close Reason: {reason} | AI Score: {trade.get('ai_score', 0)}

Return ONLY valid JSON:
{{"lesson": "..."}}
"""
    try:
        res = await ask_ai_json(session, prompt)
        return f"[{strat} {trade['side']} {outcome}] {res.get('lesson', 'Discipline aur confirmed structure follow karo.')}"
    except Exception:
        return f"[{trade['coin']} {trade.get('strategy', 'SMC')}] Closed ({reason}), Net PnL: ${trade['realized_pnl']}"
