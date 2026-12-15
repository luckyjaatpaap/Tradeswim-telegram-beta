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
                    print(f"[Gemini Active Models] {_discovered_models}")
                    return _discovered_models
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
Tum Tradeswim v3 ke Elite Quant AI Council ho (Trend-Following BTC & ETH Specialist).
Hamari strategy 9.3 saal ke 79,401 EMA backtest par based hai — hum SIRF proven 1h aur 4h macro trend ke saath trade karte hain, kabhi chop ya against-trend nahi.

LIVE PROVEN DATA ({quant['coin']}/USDT):
- Live Price: {quant['price']} | ATR(1h): {quant['atr_1h']} | RSI(1h): {quant['rsi_1h']} | ADX(1h): {quant['adx_1h']}
- 1H Proven EMA ({quant['ema_fast_1h_period']}/{quant['ema_slow_1h_period']}): Fast={quant['ema_fast_1h']} | Slow={quant['ema_slow_1h']} | Trend={quant['ema_1h_trend']} | Fresh Cross={quant['fresh_cross_1h']}
- 4H Proven EMA ({quant['ema_fast_4h_period']}/{quant['ema_slow_4h_period']}): Fast={quant['ema_fast_4h']} | Slow={quant['ema_slow_4h']} | Trend={quant['ema_4h_trend']}
- Dual-Timeframe Alignment: {quant['aligned_bias']} | Regime: {quant['regime']}
- Distance from Fast 1H EMA: {quant['dist_from_fast_pct']}%
- Setup Trigger: {quant['setup_trigger']}
- Liquidity Sweep: {quant['sweep']} | FVG: {quant['fvg']}
- Funding APR: {quant['funding_apr_pct']}% ({quant['funding_signal']}) | OI Change: {quant['oi_change_pct']}%
- Live Whale Orderflow: {quant['whale_bias']}
- TradingView (1h) Consensus: {tv_data}
- BTC Macro Guard: {quant['btc_guard']}
- Current Paper Wallet: ${balance}

PURANI GALTIYON SE SEEKH:
{lessons_text}

STRICT TRADESWIM v3 RULES:
1. Kabhi bhi 1H Proven EMA Trend ({quant['ema_1h_trend']}) ke against trade mat do. Agar trend BULL hai toh sirf LONG ya SKIP; agar BEAR hai toh sirf SHORT ya SKIP.
2. Agar BTC Macro Guard "BLOCK_ETH_LONGS_BTC_BEARISH" hai toh ETH LONG mat do; agar "BLOCK_ETH_SHORTS_BTC_BULLISH" hai toh ETH SHORT mat do.
3. Sirf tab LONG ya SHORT do jab score >= 75 ho (strong 1h/4h alignment ya fresh crossover + healthy whale/momentum confirmation). Warna SKIP do.
4. Trend-Following SL & Targets rakho:
   - Stop-Loss: 1.8x se 2.8x ATR(1h) door (taaki normal 1h noise SL na kaate).
   - TP1: ~1.8x Risk door (30% book + breakeven).
   - TP2: ~3.2x Risk door (35% book).
   - TP3: ~5.0x Risk door (35% runner target).
5. "simple_summary" ko 2-3 chhoti, ekdum aasaan Romanized Hindi lines mein likho.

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
        return f"[{trade['coin']} {trade['side']}] {res.get('lesson', 'Trend ke saath discipline rakho.')}"
    except Exception:
        return f"[{trade['coin']}] Trade closed ({reason}), PnL: ${trade['realized_pnl']}"
