import json
import re
import aiohttp
from config import GEMINI_API_KEY, GROQ_API_KEY

GEMINI_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-2.5-flash-lite",
]


def _mask_secret(text: str) -> str:
    return re.sub(r"key=[^&'\"\s]+", "key=***HIDDEN***", str(text))


def _extract_json(text: str) -> dict:
    cleaned = re.sub(r"```(?:json)?|```", "", text).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


async def _call_gemini(session: aiohttp.ClientSession, prompt: str) -> str:
    """
    AI Studio keys (AIza...) aur Vertex AI Express keys (AQ....) dono ko
    auto-detect karke sahi endpoint aur working model par call karta hai.
    """
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }

    is_vertex_key = GEMINI_API_KEY.startswith("AQ.")
    endpoints = (
        [
            "https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent",
            "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        ]
        if is_vertex_key
        else [
            "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            "https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent",
        ]
    )

    last_err = "No Gemini model responded"
    for base in endpoints:
        for model in GEMINI_MODELS:
            url = f"{base.format(model=model)}?key={GEMINI_API_KEY}"
            try:
                async with session.post(url, json=payload, timeout=25) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return data["candidates"][0]["content"]["parts"][0]["text"]
                    body = await resp.text()
                    last_err = f"{model} HTTP {resp.status}: {body[:140]}"
                    if resp.status in (401, 403):
                        break  # Is endpoint par auth fail, agla endpoint try karo
            except Exception as e:
                last_err = _mask_secret(e)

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
