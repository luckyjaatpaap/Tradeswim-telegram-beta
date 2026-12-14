import json
import re
import aiohttp
from config import GEMINI_API_KEY, GROQ_API_KEY

FALLBACK_MODELS = [
    "gemini-3-flash-preview",
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-2.0-flash",
]

_cached_working_model = None
_discovered_models = []


def _mask_secret(text: str) -> str:
    return re.sub(r"key=[^&'\"\s]+", "key=***HIDDEN***", str(text))


def _extract_json(text: str) -> dict:
    cleaned = re.sub(r"```(?:json)?|```", "", text).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def _model_priority(name: str) -> tuple:
    """Latest active Gemini Flash model ko sabse upar rakhta hai."""
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", name)
    ver = float(m.group(1)) if m else 0.0
    is_flash = 1 if "flash" in name else 0
    not_lite = 1 if "lite" not in name else 0
    not_exp = 1 if "exp" not in name else 0
    return (is_flash, ver, not_lite, not_exp)


async def _discover_models(session: aiohttp.ClientSession) -> list:
    """Google API se live check karta hai ki is key par kaunse models active hain."""
    global _discovered_models
    if _discovered_models:
        return _discovered_models

    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
    skip_words = ("embedding", "tts", "image", "audio", "veo", "imagen", "robotics", "aqa", "learnlm")
    try:
        async with session.get(url, timeout=15) as resp:
            if resp.status == 200:
                data = await resp.json()
                valid = []
                for m in data.get("models", []):
                    methods = m.get("supportedGenerationMethods", [])
                    if "generateContent" not in methods:
                        continue
                    short_name = m.get("name", "").replace("models/", "")
                    low = short_name.lower()
                    if "gemini" not in low or any(w in low for w in skip_words):
                        continue
                    valid.append(short_name)

                if valid:
                    valid.sort(key=_model_priority, reverse=True)
                    _discovered_models = valid[:8]
                    print(f"[Gemini Auto-Discovered Models] {_discovered_models}")
                    return _discovered_models
    except Exception as e:
        print(f"[Gemini Discovery Warning] {_mask_secret(e)}")

    return FALLBACK_MODELS


async def _call_gemini(session: aiohttp.ClientSession, prompt: str) -> str:
    global _cached_working_model

    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }

    candidates = []
    if _cached_working_model:
        candidates.append(_cached_working_model)

    discovered = await _discover_models(session)
    for m in discovered + FALLBACK_MODELS:
        if m not in candidates:
            candidates.append(m)

    base = (
        "https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent"
        if GEMINI_API_KEY.startswith("AQ.")
        else "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    )

    last_err = "Koi active Gemini model nahi mila"
    for model in candidates:
        url = f"{base.format(model=model)}?key={GEMINI_API_KEY}"
        try:
            async with session.post(url, json=payload, timeout=25) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    _cached_working_model = model
                    return data["candidates"][0]["content"]["parts"][0]["text"]
                body = await resp.text()
                last_err = f"{model} HTTP {resp.status}: {body[:140]}"
                if resp.status in (401, 403):
                    break
        except Exception as e:
            last_err = _mask_secret(e)

    _cached_working_model = None
    raise RuntimeError(f"Gemini failed -> {_mask_secret(last_err)}")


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
