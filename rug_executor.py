"""rug_executor.py — real Jupiter swaps, solders signing, JSON-RPC send."""
import asyncio
import base64
import logging
import os

import httpx
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

log = logging.getLogger(__name__)

SOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS = 1_000_000_000
JUP_DEFAULT = "https://lite-api.jup.ag/swap/v1"

_decimals_cache: dict[str, int] = {}

class SwapError(RuntimeError):
    pass

class RugExecutor:
    def init(self, private_key, rpc_url: str, jupiter_api: str | None = None, 
        jupiter_key: str | None = None, slippage_bps: int | None = None):
             
        if isinstance(private_key, Keypair):
                self.keypair = private_key
        elif isinstance(private_key, (bytes, bytearray)):
                self.keypair = Keypair.from_bytes(bytes(private_key))
        else:
                from base58 import b58decode
                self.keypair = Keypair.from_bytes(b58decode(private_key))

        self.pubkey = self.keypair.pubkey()
        self.rpc_url = rpc_url
        self.jupiter_api = (jupiter_api or os.getenv("JUPITER_API") or JUP_DEFAULT).rstrip("/")
        self.jupiter_key = jupiter_key or os.getenv("JUPITER_API_KEY", "")
        self.slippage_bps = slippage_bps or int(os.getenv("SLIPPAGE_BPS", "800"))
        self.headers = {"x-api-key": self.jupiter_key} if self.jupiter_key else {}

        async def _rpc(self, method: str, params: list):
                body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
                async with httpx.AsyncClient() as c:
                        r = await c.post(self.rpc_url, json=body, timeout=25.0)
                data = r.json()
                if "error" in data:
                        raise SwapError(f"{method}: {data['error'].get('message', data['error'])}")
                return data.get("result")

        async def get_sol_balance(self, owner: str | None = None) -> float:
                res = await self._rpc("getBalance", [owner or str(self.pubkey)])
        return (res or {}).get("value", 0) / LAMPORTS
        async def get_token_balance(self, mint: str, owner: str | None = None) -> int:
                owner = owner or str(self.pubkey)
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

        async def _decimals(self, mint: str) -> int:
                if mint in _decimals_cache:
                        return _decimals_cache[mint]
                res = await self._rpc("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
                try:
                        d = int(res["value"]["data"]["parsed"]["info"]["decimals"])
                except (KeyError, TypeError):
                        raise SwapError(f"cannot read decimals for {mint}")
                _decimals_cache[mint] = d
                return d
        async def _quote(self, in_mint: str, out_mint: str, amount: int, slippage_bps: int) -> dict:
                params = {
                        "inputMint": in_mint,
                        "outputMint": out_mint,
                        "amount": amount,
                        "slippageBps": slippage_bps,
                        "restrictIntermediateTokens": "true",
                }
                async with httpx.AsyncClient() as c:
                        r = await c.get(f"{self.jupiter_api}/quote", params=params,
                                headers=self.headers, timeout=25.0)
                if r.status_code != 200:
                        raise SwapError(f"quote {r.status_code}: {r.text[:180]}")
                q = r.json()
                if not q.get("routePlan"):
                        raise SwapError("no route")
                return q
        async def _sign(self, quote: dict) -> str:
                payload = {
                        "quoteResponse": quote,
                        "userPublicKey": str(self.pubkey),
                        "wrapAndUnwrapSol": True,
                        "dynamicComputeUnitLimit": True,
                        "prioritizationFeeLamports": {
                                "priorityLevelWithMaxLamports": {
                                        "maxLamports": 1_000_000,
                                        "priorityLevel": "high",
                                }
                        },
                }
                async with httpx.AsyncClient() as c:
                        r = await c.post(f"{self.jupiter_api}/swap", json=payload,
                                headers=self.headers, timeout=40.0)
                if r.status_code != 200:
                        raise SwapError(f"swap build {r.status_code}: {r.text[:180]}")

                raw = base64.b64decode(r.json()["swapTransaction"])
                unsigned = VersionedTransaction.from_bytes(raw)
                signed = VersionedTransaction(unsigned.message, [self.keypair])
                return base64.b64encode(bytes(signed)).decode()
        async def _send(self, encoded: str) -> str:
                res = await self._rpc("sendTransaction", [encoded, {
                        "encoding": "base64",
                        "skipPreflight": False,
                        "maxRetries": 3,
                        "preflightCommitment": "confirmed",
                }])
                return res if isinstance(res, str) else str(res)

        async def _confirm(self, sig: str, attempts: int = 12) -> bool:
                for _ in range(attempts):
                        await asyncio.sleep(2)
                        try:
                                res = await self._rpc("getSignatureStatuses", [[sig]])
                                val = ((res or {}).get("value") or [None])[0]
                                if val and val.get("confirmationStatus") in ("confirmed", "finalized"):
                                        return True
                                if val and val.get("err"):
                                        return False
                        except SwapError:
                                continue
                return False
        async def _swap(self, in_mint: str, out_mint: str, amount: int,
                                        slippage_bps: int) -> tuple[str | None, str]:
                if amount <= 0:
                        return None, "zero amount"
                try:
                        quote = await self._quote(in_mint, out_mint, amount, slippage_bps)
                        signed = await self._sign(quote)
                        sig = await self._send(signed)
                        ok = await self._confirm(sig)
                        return (sig, "Success") if ok else (sig, "unconfirmed")
                except SwapError as e:
                        return None, str(e)
                except Exception as e:
                        log.exception("swap failed")
                        return None, f"{type(e).__name__}: {e}"

        async def _sell(self, mint: str, percentage: float, slippage_bps: int) -> tuple[str | None, str]:
                percentage = max(1.0, min(100.0, float(percentage)))
                balance = await self.get_token_balance(mint)
                if balance <= 0:
                        return None, "no token balance"
                amount = int(balance * percentage / 100)
                if amount <= 0:
                        return None, "amount rounds to zero"
                return await self._swap(mint, SOL_MINT, amount, slippage_bps)
        async def execute_buy(self, token_mint: str, amount_sol: float) -> tuple[str | None, str]:
                lamports = int(amount_sol * LAMPORTS)
                sol_bal = await self.get_sol_balance()
                if sol_bal * LAMPORTS < lamports + 10_000_000:
                        return None, f"insufficient SOL ({sol_bal:.4f})"
                return await self._swap(SOL_MINT, token_mint, lamports, self.slippage_bps)

        async def execute_swap(self, token_mint: str, percentage: float) -> tuple[str | None, str]:
                return await self._sell(token_mint, percentage, self.slippage_bps)

        async def execute_aggressive_sell(self, token_mint: str, percentage: float,
                                                                            slippage_mult: float = 2.5) -> tuple[str | None, str]:
                return await self._sell(token_mint, percentage, int(self.slippage_bps * slippage_mult))

        async def execute_liquidation(self, token_mint: str) -> tuple[str | None, str]:
                return await self._sell(token_mint, 100.0, int(self.slippage_bps * 4))

        async def execute_buyback(self, token_mint: str, amount_sol: float) -> tuple[str | None, str]:
                return await self.execute_buy(token_mint, amount_sol)

        async def close(self):
                pass
