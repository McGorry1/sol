"""launch_client.py - pump.fun launch builder.

Account layouts, discriminators and arg encoding match idl/pump.json from
github.com/pump-fun/pump-public-docs. Account ORDER is version-sensitive and a
wrong index is a silent revert with no useful log, so re-check the IDL before
any mainnet launch.

Returns unsigned instruction groups. bundle_manager owns signing and submission.
"""
import asyncio
import logging
import os
import struct
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from solders.compute_budget import set_compute_unit_limit, set_compute_unit_price
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.system_program import CreateAccountParams, create_account
from tx_builder import ata_ix, initialize_mint2_ix

log = logging.getLogger("launch_client")

PUMP_PROGRAM = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
FEE_PROGRAM = Pubkey.from_string("pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ")
PUMP_GLOBAL = Pubkey.from_string("4wTV1YmiEkRvAtNtsSGPtUrqRYQMe5SKy2uB4Jjaxnjf")
MPL_METADATA = Pubkey.from_string("metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s")
ASSOC_TOKEN = Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")
TOKEN_PROGRAM = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
SYSTEM_PROGRAM = Pubkey.from_string("11111111111111111111111111111111")
RENT = Pubkey.from_string("SysvarRent111111111111111111111111111111111")

DISC_CREATE = bytes([24, 30, 200, 40, 5, 28, 7, 119])
DISC_BUY = bytes([102, 6, 61, 18, 1, 218, 235, 234])
DISC_SELL = bytes([51, 230, 133, 164, 1, 127, 131, 173])
DISC_EXTEND = bytes([234, 102, 194, 203, 150, 72, 62, 229])

LAMPORTS = 1_000_000_000
FEE_BPS = 100
V_TOK = 1_073_000_000_000_000
V_SOL = 30_000_000_000
RENT_MINT = 1_461_600
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
".webp": "image/webp", ".gif": "image/gif"}


def _borsh_str(s):
    b = s.encode("utf-8")
    return struct.pack("<I", len(b)) + b


def _pda(seeds, program):
    return Pubkey.find_program_address(seeds, program)[0]


def bonding_curve(mint):
    return _pda([b"bonding-curve", bytes(mint)], PUMP_PROGRAM)


def associated_bonding_curve(mint):
    bc = bonding_curve(mint)
    return Pubkey.find_program_address(
        [bytes(bc), bytes(TOKEN_PROGRAM), bytes(mint)], ASSOC_TOKEN
    )[0]


def user_ata(user, mint):
    return Pubkey.find_program_address(
        [bytes(user), bytes(TOKEN_PROGRAM), bytes(mint)], ASSOC_TOKEN
    )[0]


def creator_vault(creator):
    return _pda([b"creator-vault", bytes(creator)], PUMP_PROGRAM)


def metadata_pda(mint):
    return _pda([b"metadata", bytes(MPL_METADATA), bytes(mint)], MPL_METADATA)


def event_authority():
    return _pda([b"__event_authority"], PUMP_PROGRAM)


def fee_config_pda():
    return _pda([b"fee_config", bytes(PUMP_PROGRAM)], FEE_PROGRAM)


def global_volume_accumulator():
    return _pda([b"global_volume_accumulator"], PUMP_PROGRAM)


def user_volume_accumulator(user):
    return _pda([b"user_volume_accumulator", bytes(user)], PUMP_PROGRAM)


def mint_authority():
    return _pda([b"mint-authority"], PUMP_PROGRAM)


def fee_recipient():
    return Pubkey.from_string(
        os.getenv("PUMP_FEE_RECIPIENT", "CebN5WGQ4jvEPvsVU4EoHEpgzq1VV7AbicfhtW4xC9iM")
    )


def quote_buy_tokens(sol_lamports):
    if sol_lamports <= 0:
        return 0
    net = sol_lamports - (sol_lamports * FEE_BPS // 10_000)
    return V_TOK * net // (V_SOL + net)


@dataclass
class LaunchPlan:
    mint: Keypair
    txs: list = field(default_factory=list)
    mint_pubkey: Pubkey = None


def mime_for(path):
    return MIME.get(Path(path).suffix.lower(), "application/octet-stream")


def check_image(path):
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError("token image not found: %s" % p)
    size = p.stat().st_size
    if size > MAX_IMAGE_BYTES:
        raise ValueError("image is %.1f MB, cap is 8 MB" % (size / 1048576))
    if mime_for(path) == "application/octet-stream":
        raise ValueError("unsupported image type: %s" % p.suffix)


async def upload_metadata(name, symbol, description, image_path,
        twitter="", telegram="", website="", attempts=4):
    check_image(image_path)
    url = os.getenv("PUMP_IPFS_URL", "https://pump.fun/api/ipfs")
    data = {"name": name, "symbol": symbol, "description": description,
        "twitter": twitter, "telegram": telegram, "website": website,
        "showName": "true"}
    last = None
    for attempt in range(1, attempts + 1):
        try:
            with open(image_path, "rb") as f:
                files = {"file": (os.path.basename(image_path), f, mime_for(image_path))}
                async with httpx.AsyncClient() as c:
                    r = await c.post(url, files=files, data=data, timeout=90.0)
            r.raise_for_status()
            body = r.json()
            uri = body.get("metadataUri")
            if not uri:
                raise ValueError("no metadataUri in response: %s" % body)
            log.info("metadata uploaded: %s", uri)
            return uri
        except Exception as e:
            last = e
            log.warning("upload attempt %d/%d failed: %s", attempt, attempts, e)
            await asyncio.sleep(2 * attempt)
    raise RuntimeError("metadata upload failed after %d attempts: %s" % (attempts, last))


def create_ix(user, mint, name, symbol, uri, creator):
    keys = [
        AccountMeta(mint, True, True),
        AccountMeta(mint_authority(), False, False),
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
    data = (DISC_CREATE + _borsh_str(name) + _borsh_str(symbol)
        + _borsh_str(uri) + bytes(creator))
    return Instruction(PUMP_PROGRAM, data, keys)


def buy_ix(user, mint, creator, sol_lamports, slippage_bps=1500, track_volume=True):
    amount = quote_buy_tokens(sol_lamports)
    if amount <= 0:
        raise ValueError("buy too small to quote: %d lamports" % sol_lamports)
    max_cost = sol_lamports + (sol_lamports * slippage_bps // 10_000)
    keys = [
        AccountMeta(PUMP_GLOBAL, False, False),
        AccountMeta(fee_recipient(), False, True),
        AccountMeta(mint, False, False),
        AccountMeta(bonding_curve(mint), False, True),
        AccountMeta(associated_bonding_curve(mint), False, True),
        AccountMeta(user_ata(user, mint), False, True),
        AccountMeta(user, True, True),
        AccountMeta(SYSTEM_PROGRAM, False, False),
        AccountMeta(TOKEN_PROGRAM, False, False),
        AccountMeta(creator_vault(creator), False, True),
        AccountMeta(event_authority(), False, False),
        AccountMeta(PUMP_PROGRAM, False, False),
        AccountMeta(global_volume_accumulator(), False, False),
        AccountMeta(user_volume_accumulator(user), False, True),
        AccountMeta(fee_config_pda(), False, False),
        AccountMeta(FEE_PROGRAM, False, False),
    ]
    data = DISC_BUY + struct.pack("<QQ", amount, max_cost)
    data += bytes([1 if track_volume else 0, 0])
    return Instruction(PUMP_PROGRAM, data, keys)


def sell_ix(user, mint, creator, amount, min_sol_out):
    keys = [
        AccountMeta(PUMP_GLOBAL, False, False),
        AccountMeta(fee_recipient(), False, True),
        AccountMeta(mint, False, False),
        AccountMeta(bonding_curve(mint), False, True),
        AccountMeta(associated_bonding_curve(mint), False, True),
        AccountMeta(user_ata(user, mint), False, True),
        AccountMeta(user, True, True),
        AccountMeta(SYSTEM_PROGRAM, False, False),
        AccountMeta(creator_vault(creator), False, True),
        AccountMeta(TOKEN_PROGRAM, False, False),
        AccountMeta(event_authority(), False, False),
        AccountMeta(PUMP_PROGRAM, False, False),
        AccountMeta(fee_config_pda(), False, False),
        AccountMeta(FEE_PROGRAM, False, False),
    ]
    data = DISC_SELL + struct.pack("<QQ", amount, min_sol_out)
    return Instruction(PUMP_PROGRAM, data, keys)


def extend_account_ix(account, user):
    keys = [
        AccountMeta(account, False, True),
        AccountMeta(user, True, True),
        AccountMeta(SYSTEM_PROGRAM, False, False),
        AccountMeta(event_authority(), False, False),
        AccountMeta(PUMP_PROGRAM, False, False),
    ]
    return Instruction(PUMP_PROGRAM, DISC_EXTEND, keys)


def mint_ixs(payer, mint):
    return [
        create_account(CreateAccountParams(
            from_pubkey=payer, to_pubkey=mint, lamports=RENT_MINT,
            space=82, owner=TOKEN_PROGRAM,
        )),
        initialize_mint2_ix(mint, 6, mint_authority()),
        ata_ix(payer, payer, mint),
    ]


def cu_ixs(units=400_000, micro_lamports=100_000):
    return [set_compute_unit_limit(units), set_compute_unit_price(micro_lamports)]


def plan_launch(user, name, symbol, uri, dev_buy_sol=0.0,
        wallet_buys=None, slippage_bps=1500, creator=None):
    creator = creator or user
    mint = Keypair()
    m = mint.pubkey()
    
    groups = [cu_ixs() + mint_ixs(user, m)
        + [create_ix(user, m, name, symbol, uri, creator)]]
    
    if dev_buy_sol > 0:
        lamports = int(dev_buy_sol * LAMPORTS)
        groups.append(cu_ixs() + [buy_ix(user, m, creator, lamports, slippage_bps)])
    
    for entry in wallet_buys or []:
        buyer, amount = entry if isinstance(entry, tuple) else (user, entry)
        lamports = int(amount * LAMPORTS)
        if lamports <= 0:
            continue
        group = cu_ixs()
        if buyer != user:
            group.append(ata_ix(user, buyer, m))
        group.append(buy_ix(buyer, m, creator, lamports, slippage_bps))
        groups.append(group)
    
    log.info("plan: %d groups mint=%s dev=%.4f wallets=%d slip=%dbps",
        len(groups), m, dev_buy_sol, len(wallet_buys or []), slippage_bps)
    return LaunchPlan(mint=mint, txs=groups, mint_pubkey=m)


def audit():
    user = Keypair().pubkey()
    mint = Keypair().pubkey()
    return {
        "create_accounts": len(create_ix(user, mint, "N", "S", "u", user).accounts),
        "buy_accounts": len(buy_ix(user, mint, user, 250_000_000).accounts),
        "sell_accounts": len(sell_ix(user, mint, user, 1000, 1).accounts),
        "extend_accounts": len(extend_account_ix(mint, user).accounts),
        "create_disc": DISC_CREATE.hex(),
        "buy_tokens_for_025_sol": quote_buy_tokens(250_000_000),
        "fee_config": str(fee_config_pda()),
    }
