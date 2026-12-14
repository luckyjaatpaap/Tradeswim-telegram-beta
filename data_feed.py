import gc
import time
import aiohttp
from datetime import datetime, timezone
from config import WATCHLIST, HL_INFO_URL, HL_LEADERBOARD_URL, DANGER_UTC_WINDOWS

INTERVAL_MS = {
    "5m": 5 * 60 * 1000,
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
}


class MarketDataFeed:
    def __init__(self):
        self.top_whales = []
        self.last_whale_refresh = 0
        self.prev_oi = {}  # OI change % track karne ke liye

    def is_danger_window(self) -> bool:
        """Feature #5: High-impact US macro/NY open window check."""
        now = datetime.now(timezone.utc)
        now_mins = now.hour * 60 + now.minute
        for sh, sm, eh, em in DANGER_UTC_WINDOWS:
            if (sh * 60 + sm) <= now_mins <= (eh * 60 + em):
                return True
        return False

    async def _post_info(self, session: aiohttp.ClientSession, payload: dict):
        async with session.post(HL_INFO_URL, json=payload, timeout=15) as resp:
            resp.raise_for_status()
            return await resp.json()

    async def fetch_market_snapshot(self, session: aiohttp.ClientSession) -> dict:
        """Ek call mein 5 coins ka live price, OI, volume aur cross-exchange funding."""
        meta_ctx = await self._post_info(session, {"type": "metaAndAssetCtxs"})
        pred_fund = await self._post_info(session, {"type": "predictedFundings"})

        universe = meta_ctx[0]["universe"]
        ctxs = meta_ctx[1]

        # Cross-exchange funding map (HlPerp, BinPerp, BybitPerp)
        funding_map = {}
        for item in pred_fund:
            coin_name, venues = item[0], item[1]
            if coin_name in WATCHLIST:
                funding_map[coin_name] = {}
                for venue_name, venue_data in venues:
                    if venue_data and "fundingRate" in venue_data:
                        funding_map[coin_name][venue_name] = float(venue_data["fundingRate"])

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

            # OI % delta since previous scan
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
                "cross_funding": funding_map.get(coin, {}),
                "premium_pct": round(float(ctx.get("premium", 0.0)) * 100, 4),
            }
        return snapshot

    async def fetch_candles(
        self, session: aiohttp.ClientSession, coin: str, interval: str = "15m", limit: int = 120
    ) -> list:
        """Real-time OHLCV candles from Hyperliquid."""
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

    async def refresh_top_whales(self, session: aiohttp.ClientSession, top_n: int = 12):
        """
        24 ghante mein sirf ek baar leaderboard se top profitable wallets nikalta hai,
        phir gc.collect() karke Render RAM turant free kar deta hai.
        """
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
                if acct_val < 500_000:  # Sirf $500k+ whales
                    continue
                month_pnl = 0.0
                for window_name, stats in r.get("windowPerformances", []):
                    if window_name == "month":
                        month_pnl = float(stats.get("pnl", 0) or 0)
                        break
                if month_pnl > 100_000:  # Last 30 days mein $100k+ profit
                    scored.append((month_pnl, r["ethAddress"]))

            scored.sort(reverse=True, key=lambda x: x[0])
            self.top_whales = [addr for _, addr in scored[:top_n]]
            self.last_whale_refresh = now

            # Free 40MB leaderboard JSON from RAM immediately
            del data, rows, scored
            gc.collect()
        except Exception as e:
            print(f"[Whale Refresh Warning] {e}")

    async def fetch_whale_bias(self, session: aiohttp.ClientSession) -> dict:
        """Top profitable wallets ki live open positions aggregate karta hai."""
        await self.refresh_top_whales(session)
        bias = {c: {"long_usd": 0.0, "short_usd": 0.0, "whale_count": 0} for c in WATCHLIST}

        for addr in self.top_whales:
            try:
                state = await self._post_info(
                    session, {"type": "clearinghouseState", "user": addr}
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
        return bias
