import asyncio
import json
import time
import aiohttp
from datetime import datetime, timezone
from config import WATCHLIST, HL_INFO_URL, DANGER_UTC_WINDOWS

BINANCE_DATA_URL = "https://data-api.binance.vision/api/v3"
BINANCE_FAPI_URL = "https://fapi.binance.com/futures/data"
OKX_API_URL = "https://www.okx.com/api/v5"

INTERVAL_MS = {
    "5m": 5 * 60 * 1000,
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
}

OKX_BAR_MAP = {
    "5m": "5m",
    "15m": "15m",
    "1h": "1H",
    "4h": "4H",
}

WHALE_ORDER_MIN_USD = {
    "BTC": 10000.0,
    "ETH": 8000.0,
    "SOL": 3000.0,
    "BNB": 2500.0,
    "XRP": 2500.0,
}


class MarketDataFeed:
    def __init__(self):
        self.whale_bias_cache = None
        self.last_whale_bias_fetch = 0
        self.funding_cache = {}
        self.last_funding_fetch = 0
        self.prev_oi = {}

        # Hyperliquid rate-limit shield
        self._hl_lock = asyncio.Lock()
        self._last_hl_call = 0.0
        self._min_hl_gap = 0.85

    def is_danger_window(self) -> bool:
        """Feature #5: High-impact US macro/NY open window check."""
        now = datetime.now(timezone.utc)
        now_mins = now.hour * 60 + now.minute
        for sh, sm, eh, em in DANGER_UTC_WINDOWS:
            if (sh * 60 + sm) <= now_mins <= (eh * 60 + em):
                return True
        return False

    async def _post_info(self, session: aiohttp.ClientSession, payload: dict, retries: int = 3):
        """Rate-limit safe Hyperliquid POST call with automatic 429 retry."""
        for attempt in range(retries):
            async with self._hl_lock:
                wait = self._min_hl_gap - (time.time() - self._last_hl_call)
                if wait > 0:
                    await asyncio.sleep(wait)
                self._last_hl_call = time.time()

            async with session.post(HL_INFO_URL, json=payload, timeout=15) as resp:
                if resp.status == 429:
                    await asyncio.sleep(2.5 * (attempt + 1))
                    continue
                resp.raise_for_status()
                return await resp.json()

        raise RuntimeError("Hyperliquid 429 limit hit after retries")

    async def _fetch_binance_snapshot_fallback(self, session: aiohttp.ClientSession) -> dict:
        """Agar Hyperliquid temporarily 429 de, toh Binance Data Vision se live prices."""
        symbols = json.dumps([f"{c}USDT" for c in WATCHLIST], separators=(",", ":"))
        url = f"{BINANCE_DATA_URL}/ticker/24hr"
        async with session.get(url, params={"symbols": symbols}, timeout=15) as resp:
            resp.raise_for_status()
            rows = await resp.json()

        snapshot = {}
        for r in rows:
            coin = r["symbol"].replace("USDT", "")
            if coin not in WATCHLIST:
                continue
            snapshot[coin] = {
                "price": float(r["lastPrice"]),
                "change_24h_pct": round(float(r["priceChangePercent"]), 2),
                "oi_usd": 0.0,
                "oi_change_pct": 0.0,
                "vol_24h_usd": round(float(r["quoteVolume"]), 2),
                "funding_hourly": 0.0,
                "funding_apr_pct": 0.0,
                "cross_funding": {},
                "premium_pct": 0.0,
            }
        return snapshot

    async def fetch_market_snapshot(self, session: aiohttp.ClientSession) -> dict:
        """Live price, OI, volume aur cross-exchange funding (with automatic Binance backup)."""
        try:
            meta_ctx = await self._post_info(session, {"type": "metaAndAssetCtxs"})

            now = time.time()
            if not self.funding_cache or (now - self.last_funding_fetch) > 600:
                try:
                    pred_fund = await self._post_info(session, {"type": "predictedFundings"}, retries=2)
                    fmap = {}
                    for item in pred_fund:
                        coin_name, venues = item[0], item[1]
                        if coin_name in WATCHLIST:
                            fmap[coin_name] = {}
                            for venue_name, venue_data in venues:
                                if venue_data and "fundingRate" in venue_data:
                                    fmap[coin_name][venue_name] = float(venue_data["fundingRate"])
                    self.funding_cache = fmap
                    self.last_funding_fetch = now
                except Exception:
                    pass

            universe = meta_ctx[0]["universe"]
            ctxs = meta_ctx[1]
            snapshot = {}

            for idx, meta in enumerate(universe):
                coin = meta["name"]
                if coin not in WATCHLIST:
                    continue

                ctx = ctxs[idx]
                mark_px = float(ctx["markPx"])
                prev_px = float(ctx["prevDayPx"])
                oi_coins = float(ctx["openInterest"])
                oi_usd = oi_coins * mark_px
                funding_hr = float(ctx["funding"])

                old_oi = self.prev_oi.get(coin, oi_usd)
                oi_change_pct = ((oi_usd - old_oi) / old_oi * 100.0) if old_oi > 0 else 0.0
                self.prev_oi[coin] = oi_usd

                snapshot[coin] = {
                    "price": mark_px,
                    "change_24h_pct": ((mark_px - prev_px) / prev_px * 100.0) if prev_px > 0 else 0.0,
                    "oi_usd": round(oi_usd, 2),
                    "oi_change_pct": round(oi_change_pct, 3),
                    "vol_24h_usd": round(float(ctx["dayNtlVlm"]), 2),
                    "funding_hourly": funding_hr,
                    "funding_apr_pct": round(funding_hr * 24 * 365 * 100, 2),
                    "cross_funding": self.funding_cache.get(coin, {}),
                    "premium_pct": round(float(ctx.get("premium", 0.0)) * 100, 4),
                }
            return snapshot
        except Exception as e:
            print(f"[Hyperliquid Snapshot Fallback -> Binance] {e}")
            return await self._fetch_binance_snapshot_fallback(session)

    async def fetch_candles(
        self, session: aiohttp.ClientSession, coin: str, interval: str = "15m", limit: int = 120
    ) -> list:
        """Primary: Binance Data Vision | Fallback 1: OKX | Fallback 2: Hyperliquid."""
        try:
            url = f"{BINANCE_DATA_URL}/klines"
            params = {"symbol": f"{coin}USDT", "interval": interval, "limit": limit}
            async with session.get(url, params=params, timeout=12) as resp:
                if resp.status == 200:
                    raw = await resp.json()
                    if raw:
                        return [
                            {
                                "t": int(c[0]),
                                "o": float(c[1]),
                                "h": float(c[2]),
                                "l": float(c[3]),
                                "c": float(c[4]),
                                "v": float(c[5]),
                            }
                            for c in raw
                        ]
        except Exception:
            pass

        try:
            params = {
                "instId": f"{coin}-USDT",
                "bar": OKX_BAR_MAP.get(interval, "15m"),
                "limit": str(min(limit, 100)),
            }
            async with session.get(f"{OKX_API_URL}/market/candles", params=params, timeout=12) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    rows = data.get("data", [])
                    if rows:
                        rows.reverse()
                        return [
                            {
                                "t": int(c[0]),
                                "o": float(c[1]),
                                "h": float(c[2]),
                                "l": float(c[3]),
                                "c": float(c[4]),
                                "v": float(c[5]),
                            }
                            for c in rows
                        ]
        except Exception:
            pass

        end_ms = int(time.time() * 1000)
        start_ms = end_ms - (limit * INTERVAL_MS[interval])
        raw = await self._post_info(
            session,
            {
                "type": "candleSnapshot",
                "req": {
                    "coin": coin,
                    "interval": interval,
                    "startTime": start_ms,
                    "endTime": end_ms,
                },
            },
        )
        return [
            {
                "t": int(c["t"]),
                "o": float(c["o"]),
                "h": float(c["h"]),
                "l": float(c["l"]),
                "c": float(c["c"]),
                "v": float(c["v"]),
            }
            for c in raw
        ]

    async def _fetch_top_trader_long_pct(self, session: aiohttp.ClientSession, coin: str):
        """Binance Top 20% Pro Traders Long % (with OKX global fallback)."""
        try:
            url = f"{BINANCE_FAPI_URL}/topLongShortPositionRatio"
            params = {"symbol": f"{coin}USDT", "period": "15m", "limit": 1}
            async with session.get(url, params=params, timeout=8) as resp:
                if resp.status == 200:
                    rows = await resp.json()
                    if rows:
                        return round(float(rows[0]["longAccount"]) * 100.0, 1)
        except Exception:
            pass

        try:
            url = f"{OKX_API_URL}/rubik/stat/contracts/long-short-account-ratio"
            params = {"ccy": coin, "period": "5m"}
            async with session.get(url, params=params, timeout=8) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    rows = data.get("data", [])
                    if rows:
                        ratio = float(rows[0][1])
                        return round((ratio / (1.0 + ratio)) * 100.0, 1)
        except Exception:
            pass

        return None

    async def _fetch_coin_whale_flow(self, session: aiohttp.ClientSession, coin: str) -> dict:
        """Live large whale orders (Binance aggTrades) + Top Pro Trader Long/Short ratio."""
        min_usd = WHALE_ORDER_MIN_USD.get(coin, 3000.0)
        big_buy, big_sell, big_count = 0.0, 0.0, 0
        tot_buy, tot_sell, tot_large = 0.0, 0.0, 0

        try:
            url = f"{BINANCE_DATA_URL}/aggTrades"
            params = {"symbol": f"{coin}USDT", "limit": 1000}
            async with session.get(url, params=params, timeout=10) as resp:
                if resp.status == 200:
                    trades = await resp.json()
                    for t in trades:
                        usd = float(t["p"]) * float(t["q"])
                        is_sell = bool(t["m"])  # m=False -> aggressive buyer, m=True -> aggressive seller
                        if is_sell:
                            tot_sell += usd
                        else:
                            tot_buy += usd

                        if usd >= min_usd:
                            big_count += 1
                            if is_sell:
                                big_sell += usd
                            else:
                                big_buy += usd
                        elif usd >= 1000.0:
                            tot_large += 1
        except Exception as e:
            print(f"[Whale Flow Warning {coin}] {e}")

        # Agar abhi market shaant hai aur kam whale prints hain, toh total aggressive flow dikhao
        if big_count >= 3:
            long_usd, short_usd, count = big_buy, big_sell, big_count
        else:
            long_usd, short_usd, count = tot_buy, tot_sell, max(big_count, tot_large)

        top_long_pct = await self._fetch_top_trader_long_pct(session, coin)

        total = long_usd + short_usd
        flow_ratio = (long_usd / total) if total > 0 else 0.5
        if top_long_pct is not None:
            combined = 0.55 * flow_ratio + 0.45 * (top_long_pct / 100.0)
        else:
            combined = flow_ratio

        if total == 0 and top_long_pct is None:
            net_bias = "NEUTRAL"
        elif combined >= 0.55:
            net_bias = "BULLISH"
        elif combined <= 0.45:
            net_bias = "BEARISH"
        else:
            net_bias = "NEUTRAL"

        return {
            "long_usd": round(long_usd, 0),
            "short_usd": round(short_usd, 0),
            "whale_count": count,
            "top_trader_long_pct": top_long_pct,
            "net_bias": net_bias,
        }

    async def fetch_whale_bias(self, session: aiohttp.ClientSession) -> dict:
        """Fast concurrent Smart Money + Whale Orderflow fetch (45s cache, never caches $0)."""
        now = time.time()
        if self.whale_bias_cache and (now - self.last_whale_bias_fetch) < 45:
            return self.whale_bias_cache

        results = await asyncio.gather(
            *(self._fetch_coin_whale_flow(session, c) for c in WATCHLIST)
        )
        bias = {coin: res for coin, res in zip(WATCHLIST, results)}

        # Sirf tab cache karo jab asli non-zero data mila ho
        if any((d["long_usd"] + d["short_usd"]) > 0 for d in bias.values()):
            self.whale_bias_cache = bias
            self.last_whale_bias_fetch = now

        return bias
