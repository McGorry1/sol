"""Transaction construction: compute budget, ATA setup, Jito tips, signing."""
import base64
from solders.compute_budget import set_compute_unit_limit, set_compute_unit_price
from solders.instruction import AccountMeta, Instruction
from solders.message import Message
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer
from solders.transaction import Transaction

SYSTEM_PROGRAM = Pubkey.from_string("11111111111111111111111111111111")
COMPUTE_BUDGET = Pubkey.from_string("ComputeBudget111111111111111111111111111111")
TOKEN_PROGRAM = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
ASSOC_TOKEN = Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")


def ata_for(owner: Pubkey, mint: Pubkey) -> Pubkey:
    return Pubkey.find_program_address(
        [bytes(owner), bytes(TOKEN_PROGRAM), bytes(mint)], ASSOC_TOKEN
    )[0]


def budget_ixs(priority_fee: int, limit: int = 200_000) -> list:
    return [
        set_compute_unit_limit(limit),
        set_compute_unit_price(priority_fee),
    ]


def tip_ix(payer: Pubkey, tip_account: Pubkey, lamports: int) -> Instruction:
    return transfer(TransferParams(
        from_pubkey=payer, to_pubkey=tip_account, lamports=lamports,
    ))


def ata_ix(payer: Pubkey, owner: Pubkey, mint: Pubkey) -> Instruction:
    """Idempotent associated token account creation."""
    return Instruction(ASSOC_TOKEN, bytes([1]), [
        AccountMeta(payer, True, True),
        AccountMeta(ata_for(owner, mint), False, True),
        AccountMeta(owner, False, False),
        AccountMeta(mint, False, False),
        AccountMeta(SYSTEM_PROGRAM, False, False),
        AccountMeta(TOKEN_PROGRAM, False, False),
    ])


def initialize_mint2_ix(mint: Pubkey, decimals: int, authority: Pubkey) -> Instruction:
    data = bytes([20, decimals]) + bytes(authority) + bytes([0])
    return Instruction(TOKEN_PROGRAM, data, [AccountMeta(mint, True, True)])


def build(payer: Pubkey, ixs: list, blockhash) -> Transaction:
    msg = Message.new_with_blockhash(ixs, payer, blockhash)
    return Transaction.new_unsigned(msg)


def sign_and_encode(tx: Transaction, *keypairs) -> str:
    tx.sign(keypairs, tx.message.recent_blockhash)
    return base64.b64encode(bytes(tx)).decode()