"""
Tradeswim v7 — Module 1: Market Data Manager
Independently fetches closed 1m, 5m, 15m, and 1H BTC/USDT candles, live bid-ask spread,
perpetual funding rate, and contract specifications.
Strictly prevents unfinished candle leakage and fails closed on stale/missing feeds.
"""
import asyncio
import time
import aiohttp
from v7_scalper.config_v7 import (
    SYMBOL,
    CANDLE_LIMITS,
    CONTRACT_SPECS,
    MARKET_QUALITY_CFG,
    DEFAULT_FUNDING_8H_RATE,
)

TF_MS = {
    "1m": 60_000,
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "1h": 60 * 60_000,
}


def get_closed_candles(candles: list, tf: str, now_ms: int = None) -> list:
    """
    Strictly returns ONLY confirmed closed candles.
    Candle with open timestamp `t` is closed iff `t + tf_ms <= now_ms - 1000`.
    """
    if not candles:
        return []
    tf_ms = TF_MS.get(tf.lower(), 60_000)
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    cutoff = now_ms - 1000
    return [c for c in candles if int(c["t"]) + tf_ms <= cutoff]


def validate_bundle_freshness(
    candles_by_tf: dict,
    spread_info: dict = None,
    now_ms: int = None,
) -> dict:
    """
    Validates bar counts, timestamp freshness, cross-TF price consistency, and live spread.
    Returns closed candles strictly trimmed to confirmed bars.
    """
    if now_ms is None:
        now_ms = int(time.time() * 1000)

    max_stale_ms = int(MARKET_QUALITY_CFG["max_data_stale_sec"]) * 1000
    min_bars = {"1m": 60, "5m": 80, "15m": 70, "1h": 60}
    issues = []
    closed_map = {}

    for tf, req_n in min_bars.items():
        raw = candles_by_tf.get(tf) or []
        closed = get_closed_candles(raw, tf, now_ms)
        closed_map[tf] = closed
        if len(closed) < req_n:
            issues.append(f"{tf}_INSUFFICIENT ({len(closed)}/{req_n})")
            continue
        last_close_ts = int(closed[-1]["t"]) + TF_MS[tf]
        lag_ms = now_ms - last_close_ts
        allowed_lag = TF_MS[tf] + max_stale_ms
        if lag_ms > allowed_lag:
            issues.append(f"{tf}_STALE ({int(lag_ms / 1000)}s)")

    # Cross-timeframe sanity check (1m vs 5m close within 3%)
    if closed_map.get("1m") and closed_map.get("5m"):
        p1 = float(closed_map["1m"][-1]["c"])
        p5 = float(closed_map["5m"][-1]["c"])
        if p1 <= 0 or p5 <= 0 or abs(p1 - p5) / max(p5, 1e-9) > 0.03:
            issues.append("CROSS_TF_PRICE_MISMATCH")

    if spread_info is not None:
        if not spread_info.get("is_valid"):
            issues.append("SPREAD_UNAVAILABLE")
        else:
            age_ms = now_ms - int(spread_info.get("fetched_at_ms", 0))
            if age_ms > max_stale_ms:
                issues.append(f"SPREAD_STALE ({int(age_ms / 1000)}s)")

    fresh = len(issues) == 0
    return {
        "fresh": fresh,
        "status": "FRESH" if fresh else "STALE_OR_INCOMPLETE",
        "issues": issues,
        "closed_candles": closed_map,
        "checked_at_ms": now_ms,
    }


class V7MarketDataManager:
    """Async multi-source perpetual/spot market data fetcher for BTC/USDT."""

    def __init__(self, symbol: str = SYMBOL):
        self.symbol = symbol
        self.okx_inst = "BTC-USDT-SWAP"
        self.gate_pair = "BTC_USDT"
        self._last_funding_8h = DEFAULT_FUNDING_8H_RATE
        self._last_funding_ts = 0.0

    async def fetch_candles(self, session: aiohttp.ClientSession, tf: str, limit: int = None) -> list:
        tf_low = tf.lower()
        lim = int(limit or CANDLE_LIMITS.get(tf_low, 180))

        # 1. Binance USDT-M Perpetual Futures (Primary)
        try:
            url = "https://fapi.binance.com/fapi/v1/klines"
            params = {"symbol": self.symbol, "interval": tf_low, "limit": lim}
            async with session.get(url, params=params, timeout=10) as resp:
                if resp.status == 200:
                    rows = await resp.json()
                    if isinstance(rows, list) and len(rows) >= 20:
                        return [
                            {
                                "t": int(r[0]),
                                "o": float(r[1]),
                                "h": float(r[2]),
                                "l": float(r[3]),
                                "c": float(r[4]),
                                "v": float(r[5]),
                            }
                            for r in rows
                        ]
        except Exception:
            pass

        # 2. Binance Vision Public Spot API (Geo-unrestricted fallback)
        try:
            url = "https://data-api.binance.vision/api/v3/klines"
            params = {"symbol": self.symbol, "interval": tf_low, "limit": lim}
            async with session.get(url, params=params, timeout=10) as resp:
                if resp.status == 200:
                    rows = await resp.json()
                    if isinstance(rows, list) and len(rows) >= 20:
                        return [
                            {
                                "t": int(r[0]),
                                "o": float(r[1]),
                                "h": float(r[2]),
                                "l": float(r[3]),
                                "c": float(r[4]),
                                "v": float(r[5]),
                            }
                            for r in rows
                        ]
        except Exception:
            pass

        # 3. OKX Perpetual Swap fallback
        try:
            okx_bar = {"1m": "1m", "5m": "5m", "15m": "15m", "1h": "1H"}.get(tf_low, "5m")
            url = "https://www.okx.com/api/v5/market/candles"
            params = {"instId": self.okx_inst, "bar": okx_bar, "limit": str(min(lim, 300))}
            async with session.get(url, params=params, timeout=10) as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    rows = payload.get("data") or []
                    if len(rows) >= 20:
                        rows = list(reversed(rows))
                        return [
                            {
                                "t": int(r[0]),
                                "o": float(r[1]),
                                "h": float(r[2]),
                                "l": float(r[3]),
                                "c": float(r[4]),
                                "v": float(r[5]),
                            }
                            for r in rows
                        ]
        except Exception:
            pass

        return []

    async def fetch_orderbook_spread(self, session: aiohttp.ClientSession) -> dict:
        """Fetches live top-of-book bid/ask spread. Fails closed if unavailable (never fabricated)."""
        now_ms = int(time.time() * 1000)
        endpoints = [
            ("BINANCE_FAPI", f"https://fapi.binance.com/fapi/v1/ticker/bookTicker?symbol={self.symbol}"),
            ("BINANCE_VISION", f"https://data-api.binance.vision/api/v3/ticker/bookTicker?symbol={self.symbol}"),
            ("OKX_SWAP", f"https://www.okx.com/api/v5/market/ticker?instId={self.okx_inst}"),
        ]

        for src, url in endpoints:
            try:
                async with session.get(url, timeout=8) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json()
                    if src == "OKX_SWAP":
                        row = (data.get("data") or [{}])[0]
                        bid = float(row.get("bidPx", 0) or 0)
                        ask = float(row.get("askPx", 0) or 0)
                    else:
                        bid = float(data.get("bidPrice", 0) or 0)
                        ask = float(data.get("askPrice", 0) or 0)
                    if bid > 0 and ask >= bid:
                        mid = 0.5 * (bid + ask)
                        bps = ((ask - bid) / mid) * 10_000.0
                        return {
                            "bid": bid,
                            "ask": ask,
                            "mid": mid,
                            "spread_bps": round(bps, 3),
                            "source": src,
                            "fetched_at_ms": now_ms,
                            "is_valid": True,
                        }
            except Exception:
                continue

        return {
            "bid": 0.0,
            "ask": 0.0,
            "mid": 0.0,
            "spread_bps": 999.0,
            "source": "UNAVAILABLE",
            "fetched_at_ms": now_ms,
            "is_valid": False,
        }

    async def fetch_funding_rate_8h(self, session: aiohttp.ClientSession) -> float:
        """Fetches current BTCUSDT perpetual 8-hour funding rate (cached for 5 min)."""
        now = time.time()
        if now - self._last_funding_ts < 300.0:
            return self._last_funding_8h

        for url, parser in (
            (
                f"https://fapi.binance.com/fapi/v1/premiumIndex?symbol={self.symbol}",
                lambda d: float(d.get("lastFundingRate", DEFAULT_FUNDING_8H_RATE)),
            ),
            (
                f"https://www.okx.com/api/v5/public/funding-rate?instId={self.okx_inst}",
                lambda d: float((d.get("data") or [{}])[0].get("fundingRate", DEFAULT_FUNDING_8H_RATE)),
            ),
        ):
            try:
                async with session.get(url, timeout=8) as resp:
                    if resp.status == 200:
                        val = parser(await resp.json())
                        self._last_funding_8h = val
                        self._last_funding_ts = now
                        return val
            except Exception:
                continue

        return self._last_funding_8h

    async def fetch_mtf_bundle(self, session: aiohttp.ClientSession) -> dict:
        """Single synchronized fetch of 1m, 5m, 15m, 1h candles + live spread + funding."""
        c1m, c5m, c15m, c1h, spread, funding_8h = await asyncio.gather(
            self.fetch_candles(session, "1m", CANDLE_LIMITS["1m"]),
            self.fetch_candles(session, "5m", CANDLE_LIMITS["5m"]),
            self.fetch_candles(session, "15m", CANDLE_LIMITS["15m"]),
            self.fetch_candles(session, "1h", CANDLE_LIMITS["1h"]),
            self.fetch_orderbook_spread(session),
            self.fetch_funding_rate_8h(session),
        )
        candles = {"1m": c1m, "5m": c5m, "15m": c15m, "1h": c1h}
        return {"candles": candles, "spread": spread, "funding_8h_rate": funding_8h, "contract_specs": dict(CONTRACT_SPECS), "fetched_at_ms": int(time.time() * 1000)}
