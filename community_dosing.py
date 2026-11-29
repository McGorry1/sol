"""community_dosing.py — FUD suppression and automated buyback support."""
import time

from telegram import Update
from telegram.ext import ContextTypes
from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer

FUD_KEYWORDS = {
    "scam", "rug", "exit scam", "ponzi", "dump", "worthless",
    "going to zero", "dev dumping", "no roadmap", "ghost dev",
    "shitcoin", "pump and dump", "honeypot",
}

COUNTERS = {
    "scam": "Transparent team, public dev wallet, and a verifiable contract.",
    "rug": "Liquidity is locked and the team is on the long side of it.",
    "dump": "Team is holding — focus is on distribution, not exit.",
    "worthless": "Utility is thin, yes. The distribution is the product.",
    "going to zero": "Every memecoin goes to zero eventually. The question is the peak.",
    "dev dumping": "Dev wallet moves are for operating costs, and they're on-chain.",
    "no roadmap": "Roadmap is a fiction by design. Watch the holder chart instead.",
    "ghost dev": "Dev is in the chat daily.",
}

HYPE = [
    "Still early. The curve hasn't even bent yet.",
    "Diamond hands eat first.",
    "Volume is up, holders are up. Do the math.",
    "Chart looks like it wants another leg.",
    "If you're reading this, you're early.",
]


class CommunityDosing:
    def __init__(self, executor, admin_id: int, cooldown: int = 120):
        self.executor = executor
        self.admin_id = admin_id
        self.cooldown = cooldown
        self._last: dict[int, float] = {}
        self._analyzer = SentimentIntensityAnalyzer()

    def _ready(self, user_id: int) -> bool:
        now = time.time()
        if now - self._last.get(user_id, 0) < self.cooldown:
            return False
        self._last[user_id] = now
        return True

    def _detect(self, text: str) -> str | None:
        low = text.lower()
        for kw in FUD_KEYWORDS:
            if kw in low:
                return kw
        if self._analyzer.polarity_scores(low)["compound"] < -0.5:
            return "negative sentiment"
        return None

    async def censorship_filter(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.message or not update.message.text:
            return
        if update.effective_user.id == self.admin_id:
            return
        if not self._ready(update.effective_user.id):
            return

        trigger = self._detect(update.message.text)
        if not trigger:
            return

        reply = COUNTERS.get(trigger, "Team is shipping. Check announcements.")
        try:
            await update.message.reply_text(reply, quote=True)
        except Exception:
            return

    async def auto_support(self, token_mint: str, amount_sol: float) -> str | None:
        """Buyback into weakness. Real call, no context.executor."""
        sig, status = await self.executor.execute_buyback(token_mint, amount_sol)
        return sig if sig else None

    def hype(self) -> str:
        import random
        return random.choice(HYPE)
