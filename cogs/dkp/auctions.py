"""/auction slash commands and buttons: the DKP auction house.

Staff or auction hosts (event coordinators) list items earned on missions or
org events. Members bid DKP from buttons and pop-ups on the listing or from
the Auction House panel; the winner is charged through the DKP ledger when
the timer runs out.
"""

import re
import time
from dataclasses import replace
from datetime import datetime
from typing import Any, ClassVar

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.dkp.access import pool_autocomplete
from helpers.decorators import require_permission_level
from helpers.permissions_helper import PermissionLevel, get_permission_level
from services import auction_modes as modes
from services import dkp_auction_service as auctions
from services import dkp_pools, ops_service
from services.auction_modes import BidSettings
from services.dkp_auction_service import (
    MAX_DESCRIPTION_LENGTH,
    MAX_ITEM_NAME_LENGTH,
    Auction,
    Bid,
    CloseResult,
    Session,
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
    auctions.STATUS_AWAITING_PICK: "Waiting for officers to pick",
    auctions.STATUS_SOLD: "Sold",
    auctions.STATUS_UNSOLD: "Ended with no valid bids",
    auctions.STATUS_CANCELLED: "Cancelled",
}


# ----------------------------------------------------------------------
# Embeds and views
# ----------------------------------------------------------------------


QUICK_DURATION = "5m"
"""Default length of an item listed in a running session (quick auction)."""
LONG_DURATION = "24h"
"""Default length of an item listed outside a session (long auction)."""


def listing_url(auction: Auction) -> str | None:
    """Jump link to the auction's posted listing."""
    if auction.channel_id is None or auction.message_id is None:
        return None
    return (
        f"https://discord.com/channels/{auction.guild_id}/"
        f"{auction.channel_id}/{auction.message_id}"
    )


_KIND_LABEL = {
    modes.KIND_CLAIM: "Claimed",
    modes.KIND_NEED: "Need",
    modes.KIND_GREED: "Greed",
    modes.KIND_INTEREST: "Interested",
}


def _entry_line(index: int, entry: Bid) -> str:
    if entry.kind == modes.KIND_BID:
        return f"`{index}.` <@{entry.user_id}> · {entry.amount:,}"
    text = f"`{index}.` <@{entry.user_id}> · {_KIND_LABEL.get(entry.kind, entry.kind)}"
    if entry.roll is not None:
        text += f" · rolled **{entry.roll}**"
    return text


def build_auction_embed(
    auction: Auction,
    top_bids: list[Bid],
    *,
    on_listing: bool = True,
    entries: list[Bid] | None = None,
) -> discord.Embed:
    """Render the live (or final) state of an auction.

    Args:
        top_bids: Highest bids first (open highest-bid auctions).
        entries: Every member's entry; used by sealed and non-bid modes.

    AI Notes:
        The item picture is uploaded with the listing message and referenced
        as ``attachment://``; that only resolves on the listing itself, so
        copies shown elsewhere (``on_listing=False``) link to it instead.
        Sealed auctions show only a count while open and every bid after.
    """
    settings = auction.settings
    all_entries = entries if entries is not None else list(top_bids)
    hidden = settings.sealed and auction.is_open
    high = top_bids[0] if top_bids and not hidden else None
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
        paid = (
            f"for **{auction.final_price:,}** DKP" if auction.final_price else "(free)"
        )
        embed.add_field(
            name="Winner", value=f"<@{auction.winner_id}> {paid}", inline=False
        )
    elif not settings.takes_amounts:
        embed.add_field(
            name="Price",
            value=f"**{auction.price:,}** DKP" if auction.price else "Free",
            inline=True,
        )
    elif hidden:
        embed.add_field(
            name="Sealed bids",
            value=f"**{len(all_entries)}** so far · min **{auction.min_bid:,}** DKP",
            inline=True,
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
        if settings.takes_amounts and not hidden:
            nxt = auctions.next_minimum_bid(auction, high.amount if high else None)
            embed.add_field(name="Next bid", value=f"{nxt:,}+ DKP", inline=True)
        embed.add_field(
            name="Ends",
            value=f"<t:{auction.ends_at}:R> (<t:{auction.ends_at}:f>)",
            inline=True,
        )

    if settings != BidSettings():
        embed.add_field(
            name="How it works",
            value=settings.summary(auction.price if settings.uses_set_price else None),
            inline=False,
        )

    if settings.takes_amounts and not hidden:
        shown = (
            top_bids
            if not settings.sealed
            else sorted(all_entries, key=lambda b: (-b.amount, b.created_at))
        )
        if shown:
            lines = [
                _entry_line(i, b) for i, b in enumerate(shown[:TOP_BIDS_SHOWN], start=1)
            ]
            embed.add_field(name="Top bids", value="\n".join(lines), inline=False)
    elif not settings.takes_amounts and all_entries:
        if hidden:
            embed.add_field(
                name="Entries", value=f"**{len(all_entries)}** so far", inline=False
            )
        else:
            ordered = sorted(
                all_entries,
                key=lambda b: (
                    0 if b.kind == modes.KIND_NEED else 1,
                    -(b.roll or 0),
                    b.created_at,
                ),
            )
            lines = [_entry_line(i, b) for i, b in enumerate(ordered[:15], start=1)]
            if len(ordered) > 15:
                lines.append(f"…and {len(ordered) - 15} more")
            embed.add_field(name="Entries", value="\n".join(lines), inline=False)

    embed.add_field(name="Listed by", value=f"<@{auction.created_by}>", inline=True)
    if auction.op_id is not None:
        embed.add_field(name="From op", value=f"#{auction.op_id}", inline=True)
    if auction.image_filename and on_listing:
        embed.set_image(url=f"attachment://{auction.image_filename}")
    elif not on_listing and (url := listing_url(auction)):
        embed.add_field(name="Listing", value=f"[Open listing]({url})", inline=True)
    if auction.is_open:
        embed.set_footer(text=_open_footer(auction))
    elif auction.transaction_id:
        embed.set_footer(text=f"DKP entry #{auction.transaction_id}")
    return embed


async def render_embed(auction: Auction, *, on_listing: bool = True) -> discord.Embed:
    """Fetch an auction's bids/entries and render its embed."""
    entries = await auctions.get_entries(auction.id)
    top = await auctions.get_top_bids(auction.id, TOP_BIDS_SHOWN)
    return build_auction_embed(auction, top, on_listing=on_listing, entries=entries)


def _open_footer(auction: Auction) -> str:
    settings = auction.settings
    if settings.winner == modes.WINNER_HIGH_BID:
        if settings.sealed:
            pays = (
                "the second-highest bid"
                if settings.price == modes.PRICE_SECOND
                else "their bid"
            )
            return f"Bids stay hidden until close · Winner pays {pays} · You can change your bid"
        late = (
            " · Bids in the last 2 min extend the timer" if settings.anti_snipe else ""
        )
        return f"Min raise {auction.increment:,}{late} · Only the winner pays"
    if settings.winner == modes.WINNER_FIRST_CLAIM:
        return "First member to claim it wins"
    if settings.winner == modes.WINNER_HIGH_BALANCE:
        return "At close, the interested member with the highest balance wins"
    if settings.winner == modes.WINNER_ROLL:
        return "Rolls happen at close · Need beats Greed · DKP breaks ties"
    return "Officers pick the winner after close · Only the winner pays"


class AuctionBidButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"dkp_auction:bid:(?P<id>\d+)",
):
    """Opens a modal to bid a custom amount. Survives restarts."""

    def __init__(self, auction_id: int, label: str = "Bid") -> None:
        super().__init__(
            discord.ui.Button(
                label=label,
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


class AuctionEntryButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"dkp_auction:enter:(?P<kind>[a-z]+):(?P<id>\d+)",
):
    """Claim, Need, Greed or Interested on a non-bid auction."""

    _LOOK: ClassVar[dict[str, tuple[str, str, discord.ButtonStyle]]] = {
        modes.KIND_CLAIM: ("Claim", "🛒", discord.ButtonStyle.success),
        modes.KIND_NEED: ("Need", "🎯", discord.ButtonStyle.primary),
        modes.KIND_GREED: ("Greed", "🎲", discord.ButtonStyle.secondary),
        modes.KIND_INTEREST: ("I'm interested", "🙋", discord.ButtonStyle.primary),
    }

    def __init__(self, auction_id: int, kind: str) -> None:
        label, emoji, style = self._LOOK.get(
            kind, (kind.title(), None, discord.ButtonStyle.secondary)
        )
        super().__init__(
            discord.ui.Button(
                label=label,
                emoji=emoji,
                style=style,
                custom_id=f"dkp_auction:enter:{kind}:{auction_id}",
            )
        )
        self.auction_id = auction_id
        self.kind = kind

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> "AuctionEntryButton":
        return cls(int(match["id"]), match["kind"])

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.kind == modes.KIND_INTEREST:
            auction = await auctions.get_auction_by_id(self.auction_id)
            if (
                auction is not None
                and auction.is_open
                and auction.settings.winner == modes.WINNER_COUNCIL
            ):
                await interaction.response.send_modal(NoteModal(auction))
                return
        await submit_bid(interaction, self.auction_id, None, kind=self.kind)


class NoteModal(discord.ui.Modal):
    """Optional note for the officers on a loot council auction."""

    def __init__(self, auction: Auction) -> None:
        super().__init__(title=f"#{auction.id}: {auction.item_name}"[:45])
        self.auction_id = auction.id
        self.note: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Why you want it (optional)",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=auctions.MAX_NOTE_LENGTH,
            placeholder="e.g. I fly logi and need it for the Polaris",
        )
        self.add_item(self.note)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await submit_bid(
            interaction,
            self.auction_id,
            None,
            kind=modes.KIND_INTEREST,
            note=str(self.note.value or ""),
        )


class WithdrawButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"dkp_auction:withdraw:(?P<id>\d+)",
):
    """Takes back a sealed bid, roll or interest entry."""

    def __init__(self, auction_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Withdraw",
                emoji="↩️",
                style=discord.ButtonStyle.secondary,
                custom_id=f"dkp_auction:withdraw:{auction_id}",
            )
        )
        self.auction_id = auction_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> "WithdrawButton":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            return
        try:
            auction = await auctions.withdraw(
                guild.id, self.auction_id, interaction.user.id
            )
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"↩️ You're out of auction #{auction.id} **{auction.item_name}**. "
            "Nothing is held for it any more.",
            ephemeral=True,
        )
        fresh = await auctions.get_auction_by_id(self.auction_id)
        if fresh is not None:
            await refresh_auction_message(interaction.client, fresh)


class PickWinnerButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"dkp_auction:pick:(?P<id>\d+)",
):
    """Lets a host pick the winner of a loot council auction."""

    def __init__(self, auction_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Pick winner",
                emoji="⚖️",
                style=discord.ButtonStyle.primary,
                custom_id=f"dkp_auction:pick:{auction_id}",
            )
        )
        self.auction_id = auction_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> "PickWinnerButton":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await can_host(interaction.client, interaction):
            await interaction.response.send_message(
                "❌ Only staff or auction hosts can pick the winner.", ephemeral=True
            )
            return
        await send_pick_menu(interaction, self.auction_id)


class PickSelect(discord.ui.Select[Any]):
    """Officer's dropdown of interested members (plus 'nobody')."""

    def __init__(self, auction: Auction, options: list[discord.SelectOption]) -> None:
        super().__init__(placeholder="Who gets it?", options=options)
        self.auction = auction

    async def callback(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            return
        choice = self.values[0]
        winner = None if choice == "none" else int(choice)
        try:
            result = await auctions.pick_winner(
                guild.id, self.auction.id, winner, interaction.user.id
            )
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_message(
            "✅ Winner picked." if winner else "✅ Closed with no winner.",
            ephemeral=True,
        )
        await announce_close(interaction.client, result)


async def send_pick_menu(interaction: discord.Interaction, auction_id: int) -> None:
    """Private list of interested members with balance, recent ops and notes."""
    guild = interaction.guild
    if guild is None:
        return
    try:
        auction = await auctions.get_auction(guild.id, auction_id)
    except DkpError as exc:
        await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
        return
    if not auction.awaiting_pick:
        await interaction.response.send_message(
            f"❌ Auction #{auction_id} isn't waiting for a pick.", ephemeral=True
        )
        return
    entries = await auctions.get_entries(auction.id)
    now = int(time.time())
    lines: list[str] = []
    options: list[discord.SelectOption] = []
    for entry in entries[:24]:
        balance, _ = await auctions.get_available(
            guild.id, entry.user_id, auction.pool_id
        )
        recent = await auctions.recent_op_count(guild.id, entry.user_id, now)
        member = (
            guild.get_member(entry.user_id) if hasattr(guild, "get_member") else None
        )
        name = getattr(member, "display_name", None) or str(entry.user_id)
        note = f" · “{entry.note}”" if entry.note else ""
        lines.append(
            f"<@{entry.user_id}> · {balance:,} DKP · {recent} ops in "
            f"{modes.RECENT_WINDOW_DAYS}d{note}"
        )
        options.append(
            discord.SelectOption(
                label=name[:100],
                value=str(entry.user_id),
                description=f"{balance:,} DKP · {recent} recent ops"[:100],
            )
        )
    options.append(discord.SelectOption(label="Nobody (close unsold)", value="none"))
    view = discord.ui.View(timeout=600)
    view.add_item(PickSelect(auction, options))
    embed = discord.Embed(
        title=f"⚖️ Pick a winner · #{auction.id} {auction.item_name}"[:256],
        description="\n".join(lines)[:4000] or "Nobody entered.",
        color=AUCTION_COLOR,
    )
    embed.set_footer(
        text=f"Price {auction.price:,} DKP" if auction.price else "Free item"
    )
    await interaction.response.send_message(
        embed=embed, view=view, ephemeral=True, allowed_mentions=NO_PINGS
    )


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
                description=_price_text(a, highs, bold=False).capitalize()[:100],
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
        await interaction.response.send_message(
            embed=await render_embed(auction, on_listing=False),
            view=auction_view(auction),
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )


def auction_view(auction: Auction | int) -> discord.ui.View:
    """Buttons attached to an open auction's message (they depend on its mode)."""
    view = discord.ui.View(timeout=None)
    if isinstance(auction, int):
        auction_id, settings = auction, BidSettings()
    else:
        auction_id, settings = auction.id, auction.settings
    if settings.takes_amounts and not settings.sealed:
        view.add_item(AuctionBidButton(auction_id))
        view.add_item(AuctionQuickBidButton(auction_id))
    elif settings.takes_amounts:
        view.add_item(AuctionBidButton(auction_id, label="Place sealed bid"))
        view.add_item(WithdrawButton(auction_id))
    else:
        for kind in modes.entry_kinds(settings):
            view.add_item(AuctionEntryButton(auction_id, kind))
        if settings.winner != modes.WINNER_FIRST_CLAIM:
            view.add_item(WithdrawButton(auction_id))
    view.add_item(MyBidsButton())
    return view


def pick_view(auction_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(PickWinnerButton(auction_id))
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
        if a.settings.sealed:
            continue  # sealed amounts stay secret until the auction closes
        high = await auctions.get_high_bid(a.id)
        if high is not None:
            highs[a.id] = high.amount
    return highs


def _price_text(a: Auction, highs: dict[int, int], *, bold: bool = True) -> str:
    """What an open auction costs right now, without revealing sealed bids."""
    mark = "**" if bold else ""
    if not a.settings.takes_amounts:
        return f"price {mark}{a.price:,}{mark}" if a.price else "free"
    if a.settings.sealed:
        return f"sealed bids, min {mark}{a.min_bid:,}{mark}"
    if a.id in highs:
        return f"high {mark}{highs[a.id]:,}{mark}"
    return f"starts {mark}{a.min_bid:,}{mark}"


def _panel_line(a: Auction, highs: dict[int, int]) -> str:
    price = _price_text(a, highs)
    url = listing_url(a)
    name = f"[{a.item_name}]({url})" if url else a.item_name
    return f"`#{a.id}` {name} · {price} · ends <t:{a.ends_at}:R>"


def build_panel_embed(
    open_auctions: list[Auction],
    highs: dict[int, int],
    sessions: list[Session] | None = None,
) -> discord.Embed:
    """The Auction House panel: every open auction at a glance.

    With sessions running, quick auctions (listed in a session) show under
    "Live now" with a link to each session's channel or thread, and the rest
    under "Long auctions".
    """
    sessions = sessions or []
    live_ids = {s.id for s in sessions}
    live = [a for a in open_auctions if a.session_id in live_ids]
    long = [a for a in open_auctions if a.session_id not in live_ids]
    lines: list[str] = []
    if sessions:
        lines.append("**⚡ Live now**")
        for session in sessions:
            count = sum(1 for a in live if a.session_id == session.id)
            items = f"{count} item{'s' if count != 1 else ''} open"
            lines.append(
                f"🔴 <#{session.channel_id}> · session #{session.id} · {items}"
            )
        lines.extend(_panel_line(a, highs) for a in live[:PANEL_SHOWN])
        lines.append("")
        lines.append("**📅 Long auctions**")
        if not long:
            lines.append("None right now.")
    shown = long[: max(PANEL_SHOWN - len(live), 0)] if sessions else long[:PANEL_SHOWN]
    lines.extend(_panel_line(a, highs) for a in shown)
    hidden = len(open_auctions) - min(len(live), PANEL_SHOWN) - len(shown)
    if hidden > 0:
        lines.append(f"…and {hidden} more")
    if not open_auctions and not sessions:
        lines = ["No auctions are running right now. New ones show up here."]
    embed = discord.Embed(
        title="🏛️ Auction House",
        description="\n".join(lines)[:4000],
        color=AUCTION_COLOR,
    )
    embed.set_footer(
        text="Spend DKP on loot from missions and org events · Only the winner pays"
    )
    return embed


async def _panel_embed(guild_id: int) -> discord.Embed:
    open_auctions = await auctions.list_open_auctions(guild_id)
    sessions = await auctions.list_open_sessions(guild_id)
    return build_panel_embed(open_auctions, await _highs(open_auctions), sessions)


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


def _my_bid_text(bid: auctions.MemberBid) -> tuple[str, str]:
    """A member's entry and how it stands, without revealing sealed bids."""
    settings = bid.auction.settings
    if not settings.takes_amounts:
        entry = _KIND_LABEL.get(bid.kind, bid.kind)
        if bid.auction.awaiting_pick:
            return entry, "⚖️ Officers are picking"
        return entry, "🎟️ Entered"
    entry = f"your bid {bid.my_bid:,}"
    if settings.sealed:
        return entry, "🤫 Sealed until close"
    if bid.leading:
        return entry, "🟢 Leading"
    return entry, f"🔴 Outbid (high {bid.high_bid:,})"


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
            entry, state = _my_bid_text(b)
            url = listing_url(b.auction)
            name = f"[{b.auction.item_name}]({url})" if url else b.auction.item_name
            lines.append(
                f"`#{b.auction.id}` {name} · {entry} · {state} · "
                + ("closed" if b.auction.awaiting_pick else "ends")
                + f" <t:{b.auction.ends_at}:R>"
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
    try:
        await channel.get_partial_message(message_id).edit(
            embed=await _panel_embed(guild_id),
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


async def _auction_channel(client: Any, channel_id: int) -> Any:
    """The channel or thread an auction runs in, reopening an archived thread.

    AI Notes:
        Discord archives idle threads and discord.py then drops them from its
        cache, so ``get_channel`` returns None and edits are refused. Without
        this, an item that outlives its thread would close without a result.
    """
    channel = client.get_channel(channel_id)
    if channel is None and hasattr(client, "fetch_channel"):
        try:
            channel = await client.fetch_channel(channel_id)
        except discord.HTTPException as exc:
            logger.warning(
                "Couldn't fetch auction channel",
                extra={"channel_id": channel_id, "error": str(exc)},
            )
            return None
    if isinstance(channel, discord.Thread) and channel.archived:
        try:
            channel = await channel.edit(archived=False)
        except discord.HTTPException as exc:
            logger.warning(
                "Couldn't reopen auction thread",
                extra={"channel_id": channel_id, "error": str(exc)},
            )
    return channel


async def refresh_auction_message(client: Any, auction: Auction) -> None:
    """Re-render the auction's posted message. Failures are logged, not raised."""
    channel = (
        await _auction_channel(client, auction.channel_id)
        if auction.channel_id is not None and auction.message_id is not None
        else None
    )
    if channel is None or not hasattr(channel, "get_partial_message"):
        await refresh_panel(client, auction.guild_id)
        return
    try:
        await channel.get_partial_message(auction.message_id).edit(
            embed=await render_embed(auction),
            view=auction_view(auction) if auction.is_open else None,
            allowed_mentions=NO_PINGS,
        )
    except discord.HTTPException as exc:
        logger.warning(
            "Couldn't refresh auction message",
            extra={"auction_id": auction.id, "error": str(exc)},
        )
    await refresh_panel(client, auction.guild_id)


def _joined_at(user: Any) -> int | None:
    joined = getattr(user, "joined_at", None)
    return int(joined.timestamp()) if isinstance(joined, datetime) else None


async def _pool_member_problem(user: Any, guild: Any, pool_id: int) -> str | None:
    """Why the member can't use this pool's points, or None."""
    if pool_id == dkp_pools.MAIN_POOL_ID:
        return None
    pool = await dkp_pools.get_pool(guild.id, pool_id)
    if pool is None or pool.member_role_id is None:
        return None
    roles = getattr(user, "roles", None) or []
    if any(getattr(r, "id", None) == pool.member_role_id for r in roles):
        return None
    return f"This auction is for the **{pool.name}** pool, and you're not in it."


async def submit_bid(
    interaction: discord.Interaction,
    auction_id: int,
    amount: int | None,
    *,
    kind: str | None = None,
    note: str = "",
) -> None:
    """Shared bid/entry flow for the buttons, the modals and /auction bid."""
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message(
            "❌ Bids can only be placed in a server.", ephemeral=True
        )
        return
    if getattr(interaction.user, "bot", False):
        await interaction.response.send_message("❌ Bots can't bid.", ephemeral=True)
        return
    found = await auctions.get_auction_by_id(auction_id)
    if found is not None:
        problem = await _pool_member_problem(interaction.user, guild, found.pool_id)
        if problem:
            await interaction.response.send_message(f"❌ {problem}", ephemeral=True)
            return
    try:
        result = await auctions.place_bid(
            guild.id,
            auction_id,
            interaction.user.id,
            amount,
            kind=kind,
            note=note,
            joined_at=_joined_at(interaction.user),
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

    await interaction.response.send_message(_bid_reply(result), ephemeral=True)
    if result.close is not None:
        await announce_close(interaction.client, result.close)
    else:
        await refresh_auction_message(interaction.client, result.auction)
        await post_bid_feed(interaction.client, result, interaction.user.id)


async def post_bid_feed(client: Any, result: auctions.BidResult, user_id: int) -> None:
    """Keep a bidding run-off moving.

    Quick auctions (listed in a session thread) get one line per open bid
    with the next minimum, the new end time when a late bid extended it, a
    ping for whoever was just outbid, and a one-click Bid minimum button.
    Long auctions in a normal channel stay quiet there; the outbid member
    gets a DM instead. Sealed bids, rolls and interest entries never post.
    """
    auction = result.auction
    if auction.channel_id is None:
        return
    if not auction.settings.takes_amounts or auction.settings.sealed:
        return
    outbid = result.previous_leader_id
    if outbid == user_id:
        outbid = None
    channel = client.get_channel(auction.channel_id)
    if auction.session_id is None or not isinstance(channel, discord.Thread):
        if outbid is not None:
            await _dm_outbid(client, auction, outbid, result.amount)
        return
    nxt = auctions.next_minimum_bid(auction, result.amount)
    parts = [
        f"🔼 <@{user_id}> bid **{result.amount:,}** on "
        f"`#{auction.id}` {auction.item_name} · next **{nxt:,}**+"
    ]
    if result.extended:
        parts.append(f"⏱️ late bid, now ends <t:{auction.ends_at}:R>")
    if outbid is not None:
        parts.append(f"<@{outbid}> you've been outbid")
    try:
        await channel.send(
            " · ".join(parts),
            view=runoff_view(auction.id),
            allowed_mentions=discord.AllowedMentions(
                users=[discord.Object(outbid)] if outbid is not None else False,
                roles=False,
                everyone=False,
            ),
        )
    except discord.HTTPException as exc:
        logger.warning(
            "Couldn't post bid feed line",
            extra={"auction_id": auction.id, "error": str(exc)},
        )


def runoff_view(auction_id: int) -> discord.ui.View:
    """The one-click button under each bid line in a quick auction."""
    view = discord.ui.View(timeout=None)
    view.add_item(AuctionQuickBidButton(auction_id))
    return view


async def _dm_outbid(client: Any, auction: Auction, user_id: int, amount: int) -> None:
    """Tell a member their bid on a long auction was beaten. Best effort."""
    user = client.get_user(user_id) if hasattr(client, "get_user") else None
    if user is None:
        return
    url = listing_url(auction)
    link = f" [Open listing]({url})" if url else ""
    try:
        await user.send(
            f"📉 You've been outbid on **#{auction.id} {auction.item_name}**: "
            f"**{amount:,}** DKP. It ends <t:{auction.ends_at}:R>.{link}",
            allowed_mentions=NO_PINGS,
        )
    except discord.HTTPException:
        pass


def _bid_reply(result: auctions.BidResult) -> str:
    auction = result.auction
    settings = auction.settings
    name = f"**#{auction.id} {auction.item_name}**"
    left = result.available_before - result.amount
    if result.close is not None:
        price = f"for **{result.amount:,}** DKP" if result.amount else "for free"
        return f"🎉 You claimed {name} {price}."
    if settings.takes_amounts and settings.sealed:
        return (
            f"🤫 Your sealed bid of **{result.amount:,}** DKP on {name} is in. "
            "Nobody sees it until the auction closes, and you can change it "
            f"until then. It holds {result.amount:,} DKP; {left:,} is still free."
        )
    if settings.takes_amounts:
        lines = [
            f"✅ You're the high bidder on {name} at **{result.amount:,}** DKP.",
            f"That holds {result.amount:,} DKP until you're outbid; "
            f"{left:,} DKP is still free for other auctions.",
        ]
        if result.extended:
            lines.append(f"⏱️ Late bid: the auction now ends <t:{auction.ends_at}:R>.")
        return "\n".join(lines)
    held = (
        f" It holds the price ({result.amount:,} DKP) until close."
        if result.amount
        else ""
    )
    if result.kind in (modes.KIND_NEED, modes.KIND_GREED):
        return (
            f"🎲 You rolled in as **{result.kind.title()}** on {name}. Dice are "
            f"rolled when it closes <t:{auction.ends_at}:R>.{held}"
        )
    if settings.winner == modes.WINNER_COUNCIL:
        return (
            f"🙋 You're on the list for {name}. Officers pick the winner after it "
            f"closes <t:{auction.ends_at}:R>.{held}"
        )
    return (
        f"🙋 You're on the list for {name}. When it closes <t:{auction.ends_at}:R>, "
        f"the member with the highest balance wins.{held}"
    )


async def announce_close(client: Any, result: CloseResult) -> None:
    """Update the listing and post the result in the auction's channel."""
    auction = result.auction
    await refresh_auction_message(client, auction)
    if auction.channel_id is None:
        return
    channel = await _auction_channel(client, auction.channel_id)
    if channel is None or not hasattr(channel, "send"):
        return
    view: discord.ui.View | None = None
    if auction.awaiting_pick:
        text = (
            f"⚖️ Auction #{auction.id} **{auction.item_name}** has closed. "
            f"<@{auction.created_by}> or another host: press **Pick winner**."
        )
        mentions = discord.AllowedMentions(
            users=[discord.Object(auction.created_by)], roles=False, everyone=False
        )
        view = pick_view(auction.id)
    elif result.winner_id is not None:
        paid = f"for **{result.price:,}** DKP" if result.price else "for free"
        how = ""
        if auction.settings.price == modes.PRICE_SECOND:
            how = " (second-highest bid)"
        elif auction.settings.winner == modes.WINNER_HIGH_BALANCE:
            how = " (highest balance)"
        text = (
            f"🎉 <@{result.winner_id}> won **{auction.item_name}** "
            f"(auction #{auction.id}) {paid}{how}. "
            f"<@{auction.created_by}> will arrange the handover."
        )
        mentions = discord.AllowedMentions(
            users=[discord.Object(result.winner_id)], roles=False, everyone=False
        )
    else:
        text = f"⛔ Auction #{auction.id} **{auction.item_name}** ended with no valid bids."
        mentions = NO_PINGS
    if result.rolls:
        rolled = ", ".join(f"<@{u}> {r}" for u, r in result.rolls.items())
        text += f"\n-# Rolls: {rolled}"
    if auction.settings.sealed and not auction.is_open:
        bids = sorted(
            await auctions.get_entries(auction.id),
            key=lambda b: (-b.amount, b.created_at),
        )
        if bids and auction.settings.takes_amounts:
            shown = ", ".join(f"<@{b.user_id}> {b.amount:,}" for b in bids[:10])
            text += f"\n-# Sealed bids: {shown}"
    if result.skipped_user_ids:
        skipped = ", ".join(f"<@{u}>" for u in result.skipped_user_ids)
        text += f"\n-# Skipped (not enough DKP at close): {skipped}"
    extra: dict[str, Any] = {"view": view} if view is not None else {}
    try:
        await channel.send(text, allowed_mentions=mentions, **extra)
    except discord.HTTPException as exc:
        logger.warning(
            "Couldn't announce auction result",
            extra={"auction_id": auction.id, "error": str(exc)},
        )


# ----------------------------------------------------------------------
# Auction sessions: pick the bid mode once from a dropdown
# ----------------------------------------------------------------------

CUSTOM_VALUE = "__custom__"

_VISIBILITY_OPTIONS = (
    ("open_extend", "Open bids, late bids extend the timer"),
    ("open", "Open bids, fixed end time"),
    ("sealed", "Sealed bids (hidden until close)"),
)
_WHO_OPTIONS = (
    ("pool", "Anyone in the pool"),
    ("op", "Only this op's attendees"),
    ("recent:1", "1+ ops in the last 30 days"),
    ("recent:2", "2+ ops in the last 30 days"),
    ("recent:4", "4+ ops in the last 30 days"),
    ("new:30", "Joined in the last 30 days"),
    ("new:60", "Joined in the last 60 days"),
)


def _who_value(settings: BidSettings) -> str:
    if settings.eligibility == modes.ELIGIBLE_RECENT:
        return f"recent:{settings.recent_ops}"
    if settings.eligibility == modes.ELIGIBLE_NEW:
        return f"new:{settings.new_days}"
    return settings.eligibility


def _apply_who(settings: BidSettings, value: str) -> BidSettings:
    if value.startswith("recent:"):
        return replace(
            settings, eligibility=modes.ELIGIBLE_RECENT, recent_ops=int(value[7:])
        )
    if value.startswith("new:"):
        return replace(
            settings, eligibility=modes.ELIGIBLE_NEW, new_days=int(value[4:])
        )
    return replace(settings, eligibility=value)


def build_session_embed(
    session: Session,
    pool_name: str,
    saved: dict[str, BidSettings],
    *,
    threaded: bool = False,
) -> discord.Embed:
    label = modes.preset_label(session.preset, saved)
    embed = discord.Embed(
        title=f"🔨 Auction session #{session.id}: {label}",
        description=session.settings.summary(),
        color=AUCTION_COLOR,
    )
    embed.add_field(name="Pool", value=pool_name, inline=True)
    if session.op_id is not None:
        embed.add_field(name="Op", value=f"#{session.op_id}", inline=True)
    embed.add_field(name="Host", value=f"<@{session.started_by}>", inline=True)
    embed.set_footer(
        text=(
            "Quick auctions run in the thread below until /auction session end"
            if threaded
            else "Every item listed in this channel uses this mode until "
            "/auction session end"
        )
    )
    return embed


def build_session_summary(session: Session, listed: list[Auction]) -> discord.Embed:
    """Every item from a session and how it went."""
    lines = []
    spent = 0
    for a in listed:
        if a.status == auctions.STATUS_SOLD:
            paid = f"{a.final_price:,} DKP" if a.final_price else "free"
            lines.append(f"`#{a.id}` {a.item_name} → <@{a.winner_id}> ({paid})")
            spent += a.final_price or 0
        elif a.is_open:
            lines.append(
                f"`#{a.id}` {a.item_name} · still open, ends <t:{a.ends_at}:R>"
            )
        elif a.awaiting_pick:
            lines.append(f"`#{a.id}` {a.item_name} · waiting for officers to pick")
        else:
            lines.append(
                f"`#{a.id}` {a.item_name} · {_STATUS_LABEL.get(a.status, a.status)}"
            )
    embed = discord.Embed(
        title=f"📜 Auction session #{session.id} ended",
        description="\n".join(lines)[:4000] or "No items were listed.",
        color=SOLD_COLOR,
    )
    embed.add_field(name="Items", value=str(len(listed)), inline=True)
    embed.add_field(name="DKP spent", value=f"{spent:,}", inline=True)
    embed.set_footer(text="Items still open keep running until they close.")
    return embed


class SessionSetup:
    """What a host chose before picking the mode."""

    def __init__(
        self,
        *,
        host_id: int,
        guild_id: int,
        channel: Any,
        pool: dkp_pools.Pool,
        op_id: int | None,
        config: auctions.PoolAuctionConfig,
        use_thread: bool = True,
    ) -> None:
        self.use_thread = use_thread
        self.host_id = host_id
        self.guild_id = guild_id
        self.channel = channel
        self.pool = pool
        self.op_id = op_id
        self.config = config


async def _start_session_from(
    interaction: discord.Interaction,
    setup: SessionSetup,
    preset: str,
    settings: BidSettings,
) -> None:
    """Create the session, post its banner and confirm to the host."""
    try:
        session = await auctions.start_session(
            guild_id=setup.guild_id,
            channel_id=setup.channel.id,
            pool_id=setup.pool.id,
            preset=preset,
            settings=settings,
            started_by=setup.host_id,
            op_id=setup.op_id,
        )
    except DkpError as exc:
        await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
        return
    threaded = setup.use_thread and isinstance(setup.channel, discord.TextChannel)
    embed = build_session_embed(
        session, setup.pool.name, setup.config.presets, threaded=threaded
    )
    where = setup.channel
    try:
        message = await setup.channel.send(embed=embed, allowed_mentions=NO_PINGS)
        await auctions.set_session_message(session.id, message.id)
        if threaded:
            where = await _open_session_thread(message, session)
    except discord.HTTPException:
        pass
    await interaction.response.edit_message(
        content=(
            f"✅ Auction session #{session.id} started in "
            f"{getattr(where, 'mention', 'the channel')} "
            f"with **{modes.preset_label(preset, setup.config.presets)}**. "
            f"Use `/auction create` there to list items; each runs "
            f"**{QUICK_DURATION}** unless you set `duration`."
        ),
        embed=None,
        view=None,
    )
    await refresh_panel(interaction.client, setup.guild_id)


def _thread_name(session: Session) -> str:
    if session.op_id is not None:
        return f"Loot · Op #{session.op_id} · session #{session.id}"
    return f"Loot · session #{session.id}"


async def _open_session_thread(message: discord.Message, session: Session) -> Any:
    """Start the session's thread on its banner and move the session into it.

    Returns the thread, or the original channel when Discord refuses (the
    session then simply runs in the channel as before).
    """
    try:
        thread = await message.create_thread(
            name=_thread_name(session), auto_archive_duration=1440
        )
    except discord.HTTPException as exc:
        logger.warning(
            "Couldn't open auction session thread; using the channel",
            extra={"session_id": session.id, "error": str(exc)},
        )
        return message.channel
    await auctions.move_session(session.id, thread.id)
    try:
        await thread.send(
            f"🔨 Quick auctions for session #{session.id} run here. List items with "
            f"`/auction create` in this thread; each runs **{QUICK_DURATION}** "
            "unless you set `duration`. Bids show up below as they come in.",
            allowed_mentions=NO_PINGS,
        )
    except discord.HTTPException:
        pass
    return thread


class PresetSelect(discord.ui.Select[Any]):
    """The preset dropdown: built-ins, the pool's saved presets, then Custom."""

    def __init__(self, setup: SessionSetup) -> None:
        self.setup = setup
        default = setup.config.default_preset
        options: list[discord.SelectOption] = [
            discord.SelectOption(
                label=p.label,
                value=p.key,
                description=p.describe[:100],
                default=p.key == default,
            )
            for p in modes.BUILTIN_PRESETS
        ]
        for name, saved in list(setup.config.presets.items())[:16]:
            key = f"custom:{name}"
            options.append(
                discord.SelectOption(
                    label=name[:100],
                    value=key,
                    description=saved.summary()[:100],
                    default=key == default,
                    emoji="⭐",
                )
            )
        options.append(
            discord.SelectOption(
                label="Custom...",
                value=CUSTOM_VALUE,
                description="Pick each setting yourself (and save it)",
                emoji="🛠️",
            )
        )
        super().__init__(placeholder="Pick the bid mode", options=options[:25])

    async def callback(self, interaction: discord.Interaction) -> None:
        value = self.values[0]
        if value == CUSTOM_VALUE:
            view = CustomSettingsView(self.setup)
            await interaction.response.edit_message(
                content=view.describe(), embed=None, view=view
            )
            return
        try:
            settings = modes.resolve_preset(value, self.setup.config.presets)
        except modes.SettingsError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await _start_session_from(interaction, self.setup, value, settings)


class _SettingSelect(discord.ui.Select[Any]):
    def __init__(  # noqa: PLR0917
        self,
        parent: "CustomSettingsView",
        name: str,
        placeholder: str,
        choices: tuple[tuple[str, str], ...],
        current: str,
        row: int,
    ) -> None:
        self.parent_view = parent
        self.name = name
        super().__init__(
            placeholder=placeholder,
            options=[
                discord.SelectOption(label=label, value=value, default=value == current)
                for value, label in choices
            ],
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        self.parent_view.choose(self.name, self.values[0])
        await interaction.response.edit_message(
            content=self.parent_view.describe(), view=self.parent_view
        )


class CustomSettingsView(discord.ui.View):
    """One dropdown per setting, then Start or Save & start."""

    def __init__(self, setup: SessionSetup) -> None:
        super().__init__(timeout=900)
        self.setup = setup
        self.settings = BidSettings()
        self._rebuild()

    def choose(self, name: str, value: str) -> None:
        if name == "visibility":
            self.settings = replace(
                self.settings,
                sealed=value == "sealed",
                anti_snipe=value == "open_extend",
            )
        elif name == "winner":
            price = self.settings.price
            if value == modes.WINNER_HIGH_BID and price not in (
                modes.PRICE_OWN,
                modes.PRICE_SECOND,
            ):
                price = modes.PRICE_OWN
            elif value != modes.WINNER_HIGH_BID and price in (
                modes.PRICE_OWN,
                modes.PRICE_SECOND,
            ):
                price = modes.PRICE_FIXED
            self.settings = replace(self.settings, winner=value, price=price)
        elif name == "price":
            self.settings = replace(self.settings, price=value)
        elif name == "who":
            self.settings = _apply_who(self.settings, value)
        self._rebuild()

    def _rebuild(self) -> None:
        self.clear_items()
        s = self.settings
        visibility = (
            "sealed" if s.sealed else ("open_extend" if s.anti_snipe else "open")
        )
        self.add_item(
            _SettingSelect(
                self, "visibility", "Bids", _VISIBILITY_OPTIONS, visibility, 0
            )
        )
        self.add_item(
            _SettingSelect(
                self,
                "winner",
                "Who wins",
                tuple(modes.WINNER_LABELS.items()),
                s.winner,
                1,
            )
        )
        prices = (
            (modes.PRICE_OWN, modes.PRICE_SECOND)
            if s.takes_amounts
            else (modes.PRICE_FIXED, modes.PRICE_FREE)
        )
        self.add_item(
            _SettingSelect(
                self,
                "price",
                "What the winner pays",
                tuple((p, modes.PRICE_LABELS[p]) for p in prices),
                s.price,
                2,
            )
        )
        self.add_item(
            _SettingSelect(self, "who", "Who can bid", _WHO_OPTIONS, _who_value(s), 3)
        )
        start: discord.ui.Button[Any] = discord.ui.Button(
            label="Start session", style=discord.ButtonStyle.success, row=4
        )
        start.callback = self._start  # type: ignore[method-assign]
        save: discord.ui.Button[Any] = discord.ui.Button(
            label="Save as preset & start", style=discord.ButtonStyle.primary, row=4
        )
        save.callback = self._save  # type: ignore[method-assign]
        self.add_item(start)
        self.add_item(save)

    def describe(self) -> str:
        return (
            "🛠️ **Custom bid mode**: pick each setting, then start.\n"
            f"Now: {self.settings.summary()}\n"
            "-# For a set-price mode, the price is the amount you give "
            "`/auction create`."
        )

    async def _start(self, interaction: discord.Interaction) -> None:
        try:
            self.settings.validate()
        except modes.SettingsError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        key = modes.matching_preset(self.settings, self.setup.config.presets)
        await _start_session_from(interaction, self.setup, key, self.settings)

    async def _save(self, interaction: discord.Interaction) -> None:
        try:
            self.settings.validate()
        except modes.SettingsError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_modal(SavePresetModal(self))


class SavePresetModal(discord.ui.Modal):
    """Names a custom preset, saves it to the pool, then starts the session."""

    def __init__(self, view: CustomSettingsView) -> None:
        super().__init__(title="Save this bid mode")
        self.settings_view = view
        self.name: discord.ui.TextInput[Any] = discord.ui.TextInput(
            label="Preset name",
            placeholder="e.g. Ironclad loot night",
            max_length=modes.MAX_PRESET_NAME,
        )
        self.add_item(self.name)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        setup = self.settings_view.setup
        try:
            saved = await auctions.save_preset(
                setup.guild_id,
                setup.pool.id,
                str(self.name.value),
                self.settings_view.settings,
                interaction.user.id,
            )
        except modes.SettingsError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        setup.config = await auctions.get_pool_config(setup.guild_id, setup.pool.id)
        await _start_session_from(
            interaction, setup, f"custom:{saved}", self.settings_view.settings
        )


async def preset_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Built-in presets plus the pool's saved ones."""
    guild = interaction.guild
    saved: dict[str, BidSettings] = {}
    if guild is not None:
        pool_name = getattr(interaction.namespace, "pool", None)
        try:
            pool = await dkp_pools.find_pool(guild.id, pool_name)
            saved = (await auctions.get_pool_config(guild.id, pool.id)).presets
        except Exception:
            saved = {}
    needle = current.casefold().strip()
    choices = [
        app_commands.Choice(name=p.label, value=p.key)
        for p in modes.BUILTIN_PRESETS
        if needle in p.label.casefold() or needle in p.key
    ]
    choices += [
        app_commands.Choice(name=f"⭐ {name}"[:100], value=f"custom:{name}"[:100])
        for name in saved
        if needle in name.casefold()
    ]
    return choices[:25]


# ----------------------------------------------------------------------
# Slash commands
# ----------------------------------------------------------------------


async def _find_session(client: Any, guild_id: int, target: Any) -> Session | None:
    """The session running in this channel, or in a thread under it."""
    session = await auctions.get_open_session(guild_id, target.id)
    if session is not None or isinstance(target, discord.Thread):
        return session
    for candidate in reversed(await auctions.list_open_sessions(guild_id)):
        thread = client.get_channel(candidate.channel_id)
        if isinstance(thread, discord.Thread) and thread.parent_id == target.id:
            return candidate
    return None


async def _wrap_up_thread(
    interaction: discord.Interaction,
    session: Session,
    listed: list[Auction],
    summary: discord.Embed,
) -> None:
    """Post the summary in the session's thread and archive it when done.

    The thread stays open while any of its items is still running, so late
    bids keep working; Discord archives it by itself after a day idle.
    """
    thread = interaction.client.get_channel(session.channel_id)
    if not isinstance(thread, discord.Thread):
        return
    try:
        if interaction.channel is None or interaction.channel.id != thread.id:
            await thread.send(embed=summary, allowed_mentions=NO_PINGS)
        if not any(a.is_open or a.awaiting_pick for a in listed):
            await thread.edit(archived=True)
    except discord.HTTPException as exc:
        logger.warning(
            "Couldn't wrap up auction session thread",
            extra={"session_id": session.id, "error": str(exc)},
        )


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
        try:
            message = await target.send(
                embed=await _panel_embed(guild.id),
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
        min_bid="Opening bid in DKP, or the price for set-price modes (0 if free)",
        duration="How long it runs, e.g. 5m, 2h, 7d, up to 14d (default 5m in a session, else 24h)",
        increment="Smallest raise over the high bid (default 1)",
        description="Details: where it came from, condition, handover",
        channel="Where to post it (defaults to this channel)",
        image="Picture of the item (PNG, JPG, GIF or WEBP, up to 8 MB)",
        mode="Bid mode for this item (defaults to the session's or the pool's)",
        pool="DKP pool it's paid from (defaults to the session's, or Main)",
        op="Op the loot came from (needed for 'this op's attendees')",
    )
    @app_commands.autocomplete(pool=pool_autocomplete, mode=preset_autocomplete)
    @app_commands.guild_only()
    async def create(  # noqa: PLR0917
        self,
        interaction: discord.Interaction,
        item: app_commands.Range[str, 1, MAX_ITEM_NAME_LENGTH],
        min_bid: app_commands.Range[int, 0, MAX_ADJUSTMENT],
        duration: str | None = None,
        increment: app_commands.Range[int, 1, MAX_ADJUSTMENT] = 1,
        description: app_commands.Range[str, 0, MAX_DESCRIPTION_LENGTH] = "",
        channel: discord.TextChannel | None = None,
        image: discord.Attachment | None = None,
        mode: str | None = None,
        pool: str | None = None,
        op: int | None = None,
    ) -> None:
        """Create an auction and post its live listing with bid buttons.

        AI Notes:
            An open session in the target channel supplies the pool, op and
            bid mode; explicit options override it for this one item.
        """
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
            if op is not None and await ops_service.get_op(op, guild.id) is None:
                raise auctions.AuctionError(f"No op #{op} in this server.")
            session = await auctions.get_open_session(guild.id, target.id)
            if pool is not None:
                pool_id = (await dkp_pools.find_pool(guild.id, pool)).id
            elif session is not None:
                pool_id = session.pool_id
            else:
                pool_id = dkp_pools.MAIN_POOL_ID
            in_session = session is not None and session.pool_id == pool_id
            config = await auctions.get_pool_config(guild.id, pool_id)
            if mode is not None:
                settings = modes.resolve_preset(mode, config.presets)
            elif in_session and session is not None:
                settings = session.settings
            else:
                settings = modes.resolve_preset(config.default_preset, config.presets)
            op_id = (
                op
                if op is not None
                else (session.op_id if in_session and session else None)
            )
            seconds = auctions.parse_duration(
                duration or (QUICK_DURATION if in_session else LONG_DURATION)
            )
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
                pool_id=pool_id,
                settings=settings,
                session_id=session.id if in_session and session else None,
                op_id=op_id,
            )
        except (DkpError, modes.SettingsError) as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return

        embed = build_auction_embed(auction, [])
        view = auction_view(auction)
        extra: dict[str, Any] = {}
        message: discord.Message
        deferred = image is not None
        try:
            if image is not None and image_filename is not None:
                # Copying the picture can take longer than Discord's 3 seconds
                await interaction.response.defer(ephemeral=channel is not None)
                extra["file"] = await image.to_file(filename=image_filename)
            if channel is None and deferred:
                message = await interaction.followup.send(
                    embed=embed,
                    view=view,
                    allowed_mentions=NO_PINGS,
                    wait=True,
                    **extra,
                )
            elif channel is None:
                await interaction.response.send_message(
                    embed=embed, view=view, allowed_mentions=NO_PINGS, **extra
                )
                message = await interaction.original_response()
            else:
                message = await channel.send(
                    embed=embed, view=view, allowed_mentions=NO_PINGS, **extra
                )
                posted = f"✅ Auction #{auction.id} posted in {channel.mention}."
                if deferred:
                    await interaction.followup.send(posted, ephemeral=True)
                else:
                    await interaction.response.send_message(posted, ephemeral=True)
        except discord.HTTPException as exc:
            await auctions.cancel_auction(guild.id, auction.id, interaction.user.id)
            logger.warning(
                "Couldn't post auction; cancelled it",
                extra=get_interaction_extra(interaction, auction_id=auction.id),
                exc_info=exc,
            )
            failed = "❌ I couldn't post in that channel, so the auction was cancelled."
            if deferred:
                await interaction.followup.send(failed, ephemeral=True)
            elif not interaction.response.is_done():
                await interaction.response.send_message(failed, ephemeral=True)
            return
        await auctions.set_message(guild.id, auction.id, message.channel.id, message.id)
        await refresh_panel(interaction.client, guild.id)

    # -- Sessions and presets -------------------------------------------

    session_group = app_commands.Group(
        name="session", description="Auction sessions: pick the bid mode once"
    )

    @session_group.command(
        name="start", description="Start an auction session and pick its bid mode"
    )
    @app_commands.describe(
        pool="DKP pool the session spends (default Main)",
        op="Op the loot came from (lets you limit bidding to its attendees)",
        channel="Channel the session runs in (defaults to this one)",
        thread="Run the quick auctions in their own thread (default on)",
    )
    @app_commands.autocomplete(pool=pool_autocomplete)
    @app_commands.guild_only()
    async def session_start(
        self,
        interaction: discord.Interaction,
        pool: str | None = None,
        op: int | None = None,
        channel: discord.TextChannel | None = None,
        thread: bool = True,
    ) -> None:
        guild = interaction.guild
        target = channel or interaction.channel
        if guild is None or not await self._require_host(interaction):
            return
        if target is None or not hasattr(target, "send"):
            await interaction.response.send_message(
                "❌ Run this in a server text channel.", ephemeral=True
            )
            return
        try:
            found = await dkp_pools.find_pool(guild.id, pool)
            if op is not None and await ops_service.get_op(op, guild.id) is None:
                raise auctions.AuctionError(f"No op #{op} in this server.")
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        existing = await auctions.get_open_session(guild.id, target.id)
        if existing is not None:
            await interaction.response.send_message(
                f"❌ Auction session #{existing.id} is already running there. "
                "End it with `/auction session end` first.",
                ephemeral=True,
            )
            return
        setup = SessionSetup(
            host_id=interaction.user.id,
            guild_id=guild.id,
            channel=target,
            pool=found,
            op_id=op,
            config=await auctions.get_pool_config(guild.id, found.id),
            use_thread=thread,
        )
        view = discord.ui.View(timeout=900)
        view.add_item(PresetSelect(setup))
        await interaction.response.send_message(
            f"🔨 New auction session for the **{found.name}** pool"
            + (f", op #{op}" if op is not None else "")
            + ". Pick how bidding works; every item you list in "
            f"{getattr(target, 'mention', 'the channel')} will use it.",
            view=view,
            ephemeral=True,
        )

    @session_group.command(
        name="end", description="End the auction session and post a summary"
    )
    @app_commands.describe(
        channel="Channel whose session to end (defaults to this one)"
    )
    @app_commands.guild_only()
    async def session_end(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        guild = interaction.guild
        target = channel or interaction.channel
        if guild is None or target is None or not await self._require_host(interaction):
            return
        session = await _find_session(interaction.client, guild.id, target)
        if session is None:
            await interaction.response.send_message(
                "❌ No auction session is running there.", ephemeral=True
            )
            return
        try:
            session, listed = await auctions.end_session(
                guild.id, session.id, interaction.user.id
            )
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        embed = build_session_summary(session, listed)
        await interaction.response.send_message(embed=embed, allowed_mentions=NO_PINGS)
        await _wrap_up_thread(interaction, session, listed, embed)
        await refresh_panel(interaction.client, guild.id)

    @session_group.command(
        name="status", description="Show the auction session running here"
    )
    @app_commands.guild_only()
    async def session_status(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        target = interaction.channel
        if guild is None or target is None:
            return
        session = await _find_session(interaction.client, guild.id, target)
        if session is None:
            await interaction.response.send_message(
                "No auction session is running in this channel.", ephemeral=True
            )
            return
        pool = await dkp_pools.get_pool(guild.id, session.pool_id)
        config = await auctions.get_pool_config(guild.id, session.pool_id)
        await interaction.response.send_message(
            embed=build_session_embed(
                session, pool.name if pool else "Main", config.presets
            ),
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )

    @app_commands.command(
        name="settings",
        description="A pool's default bid mode and lowest allowed bid",
    )
    @app_commands.describe(
        pool="DKP pool (default Main)",
        default_mode="Bid mode picked by default for new sessions and items",
        min_bid_floor="Lowest opening bid or price any item may have (0 = none)",
    )
    @app_commands.autocomplete(pool=pool_autocomplete, default_mode=preset_autocomplete)
    @app_commands.guild_only()
    async def settings_cmd(
        self,
        interaction: discord.Interaction,
        pool: str | None = None,
        default_mode: str | None = None,
        min_bid_floor: app_commands.Range[int, 0, MAX_ADJUSTMENT] | None = None,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            return
        changing = default_mode is not None or min_bid_floor is not None
        if changing:
            member = interaction.user
            level = (
                await get_permission_level(self.bot, member, guild)
                if isinstance(member, discord.Member)
                else PermissionLevel.USER
            )
            if level < PermissionLevel.MODERATOR:
                await interaction.response.send_message(
                    "❌ Only moderators can change auction settings.", ephemeral=True
                )
                return
        try:
            found = await dkp_pools.find_pool(guild.id, pool)
            config = await auctions.get_pool_config(guild.id, found.id)
            if default_mode is not None:
                modes.resolve_preset(default_mode, config.presets)
                config.default_preset = default_mode
            if min_bid_floor is not None:
                config.min_bid_floor = min_bid_floor
            if changing:
                await auctions.save_pool_config(
                    guild.id, found.id, config, interaction.user.id
                )
        except (DkpError, modes.SettingsError) as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        saved = ", ".join(config.presets) or "none"
        await interaction.response.send_message(
            ("✅ Saved. " if changing else "") + f"**{found.name}** pool auctions:\n"
            f"• Default mode: **{modes.preset_label(config.default_preset, config.presets)}**\n"
            f"• Lowest allowed bid or price: **{config.min_bid_floor:,}** DKP\n"
            f"• Saved presets: {saved}",
            ephemeral=True,
        )

    @app_commands.command(
        name="preset-delete", description="Delete a saved custom bid mode"
    )
    @app_commands.describe(
        name="Saved preset to delete", pool="DKP pool (default Main)"
    )
    @app_commands.autocomplete(pool=pool_autocomplete, name=preset_autocomplete)
    @app_commands.guild_only()
    async def preset_delete(
        self,
        interaction: discord.Interaction,
        name: str,
        pool: str | None = None,
    ) -> None:
        guild = interaction.guild
        if guild is None or not await self._require_host(interaction):
            return
        try:
            found = await dkp_pools.find_pool(guild.id, pool)
            deleted = await auctions.delete_preset(
                guild.id, found.id, name.removeprefix("custom:"), interaction.user.id
            )
        except (DkpError, modes.SettingsError) as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"✅ Deleted the **{deleted}** preset from the {found.name} pool.",
            ephemeral=True,
        )

    @app_commands.command(
        name="pick", description="Pick the winner of a loot council auction"
    )
    @app_commands.describe(auction="Auction waiting for a pick")
    @app_commands.guild_only()
    async def pick(self, interaction: discord.Interaction, auction: int) -> None:
        if not await self._require_host(interaction):
            return
        await send_pick_menu(interaction, auction)

    @app_commands.command(
        name="withdraw", description="Take back a sealed bid, roll or interest"
    )
    @app_commands.describe(auction="Auction to pull out of")
    @app_commands.guild_only()
    async def withdraw_cmd(
        self, interaction: discord.Interaction, auction: int
    ) -> None:
        await WithdrawButton(auction).callback(interaction)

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
        if result.auction.awaiting_pick:
            msg = (
                f"✅ Closed auction #{auction} to new entries. Pick the winner with "
                "**Pick winner** or `/auction pick`; nobody is charged until then."
            )
        elif result.winner_id is not None and not result.price:
            msg = (
                f"✅ Closed auction #{auction}: <@{result.winner_id}> gets it for free."
            )
        elif result.winner_id is not None:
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
        highs = await _highs(open_auctions)
        for a in open_auctions:
            price = _price_text(a, highs)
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
        await interaction.response.send_message(
            embed=await render_embed(found, on_listing=False),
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

    async def _pick_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        if interaction.guild is None:
            return []
        try:
            waiting = await auctions.list_awaiting_pick(interaction.guild.id)
        except Exception:
            return []
        needle = current.lower().lstrip("#")
        return [
            app_commands.Choice(name=f"#{a.id} {a.item_name}"[:100], value=a.id)
            for a in waiting
            if needle in str(a.id) or needle in a.item_name.lower()
        ][:25]

    pick.autocomplete("auction")(_pick_autocomplete)
    withdraw_cmd.autocomplete("auction")(_open_auction_autocomplete)
    close.autocomplete("auction")(_open_auction_autocomplete)
    cancel.autocomplete("auction")(_open_auction_autocomplete)
    bid.autocomplete("auction")(_open_auction_autocomplete)


DYNAMIC_ITEMS = (
    AuctionBidButton,
    AuctionQuickBidButton,
    MyBidsButton,
    BrowseButton,
    AuctionEntryButton,
    WithdrawButton,
    PickWinnerButton,
)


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
