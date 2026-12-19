import json
import os
import re
import aiohttp
from config import GEMINI_API_KEY, GROQ_API_KEY

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()

FALLBACK_MODELS = [
    "gemini-flash-latest",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-pro-latest",
]

_cached_working_model = None
_discovered_models = []


def _mask_secret(text: str) -> str:
    s = re.sub(r"key=[^&'\"\s]+", "key=***HIDDEN***", str(text))
    s = re.sub(r"(AIza|AQ\.)[A-Za-z0-9._-]+", "***KEY***", s)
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
        f"1H Futures Taker={wb.get('taker_1h_bias', 'N/A')} ({t1h_pct}% Buy) | "
        f"1H OI Delta={oi_1h}% | 1H Pro Long={pro_1h}% | "
        f"Live Tape={wb.get('tape_bias', 'NEUTRAL')} (Buy ${wb.get('long_usd', 0):,.0f} vs Sell ${wb.get('short_usd', 0):,.0f})"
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
    last_err = "Koi active Gemini model respond nahi kar raha"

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
                    err_txt = f"{model} HTTP {resp.status}: {body[:160]}"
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

    raise RuntimeError(" | ".join(errors) or "GEMINI_API_KEY set nahi hai")


async def review_smc_setup(
    session: aiohttp.ClientSession,
    quant: dict,
    smc: dict,
    tv_data: dict,
    past_lessons: list,
    balance: float,
    streak_ctx: dict = None,
) -> dict:
    """
    Tradeswim v5 Neutral & Skeptical Risk Council (No Yes-Man Bias).
    Audits Virgin OB + 15m CHoCH + 1H Orderflow + Recent Loss Streak before approving.
    """
    setup = smc["setup"]
    ob = setup["ob"]
    streak_ctx = streak_ctx or {"consecutive_losses": 0, "same_side_losses": 0, "recent_win_rate": 0.0}
    c_losses = int(streak_ctx.get("consecutive_losses", 0))
    s_losses = int(streak_ctx.get("same_side_losses", 0))
    lessons_text = "\n".join(f"- {x}" for x in past_lessons[-10:]) if past_lessons else "- Abhi koi purani galti nahi hai."
    whale_str = _format_whale_summary(quant.get("whale_bias"))

    prompt = f"""
Tum Tradeswim v5 (BTC Institutional Risk Officer) ho. Tumhara sabse bada kaam hai CAPITAL BACHANA — har setup ko haan mat bolo, sirf genuine high-probability setups hi APPROVE karo.

PROPOSED SMC + EMA SETUP ({quant['coin']}/USDT):
- Action: {setup['side']} via {setup['entry_mode']}
- Trigger: {setup['trigger_label']}
- Order Block: {ob['tf']} [{ob['low']} - {ob['high']}] | Virgin={ob.get('virgin', True)} | POI={setup['poi_score']}/5 | FVG={ob['has_fvg']} | BOS={ob['has_bos']} | Refined={ob['refined']}
- SL Hunting Confirmed: {setup['sl_hunt']} | Limit: {setup['limit_price']} | Structural SL: {setup['stop_loss']} ({setup['sl_dist_pct']}%) | 2R Gate: {setup['tp_2r']}
- Anti-Squeeze & Spike Shield: {smc.get('shield_reason', 'CLEAR')}
- Live Price: {quant['price']} | 1H EMA({quant['ema_fast_1h_period']}/{quant['ema_slow_1h_period']}): {quant['ema_1h_trend']} | 4H EMA: {quant['ema_4h_trend']}
- RSI(1h): {quant['rsi_1h']} | ADX(1h): {quant['adx_1h']}
- Funding APR: {quant['funding_apr_pct']}% ({quant['funding_signal']}) | Snap OI Change: {quant['oi_change_pct']}%
- 1H Synced Whale & Futures Flow: {whale_str}
- TradingView (1H): {tv_data}
- Current Wallet: ${balance}

ACCOUNT HEAT & LOSS STREAK (CRITICAL):
- Global Consecutive Losses: {c_losses}
- Same-Side ({setup['side']}) Consecutive Losses: {s_losses}
- Closed Win Rate: {streak_ctx.get('recent_win_rate', 0.0)}%

SELF-LEARNING JOURNAL (PURANI GALTIYAN — REPEAT MAT KARNA):
{lessons_text}

STRICT SKEPTICAL AUDIT RULES (ZERO YES-MAN BIAS):
1. Tumhara default bias NEUTRAL hai. Agar setup average ya choppy lag raha hai toh bina hichkichaye "SKIP" do (score 50-72).
2. VETO ("SKIP") turant do agar:
   - 1H Futures Taker Flow clearly setup ke against hai (>55% opposite side) ya TV(1H) rating opposite side strong hai.
   - RSI short mein >50 aur climb kar raha ho, ya long mein <50 aur gir raha ho.
   - ADX(1h) < 16 (dead sideways chop market jisme dono side SL hit hote hain).
   - Yeh setup Self-Learning Journal ki kisi recent galti ko repeat kar raha hai.
3. LOSS-STREAK STRICTNESS: Agar Global Consecutive Losses >= 1 ya Same-Side Losses >= 1 hain, toh sirf A+ textbook setup (POI >= 3 + 1H Futures Taker setup ke favor mein + clean structure) par hi APPROVE (score >= 82) do — warna "SKIP" do.
4. Score 78-92 sirf tab do jab EMA, Virgin OB, 1H Taker Flow, aur RSI sab ek hi kahani bol rahe hon.
5. "simple_summary" ko 2-3 chhoti, ekdum aasaan Romanized Hindi lines mein likho.

Return ONLY valid JSON:
{{
  "decision": "APPROVE" | "SKIP",
  "score": 0-100,
  "simple_summary": "Aasaan bhasha mein 2-3 lines honest reason"
}}
"""
    try:
        res = await ask_ai_json(session, prompt)
        dec = str(res.get("decision", "SKIP")).upper()
        score = int(res.get("score", 60) or 60)
        summary = str(res.get("simple_summary") or setup["trigger_label"])
        return {"decision": dec, "score": score, "simple_summary": summary}
    except Exception as e:
        # Safe fallback: Never auto-approve during an active loss streak when AI is unavailable
        if c_losses == 0 and setup.get("is_a_plus"):
            return {
                "decision": "APPROVE",
                "score": 82,
                "simple_summary": f"A+ Quant SMC approved (0 loss streak). AI busy ({_mask_secret(e)[:35]}).",
            }
        return {
            "decision": "SKIP",
            "score": 0,
            "simple_summary": f"AI unavailable aur loss-streak/non-A+ safety ki wajah se SKIP ({_mask_secret(e)[:35]}).",
        }


async def run_ai_council(
    session: aiohttp.ClientSession,
    quant: dict,
    tv_data: dict,
    past_lessons: list,
    balance: float,
    smc: dict = None,
) -> dict:
    """Manual 'Ask AI Council' on-demand consultant with full v5 EMA + SMC + Shield + 1H Flow."""
    lessons_text = "\n".join(f"- {x}" for x in past_lessons[-8:]) if past_lessons else "- Abhi koi purani galti nahi hai."
    whale_str = _format_whale_summary(quant.get("whale_bias"))
    smc_block = "No SMC data."
    if smc:
        nob = smc.get("nearest_ob")
        ob_txt = f"{nob['tf']} {nob['side']} OB [{nob['low']} - {nob['high']}] (POI {nob['poi']}, Virgin={nob.get('virgin', True)})" if nob else "None"
        smc_block = (
            f"Mode={smc['entry_mode']} | Status={smc['summary_text']} | "
            f"Shield={smc.get('shield_reason', 'CLEAR')} | "
            f"Aligned OBs={smc['aligned_ob_count']} | Nearest OB={ob_txt} | SL Hunt={smc['sl_hunt_seen']}"
        )

    prompt = f"""
Tum Tradeswim v5 ke Elite Quant + SMC AI Council ho (BTC Specialist — Capital Protection First).

LIVE DATA ({quant['coin']}/USDT):
- Live Price: {quant['price']} | ATR(1h): {quant['atr_1h']} | RSI(1h): {quant['rsi_1h']} | ADX(1h): {quant['adx_1h']}
- 1H Proven EMA ({quant['ema_fast_1h_period']}/{quant['ema_slow_1h_period']}): {quant['ema_1h_trend']} | 4H Proven EMA: {quant['ema_4h_trend']} | Alignment: {quant['aligned_bias']}
- SMC Engine Status: {smc_block}
- Funding APR: {quant['funding_apr_pct']}% ({quant['funding_signal']})
- 1H Synced Whale & Futures Flow: {whale_str}
- TradingView (1H): {tv_data} | Wallet: ${balance}

SELF-LEARNING JOURNAL:
{lessons_text}

RULES:
1. Kabhi 1H/4H Proven EMA trend ke against advice mat do. Agar Dual EMA mixed hai ya Anti-Squeeze/Spike Shield blocked hai toh strict SKIP do.
2. Agar Virgin SMC OB + 15m CHoCH + 1H Flow clear hai tabhi Limit Entry + Structural SL plan batao, warna honest WAIT / SKIP do.
3. "simple_summary" ko 2-3 aasaan Romanized Hindi lines mein likho.

Return ONLY valid JSON:
{{
  "decision": "LONG" | "SHORT" | "SKIP",
  "score": 0-100,
  "entry": {quant['price']},
  "stop_loss": 0.0,
  "tp1": 0.0,
  "tp2": 0.0,
  "tp3": 0.0,
  "simple_summary": "Aasaan bhasha mein 2-3 lines reason"
}}
"""
    result = await ask_ai_json(session, prompt)
    result["coin"] = quant["coin"]
    return result


async def generate_postmortem_lesson(session: aiohttp.ClientSession, trade: dict, reason: str) -> str:
    outcome = "WIN" if float(trade.get("realized_pnl", 0)) > 0 else "LOSS"
    prompt = f"""
Yeh Tradeswim v5 crypto paper trade close hua hai — isse ek concrete future trading rule seekho:
Coin: {trade['coin']} | Side: {trade['side']} | Outcome: {outcome}
Mode: {trade.get('entry_mode', 'SMC')} | OB: {trade.get('ob_tf', '1H')} (POI {trade.get('poi_score', 2)}) | SL Hunt: {trade.get('sl_hunt', False)} | Score: {trade['score']}
Entry: {trade['entry']} | Exit: {trade.get('last_exit_price')} | Net PnL: ${trade['realized_pnl']}
Close Reason: {reason}
Original Plan: {trade.get('summary')}

Is trade se 1 sharp, actionable rule (max 24 words, simple Hinglish) JSON mein do jo agle trade mein galti rokne ya winning habit repeat karne mein kaam aaye:
{{"lesson": "..."}}
"""
    try:
        res = await ask_ai_json(session, prompt)
        tag = f"{trade['coin']} {trade['side']} {outcome}"
        return f"[{tag}] {res.get('lesson', 'Trend, 1H flow aur anti-squeeze discipline follow karo.')}"
    except Exception:
        return f"[{trade['coin']}] Trade closed ({reason}), PnL: ${trade['realized_pnl']}"
