"""bundle_manager.py — atomic pump.fun launch via Jito.

Wallets derive deterministically from the dev secret so a restart doesn't orphan
funded keys. Funding is a separate confirmed bundle; the launch is one bundle of
<=5 transactions, buys packed by serialized size.
"""
import asyncio
import logging

from solders.hash import Hash
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer
from solders.transaction import Transaction

from jito_client import Jito
from launch_client import plan_launch
from tx_builder import budget_ixs, build, sign_and_encode, tip_ix
import wallet_store

log = logging.getLogger(__name__)

MAX_TXS = 5
MAX_TX_BYTES = 1150
LAMPORTS = 1_000_000_000


class BundleError(RuntimeError):
    pass


class BundleManager:
    def __init__(self, dev_keypair: Keypair, rpc_url: str, jito_url: str,
                 store_path: str, count: int = 6, priority_fee: int = 50_000,
                 tip_lamports: int = 5_000):
        self.dev = dev_keypair
        self.rpc_url = rpc_url
        self.jito = Jito(jito_url)
        self.store_path = store_path
        self.count = count
        self.priority_fee = priority_fee
        self.tip_lamports = tip_lamports
        self._wallets = self._load_or_create()

    def _load_or_create(self) -> list[Keypair]:
        try:
            existing = wallet_store.load(self.store_path)
            if len(existing) == self.count:
                return existing
        except (FileNotFoundError, ValueError):
            pass
        wallets = wallet_store.build(bytes(self.dev), self.count)
        wallet_store.save(self.store_path, wallets)
        return wallets

    # ---------- rpc ----------

    async def _rpc(self, method: str, params: list):
        import httpx
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        async with httpx.AsyncClient() as c:
            r = await c.post(self.rpc_url, json=body, timeout=25.0)
        data = r.json()
        if "error" in data:
            raise BundleError(f"{method}: {data['error'].get('message')}")
        return data.get("result")

    async def _blockhash(self) -> Hash:
        res = await self._rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
        return Hash.from_string(res["value"]["blockhash"])

    async def _confirm_sig(self, sig: str, attempts: int = 20) -> bool:
        for _ in range(attempts):
            await asyncio.sleep(2)
            try:
                res = await self._rpc("getSignatureStatuses", [[sig]])
                val = ((res or {}).get("value") or [None])[0]
                if val and val.get("confirmationStatus") in ("confirmed", "finalized"):
                    return True
                if val and val.get("err"):
                    return False
            except BundleError:
                continue
        return False

    async def _send_tx(self, signed: str) -> str:
        return await self._rpc("sendTransaction", [signed, {
            "encoding": "base64", "skipPreflight": False, "maxRetries": 3,
        }])

    # ---------- funding ----------

    async def fund(self, lamports_each: int) -> str:
        """One transaction, all transfers, then wait for confirmation."""
        bh = await self._blockhash()
        ixs = budget_ixs(self.priority_fee)
        for w in self._wallets:
            ixs.append(transfer(TransferParams(
                from_pubkey=self.dev.pubkey(), to_pubkey=w.pubkey(),
                lamports=lamports_each,
            )))
        tx = build(self.dev.pubkey(), ixs, bh)
        sig = await self._send_tx(sign_and_encode(tx, self.dev))
        if not await self._confirm_sig(sig):
            raise BundleError(f"funding tx not confirmed: {sig}")
        log.info("funded %d wallets (%s)", len(self._wallets), sig)
        return sig

    # ---------- launch ----------

    def _pack(self, groups: list[list], payer: Pubkey, bh: Hash) -> list[Transaction]:
        """Greedily pack instruction groups into size-capped transactions."""
        out, current = [], []
        for g in groups:
            trial = current + g
            tx = build(payer, budget_ixs(self.priority_fee) + trial, bh)
            if current and len(bytes(tx)) > MAX_TX_BYTES:
                out.append(current)
                current = list(g)
            else:
                current = trial
        if current:
            out.append(current)
        if len(out) > MAX_TXS:
            raise BundleError(f"{len(out)} txs exceeds Jito limit of {MAX_TXS}")
        return out

    async def launch(self, name: str, symbol: str, uri: str,
                     dev_buy_sol: float, wallet_buy_sol: float) -> str:
        plan = plan_launch(
            self.dev.pubkey(), name, symbol, uri, dev_buy_sol,
            [wallet_buy_sol] * len(self._wallets),
        )
        bh = await self._blockhash()
        tip_acct = Pubkey.from_string(await self.jito.tip_account())

        # group i+1 belongs to wallet i; group 0 is create (+ dev buy)
        packed = self._pack(plan.txs, self.dev.pubkey(), bh)

        signed: list[str] = []
        for idx, ixs in enumerate(packed):
            body = list(ixs)
            if idx == len(packed) - 1:
                body.append(tip_ix(self.dev.pubkey(), tip_acct, self.tip_lamports))
            tx = build(self.dev.pubkey(), body, bh)
            signers = [self.dev]
            if idx == 0:
                signers.append(plan.mint)
            # any wallet that owns a buy in this tx must sign it
            for w in self._wallets:
                if any(m.pubkey == w.pubkey() and m.is_signer for ix in ixs
                       for m in ix.accounts):
                    if w not in signers:
                        signers.append(w)
            signed.append(sign_and_encode(tx, *signers))

        bundle_id = await self.jito.send(signed)
        ok = await self.jito.wait(bundle_id)
        if not ok:
            raise BundleError(f"bundle not landed: {bundle_id}")
        log.info("launched %s bundle %s", plan.mint_pubkey, bundle_id)
        return bundle_id

    # ---------- exit ----------

    async def sweep(self, destination: Pubkey | None = None) -> str:
        """Return remaining SOL to the dev wallet."""
        dest = destination or self.dev.pubkey()
        bh = await self._blockhash()
        ixs = budget_ixs(self.priority_fee)
        for w in self._wallets:
            bal = await self._rpc("getBalance", [str(w.pubkey())])
            keep = 5000
            amount = (bal or {}).get("value", 0) - keep
            if amount > 0:
                ixs.append(transfer(TransferParams(
                    from_pubkey=w.pubkey(), to_pubkey=dest, lamports=amount,
                )))
        tx = build(self.dev.pubkey(), ixs, bh)
        sig = await self._send_tx(sign_and_encode(tx, self.dev, *self._wallets))
        await self._confirm_sig(sig)
        return sig

    def public_keys(self) -> list[str]:
        return [str(w.pubkey()) for w in self._wallets]
    
    def wallets(self) -> list:
        return list(self._wallets)
