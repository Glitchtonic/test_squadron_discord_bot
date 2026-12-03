"""/auction slash commands and buttons: the DKP auction house.

Staff or auction hosts (event coordinators) list items earned on missions or
org events. Members bid DKP from buttons and pop-ups on the listing or from
the Auction House panel; the winner is charged through the DKP ledger when
the timer runs out.
"""

import re
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from helpers.decorators import require_permission_level
from helpers.permissions_helper import PermissionLevel, get_permission_level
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
MAX_IMAGE_BYTES = 8 * 1024 * 1024
PANEL_SHOWN = 15
HOST_ROLES_KEY = "dkp.auction_host_roles"

NO_PINGS = discord.AllowedMentions.none()

_STATUS_LABEL = {
    auctions.STATUS_SOLD: "Sold",
    auctions.STATUS_UNSOLD: "Ended with no valid bids",
    auctions.STATUS_CANCELLED: "Cancelled",
}


# ----------------------------------------------------------------------
# Embeds and views
# ----------------------------------------------------------------------


def listing_url(auction: Auction) -> str | None:
    """Jump link to the auction's posted listing."""
    if auction.channel_id is None or auction.message_id is None:
        return None
    return (
        f"https://discord.com/channels/{auction.guild_id}/"
        f"{auction.channel_id}/{auction.message_id}"
    )


def build_auction_embed(
    auction: Auction, top_bids: list[Bid], *, on_listing: bool = True
) -> discord.Embed:
    """Render the live (or final) state of an auction.

    AI Notes:
        The item picture is uploaded with the listing message and referenced
        as ``attachment://``; that only resolves on the listing itself, so
        copies shown elsewhere (``on_listing=False``) link to it instead.
    """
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
    if auction.image_filename and on_listing:
        embed.set_image(url=f"attachment://{auction.image_filename}")
    elif not on_listing and (url := listing_url(auction)):
        embed.add_field(name="Listing", value=f"[Open listing]({url})", inline=True)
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


class MyBidsButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"dkp_auction:mine",
):
    """Shows the clicker their bids, wallet and which auctions they lead."""

    def __init__(self) -> None:
        super().__init__(
            discord.ui.Button(
                label="My bids",
                emoji="📋",
                style=discord.ButtonStyle.secondary,
                custom_id="dkp_auction:mine",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> "MyBidsButton":
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        await send_my_bids(interaction)


class BrowseButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"dkp_auction:browse",
):
    """Opens a private picker of open auctions (on the Auction House panel)."""

    def __init__(self) -> None:
        super().__init__(
            discord.ui.Button(
                label="Browse & bid",
                emoji="🛒",
                style=discord.ButtonStyle.primary,
                custom_id="dkp_auction:browse",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> "BrowseButton":
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        await send_browser(interaction)


class AuctionPicker(discord.ui.Select[Any]):
    """Dropdown of open auctions; picking one shows its card with bid buttons."""

    def __init__(self, open_auctions: list[Auction], highs: dict[int, int]) -> None:
        options = [
            discord.SelectOption(
                label=f"#{a.id} {a.item_name}"[:100],
                value=str(a.id),
                description=(
                    f"High bid {highs[a.id]:,} DKP"
                    if a.id in highs
                    else f"Starts at {a.min_bid:,} DKP"
                )[:100],
            )
            for a in open_auctions[:25]
        ]
        super().__init__(placeholder="Pick an item to bid on", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        auction = await auctions.get_auction_by_id(int(self.values[0]))
        if auction is None or not auction.is_open:
            await interaction.response.send_message(
                "❌ That auction just closed.", ephemeral=True
            )
            return
        top = await auctions.get_top_bids(auction.id, TOP_BIDS_SHOWN)
        await interaction.response.send_message(
            embed=build_auction_embed(auction, top, on_listing=False),
            view=auction_view(auction.id),
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )


def auction_view(auction_id: int) -> discord.ui.View:
    """Buttons attached to an open auction's message."""
    view = discord.ui.View(timeout=None)
    view.add_item(AuctionBidButton(auction_id))
    view.add_item(AuctionQuickBidButton(auction_id))
    view.add_item(MyBidsButton())
    return view


def panel_view() -> discord.ui.View:
    """Buttons on the Auction House panel."""
    view = discord.ui.View(timeout=None)
    view.add_item(BrowseButton())
    view.add_item(MyBidsButton())
    return view


async def _highs(open_auctions: list[Auction]) -> dict[int, int]:
    highs: dict[int, int] = {}
    for a in open_auctions:
        high = await auctions.get_high_bid(a.id)
        if high is not None:
            highs[a.id] = high.amount
    return highs


def build_panel_embed(
    open_auctions: list[Auction], highs: dict[int, int]
) -> discord.Embed:
    """The Auction House panel: every open auction at a glance."""
    if open_auctions:
        lines = []
        for a in open_auctions[:PANEL_SHOWN]:
            price = (
                f"high **{highs[a.id]:,}**"
                if a.id in highs
                else f"starts **{a.min_bid:,}**"
            )
            url = listing_url(a)
            name = f"[{a.item_name}]({url})" if url else a.item_name
            lines.append(f"`#{a.id}` {name} · {price} · ends <t:{a.ends_at}:R>")
        if len(open_auctions) > PANEL_SHOWN:
            lines.append(f"…and {len(open_auctions) - PANEL_SHOWN} more")
        body = "\n".join(lines)
    else:
        body = "No auctions are running right now. New ones show up here."
    embed = discord.Embed(
        title="🏛️ Auction House",
        description=body[:4000],
        color=AUCTION_COLOR,
    )
    embed.set_footer(
        text="Spend DKP on loot from missions and org events · Only the winner pays"
    )
    return embed


async def send_browser(interaction: discord.Interaction) -> None:
    """Private dropdown of open auctions."""
    guild = interaction.guild
    if guild is None:
        return
    open_auctions = await auctions.list_open_auctions(guild.id)
    if not open_auctions:
        await interaction.response.send_message(
            "There are no open auctions right now.", ephemeral=True
        )
        return
    view = discord.ui.View(timeout=300)
    view.add_item(AuctionPicker(open_auctions, await _highs(open_auctions)))
    balance, held = await auctions.get_available(guild.id, interaction.user.id)
    await interaction.response.send_message(
        f"💰 You have **{max(balance - held, 0):,}** DKP free to bid. Pick an item:",
        view=view,
        ephemeral=True,
    )


async def send_my_bids(interaction: discord.Interaction) -> None:
    """Private summary of the member's DKP and their bids."""
    guild = interaction.guild
    if guild is None:
        return
    balance, held = await auctions.get_available(guild.id, interaction.user.id)
    mine = await auctions.get_member_bids(guild.id, interaction.user.id)
    embed = discord.Embed(title="📋 My bids", color=AUCTION_COLOR)
    embed.add_field(name="Balance", value=f"{balance:,} DKP", inline=True)
    embed.add_field(name="Held by bids", value=f"{held:,} DKP", inline=True)
    embed.add_field(
        name="Free to bid", value=f"**{max(balance - held, 0):,}** DKP", inline=True
    )
    if mine:
        lines = []
        for b in mine:
            state = "🟢 Leading" if b.leading else f"🔴 Outbid (high {b.high_bid:,})"
            url = listing_url(b.auction)
            name = f"[{b.auction.item_name}]({url})" if url else b.auction.item_name
            lines.append(
                f"`#{b.auction.id}` {name} · your bid {b.my_bid:,} · {state} · "
                f"ends <t:{b.auction.ends_at}:R>"
            )
        embed.description = "\n".join(lines)[:4000]
    else:
        embed.description = "You haven't bid on any open auctions."
    await interaction.response.send_message(
        embed=embed, ephemeral=True, allowed_mentions=NO_PINGS
    )


async def refresh_panel(client: Any, guild_id: int) -> None:
    """Re-render the guild's Auction House panel, if one was posted."""
    try:
        panel = await auctions.get_panel(guild_id)
    except Exception:
        return
    if panel is None:
        return
    channel_id, message_id = panel
    channel = client.get_channel(channel_id)
    if channel is None or not hasattr(channel, "get_partial_message"):
        return
    open_auctions = await auctions.list_open_auctions(guild_id)
    try:
        await channel.get_partial_message(message_id).edit(
            embed=build_panel_embed(open_auctions, await _highs(open_auctions)),
            view=panel_view(),
            allowed_mentions=NO_PINGS,
        )
    except discord.NotFound:
        await auctions.clear_panel(guild_id)
    except discord.HTTPException as exc:
        logger.warning(
            "Couldn't refresh auction panel",
            extra={"guild_id": guild_id, "error": str(exc)},
        )


async def get_host_role_ids(bot: Any, guild_id: int) -> list[int]:
    """Roles allowed to run auctions without being moderators."""
    config = getattr(getattr(bot, "services", None), "config", None)
    if config is None:
        return []
    try:
        raw = await config.get_guild_setting(guild_id, HOST_ROLES_KEY, [])
    except Exception:
        return []
    return [int(r) for r in (raw or []) if str(r).isdigit()]


async def can_host(bot: Any, interaction: discord.Interaction) -> bool:
    """Moderator+ or a member of a configured auction host role."""
    member = interaction.user
    guild = interaction.guild
    if guild is None or not isinstance(member, discord.Member):
        return False
    level = await get_permission_level(bot, member, guild)
    if level >= PermissionLevel.MODERATOR:
        return True
    host_ids = set(await get_host_role_ids(bot, guild.id))
    return any(role.id in host_ids for role in getattr(member, "roles", []))


async def refresh_auction_message(client: Any, auction: Auction) -> None:
    """Re-render the auction's posted message. Failures are logged, not raised."""
    channel = (
        client.get_channel(auction.channel_id)
        if auction.channel_id is not None and auction.message_id is not None
        else None
    )
    if channel is None or not hasattr(channel, "get_partial_message"):
        await refresh_panel(client, auction.guild_id)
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
    await refresh_panel(client, auction.guild_id)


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

    async def _require_host(self, interaction: discord.Interaction) -> bool:
        if await can_host(self.bot, interaction):
            return True
        await interaction.response.send_message(
            "❌ Only staff or auction hosts can run auctions.", ephemeral=True
        )
        return False

    # -- Officer commands ------------------------------------------------

    @app_commands.command(
        name="panel",
        description="Post the Auction House panel members browse and bid from",
    )
    @app_commands.describe(channel="Where to post it (defaults to this channel)")
    @app_commands.guild_only()
    async def panel(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        """Post (or move) the guild's live Auction House panel."""
        guild = interaction.guild
        target = channel or interaction.channel
        if guild is None or not await self._require_host(interaction):
            return
        if target is None or not hasattr(target, "send"):
            await interaction.response.send_message(
                "❌ Run this in a server text channel.", ephemeral=True
            )
            return
        open_auctions = await auctions.list_open_auctions(guild.id)
        try:
            message = await target.send(
                embed=build_panel_embed(open_auctions, await _highs(open_auctions)),
                view=panel_view(),
                allowed_mentions=NO_PINGS,
            )
        except discord.HTTPException:
            await interaction.response.send_message(
                "❌ I couldn't post in that channel.", ephemeral=True
            )
            return
        await auctions.set_panel(guild.id, message.channel.id, message.id)
        await interaction.response.send_message(
            "✅ Auction House panel posted. It updates by itself as auctions "
            "open, get bids and close.",
            ephemeral=True,
        )

    @app_commands.command(
        name="host-role",
        description="Let a role (e.g. event coordinators) run auctions, or remove it",
    )
    @app_commands.describe(role="Role to add or remove as auction hosts")
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.MODERATOR)
    async def host_role(
        self, interaction: discord.Interaction, role: discord.Role
    ) -> None:
        """Toggle a role in the auction host list."""
        guild = interaction.guild
        config = getattr(getattr(self.bot, "services", None), "config", None)
        if guild is None or config is None:
            await interaction.response.send_message(
                "❌ Settings aren't available right now.", ephemeral=True
            )
            return
        current = await get_host_role_ids(self.bot, guild.id)
        if role.id in current:
            current.remove(role.id)
            verb = "can no longer"
        else:
            current.append(role.id)
            verb = "can now"
        await config.set_guild_setting(guild.id, HOST_ROLES_KEY, current)
        listed = ", ".join(f"<@&{r}>" for r in current) or "none"
        await interaction.response.send_message(
            f"✅ {role.mention} {verb} create, close and cancel auctions.\n"
            f"Auction host roles: {listed}",
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )

    @app_commands.command(name="create", description="List an item for DKP bidding")
    @app_commands.describe(
        item="What is being auctioned",
        min_bid="Lowest opening bid in DKP",
        duration="How long it runs, e.g. 30m, 2h, 1d (default 24h)",
        increment="Smallest raise over the high bid (default 1)",
        description="Details: where it came from, condition, handover",
        channel="Where to post it (defaults to this channel)",
        image="Picture of the item (PNG, JPG, GIF or WEBP, up to 8 MB)",
    )
    @app_commands.guild_only()
    async def create(  # noqa: PLR0917
        self,
        interaction: discord.Interaction,
        item: app_commands.Range[str, 1, MAX_ITEM_NAME_LENGTH],
        min_bid: app_commands.Range[int, 1, MAX_ADJUSTMENT],
        duration: str = "24h",
        increment: app_commands.Range[int, 1, MAX_ADJUSTMENT] = 1,
        description: app_commands.Range[str, 0, MAX_DESCRIPTION_LENGTH] = "",
        channel: discord.TextChannel | None = None,
        image: discord.Attachment | None = None,
    ) -> None:
        """Create an auction and post its live listing with bid buttons."""
        if not await self._require_host(interaction):
            return
        guild = interaction.guild
        target = channel or interaction.channel
        if guild is None or target is None or not hasattr(target, "send"):
            await interaction.response.send_message(
                "❌ Run this in a server text channel.", ephemeral=True
            )
            return
        image_filename: str | None = None
        if image is not None:
            ext = (
                image.filename.rsplit(".", 1)[-1].lower()
                if "." in image.filename
                else ""
            )
            if ext not in {"png", "jpg", "jpeg", "gif", "webp"}:
                await interaction.response.send_message(
                    "❌ The picture must be a PNG, JPG, GIF or WEBP.", ephemeral=True
                )
                return
            if image.size > MAX_IMAGE_BYTES:
                await interaction.response.send_message(
                    "❌ The picture must be 8 MB or smaller.", ephemeral=True
                )
                return
            image_filename = f"item.{ext}"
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
                image_filename=image_filename,
            )
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return

        embed = build_auction_embed(auction, [])
        view = auction_view(auction.id)
        extra: dict[str, Any] = {}
        message: discord.Message
        try:
            if image is not None and image_filename is not None:
                extra["file"] = await image.to_file(filename=image_filename)
            if channel is None:
                await interaction.response.send_message(
                    embed=embed, view=view, allowed_mentions=NO_PINGS, **extra
                )
                message = await interaction.original_response()
            else:
                message = await channel.send(
                    embed=embed, view=view, allowed_mentions=NO_PINGS, **extra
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
        await refresh_panel(interaction.client, guild.id)

    @app_commands.command(
        name="close", description="End an auction now and charge the winner"
    )
    @app_commands.describe(auction="Auction to end")
    @app_commands.guild_only()
    async def close(self, interaction: discord.Interaction, auction: int) -> None:
        guild = interaction.guild
        if guild is None or not await self._require_host(interaction):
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
    async def cancel(self, interaction: discord.Interaction, auction: int) -> None:
        guild = interaction.guild
        if guild is None or not await self._require_host(interaction):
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
            embed=build_auction_embed(found, top, on_listing=False),
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )

    @app_commands.command(
        name="wallet",
        description="Your DKP, what your bids hold, and how each bid stands",
    )
    @app_commands.guild_only()
    async def wallet(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            return
        await send_my_bids(interaction)

    close.autocomplete("auction")(_open_auction_autocomplete)
    cancel.autocomplete("auction")(_open_auction_autocomplete)
    bid.autocomplete("auction")(_open_auction_autocomplete)


DYNAMIC_ITEMS = (AuctionBidButton, AuctionQuickBidButton, MyBidsButton, BrowseButton)


class AuctionCog(commands.Cog):
    """Registers /auction, the persistent bid buttons, and the closing timer."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.group = AuctionCommands(bot)

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self.group)
        self.bot.add_dynamic_items(*DYNAMIC_ITEMS)
        self.close_due_auctions.start()
        logger.info("Loaded AuctionCommands")

    async def cog_unload(self) -> None:
        self.close_due_auctions.cancel()
        self.bot.remove_dynamic_items(*DYNAMIC_ITEMS)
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
