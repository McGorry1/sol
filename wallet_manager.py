"""wallet_manager.py — thin holder for the dev keypair. Config owns decoding."""
import httpx
from solders.keypair import Keypair

from config import Settings

LAMPORTS = 1_000_000_000

class WalletManager:
    def init(self, settings: Settings):
        self._settings = settings
        self._keypair: Keypair | None = None

    @property
    def keypair(self) -> Keypair:
            if self._keypair is None:
                    self._keypair = Keypair.from_bytes(self._settings.dev_secret)
            return self._keypair
    
    @property
    def pubkey(self):
            return self.keypair.pubkey()
    
    @property
    def address(self) -> str:
            return str(self.pubkey)
    
    async def get_sol_balance(self) -> float:
            body = {"jsonrpc": "2.0", "id": 1, "method": "getBalance",
                            "params": [self.address]}
            async with httpx.AsyncClient() as c:
                    r = await c.post(self._settings.rpc_url, json=body, timeout=20.0)
            return r.json().get("result", {}).get("value", 0) / LAMPORTS
    
    def __str__(self) -> str:
            return f"Wallet({self.address})"
    
    __repr__ = __str__