"""launch_client.py — venue-agnostic launch. pump.fun implemented; Raydium stubbed.

Returns unsigned transactions so bundle_manager owns signing and submission.

ACCOUNT ORDER IS VERSION-SENSITIVE. pump.fun rotates accounts and adds fee/creator
PDAs. A wrong order is a silent revert with no useful log. Verify against the live
IDL before the first mainnet launch.
"""
import base64
import os
import struct
from dataclasses import dataclass, field

import httpx
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.system_program import CreateAccountParams, create_account
from spl.token.instructions import initialize_mint2
from spl.token.instructions import create_idempotent_associated_token_account

PUMP_PROGRAM = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
PUMP_GLOBAL = Pubkey.from_string("4wTV1YmiEkRvAtNtsSGPtUrqRYQMe5SKy2uB4Jjaxnjf")
MPL_METADATA = Pubkey.from_string("metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s")
ASSOC_TOKEN = Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")
TOKEN_PROGRAM = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
SYSTEM_PROGRAM = Pubkey.from_string("11111111111111111111111111111111")
RENT = Pubkey.from_string("SysvarRent111111111111111111111111111111111")
SOL_MINT = Pubkey.from_string("So11111111111111111111111111111111111111112")

DISC_CREATE = bytes([24, 70, 98, 191, 58, 144, 123, 158])
DISC_BUY = bytes([102, 6, 61, 18, 1, 218, 235, 234])
DISC_SELL = bytes([51, 230, 133, 164, 1, 127, 131, 173])

LAMPORTS = 1_000_000_000


def _borsh_str(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("<I", len(b)) + b


def _pda(seeds: list[bytes], program: Pubkey) -> Pubkey:
    return Pubkey.find_program_address(seeds, program)[0]


def bonding_curve(mint: Pubkey) -> Pubkey:
    return _pda([b"bonding-curve", bytes(mint)], PUMP_PROGRAM)


def associated_bonding_curve(mint: Pubkey) -> Pubkey:
    bc = bonding_curve(mint)
    return Pubkey.find_program_address(
        [bytes(bc), bytes(TOKEN_PROGRAM), bytes(mint)], ASSOC_TOKEN
    )[0]


def creator_vault(creator: Pubkey) -> Pubkey:
    return _pda([b"creator-vault", bytes(creator)], PUMP_PROGRAM)


def metadata_pda(mint: Pubkey) -> Pubkey:
    return _pda([b"metadata", bytes(MPL_METADATA), bytes(mint)], MPL_METADATA)


def event_authority() -> Pubkey:
    return _pda([b"__event_authority"], PUMP_PROGRAM)


def fee_config() -> Pubkey:
    return _pda([b"fee-config"], PUMP_PROGRAM)


def fee_recipient() -> Pubkey:
    return Pubkey.from_string(
        os.getenv("PUMP_FEE_RECIPIENT", "CebN5WGQ4jvEPvsVU4EoHEpgzq1VV7AbicfhtW4xC9iM")
    )


@dataclass
class LaunchPlan:
    mint: Keypair
    txs: list = field(default_factory=list)
    mint_pubkey: Pubkey = None


async def upload_metadata(name: str, symbol: str, description: str,
                          image_path: str, twitter: str = "",
                          telegram: str = "", website: str = "") -> str:
    """Push image + metadata to pump's IPFS endpoint, return the uri for create."""
    url = os.getenv("PUMP_IPFS_URL", "https://pump.fun/api/ipfs")
    with open(image_path, "rb") as f:
        files = {"file": (os.path.basename(image_path), f, "image/png")}
        data = {
            "name": name, "symbol": symbol, "description": description,
            "twitter": twitter, "telegram": telegram, "website": website,
            "showName": "true",
        }
        async with httpx.AsyncClient() as c:
            r = await c.post(url, files=files, data=data, timeout=60.0)
    r.raise_for_status()
    return r.json()["metadataUri"]


def create_ix(user: Pubkey, mint: Pubkey, name: str, symbol: str, uri: str) -> Instruction:
    keys = [
        AccountMeta(mint, True, True),
        AccountMeta(_pda([b"mint-authority"], PUMP_PROGRAM), False, False),
        AccountMeta(bonding_curve(mint), False, True),
        AccountMeta(associated_bonding_curve(mint), False, True),
        AccountMeta(PUMP_GLOBAL, False, False),
        AccountMeta(MPL_METADATA, False, False),
        AccountMeta(metadata_pda(mint), False, True),
        AccountMeta(user, True, True),
        AccountMeta(SYSTEM_PROGRAM, False, False),
        AccountMeta(TOKEN_PROGRAM, False, False),
        AccountMeta(ASSOC_TOKEN, False, False),
        AccountMeta(RENT, False, False),
        AccountMeta(event_authority(), False, False),
        AccountMeta(PUMP_PROGRAM, False, False),
    ]
    data = DISC_CREATE + _borsh_str(name) + _borsh_str(symbol) + _borsh_str(uri) + bytes(user)
    return Instruction(PUMP_PROGRAM, data, keys)


def buy_ix(user: Pubkey, mint: Pubkey, lamports: int, max_sol_cost: int) -> Instruction:
    keys = [
        AccountMeta(PUMP_GLOBAL, False, False),
        AccountMeta(fee_recipient(), False, True),
        AccountMeta(mint, False, False),
        AccountMeta(bonding_curve(mint), False, True),
        AccountMeta(associated_bonding_curve(mint), False, True),
        AccountMeta(Pubkey.find_program_address(
            [bytes(user), bytes(TOKEN_PROGRAM), bytes(mint)], ASSOC_TOKEN)[0], False, True),
        AccountMeta(user, True, True),
        AccountMeta(SYSTEM_PROGRAM, False, False),
        AccountMeta(TOKEN_PROGRAM, False, False),
        AccountMeta(creator_vault(user), False, True),
        AccountMeta(event_authority(), False, False),
        AccountMeta(PUMP_PROGRAM, False, False),
    ]
    data = DISC_BUY + struct.pack("<QQ", lamports, max_sol_cost)
    return Instruction(PUMP_PROGRAM, data, keys)


def sell_ix(user: Pubkey, mint: Pubkey, amount: int, min_sol_out: int) -> Instruction:
    keys = [
        AccountMeta(PUMP_GLOBAL, False, False),
        AccountMeta(fee_recipient(), False, True),
        AccountMeta(mint, False, False),
        AccountMeta(bonding_curve(mint), False, True),
        AccountMeta(associated_bonding_curve(mint), False, True),
        AccountMeta(Pubkey.find_program_address(
            [bytes(user), bytes(TOKEN_PROGRAM), bytes(mint)], ASSOC_TOKEN)[0], False, True),
        AccountMeta(user, True, True),
        AccountMeta(SYSTEM_PROGRAM, False, False),
        AccountMeta(ASSOC_TOKEN, False, False),
        AccountMeta(TOKEN_PROGRAM, False, False),
        AccountMeta(creator_vault(user), False, True),
        AccountMeta(event_authority(), False, False),
        AccountMeta(PUMP_PROGRAM, False, False),
    ]
    data = DISC_SELL + struct.pack("<QQ", amount, min_sol_out)
    return Instruction(PUMP_PROGRAM, data, keys)


def mint_ixs(payer: Pubkey, mint: Pubkey) -> list:
    """System create + initialize mint + owner ATA, for the create transaction."""
    return [
        create_account(CreateAccountParams(
            from_pubkey=payer, to_pubkey=mint, lamports=1_461_600,
            space=82, owner=TOKEN_PROGRAM,
        )),
        initialize_mint2(
            mint=mint, decimals=6, mint_authority=_pda([b"mint-authority"], PUMP_PROGRAM),
            freeze_authority=None, program_id=TOKEN_PROGRAM,
        ),
        create_idempotent_associated_token_account(payer, payer, mint),
    ]


def plan_launch(user: Pubkey, name: str, symbol: str, uri: str,
                dev_buy_sol: float, wallet_buys: list[float]) -> LaunchPlan:
    """Build the ordered instruction groups. Caller chunks them into txs."""
    mint = Keypair()
    m = mint.pubkey()

    groups = [mint_ixs(user, m) + [create_ix(user, m, name, symbol, uri)]]

    if dev_buy_sol > 0:
        lamports = int(dev_buy_sol * LAMPORTS)
        groups.append([buy_ix(user, m, lamports, int(lamports * 1.35))])

    for amount in wallet_buys:
        lamports = int(amount * LAMPORTS)
        groups.append([buy_ix(user, m, lamports, int(lamports * 1.35))])

    return LaunchPlan(mint=mint, txs=groups, mint_pubkey=m)
