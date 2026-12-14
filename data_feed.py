import asyncio
import gc
import json
import time
import aiohttp
from datetime import datetime, timezone
from config import WATCHLIST, HL_INFO_URL, HL_LEADERBOARD_URL, DANGER_UTC_WINDOWS

BINANCE_DATA_URL = "https://data-api.binance.vision/api/v3"
OKX_CANDLE_URL = "https://www.okx.com/api/v5/market/candles"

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


class MarketDataFeed:
    def __init__(self):
        self.top_whales = []
        self.last_whale_refresh = 0
        self.whale_bias_cache = None
        self.last_whale_bias_fetch = 0
        self.funding_cache = {}
        self.last_funding_fetch = 0
        self.prev_oi = {}

        # Hyperliquid rate-limit shield (calls ko smooth space karta hai)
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

            # Cross-exchange funding har 10 min mein sirf 1 baar refresh karo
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
        """
        Primary: Binance Data Vision (zero geo-block, high limit, TradingView exact match).
        Fallback 1: OKX Public API | Fallback 2: Hyperliquid.
        """
        # 1. Binance Data Vision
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

        # 2. OKX Fallback
        try:
            params = {
                "instId": f"{coin}-USDT",
                "bar": OKX_BAR_MAP.get(interval, "15m"),
                "limit": str(min(limit, 100)),
            }
            async with session.get(OKX_CANDLE_URL, params=params, timeout=12) as resp:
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

        # 3. Hyperliquid Fallback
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

    async def refresh_top_whales(self, session: aiohttp.ClientSession, top_n: int = 6):
        """24 ghante mein sirf 1 baar top profitable wallets nikalta hai."""
        now = time.time()
        if self.top_whales and (now - self.last_whale_refresh) < 86400:
            return

        try:
            async with session.get(HL_LEADERBOARD_URL, timeout=30) as resp:
                if resp.status != 200:
                    return
                data = await resp.json()

            rows = data.get("leaderboardRows", [])
            scored = []
            for r in rows:
                acct_val = float(r.get("accountValue", 0) or 0)
                if acct_val < 500_000:
                    continue
                month_pnl = 0.0
                for window_name, stats in r.get("windowPerformances", []):
                    if window_name == "month":
                        month_pnl = float(stats.get("pnl", 0) or 0)
                        break
                if month_pnl > 100_000:
                    scored.append((month_pnl, r["ethAddress"]))

            scored.sort(reverse=True, key=lambda x: x[0])
            self.top_whales = [addr for _, addr in scored[:top_n]]
            self.last_whale_refresh = now

            del data, rows, scored
            gc.collect()
        except Exception as e:
            print(f"[Whale Refresh Warning] {e}")

    async def fetch_whale_bias(self, session: aiohttp.ClientSession) -> dict:
        """Top 6 whales ki live positions — har 30 minute mein cached update (zero 429 spam)."""
        now = time.time()
        if self.whale_bias_cache and (now - self.last_whale_bias_fetch) < 1800:
            return self.whale_bias_cache

        await self.refresh_top_whales(session, top_n=6)
        bias = {c: {"long_usd": 0.0, "short_usd": 0.0, "whale_count": 0} for c in WATCHLIST}

        for addr in self.top_whales:
            try:
                state = await self._post_info(
                    session, {"type": "clearinghouseState", "user": addr}, retries=2
                )
                for ap in state.get("assetPositions", []):
                    pos = ap.get("position", {})
                    coin = pos.get("coin")
                    if coin not in bias:
                        continue
                    szi = float(pos.get("szi", 0) or 0)
                    pos_val = abs(float(pos.get("positionValue", 0) or 0))
                    if pos_val < 50_000:
                        continue
                    bias[coin]["whale_count"] += 1
                    if szi > 0:
                        bias[coin]["long_usd"] += pos_val
                    elif szi < 0:
                        bias[coin]["short_usd"] += pos_val
            except Exception:
                continue

        for coin, d in bias.items():
            total = d["long_usd"] + d["short_usd"]
            d["long_usd"] = round(d["long_usd"], 0)
            d["short_usd"] = round(d["short_usd"], 0)
            if total > 0:
                d["net_bias"] = (
                    "BULLISH" if d["long_usd"] > d["short_usd"] * 1.3
                    else "BEARISH" if d["short_usd"] > d["long_usd"] * 1.3
                    else "NEUTRAL"
                )
            else:
                d["net_bias"] = "NEUTRAL"

        self.whale_bias_cache = bias
        self.last_whale_bias_fetch = now
        return bias
