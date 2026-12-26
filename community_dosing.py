"""community_dosing.py — group hygiene plus price-drop support buys.

Deletes competitor shills and CA spam, replies once with our own, and fires a
small dev buyback when price drops hard. Every action is debounced.
"""
import logging
import os
import re
import time

log = logging.getLogger(__name__)

SHILL_RE = re.compile("(?:dexscreener[.]com|pump[.]fun/|[1-9A-HJ-NP-Za-km-z]{32,44}|shill|next 100x|aped in|gem)", re.IGNORECASE)

USER_TTL = 90.0
REPLY_TTL = 20.0
SUPPORT_COOLDOWN = 120.0
class CommunityDosing:
    def __init__(self, executor, admin_id):
        self.executor = executor
        self.admin_id = int(admin_id or 0)
        self.mint = os.getenv("TARGET_TOKEN_MINT") or None
        self.support_sol = float(os.getenv("SUPPORT_BUY_SOL", "0.02"))
        self.drop_pct = float(os.getenv("SUPPORT_DROP_PCT", "8"))
        self.max_buys = int(os.getenv("MAX_SUPPORT_BUYS", "10"))
        self._recent = {}
        self._last_reply = 0.0
        self._last_price = None
        self._last_buy = 0.0
        self._buys = 0

    def set_mint(self, mint) -> None:
        self.mint = mint
    def _is_ours(self, text: str) -> bool:
        if self.mint and self.mint in text:
                return True
        return "ribbit" in text.lower()

    async def censorship_filter(self, update, context):
        msg = update.effective_message
        user = update.effective_user
        if msg is None or not msg.text or user is None:
                return
        if user.id == self.admin_id:
                return
        if not SHILL_RE.search(msg.text) or self._is_ours(msg.text):
                return
        now = time.time()
        if now - self._recent.get(user.id, 0.0) < USER_TTL:
                return
        self._recent[user.id] = now
        try:
                await msg.delete()
        except Exception as e:
                log.debug("delete: %s", e)
        if now - self._last_reply < REPLY_TTL:
                return
        self._last_reply = now
        try:
                await msg.reply_text(self._reply())
        except Exception as e:
                log.debug("reply: %s", e)

    def _reply(self) -> str:
        line = "shill elsewhere, this is the one"
        if self.mint:
                return line + "\n" + self.mint
        return line
    async def maybe_support(self, mint, price_usd: float):
        if self._last_price is None:
                self._last_price = price_usd
                return
        prev, self._last_price = self._last_price, price_usd
        if not prev or self._buys >= self.max_buys:
                return
        drop = (prev - price_usd) / prev * 100.0
        if drop < self.drop_pct:
                return
        now = time.time()
        if now - self._last_buy < SUPPORT_COOLDOWN:
                return
        self._last_buy = now
        self._buys += 1
        try:
                sig, status = await self.executor.execute_buy(mint, self.support_sol)
                log.info("support buy %.4f after -%.1f%% -> %s %s",
                                        self.support_sol, drop, sig[:8], status)
        except Exception as e:
                log.warning("support buy: %s", e)
