"""bot.py — command surface. Config-driven, async throughout, state-backed."""
import asyncio
import logging
import os

from telegram import Update
from telegram.ext import (Application, CommandHandler, ContextTypes,
                          MessageHandler, filters)

import config
from bundle_manager import BundleError, BundleManager
from community_dosing import CommunityDosing
from launch_client import upload_metadata
from position_monitor import PositionMonitor
from rug_executor import RugExecutor, SwapError
from state import State
from twitter_manager import TwitterManager
from volume_generator import VolumeGenerator
from wallet_manager import WalletManager

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)


def admin_only(fn):
    async def wrapper(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != self.admin_id:
            return None
        return await fn(self, update, context)
    return wrapper


class RugBot:
    def __init__(self):
        self.settings = config.load()
        self.admin_id = int(os.getenv("ADMIN_TELEGRAM_ID", "0"))

        self.state = State(os.getenv("STATE_FILE", "state.json"))
        self.wallet_manager = WalletManager(self.settings)
        self.monitor = PositionMonitor(self.settings.rpc_url, self.state)
        self.executor = RugExecutor(
            self.wallet_manager.keypair, self.settings.rpc_url,
            self.settings.jupiter_api, self.settings.jupiter_key,
            self.settings.slippage_bps,
        )
        self.bundle = BundleManager(
            self.wallet_manager.keypair, self.settings.rpc_url,
            self.settings.jito_url, self.settings.wallet_store,
            self.settings.bundle_wallets, self.settings.priority_fee,
            self.settings.jito_tip,
        )
        self.community_manager = CommunityDosing(self.executor, self.admin_id)
        self.twitter_manager = TwitterManager(self.settings)
        self.volume = VolumeGenerator(self.bundle, self.monitor)

        if self.settings.target_mint:
            self.state.add(self.settings.target_mint, **{
                "name": os.getenv("TOKEN_NAME", "Default Token"),
                "symbol": os.getenv("TOKEN_SYMBOL", "TOKEN"),
                "total_extracted": 0.0, "sell_count": 0, "last_sell": None,
            })

    # ---------- helpers ----------

    def primary_token(self) -> str | None:
        tokens = self.state.all()
        return tokens[0]["mint"] if tokens else None

    def require_token(self) -> str:
        t = self.primary_token()
        if not t:
            raise SwapError("no token registered — /add_token first")
        return t

    async def _tweet(self, fn, *args):
        try:
            await asyncio.to_thread(fn, *args)
        except Exception as e:
            log.warning("twitter: %s", e)

    # ---------- commands ----------

    @admin_only
    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text(
            f"Bot active. devnet={self.settings.devnet} wallets={self.settings.bundle_wallets}"
        )
        await self._tweet(self.twitter_manager.post_token_launch)

    async def help_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text(
            "/status /position /position_all /balance /pool\n"
            "/add_token [mint] [name] [symbol]\n"
            "/sell [pct] — default 15\n"
            "/launch [image_path] — pump.fun, funds + atomic bundle\n"
            "/bundle — wallet public keys\n"
            "/sweep — return SOL to dev\n"
            "/volume [buy_sol] /stop_volume"
        )

    @admin_only
    async def status(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        sol = await self.wallet_manager.get_sol_balance()
        await update.message.reply_text(
            f"devnet={self.settings.devnet}\n"
            f"dev={self.wallet_manager.address}\n"
            f"SOL={sol:.4f}\n"
            f"wallets={len(self.bundle.public_keys())}\n"
            f"tokens={len(self.state.all())}\n"
            f"volume={'on' if self.volume.is_running else 'off'}"
        )

    @admin_only
    async def balance(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        sol = await self.wallet_manager.get_sol_balance()
        await update.message.reply_text(f"SOL: {sol:.4f}")

    @admin_only
    async def position(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        try:
            mint = self.require_token()
            r = await self.monitor.position_report(mint, self.wallet_manager.address)
            t = self.state.get(mint) or {}
            await update.message.reply_text(
                f"{t.get('name','?')} ({t.get('symbol','?')})\n"
                f"held: {r['tokens']:,.4f} (${r['position_usd']:,.2f})\n"
                f"price: ${r['price_usd']:.8f}\n"
                f"liq: ${r['liquidity_usd']:,.2f}\n"
                f"cap: ${r['market_cap']:,.2f}\n"
                f"stage: {r['stage']} | sellable: {r['sellable_pct']}%\n"
                f"sells: {t.get('sell_count',0)} | extracted: ${t.get('total_extracted',0):,.2f}"
            )
        except Exception as e:
            await update.message.reply_text(f"error: {e}")

    @admin_only
    async def position_all(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        tokens = self.state.all()
        if not tokens:
            await update.message.reply_text("nothing registered")
            return
        lines = []
        for t in tokens:
            try:
                r = await self.monitor.position_report(t["mint"], self.wallet_manager.address)
                lines.append(
                    f"{t.get('symbol','?')} {t['mint'][:6]}.. "
                    f"{r['tokens']:,.2f} @ ${r['price_usd']:.8f} [{r['stage']}]"
                )
            except Exception as e:
                lines.append(f"{t['mint'][:6]}.. err {e}")
        await update.message.reply_text("\n".join(lines))

    @admin_only
    async def pool(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        try:
            info = await self.monitor.get_pool_info(self.require_token())
            await update.message.reply_text(
                f"price ${info['price_usd']:.8f}\n"
                f"liq ${info['liquidity_usd']:,.2f}\n"
                f"vol24h ${info['volume_24h']:,.2f}\n"
                f"holders {info['holders']}\n"
                f"rug_worthy {info['live']}"
            )
        except Exception as e:
            await update.message.reply_text(f"error: {e}")

    @admin_only
    async def sell(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        try:
            pct = float(context.args[0]) if context.args else self.settings.default_sell_pct
        except (ValueError, IndexError):
            await update.message.reply_text("usage: /sell [0-100]")
            return
        if not 0 < pct <= 100:
            await update.message.reply_text("percentage must be 1-100")
            return

        try:
            mint = self.require_token()
            held = await self.monitor.get_token_balance_ui(mint, self.wallet_manager.address)
            info = await self.monitor.get_pool_info(mint)
            est = held * (pct / 100) * info["price_usd"] * (1 - pct / 200)

            await update.message.reply_text(f"selling {pct}%...")
            sig, status = await self.executor.execute_swap(mint, pct)

            if not sig:
                await update.message.reply_text(f"failed: {status}")
                return

            self.state.update(mint, last_sell=sig,
                              total_extracted=(self.state.get(mint) or {}).get("total_extracted", 0) + est)
            cur = self.state.get(mint) or {}
            self.state.update(mint, sell_count=cur.get("sell_count", 0) + 1)

            await update.message.reply_text(f"sold {pct}%\n{sig}\n~${est:,.2f}")
            await self._tweet(self.twitter_manager.post_milestone, "extraction", est)
        except (SwapError, Exception) as e:
            await update.message.reply_text(f"error: {e}")

    @admin_only
    async def add_token(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if len(context.args) < 1:
            await update.message.reply_text("usage: /add_token [mint] [name] [symbol]")
            return
        mint = context.args[0]
        self.state.add(
            mint,
            name=context.args[1] if len(context.args) > 1 else "?",
            symbol=context.args[2] if len(context.args) > 2 else "?",
            total_extracted=0.0, sell_count=0, last_sell=None,
        )
        await update.message.reply_text(f"monitoring {mint}")

    @admin_only
    async def launch(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if self.settings.devnet:
            await update.message.reply_text("DEVNET has no pump.fun — set DEVNET=false to launch")
            return

        image = context.args[0] if context.args else os.getenv("TOKEN_IMAGE_PATH", "")
        name, symbol = os.getenv("TOKEN_NAME", ""), os.getenv("TOKEN_SYMBOL", "")
        if not (image and name and symbol):
            await update.message.reply_text("need TOKEN_NAME, TOKEN_SYMBOL, image path")
            return

        await update.message.reply_text("uploading metadata...")
        try:
            uri = await upload_metadata(
                name, symbol, os.getenv("TOKEN_DESCRIPTION", ""), image,
                os.getenv("TOKEN_TWITTER", ""), os.getenv("TOKEN_TELEGRAM", ""),
                os.getenv("TOKEN_WEBSITE", ""),
            )
            await update.message.reply_text(f"metadata {uri}\nfunding wallets...")
            each = int(self.settings.max_buy_sol * 1_000_000_000) + 3_000_000
            await self.bundle.fund(each)
            await update.message.reply_text("launching atomic bundle...")
            bid = await self.bundle.launch(
                name, symbol, uri,
                float(os.getenv("DEV_BUY_SOL", "1.5")),
                self.settings.max_buy_sol,
            )
            await update.message.reply_text(f"bundle landed\n{bid}")
            await self._tweet(self.twitter_manager.post_token_launch)
        except (BundleError, Exception) as e:
            await update.message.reply_text(f"launch failed: {e}")

    @admin_only
    async def bundle_keys(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text("\n".join(self.bundle.public_keys()))

    @admin_only
    async def sweep(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        try:
            sig = await self.bundle.sweep()
            await update.message.reply_text(f"swept\n{sig}")
        except Exception as e:
            await update.message.reply_text(f"sweep failed: {e}")

    @admin_only
    async def volume_cmd(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if self.volume.is_running:
            await update.message.reply_text("already running")
            return
        amount = float(context.args[0]) if context.args else 0.05
        asyncio.create_task(self.volume.start(self.require_token(), amount))
        await update.message.reply_text(f"volume on, {amount} SOL/buy")

    @admin_only
    async def stop_volume(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        self.volume.stop()
        await update.message.reply_text("volume stopping")

    async def handle_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        await self.community_manager.censorship_filter(update, context)

    async def post_twitter_update(self, context: ContextTypes.DEFAULT_TYPE):
        try:
            mint = self.require_token()
            info = await self.monitor.get_pool_info(mint)
            await self._tweet(self.twitter_manager.post_price_update,
                              info["price_usd"], 0.0)
            cap = int(info["market_cap"])
            milestone = (cap // 10_000) * 10_000
            if milestone > self.twitter_manager.last_marketcap_milestone:
                self.twitter_manager.last_marketcap_milestone = milestone
                await self._tweet(self.twitter_manager.post_milestone, "marketcap", milestone)
        except Exception as e:
            log.warning("scheduled update: %s", e)

    def run(self):
        app = Application.builder().token(os.getenv("TELEGRAM_BOT_TOKEN")).build()
        for name, fn in [
            ("start", self.start), ("help", self.help_command), ("status", self.status),
            ("balance", self.balance), ("position", self.position),
            ("position_all", self.position_all), ("pool", self.pool),
            ("sell", self.sell), ("add_token", self.add_token),
            ("launch", self.launch), ("bundle", self.bundle_keys),
            ("sweep", self.sweep), ("volume", self.volume_cmd),
            ("stop_volume", self.stop_volume),
        ]:
            app.add_handler(CommandHandler(name, fn))

        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_message))
        app.job_queue.run_repeating(self.post_twitter_update, interval=900, first=60)
        app.run_polling()


if __name__ == "__main__":
    RugBot().run()
