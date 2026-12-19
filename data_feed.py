import asyncio
import json
import time
import aiohttp
from datetime import datetime, timezone
from config import (
    WATCHLIST,
    HL_INFO_URL,
    DANGER_UTC_WINDOWS,
    TREND_TF,
    PRIMARY_TF,
    LTF_TF,
    M5_TF,
    M1_TF,
    TREND_CANDLE_LIMIT,
    PRIMARY_CANDLE_LIMIT,
    LTF_CANDLE_LIMIT,
    M5_CANDLE_LIMIT,
    M1_CANDLE_LIMIT,
)

BINANCE_DATA_URL = "https://data-api.binance.vision/api/v3"
OKX_API_URL = "https://www.okx.com/api/v5"
GATE_API_URL = "https://api.gateio.ws/api/v4"

INTERVAL_MS = {
    "1m": 60 * 1000,
    "5m": 5 * 60 * 1000,
    "15m": 15 * 60 * 1000,
    "30m": 30 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
}

OKX_BAR_MAP = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1H",
    "4h": "4H",
    "1d": "1D",
}

WHALE_ORDER_MIN_USD = {
    "BTC": 5000.0,
    "ETH": 4000.0,
}


class MarketDataFeed:
    def __init__(self):
        self.whale_bias_cache = None
        self.last_whale_bias_fetch = 0
        self.funding_cache = {}
        self.last_funding_fetch = 0
        self.prev_oi = {}

        self._hl_lock = asyncio.Lock()
        self._last_hl_call = 0.0
        self._min_hl_gap = 0.85

    def is_danger_window(self) -> bool:
        now = datetime.now(timezone.utc)
        now_mins = now.hour * 60 + now.minute
        for sh, sm, eh, em in DANGER_UTC_WINDOWS:
            if (sh * 60 + sm) <= now_mins <= (eh * 60 + em):
                return True
        return False

    async def _post_info(self, session: aiohttp.ClientSession, payload: dict, retries: int = 3):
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

    async def fetch_orderbook_spread(self, session: aiohttp.ClientSession, coin: str) -> dict:
        """
        Fetches live best bid/ask for Spread Guard & realistic limit execution simulation.
        Never fabricates spread data — returns is_valid=False if all venues fail.
        """
        now_ms = int(time.time() * 1000)

        # 1. Binance Data Vision bookTicker
        try:
            url = f"{BINANCE_DATA_URL}/ticker/bookTicker"
            async with session.get(url, params={"symbol": f"{coin}USDT"}, timeout=8) as resp:
                if resp.status == 200:
                    d = await resp.json()
                    bid = float(d["bidPrice"])
                    ask = float(d["askPrice"])
                    if bid > 0 and ask >= bid:
                        mid = 0.5 * (bid + ask)
                        spread_bps = ((ask - bid) / mid) * 10_000.0
                        return {
                            "bid": bid,
                            "ask": ask,
                            "mid": mid,
                            "spread_bps": round(spread_bps, 3),
                            "source": "BINANCE_VISION",
                            "fetched_at_ms": now_ms,
                            "is_valid": True,
                        }
        except Exception:
            pass

        # 2. OKX Spot Ticker fallback
        try:
            url = f"{OKX_API_URL}/market/ticker"
            async with session.get(url, params={"instId": f"{coin}-USDT"}, timeout=8) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    rows = data.get("data", [])
                    if rows:
                        bid = float(rows[0]["bidPx"])
                        ask = float(rows[0]["askPx"])
                        if bid > 0 and ask >= bid:
                            mid = 0.5 * (bid + ask)
                            spread_bps = ((ask - bid) / mid) * 10_000.0
                            return {
                                "bid": bid,
                                "ask": ask,
                                "mid": mid,
                                "spread_bps": round(spread_bps, 3),
                                "source": "OKX",
                                "fetched_at_ms": now_ms,
                                "is_valid": True,
                            }
        except Exception:
            pass

        # 3. Gate.io Ticker fallback
        try:
            url = f"{GATE_API_URL}/spot/tickers"
            async with session.get(url, params={"currency_pair": f"{coin}_USDT"}, timeout=8) as resp:
                if resp.status == 200:
                    rows = await resp.json()
                    if rows:
                        bid = float(rows[0]["highest_bid"])
                        ask = float(rows[0]["lowest_ask"])
                        if bid > 0 and ask >= bid:
                            mid = 0.5 * (bid + ask)
                            spread_bps = ((ask - bid) / mid) * 10_000.0
                            return {
                                "bid": bid,
                                "ask": ask,
                                "mid": mid,
                                "spread_bps": round(spread_bps, 3),
                                "source": "GATE",
                                "fetched_at_ms": now_ms,
                                "is_valid": True,
                            }
        except Exception:
            pass

        return {
            "bid": 0.0,
            "ask": 0.0,
            "mid": 0.0,
            "spread_bps": 999.0,
            "source": "UNAVAILABLE",
            "fetched_at_ms": now_ms,
            "is_valid": False,
        }

    async def _fetch_okx_snapshot_fallback(self, session: aiohttp.ClientSession) -> dict:
        url = f"{OKX_API_URL}/market/tickers"
        async with session.get(url, params={"instType": "SPOT"}, timeout=15) as resp:
            resp.raise_for_status()
            data = await resp.json()

        wanted = {f"{c}-USDT": c for c in WATCHLIST}
        snapshot = {}
        for r in data.get("data", []):
            coin = wanted.get(r.get("instId"))
            if not coin:
                continue
            last_px = float(r["last"])
            open_24 = float(r.get("open24h") or last_px)
            chg = ((last_px - open_24) / open_24 * 100.0) if open_24 > 0 else 0.0
            snapshot[coin] = {
                "price": last_px,
                "change_24h_pct": round(chg, 2),
                "oi_usd": 0.0,
                "oi_change_pct": 0.0,
                "vol_24h_usd": round(float(r.get("volCcy24h") or 0.0), 2),
                "funding_hourly": 0.0,
                "funding_apr_pct": 0.0,
                "cross_funding": {},
                "premium_pct": 0.0,
                "fetched_at_ms": int(time.time() * 1000),
            }
        return snapshot

    async def _fetch_binance_snapshot_fallback(self, session: aiohttp.ClientSession) -> dict:
        symbols = json.dumps([f"{c}USDT" for c in WATCHLIST], separators=(",", ":"))
        url = f"{BINANCE_DATA_URL}/ticker/24hr"
        async with session.get(url, params={"symbols": symbols}, timeout=12) as resp:
            resp.raise_for_status()
            rows = await resp.json()

        snapshot = {}
        now_ms = int(time.time() * 1000)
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
                "fetched_at_ms": now_ms,
            }
        return snapshot

    async def fetch_market_snapshot(self, session: aiohttp.ClientSession) -> dict:
        """Primary: Hyperliquid (OI + Funding) | Fallback 1: Binance | Fallback 2: OKX."""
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
            now_ms = int(now * 1000)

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
                    "fetched_at_ms": now_ms,
                }
            return snapshot
        except Exception as e:
            print(f"[Snapshot Fallback 1 -> Binance] {e}", flush=True)
            try:
                return await self._fetch_binance_snapshot_fallback(session)
            except Exception:
                return await self._fetch_okx_snapshot_fallback(session)

    async def _fetch_okx_candles_paginated(
        self, session: aiohttp.ClientSession, coin: str, interval: str, limit: int
    ) -> list:
        bar = OKX_BAR_MAP.get(interval, "1H")
        collected = []
        seen_ts = set()
        after_ts = None

        for page in range(5):
            if len(collected) >= limit:
                break
            endpoint = "/market/candles" if page == 0 else "/market/history-candles"
            params = {"instId": f"{coin}-USDT", "bar": bar, "limit": "300" if page == 0 else "100"}
            if after_ts:
                params["after"] = str(after_ts)
            try:
                async with session.get(f"{OKX_API_URL}{endpoint}", params=params, timeout=10) as resp:
                    if resp.status != 200:
                        break
                    data = await resp.json()
                    rows = data.get("data", [])
                    if not rows:
                        break
                    for c in rows:
                        ts = int(c[0])
                        if ts not in seen_ts:
                            seen_ts.add(ts)
                            collected.append(
                                {
                                    "t": ts,
                                    "o": float(c[1]),
                                    "h": float(c[2]),
                                    "l": float(c[3]),
                                    "c": float(c[4]),
                                    "v": float(c[5]),
                                }
                            )
                    after_ts = rows[-1][0]
            except Exception:
                break

        collected.sort(key=lambda x: x["t"])
        return collected[-limit:]

    async def fetch_candles(
        self, session: aiohttp.ClientSession, coin: str, interval: str = "1h", limit: int = 900
    ) -> list:
        """Multi-timeframe candle fetcher (1m/5m/15m/1h/4h): Binance Vision -> Gate -> OKX -> Hyperliquid."""
        tf = interval.lower()
        req_limit = min(max(limit, 100), 1000)
        min_acceptable = min(req_limit, 600) if req_limit >= 600 else min(req_limit, 80)
        best_backup = []

        # 1. Binance Data Vision
        try:
            url = f"{BINANCE_DATA_URL}/klines"
            params = {"symbol": f"{coin}USDT", "interval": tf, "limit": req_limit}
            async with session.get(url, params=params, timeout=12) as resp:
                if resp.status == 200:
                    raw = await resp.json()
                    if raw:
                        candles = [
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
                        if len(candles) >= min_acceptable:
                            return candles
                        if len(candles) > len(best_backup):
                            best_backup = candles
        except Exception as e:
            print(f"[Binance Candles Fallback {coin} {tf}] {e}", flush=True)

        # 2. Gate.io
        try:
            url = f"{GATE_API_URL}/spot/candlesticks"
            params = {"currency_pair": f"{coin}_USDT", "interval": tf, "limit": req_limit}
            async with session.get(url, params=params, timeout=12) as resp:
                if resp.status == 200:
                    raw = await resp.json()
                    if raw:
                        candles = [
                            {
                                "t": int(c[0]) * 1000,
                                "o": float(c[5]),
                                "h": float(c[3]),
                                "l": float(c[4]),
                                "c": float(c[2]),
                                "v": float(c[6]),
                            }
                            for c in raw
                        ]
                        candles.sort(key=lambda x: x["t"])
                        if len(candles) >= min_acceptable:
                            return candles
                        if len(candles) > len(best_backup):
                            best_backup = candles
        except Exception as e:
            print(f"[Gate Candles Fallback {coin} {tf}] {e}", flush=True)

        # 3. OKX Paginated
        okx_candles = await self._fetch_okx_candles_paginated(session, coin, tf, req_limit)
        if len(okx_candles) >= min_acceptable:
            return okx_candles
        if len(okx_candles) > len(best_backup):
            best_backup = okx_candles

        # 4. Hyperliquid
        try:
            end_ms = int(time.time() * 1000)
            start_ms = end_ms - (req_limit * INTERVAL_MS.get(tf, 3600000))
            raw = await self._post_info(
                session,
                {
                    "type": "candleSnapshot",
                    "req": {
                        "coin": coin,
                        "interval": tf,
                        "startTime": start_ms,
                        "endTime": end_ms,
                    },
                },
            )
            hl_candles = [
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
            if len(hl_candles) > len(best_backup):
                best_backup = hl_candles
        except Exception:
            pass

        return best_backup

    # ================= 1H SYNCED WHALE & FUTURES OI FLOW =================

    async def _fetch_okx_1h_taker_volume(self, session: aiohttp.ClientSession, coin: str):
        try:
            url = f"{OKX_API_URL}/rubik/stat/taker-volume"
            params = {"ccy": coin, "instType": "CONTRACTS", "period": "1H"}
            async with session.get(url, params=params, timeout=8) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    rows = data.get("data", [])
                    if rows:
                        sell_1h = float(rows[0][1])
                        buy_1h = float(rows[0][2])
                        tot = buy_1h + sell_1h
                        buy_pct = round((buy_1h / tot) * 100.0, 1) if tot > 0 else 50.0
                        return {
                            "buy_1h": round(buy_1h, 0),
                            "sell_1h": round(sell_1h, 0),
                            "buy_1h_pct": buy_pct,
                        }
        except Exception:
            pass
        return None

    async def _fetch_okx_1h_oi_delta(self, session: aiohttp.ClientSession, coin: str):
        try:
            url = f"{OKX_API_URL}/rubik/stat/contracts/open-interest-volume"
            params = {"ccy": coin, "period": "1H"}
            async with session.get(url, params=params, timeout=8) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    rows = data.get("data", [])
                    if len(rows) >= 2:
                        cur_oi = float(rows[0][1])
                        prev_oi = float(rows[1][1])
                        if prev_oi > 0:
                            return round(((cur_oi - prev_oi) / prev_oi) * 100.0, 2)
        except Exception:
            pass
        return None

    async def _fetch_top_trader_long_pct_1h(self, session: aiohttp.ClientSession, coin: str):
        try:
            url = f"{OKX_API_URL}/rubik/stat/contracts/long-short-account-ratio"
            params = {"ccy": coin, "period": "1H"}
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

    async def _fetch_recent_trades_tape(self, session: aiohttp.ClientSession, coin: str) -> list:
        try:
            url = f"{OKX_API_URL}/market/trades"
            params = {"instId": f"{coin}-USDT", "limit": "500"}
            async with session.get(url, params=params, timeout=10) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    rows = data.get("data", [])
                    if rows:
                        return [
                            (float(t["px"]) * float(t["sz"]), t.get("side") == "sell")
                            for t in rows
                        ]
        except Exception:
            pass

        try:
            url = f"{GATE_API_URL}/spot/trades"
            params = {"currency_pair": f"{coin}_USDT", "limit": "500"}
            async with session.get(url, params=params, timeout=10) as resp:
                if resp.status == 200:
                    rows = await resp.json()
                    if rows:
                        return [
                            (float(t["price"]) * float(t["amount"]), t.get("side") == "sell")
                            for t in rows
                        ]
        except Exception:
            pass

        return []

    async def _fetch_coin_whale_flow(self, session: aiohttp.ClientSession, coin: str) -> dict:
        min_usd = WHALE_ORDER_MIN_USD.get(coin, 3000.0)
        tape, taker_1h, oi_1h_delta, top_long_1h = await asyncio.gather(
            self._fetch_recent_trades_tape(session, coin),
            self._fetch_okx_1h_taker_volume(session, coin),
            self._fetch_okx_1h_oi_delta(session, coin),
            self._fetch_top_trader_long_pct_1h(session, coin),
        )

        big_buy, big_sell, big_count = 0.0, 0.0, 0
        tot_buy, tot_sell = 0.0, 0.0

        for usd, is_sell in tape:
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

        if big_count >= 5:
            long_usd, short_usd, count = big_buy, big_sell, big_count
        else:
            long_usd, short_usd, count = tot_buy, tot_sell, len(tape)

        total_tape = long_usd + short_usd
        tape_ratio = (long_usd / total_tape) if total_tape > 0 else 0.5
        if total_tape == 0:
            tape_bias = "NEUTRAL"
        elif tape_ratio >= 0.55:
            tape_bias = "BULLISH"
        elif tape_ratio <= 0.45:
            tape_bias = "BEARISH"
        else:
            tape_bias = "NEUTRAL"

        taker_1h_buy = 0.0
        taker_1h_sell = 0.0
        taker_1h_buy_pct = None
        taker_1h_bias = "UNAVAILABLE"

        if taker_1h:
            taker_1h_buy = taker_1h["buy_1h"]
            taker_1h_sell = taker_1h["sell_1h"]
            taker_1h_buy_pct = taker_1h["buy_1h_pct"]
            if taker_1h_buy_pct >= 53.0:
                taker_1h_bias = "BULLISH"
            elif taker_1h_buy_pct <= 47.0:
                taker_1h_bias = "BEARISH"
            else:
                taker_1h_bias = "NEUTRAL"

        if taker_1h_bias in ("BULLISH", "BEARISH"):
            if tape_bias in (taker_1h_bias, "NEUTRAL"):
                net_bias = taker_1h_bias
            elif taker_1h_buy_pct is not None and taker_1h_buy_pct >= 57.0:
                net_bias = "BULLISH"
            elif taker_1h_buy_pct is not None and taker_1h_buy_pct <= 43.0:
                net_bias = "BEARISH"
            else:
                net_bias = "NEUTRAL"
        else:
            net_bias = tape_bias

        return {
            "long_usd": round(long_usd, 0),
            "short_usd": round(short_usd, 0),
            "whale_count": count,
            "tape_bias": tape_bias,
            "taker_1h_buy": taker_1h_buy,
            "taker_1h_sell": taker_1h_sell,
            "taker_1h_buy_pct": taker_1h_buy_pct,
            "taker_1h_bias": taker_1h_bias,
            "oi_1h_delta_pct": oi_1h_delta,
            "top_trader_long_pct": top_long_1h,
            "net_bias": net_bias,
        }

    async def fetch_whale_bias(self, session: aiohttp.ClientSession) -> dict:
        now = time.time()
        if self.whale_bias_cache and (now - self.last_whale_bias_fetch) < 60:
            return self.whale_bias_cache

        results = await asyncio.gather(
            *(self._fetch_coin_whale_flow(session, c) for c in WATCHLIST)
        )
        bias = {coin: res for coin, res in zip(WATCHLIST, results)}

        if any((d["long_usd"] + d["short_usd"] + d["taker_1h_buy"] + d["taker_1h_sell"]) > 0 for d in bias.values()):
            self.whale_bias_cache = bias
            self.last_whale_bias_fetch = now

        return bias

    async def fetch_mtf_bundle(self, session: aiohttp.ClientSession, coin: str = "BTC") -> dict:
        """
        Fetches a single synchronized multi-timeframe snapshot (4H, 1H, 15m, 5m, 1m + spread)
        so all four strategy engines evaluate identical market data.
        """
        c4h, c1h, c15m, c5m, c1m, spread = await asyncio.gather(
            self.fetch_candles(session, coin, TREND_TF, TREND_CANDLE_LIMIT),
            self.fetch_candles(session, coin, PRIMARY_TF, PRIMARY_CANDLE_LIMIT),
            self.fetch_candles(session, coin, LTF_TF, LTF_CANDLE_LIMIT),
            self.fetch_candles(session, coin, M5_TF, M5_CANDLE_LIMIT),
            self.fetch_candles(session, coin, M1_TF, M1_CANDLE_LIMIT),
            self.fetch_orderbook_spread(session, coin),
        )
        bundle = {
            "coin": coin,
            "candles": {
                "4h": c4h,
                "1h": c1h,
                "15m": c15m,
                "5m": c5m,
                "1m": c1m,
            },
            "spread": spread,
            "fetched_at_ms": int(time.time() * 1000),
        }
        return bundle
