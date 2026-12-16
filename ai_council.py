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


async def review_smc_setup(
    session: aiohttp.ClientSession,
    quant: dict,
    smc: dict,
    tv_data: dict,
    past_lessons: list,
    balance: float,
) -> dict:
    """
    Tradeswim v4 SMC Sniper Council:
    Validates a math-proven SMC Limit Setup (Limit Price & 0.6x ATR SL are locked by SMC Engine).
    AI scores confluence (0-100), approves/vetoes obvious traps, and writes simple Hinglish summary.
    """
    setup = smc["setup"]
    ob = setup["ob"]
    lessons_text = "\n".join(past_lessons[-5:]) if past_lessons else "Abhi koi purani galti nahi hai."

    prompt = f"""
Tum Tradeswim v4 (Proven EMA + SMC Sniper) ke Elite Risk & Confluence Council ho.
Hamara SMC Engine 9.3 saal ke backtest par proven exact Limit Entry & Structural SL calculate kar chuka hai. Tumhara kaam hai confluence check karke APPROVE ya SKIP dena.

PROVEN SMC + EMA SETUP ({quant['coin']}/USDT):
- Proposed Action: {setup['side']} via {setup['entry_mode']}
- Trigger: {setup['trigger_label']}
- Order Block Zone: {ob['tf']} [{ob['low']} - {ob['high']}] | POI Score: {setup['poi_score']}/5 | FVG={ob['has_fvg']} | BOS={ob['has_bos']} | Refined={ob['refined']}
- SL Hunting Confirmed: {setup['sl_hunt']} | A+ Tier: {setup['is_a_plus']}
- Exact Limit Entry: {setup['limit_price']} | Structural SL (0.6x ATR1H): {setup['stop_loss']} ({setup['sl_dist_pct']}% risk dist)
- 2R Runner Milestone: {setup['tp_2r']} | Exit Style: {setup['exit_mode']}
- Live Price: {quant['price']} | 1H EMA({quant['ema_fast_1h_period']}/{quant['ema_slow_1h_period']}): {quant['ema_1h_trend']} | 4H EMA: {quant['ema_4h_trend']}
- RSI(1h): {quant['rsi_1h']} | ADX(1h): {quant['adx_1h']}
- Funding APR: {quant['funding_apr_pct']}% ({quant['funding_signal']}) | OI Change: {quant['oi_change_pct']}%
- Live Whale Orderflow: {quant['whale_bias']}
- TradingView (1H): {tv_data}
- BTC Macro Guard: {quant['btc_guard']}
- Current Wallet: ${balance}

PURANI GALTIYON SE SEEKH:
{lessons_text}

STRICT APPROVAL RULES:
1. Kyunki Dual EMA + Valid OB + SMC rules pehle se pass ho chuke hain, default bias APPROVE rakho (score 75-92) jab tak koi extreme red flag na ho (jaise Funding extreme against ho ya BTC Macro Guard block kar raha ho).
2. Agar A+ setup hai (POI >= 3 ya SL Hunt confirmed + whales aligned), toh score 85-95 do.
3. Agar clear trap dikhe (jaise Funding extreme overheated same side + heavy opposite whale dumping), toh decision "SKIP" aur score < 70 do.
4. "simple_summary" ko 2-3 chhoti, ekdum aasaan Romanized Hindi lines mein likho.

Return ONLY valid JSON:
{{
  "decision": "APPROVE" | "SKIP",
  "score": 0-100,
  "simple_summary": "Aasaan bhasha mein 2-3 lines reason"
}}
"""
    try:
        res = await ask_ai_json(session, prompt)
        dec = str(res.get("decision", "APPROVE")).upper()
        score = int(res.get("score", 80) or 80)
        summary = str(res.get("simple_summary") or setup["trigger_label"])
        return {"decision": dec, "score": score, "simple_summary": summary}
    except Exception as e:
        # Fallback: Proven quantitative SMC setup ko API 429 ki wajah se miss mat hone do
        fallback_score = 86 if setup["is_a_plus"] else 78
        return {
            "decision": "APPROVE",
            "score": fallback_score,
            "simple_summary": f"Quant SMC Engine approved ({setup['trigger_label']}). AI busy tha ({_mask_secret(e)[:40]}).",
        }


async def run_ai_council(
    session: aiohttp.ClientSession,
    quant: dict,
    tv_data: dict,
    past_lessons: list,
    balance: float,
    smc: dict = None,
) -> dict:
    """Manual 'Ask AI Council' on-demand consultant showing full EMA + SMC perspective."""
    lessons_text = "\n".join(past_lessons[-5:]) if past_lessons else "Abhi koi purani galti nahi hai."
    smc_block = "No SMC data."
    if smc:
        nob = smc.get("nearest_ob")
        ob_txt = f"{nob['tf']} {nob['side']} OB [{nob['low']} - {nob['high']}] (POI {nob['poi']})" if nob else "None"
        smc_block = (
            f"Mode={smc['entry_mode']} | Status={smc['summary_text']} | "
            f"Aligned OBs={smc['aligned_ob_count']} | Nearest OB={ob_txt} | SL Hunt={smc['sl_hunt_seen']}"
        )

    prompt = f"""
Tum Tradeswim v4 ke Elite Quant + SMC AI Council ho (BTC & ETH Swing Specialist).

LIVE DATA ({quant['coin']}/USDT):
- Live Price: {quant['price']} | ATR(1h): {quant['atr_1h']} | RSI(1h): {quant['rsi_1h']} | ADX(1h): {quant['adx_1h']}
- 1H Proven EMA ({quant['ema_fast_1h_period']}/{quant['ema_slow_1h_period']}): {quant['ema_1h_trend']} | 4H Proven EMA: {quant['ema_4h_trend']} | Alignment: {quant['aligned_bias']}
- SMC Engine Status: {smc_block}
- Funding APR: {quant['funding_apr_pct']}% ({quant['funding_signal']}) | Whale Flow: {quant['whale_bias']}
- TradingView (1H): {tv_data} | BTC Macro Guard: {quant['btc_guard']} | Wallet: ${balance}

PURANI SEEKH:
{lessons_text}

RULES:
1. Kabhi 1H/4H Proven EMA trend ke against advice mat do. Agar Dual EMA mixed hai toh SKIP do.
2. Agar SMC OB/CHoCH setup clear hai toh Limit Entry + Structural SL + 2R Runner plan batao, warna WAIT / SKIP do.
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
    prompt = f"""
Yeh Tradeswim v4 crypto paper trade close ho gaya:
Coin: {trade['coin']} | Side: {trade['side']} | Mode: {trade.get('entry_mode', 'EMA')} | Score: {trade['score']}
Entry: {trade['entry']} | Exit: {trade.get('last_exit_price')} | Net PnL: ${trade['realized_pnl']}
Close Reason: {reason} | Original Plan: {trade.get('summary')}

Is trade se 1 chhota aur practical lesson (max 20 words, simple Hinglish) JSON mein do:
{{"lesson": "..."}}
"""
    try:
        res = await ask_ai_json(session, prompt)
        return f"[{trade['coin']} {trade['side']}] {res.get('lesson', 'Trend aur SMC discipline rakho.')}"
    except Exception:
        return f"[{trade['coin']}] Trade closed ({reason}), PnL: ${trade['realized_pnl']}"
