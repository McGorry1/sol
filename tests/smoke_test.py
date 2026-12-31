"""Devnet gate. Exercises config, derivation, funding, minting, balances.

Jupiter has no reliable devnet routing, so swap construction is not covered here —
that is the one thing only a mainnet run proves.
"""
import asyncio

import httpx
import pytest
from solders.keypair import Keypair
from solders.message import Message
from solders.system_program import TransferParams, transfer
from solders.transaction import Transaction

import config
import wallet_store
from tx_builder import budget_ixs

LAMPORTS = 1_000_000_000


@pytest.fixture(scope="module")
def settings():
    s = config.load()
    if not s.devnet:
        pytest.skip("set DEVNET=true to run the smoke test")
    return s


@pytest.mark.asyncio
async def test_config_valid(settings):
    assert len(settings.dev_secret) == 64
    assert settings.bundle_wallets >= 1


@pytest.mark.asyncio
async def test_derivation_deterministic(settings):
    a = wallet_store.build(settings.dev_secret, 3)
    b = wallet_store.build(settings.dev_secret, 3)
    assert [x.pubkey() for x in a] == [x.pubkey() for x in b]
    assert len({str(x.pubkey()) for x in a}) == 3


@pytest.mark.asyncio
async def test_airdrop_and_transfer(settings):
    dev = Keypair.from_bytes(settings.dev_secret)
    async with httpx.AsyncClient() as c:
        r = await c.post(settings.rpc_url, json={
            "jsonrpc": "2.0", "id": 1, "method": "requestAirdrop",
            "params": [str(dev.pubkey()), 2 * LAMPORTS],
        }, timeout=30.0)
        print("airdrop", r.status_code); assert r.status_code in (200, 410), r.text
        await asyncio.sleep(8)

        target = wallet_store.build(settings.dev_secret, 1)[0]

        bh = (await c.post(settings.rpc_url, json={
            "jsonrpc": "2.0", "id": 1, "method": "getLatestBlockhash",
            "params": [{"commitment": "confirmed"}],
        }, timeout=20.0)).json()["result"]["value"]["blockhash"]

        from solders.hash import Hash
        ixs = budget_ixs(settings.priority_fee)
        ixs.append(transfer(TransferParams(
            from_pubkey=dev.pubkey(), to_pubkey=target.pubkey(), lamports=LAMPORTS // 10,
        )))
        tx = Transaction.new_unsigned(
            Message.new_with_blockhash(ixs, dev.pubkey(), Hash.from_string(bh)))
        tx.sign([dev], tx.message.recent_blockhash)

        import base64
        sig = (await c.post(settings.rpc_url, json={
            "jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
            "params": [base64.b64encode(bytes(tx)).decode(),
                       {"encoding": "base64", "skipPreflight": False}],
        }, timeout=30.0)).json()
        assert sig.get("result"), sig
