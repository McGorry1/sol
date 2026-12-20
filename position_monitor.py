"""position_monitor.py — real balances and market data. No literals."""
import httpx

import price_feed

LAMPORTS = 1_000_000_000

STAGES = [
    (5_000, "fresh"),
    (25_000, "early"),
    (100_000, "mid"),
    (500_000, "late"),
    (float("inf"), "mature"),
]

class PositionMonitor:
    def __init__(self, rpc_url: str, state=None):
        self.rpc_url = rpc_url
        self.state = state

        async def _rpc(self, method: str, params: list):
                body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
                async with httpx.AsyncClient() as c:
                        r = await c.post(self.rpc_url, json=body, timeout=20.0)
                return r.json().get("result")

        async def get_token_balance(self, mint: str, owner: str) -> int:
                res = await self._rpc("getTokenAccountsByOwner", [
                        owner, {"mint": mint}, {"encoding": "jsonParsed"}
                ])
                total = 0
                for acct in (res or {}).get("value", []):
                        try:
                                total += int(acct["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
                        except (KeyError, TypeError, ValueError):
                                continue
                return total

        async def get_token_balance_ui(self, mint: str, owner: str) -> float:
                res = await self._rpc("getTokenAccountsByOwner", [
                        owner, {"mint": mint}, {"encoding": "jsonParsed"}
                ])
                total = 0.0
                for acct in (res or {}).get("value", []):
                        try:
                                info = acct["account"]["data"]["parsed"]["info"]["tokenAmount"]
                                total += float(info["uiAmountString"])
                        except (KeyError, TypeError, ValueError):
                                continue
                return total
        async def get_sol_balance(self, owner: str) -> float:
                res = await self._rpc("getBalance", [owner])
                return (res or {}).get("value", 0) / LAMPORTS

        async def get_pool_info(self, mint: str) -> dict:
                return await price_feed.token_stats(mint, self.rpc_url)

        async def is_rug_worthy(self, mint: str) -> bool:
                return price_feed.is_rug_worthy(await self.get_pool_info(mint))

        async def lifecycle_stage(self, mint: str) -> str:
                info = await self.get_pool_info(mint)
                cap = info.get("market_cap") or 0
                for threshold, name in STAGES:
                        if cap < threshold:
                                return name
                return "mature"

        async def calculate_maximum_extractable(self, mint: str, owner: str) -> dict:
                info = await self.get_pool_info(mint)
                price = info.get("price_usd") or 0.0
                cap_usd = (info.get("liquidity_usd") or 0.0) * 0.25
                held = await self.get_token_balance_ui(mint, owner)
                held_usd = held * price
                return {
                        "cap_usd": round(cap_usd, 2),
                        "position_usd": round(held_usd, 2),
                        "tokens": round(held, 6),
                        "sellable_pct": round(min(100.0, (cap_usd / held_usd * 100) if held_usd else 0), 1),
                }

        async def position_report(self, mint: str, owner: str) -> dict:
                info = await self.get_pool_info(mint)
                extract = await self.calculate_maximum_extractable(mint, owner)
                return {
                        **info,
                        **extract,
                        "stage": await self.lifecycle_stage(mint),
                        "rug_worthy": price_feed.is_rug_worthy(info),
                }
