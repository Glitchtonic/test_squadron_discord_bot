"""/auction slash commands and buttons: the DKP auction house.

Officers list items earned on missions or org events; members bid DKP with
buttons on the listing (or ``/auction bid``); the winner is charged through
the DKP ledger when the timer runs out.
"""

import re
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from helpers.decorators import require_permission_level
from helpers.permissions_helper import PermissionLevel
from services import dkp_auction_service as auctions
from services.dkp_auction_service import (
    MAX_DESCRIPTION_LENGTH,
    MAX_ITEM_NAME_LENGTH,
    Auction,
    Bid,
    CloseResult,
)
from services.dkp_service import MAX_ADJUSTMENT, DkpError
from utils.log_context import get_interaction_extra
from utils.logging import get_logger

logger = get_logger(__name__)

AUCTION_COLOR = 0x9B59B6
SOLD_COLOR = 0x2ECC71
CLOSED_COLOR = 0x95A5A6
TOP_BIDS_SHOWN = 5
SWEEP_SECONDS = 30

NO_PINGS = discord.AllowedMentions.none()

_STATUS_LABEL = {
    auctions.STATUS_SOLD: "Sold",
    auctions.STATUS_UNSOLD: "Ended with no valid bids",
    auctions.STATUS_CANCELLED: "Cancelled",
}


# ----------------------------------------------------------------------
# Embeds and views
# ----------------------------------------------------------------------


def build_auction_embed(auction: Auction, top_bids: list[Bid]) -> discord.Embed:
    """Render the live (or final) state of an auction."""
    high = top_bids[0] if top_bids else None
    if auction.is_open:
        color = AUCTION_COLOR
        title = f"🔨 Auction #{auction.id}: {auction.item_name}"
    elif auction.status == auctions.STATUS_SOLD:
        color = SOLD_COLOR
        title = f"✅ Sold · Auction #{auction.id}: {auction.item_name}"
    else:
        color = CLOSED_COLOR
        title = f"⛔ {_STATUS_LABEL.get(auction.status, auction.status.title())} · Auction #{auction.id}: {auction.item_name}"

    embed = discord.Embed(
        title=title[:256], description=auction.description or None, color=color
    )

    if auction.status == auctions.STATUS_SOLD:
        embed.add_field(
            name="Winner",
            value=f"<@{auction.winner_id}> for **{auction.final_price:,}** DKP",
            inline=False,
        )
    elif high is not None:
        embed.add_field(
            name="High bid",
            value=f"**{high.amount:,}** DKP by <@{high.user_id}>",
            inline=True,
        )
    else:
        embed.add_field(
            name="Starting bid", value=f"**{auction.min_bid:,}** DKP", inline=True
        )

    if auction.is_open:
        nxt = auctions.next_minimum_bid(auction, high.amount if high else None)
        embed.add_field(name="Next bid", value=f"{nxt:,}+ DKP", inline=True)
        embed.add_field(
            name="Ends",
            value=f"<t:{auction.ends_at}:R> (<t:{auction.ends_at}:f>)",
            inline=True,
        )

    if top_bids:
        lines = [
            f"`{i}.` <@{b.user_id}> · {b.amount:,}"
            for i, b in enumerate(top_bids[:TOP_BIDS_SHOWN], start=1)
        ]
        embed.add_field(name="Top bids", value="\n".join(lines), inline=False)

    embed.add_field(name="Listed by", value=f"<@{auction.created_by}>", inline=True)
    if auction.is_open:
        embed.set_footer(
            text=(
                f"Min raise {auction.increment:,} · Bids in the last 2 min extend "
                "the timer · Only the winner pays"
            )
        )
    elif auction.transaction_id:
        embed.set_footer(text=f"DKP entry #{auction.transaction_id}")
    return embed


class AuctionBidButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"dkp_auction:bid:(?P<id>\d+)",
):
    """Opens a modal to bid a custom amount. Survives restarts."""

    def __init__(self, auction_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Bid",
                emoji="🔨",
                style=discord.ButtonStyle.primary,
                custom_id=f"dkp_auction:bid:{auction_id}",
            )
        )
        self.auction_id = auction_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> "AuctionBidButton":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        auction = await auctions.get_auction_by_id(self.auction_id)
        if auction is None or not auction.is_open:
            await interaction.response.send_message(
                "❌ This auction is closed.", ephemeral=True
            )
            return
        high = await auctions.get_high_bid(auction.id)
        minimum = auctions.next_minimum_bid(auction, high.amount if high else None)
        await interaction.response.send_modal(BidModal(auction, minimum))


class AuctionQuickBidButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"dkp_auction:min:(?P<id>\d+)",
):
    """Bids the next minimum amount in one click."""

    def __init__(self, auction_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Bid minimum",
                emoji="⚡",
                style=discord.ButtonStyle.secondary,
                custom_id=f"dkp_auction:min:{auction_id}",
            )
        )
        self.auction_id = auction_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> "AuctionQuickBidButton":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await submit_bid(interaction, self.auction_id, None)


class BidModal(discord.ui.Modal):
    """Asks for a bid amount."""

    def __init__(self, auction: Auction, minimum: int) -> None:
        super().__init__(title=f"Bid on #{auction.id}: {auction.item_name}"[:45])
        self.auction_id = auction.id
        self.amount: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Your bid (DKP)",
            placeholder=f"At least {minimum:,}",
            default=str(minimum),
            min_length=1,
            max_length=10,
        )
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = str(self.amount.value).replace(",", "").strip()
        if not raw.isdigit():
            await interaction.response.send_message(
                "❌ Enter a whole number of DKP.", ephemeral=True
            )
            return
        await submit_bid(interaction, self.auction_id, int(raw))


def auction_view(auction_id: int) -> discord.ui.View:
    """Buttons attached to an open auction's message."""
    view = discord.ui.View(timeout=None)
    view.add_item(AuctionBidButton(auction_id))
    view.add_item(AuctionQuickBidButton(auction_id))
    return view


async def refresh_auction_message(client: Any, auction: Auction) -> None:
    """Re-render the auction's posted message. Failures are logged, not raised."""
    if auction.channel_id is None or auction.message_id is None:
        return
    channel = client.get_channel(auction.channel_id)
    if channel is None or not hasattr(channel, "get_partial_message"):
        return
    try:
        top = await auctions.get_top_bids(auction.id, TOP_BIDS_SHOWN)
        await channel.get_partial_message(auction.message_id).edit(
            embed=build_auction_embed(auction, top),
            view=auction_view(auction.id) if auction.is_open else None,
            allowed_mentions=NO_PINGS,
        )
    except discord.HTTPException as exc:
        logger.warning(
            "Couldn't refresh auction message",
            extra={"auction_id": auction.id, "error": str(exc)},
        )


async def submit_bid(
    interaction: discord.Interaction, auction_id: int, amount: int | None
) -> None:
    """Shared bid flow for the buttons, the modal and /auction bid."""
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "❌ Bids can only be placed in a server.", ephemeral=True
        )
        return
    if getattr(interaction.user, "bot", False):
        await interaction.response.send_message("❌ Bots can't bid.", ephemeral=True)
        return
    try:
        result = await auctions.place_bid(
            guild.id, auction_id, interaction.user.id, amount
        )
    except DkpError as exc:
        await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
        return
    except Exception as exc:
        logger.exception(
            "Auction bid failed",
            extra=get_interaction_extra(interaction, auction_id=auction_id),
            exc_info=exc,
        )
        await interaction.response.send_message(
            "❌ Couldn't place that bid right now. Please try again soon.",
            ephemeral=True,
        )
        return

    left = result.available_before - result.amount
    lines = [
        f"✅ You're the high bidder on **#{auction_id} {result.auction.item_name}** "
        f"at **{result.amount:,}** DKP.",
        f"That holds {result.amount:,} DKP until you're outbid; "
        f"{left:,} DKP is still free for other auctions.",
    ]
    if result.extended:
        lines.append(
            f"⏱️ Late bid: the auction now ends <t:{result.auction.ends_at}:R>."
        )
    await interaction.response.send_message("\n".join(lines), ephemeral=True)
    await refresh_auction_message(interaction.client, result.auction)


async def announce_close(client: Any, result: CloseResult) -> None:
    """Update the listing and post the result in the auction's channel."""
    auction = result.auction
    await refresh_auction_message(client, auction)
    if auction.channel_id is None:
        return
    channel = client.get_channel(auction.channel_id)
    if channel is None or not hasattr(channel, "send"):
        return
    if result.winner_id is not None:
        text = (
            f"🎉 <@{result.winner_id}> won **{auction.item_name}** "
            f"(auction #{auction.id}) for **{result.price:,}** DKP. "
            f"<@{auction.created_by}> will arrange the handover."
        )
        mentions = discord.AllowedMentions(
            users=[discord.Object(result.winner_id)], roles=False, everyone=False
        )
    else:
        text = f"⛔ Auction #{auction.id} **{auction.item_name}** ended with no valid bids."
        mentions = NO_PINGS
    if result.skipped_user_ids:
        skipped = ", ".join(f"<@{u}>" for u in result.skipped_user_ids)
        text += f"\n-# Skipped (not enough DKP at close): {skipped}"
    try:
        await channel.send(text, allowed_mentions=mentions)
    except discord.HTTPException as exc:
        logger.warning(
            "Couldn't announce auction result",
            extra={"auction_id": auction.id, "error": str(exc)},
        )


# ----------------------------------------------------------------------
# Slash commands
# ----------------------------------------------------------------------


class AuctionCommands(app_commands.Group):
    """Slash command group for the DKP auction house."""

    def __init__(self, bot: commands.Bot) -> None:
        super().__init__(name="auction", description="DKP auction house: bid on loot")
        self.bot = bot

    async def _open_auction_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        if interaction.guild is None:
            return []
        try:
            open_auctions = await auctions.list_open_auctions(interaction.guild.id)
        except Exception:
            return []
        needle = current.lower().lstrip("#")
        choices = [
            app_commands.Choice(name=f"#{a.id} {a.item_name}"[:100], value=a.id)
            for a in open_auctions
            if needle in str(a.id) or needle in a.item_name.lower()
        ]
        return choices[:25]

    # -- Officer commands ------------------------------------------------

    @app_commands.command(name="create", description="List an item for DKP bidding")
    @app_commands.describe(
        item="What is being auctioned",
        min_bid="Lowest opening bid in DKP",
        duration="How long it runs, e.g. 30m, 2h, 1d (default 24h)",
        increment="Smallest raise over the high bid (default 1)",
        description="Details: where it came from, condition, handover",
        channel="Where to post it (defaults to this channel)",
    )
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.MODERATOR)
    async def create(  # noqa: PLR0917
        self,
        interaction: discord.Interaction,
        item: app_commands.Range[str, 1, MAX_ITEM_NAME_LENGTH],
        min_bid: app_commands.Range[int, 1, MAX_ADJUSTMENT],
        duration: str = "24h",
        increment: app_commands.Range[int, 1, MAX_ADJUSTMENT] = 1,
        description: app_commands.Range[str, 0, MAX_DESCRIPTION_LENGTH] = "",
        channel: discord.TextChannel | None = None,
    ) -> None:
        """Create an auction and post its live listing with bid buttons."""
        guild = interaction.guild
        target = channel or interaction.channel
        if guild is None or target is None or not hasattr(target, "send"):
            await interaction.response.send_message(
                "❌ Run this in a server text channel.", ephemeral=True
            )
            return
        try:
            seconds = auctions.parse_duration(duration)
            auction = await auctions.create_auction(
                guild_id=guild.id,
                item_name=item,
                description=description,
                min_bid=min_bid,
                increment=increment,
                duration_seconds=seconds,
                created_by=interaction.user.id,
                channel_id=target.id,
            )
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return

        embed = build_auction_embed(auction, [])
        view = auction_view(auction.id)
        message: discord.Message
        try:
            if channel is None:
                await interaction.response.send_message(
                    embed=embed, view=view, allowed_mentions=NO_PINGS
                )
                message = await interaction.original_response()
            else:
                message = await channel.send(
                    embed=embed, view=view, allowed_mentions=NO_PINGS
                )
                await interaction.response.send_message(
                    f"✅ Auction #{auction.id} posted in {channel.mention}.",
                    ephemeral=True,
                )
        except discord.HTTPException as exc:
            await auctions.cancel_auction(guild.id, auction.id, interaction.user.id)
            logger.warning(
                "Couldn't post auction; cancelled it",
                extra=get_interaction_extra(interaction, auction_id=auction.id),
                exc_info=exc,
            )
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ I couldn't post in that channel, so the auction was cancelled.",
                    ephemeral=True,
                )
            return
        await auctions.set_message(guild.id, auction.id, message.channel.id, message.id)

    @app_commands.command(
        name="close", description="End an auction now and charge the winner"
    )
    @app_commands.describe(auction="Auction to end")
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.MODERATOR)
    async def close(self, interaction: discord.Interaction, auction: int) -> None:
        guild = interaction.guild
        if guild is None:  # pragma: no cover - guarded by decorator
            return
        try:
            result = await auctions.close_auction(
                guild.id, auction, closed_by=interaction.user.id
            )
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        if result.winner_id is not None:
            msg = (
                f"✅ Closed auction #{auction}: <@{result.winner_id}> pays "
                f"{result.price:,} DKP (entry #{result.transaction_id})."
            )
        else:
            msg = f"✅ Closed auction #{auction}: no valid bids, nobody was charged."
        await interaction.response.send_message(
            msg, ephemeral=True, allowed_mentions=NO_PINGS
        )
        await announce_close(interaction.client, result)

    @app_commands.command(
        name="cancel", description="Cancel an auction; nobody is charged"
    )
    @app_commands.describe(auction="Auction to cancel")
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.MODERATOR)
    async def cancel(self, interaction: discord.Interaction, auction: int) -> None:
        guild = interaction.guild
        if guild is None:  # pragma: no cover - guarded by decorator
            return
        try:
            updated = await auctions.cancel_auction(
                guild.id, auction, interaction.user.id
            )
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"✅ Auction #{auction} **{updated.item_name}** was cancelled. No DKP was taken.",
            ephemeral=True,
        )
        await refresh_auction_message(interaction.client, updated)

    # -- Member commands -------------------------------------------------

    @app_commands.command(name="bid", description="Bid DKP on an auction")
    @app_commands.describe(
        auction="Auction to bid on",
        amount="Your bid (leave empty to bid the minimum)",
    )
    @app_commands.guild_only()
    async def bid(
        self,
        interaction: discord.Interaction,
        auction: int,
        amount: app_commands.Range[int, 1, MAX_ADJUSTMENT] | None = None,
    ) -> None:
        await submit_bid(interaction, auction, amount)

    @app_commands.command(name="list", description="Show open auctions")
    @app_commands.guild_only()
    async def list_open(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            return
        open_auctions = await auctions.list_open_auctions(guild.id)
        if not open_auctions:
            await interaction.response.send_message(
                "There are no open auctions right now.", ephemeral=True
            )
            return
        lines = []
        for a in open_auctions:
            high = await auctions.get_high_bid(a.id)
            price = (
                f"high **{high.amount:,}**" if high else f"starts at **{a.min_bid:,}**"
            )
            link = (
                f" · [view](https://discord.com/channels/{guild.id}/{a.channel_id}/{a.message_id})"
                if a.channel_id and a.message_id
                else ""
            )
            lines.append(
                f"`#{a.id}` **{a.item_name}** · {price} · ends <t:{a.ends_at}:R>{link}"
            )
        embed = discord.Embed(
            title="🔨 Open auctions",
            description="\n".join(lines)[:4000],
            color=AUCTION_COLOR,
        )
        await interaction.response.send_message(
            embed=embed, ephemeral=True, allowed_mentions=NO_PINGS
        )

    @app_commands.command(name="info", description="Show an auction's details and bids")
    @app_commands.describe(auction="Auction to show")
    @app_commands.guild_only()
    async def info(self, interaction: discord.Interaction, auction: int) -> None:
        guild = interaction.guild
        if guild is None:
            return
        try:
            found = await auctions.get_auction(guild.id, auction)
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        top = await auctions.get_top_bids(found.id, TOP_BIDS_SHOWN)
        await interaction.response.send_message(
            embed=build_auction_embed(found, top),
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )

    @app_commands.command(
        name="wallet", description="Your DKP: balance, held by bids, and free to bid"
    )
    @app_commands.guild_only()
    async def wallet(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            return
        balance, committed = await auctions.get_available(guild.id, interaction.user.id)
        await interaction.response.send_message(
            f"💰 Balance **{balance:,}** DKP · held by bids you're leading "
            f"**{committed:,}** · free to bid **{max(balance - committed, 0):,}**",
            ephemeral=True,
        )

    close.autocomplete("auction")(_open_auction_autocomplete)
    cancel.autocomplete("auction")(_open_auction_autocomplete)
    bid.autocomplete("auction")(_open_auction_autocomplete)


class AuctionCog(commands.Cog):
    """Registers /auction, the persistent bid buttons, and the closing timer."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.group = AuctionCommands(bot)

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self.group)
        self.bot.add_dynamic_items(AuctionBidButton, AuctionQuickBidButton)
        self.close_due_auctions.start()
        logger.info("Loaded AuctionCommands")

    async def cog_unload(self) -> None:
        self.close_due_auctions.cancel()
        self.bot.remove_dynamic_items(AuctionBidButton, AuctionQuickBidButton)
        self.bot.tree.remove_command(self.group.name)
        logger.info("Unloaded AuctionCommands")

    @tasks.loop(seconds=SWEEP_SECONDS)
    async def close_due_auctions(self) -> None:
        """Close every auction whose timer has run out (also catches up after a restart)."""
        await sweep_due_auctions(self.bot)

    @close_due_auctions.before_loop
    async def _before_sweep(self) -> None:
        await self.bot.wait_until_ready()


async def sweep_due_auctions(client: Any, now: int | None = None) -> list[CloseResult]:
    """Close and announce all due auctions. Errors on one don't stop the rest."""
    current = int(time.time()) if now is None else now
    results: list[CloseResult] = []
    for auction in await auctions.get_due_auctions(current):
        try:
            result = await auctions.close_auction(
                auction.guild_id, auction.id, now=current
            )
        except DkpError:
            continue  # closed by an officer in the meantime
        except Exception as exc:
            logger.exception(
                "Auto-close failed", extra={"auction_id": auction.id}, exc_info=exc
            )
            continue
        results.append(result)
        await announce_close(client, result)
    return results


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AuctionCog(bot))
