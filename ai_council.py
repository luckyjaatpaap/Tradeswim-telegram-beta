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
    """Latest active Gemini Flash model ko sabse upar sort karta hai."""
    low = name.lower()
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", low)
    ver = float(m.group(1)) if m else 0.0
    is_flash = 1 if "flash" in low else 0
    is_latest = 1 if "latest" in low else 0
    not_lite = 1 if "lite" not in low else 0
    not_preview = 1 if ("preview" not in low and "exp" not in low) else 0
    return (is_flash, ver, not_lite, not_preview, is_latest)


async def _discover_models(session: aiohttp.ClientSession) -> list:
    """Google AI Studio se live active models list nikalta hai (x-goog-api-key header ke saath)."""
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
                    print(f"[Gemini Active Models] {_discovered_models}")
                    return _discovered_models
            else:
                body = await resp.text()
                print(f"[Gemini Discovery HTTP {resp.status}] {body[:150]}")
    except Exception as e:
        print(f"[Gemini Discovery Warning] {_mask_secret(e)}")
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
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    payload_plain = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2},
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
                        print(f"[Gemini OK] Active model: {model}")
                        return data["candidates"][0]["content"]["parts"][0]["text"]
                    body = await resp.text()
                    err_txt = f"{model} HTTP {resp.status}: {body[:160]}"
                    if not first_err:
                        first_err = err_txt
                    last_err = err_txt
                    # Agar 400 nahi hai toh plain retry ka fayda nahi, agle model par jao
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
            "temperature": 0.2,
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
        "temperature": 0.2,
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


async def run_ai_council(
    session: aiohttp.ClientSession,
    quant: dict,
    tv_data: dict,
    past_lessons: list,
    balance: float,
) -> dict:
    lessons_text = "\n".join(past_lessons[-5:]) if past_lessons else "Abhi koi purani galti nahi hai."

    prompt = f"""
Tum ek elite Crypto Trading AI Council ho (4 Experts: Technical Analyst, Liquidity/Funding Expert, Whale Tracker, Risk Manager).
Neeche diye gaye LIVE data ko check karo aur strict JSON return karo.

LIVE MARKET DATA ({quant['coin']}/USDT):
- Price: {quant['price']} | ATR(15m): {quant['atr_15m']} | RSI(15m): {quant['rsi_15m']}
- Regime: {quant['regime']} (ADX: {quant['adx_15m']})
- EMA20(15m): {quant['ema20_15m']} | EMA50(15m): {quant['ema50_15m']} | EMA50(1h): {quant['ema50_1h']}
- Liquidity Sweep: {quant['sweep']} | FVG: {quant['fvg']}
- Funding APR: {quant['funding_apr_pct']}% ({quant['funding_signal']}) | OI Change: {quant['oi_change_pct']}%
- Top Whales Bias: {quant['whale_bias']}
- TradingView Consensus: {tv_data}
- BTC Guard Warning: {quant['btc_guard']}
- Current Paper Balance: ${balance}

PURANI GALTIYON SE SEEKH (Inko repeat mat karna):
{lessons_text}

STRICT RULES:
1. Agar BTC Guard "BLOCK_ALT_LONGS_BTC_BEARISH" hai toh LONG mat do.
2. Sirf tab "LONG" ya "SHORT" do jab score >= 75 ho aur Risk:Reward kam se kam 1:2.5 ho. Warna "SKIP" do.
3. Stop-Loss realistic rakho (1.5x se 2.5x ATR door).
4. "simple_summary" ko 2-3 chhoti, ekdum aasaan Romanized Hindi lines mein likho — koi bhari jargon nahi, taaki naya banda bhi samajh jaye ki trade kyun le rahe hain.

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
    prompt = f"""
Yeh crypto paper trade close ho gaya:
Coin: {trade['coin']} | Side: {trade['side']} | Score: {trade['score']}
Entry: {trade['entry']} | Exit: {trade.get('last_exit_price')} | Net PnL: ${trade['realized_pnl']}
Close Reason: {reason} | Original Plan: {trade.get('summary')}

Is trade se 1 chhota aur practical lesson (max 20 words, simple Hinglish) JSON mein do:
{{"lesson": "..."}}
"""
    try:
        res = await ask_ai_json(session, prompt)
        return f"[{trade['coin']} {trade['side']}] {res.get('lesson', 'Discipline maintain rakho.')}"
    except Exception:
        return f"[{trade['coin']}] Trade closed ({reason}), PnL: ${trade['realized_pnl']}"
