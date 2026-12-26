"""volume_generator.py — wash volume across the bundle wallets.

Each wallet gets its own executor so sells come from a wallet that actually
holds tokens. Sizes and gaps are jittered so the tape isn't a metronome.
"""
import asyncio
import logging
import random

from rug_executor import RugExecutor, SwapError

log = logging.getLogger(__name__)

BUY_CHANCE = 0.65
GAP_MIN = 12.0
GAP_MAX = 45.0

class VolumeGenerator:
    def __init__(self, bundle, monitor, jupiter_api=None, jupiter_key=None,
                slippage_bps=None):
        self.bundle = bundle
        self.monitor = monitor
        self.jupiter_api = jupiter_api
        self.jupiter_key = jupiter_key
        self.slippage_bps = slippage_bps
        self._executors = {}
        self._task = None
        self._stop = asyncio.Event()

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()
    def __executor(self, keypair) -> RugExecutor:
        key =str(keypair.pubkey())
        ex = self._executors.get(key)
        if ex is None:
                ex = RugExecutor(keypair, self.bundle.rpc_url, self.jupiter_api,
                                                self.jupiter_key, self.slippage_bps)
                self._executors[key] = ex
        return ex

    def stop(self) -> None:
        self._stop.set()

    async def start(self, mint, amount_sol) -> None:
        if self.is_running:
                return
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._loop(mint, float(amount_sol)))
        try:
                await self._task
        except asyncio.CancelledError:
            pass
    async def _loop(self, mint, amount_sol):
        wallets = self.bundle.wallets()
        if not wallets:
                log.warning("volume: no bundle wallets")
                return
        log.info("volume on %s %.4f SOL", mint[:8], amount_sol)
        try:
                while not self._stop.is_set():
                        try:
                                await self._tick(mint, amount_sol, wallets)
                        except SwapError as e:
                                log.warning("volume swap: %s", e)
                        except Exception as e:
                                log.warning("volume tick: %s", e)
                        try:
                                await asyncio.wait_for(self._stop.wait(),
                                                                                timeout=random.uniform(GAP_MIN, GAP_MAX))
                        except asyncio.TimeoutError:
                                pass
        finally:
                await self._shutdown()
    async def _shutdown(self):
        for ex in self._executors.values():
                try:
                        await ex.close()
                except Exception:
                        pass
        self._executors.clear()
        self._task = None
        log.info("volume stopped")

    async def _tick(self, mint, amount_sol, wallets):
        if random.random() < BUY_CHANCE:
                w = random.choice(wallets)
                amount = round(amount_sol * random.uniform(0.5, 1.5), 4)
                if amount <= 0:
                        return
                sig, status = await self._executor(w).execute_buy(mint, amount)
                log.info("vol buy %.4f -> %s %s", amount, sig[:8], status)
        random.shuffle(wallets)
        for w in wallets:
                ex = self._executor(w)
                bal = await ex.get_token_balance(mint)
                if bal <= 0:
                        continue
                pct = random.uniform(20.0, 60.0)
                sig, status = await ex.execute_swap(mint, pct)
                log.info("vol sell %.0f%% -> %s %s", pct, sig[:8], status)
                return