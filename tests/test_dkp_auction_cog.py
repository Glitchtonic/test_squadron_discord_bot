"""Tests for the /auction commands, bid buttons and auto-close sweep."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs.dkp import auctions as auction_cog
from cogs.dkp.auctions import (
    AuctionBidButton,
    AuctionCommands,
    AuctionPicker,
    AuctionQuickBidButton,
    BidModal,
    BrowseButton,
    MyBidsButton,
    build_auction_embed,
    sweep_due_auctions,
)
from helpers.permissions_helper import PermissionLevel
from services import dkp_auction_service as auctions
from services import dkp_service
from tests.test_helpers import FakeInteraction

GUILD_ID = 123
OFFICER = 99
CHANNEL_ID = 555


def _member(user_id: int, name: str = "Member") -> Any:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.display_name = name
    member.mention = f"<@{user_id}>"
    member.bot = False
    return member


class FakeChannel:
    def __init__(self) -> None:
        self.id = CHANNEL_ID
        self.mention = f"<#{CHANNEL_ID}>"
        self.sent: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []

    async def send(self, content: str | None = None, **kwargs: Any) -> Any:
        self.sent.append({"content": content, **kwargs})
        return SimpleNamespace(id=777, channel=self)

    def get_partial_message(self, message_id: int) -> Any:
        async def edit(**kwargs: Any) -> None:
            self.edits.append({"message_id": message_id, **kwargs})

        return SimpleNamespace(edit=edit)


@pytest.fixture
def channel() -> FakeChannel:
    return FakeChannel()


def _interaction(user_id: int, channel: FakeChannel) -> FakeInteraction:
    ix = FakeInteraction(_member(user_id))  # type: ignore[arg-type]
    ix.guild = SimpleNamespace(id=GUILD_ID, name="TestGuild")
    ix.channel = channel
    ix.client = SimpleNamespace(get_channel=lambda cid: channel)  # type: ignore[attr-defined]
    ix.original_response = AsyncMock(  # type: ignore[attr-defined]
        return_value=SimpleNamespace(id=777, channel=channel)
    )
    return ix


def _set_level(monkeypatch: pytest.MonkeyPatch, level: PermissionLevel) -> None:
    async def fake_level(*_args: Any, **_kwargs: Any) -> PermissionLevel:
        return level

    monkeypatch.setattr("helpers.decorators.get_permission_level", fake_level)
    monkeypatch.setattr("cogs.dkp.auctions.get_permission_level", fake_level)


def _last(ix: FakeInteraction) -> dict[str, Any]:
    return ix.response._messages[-1]  # type: ignore[no-any-return]


@pytest.fixture
def group(mock_bot: Any) -> AuctionCommands:
    return AuctionCommands(mock_bot)


async def _create(
    group: AuctionCommands, channel: FakeChannel, monkeypatch: pytest.MonkeyPatch
) -> auctions.Auction:
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(OFFICER, channel)
    await group.create.callback(
        group, ix, "Polaris paint", 10, "2h", 5, "From Jumptown", None
    )  # type: ignore[arg-type]
    listed = await auctions.list_open_auctions(GUILD_ID)
    return listed[0]


@pytest.mark.asyncio
async def test_create_posts_listing_with_buttons(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(OFFICER, channel)

    await group.create.callback(
        group, ix, "Polaris paint", 10, "2h", 5, "From Jumptown", None
    )  # type: ignore[arg-type]

    msg = _last(ix)
    assert msg["ephemeral"] is False
    assert "Polaris paint" in msg["embed"].title
    custom_ids = [c.custom_id for c in msg["view"].children]
    assert custom_ids == ["dkp_auction:bid:1", "dkp_auction:min:1", "dkp_auction:mine"]
    auction = await auctions.get_auction(GUILD_ID, 1)
    assert (auction.channel_id, auction.message_id) == (CHANNEL_ID, 777)


@pytest.mark.asyncio
async def test_create_requires_moderator(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    _set_level(monkeypatch, PermissionLevel.USER)
    ix = _interaction(1, channel)

    await group.create.callback(group, ix, "Loot", 10, "2h", 1, "", None)  # type: ignore[arg-type]

    assert await auctions.list_open_auctions(GUILD_ID) == []


@pytest.mark.asyncio
async def test_create_rejects_bad_duration(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(OFFICER, channel)

    await group.create.callback(group, ix, "Loot", 10, "forever", 1, "", None)  # type: ignore[arg-type]

    assert _last(ix)["ephemeral"] is True
    assert await auctions.list_open_auctions(GUILD_ID) == []


@pytest.mark.asyncio
async def test_quick_bid_button_bids_minimum_and_refreshes(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    auction = await _create(group, channel, monkeypatch)
    await dkp_service.adjust_points(GUILD_ID, 1, 100, "Op", OFFICER)
    ix = _interaction(1, channel)

    await AuctionQuickBidButton(auction.id).callback(ix)  # type: ignore[arg-type]

    msg = _last(ix)
    assert msg["ephemeral"] is True
    assert "high bidder" in msg["content"]
    high = await auctions.get_high_bid(auction.id)
    assert high is not None and (high.user_id, high.amount) == (1, 10)
    assert channel.edits[-1]["message_id"] == 777


@pytest.mark.asyncio
async def test_bid_button_opens_modal_and_modal_bids(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    auction = await _create(group, channel, monkeypatch)
    await dkp_service.adjust_points(GUILD_ID, 2, 100, "Op", OFFICER)
    ix = _interaction(2, channel)

    await AuctionBidButton(auction.id).callback(ix)  # type: ignore[arg-type]
    modal = ix.response.sent_modal
    assert isinstance(modal, BidModal)
    assert modal.amount.default == "10"

    modal.amount._value = "50"  # type: ignore[attr-defined]
    ix2 = _interaction(2, channel)
    await modal.on_submit(ix2)  # type: ignore[arg-type]

    high = await auctions.get_high_bid(auction.id)
    assert high is not None and (high.user_id, high.amount) == (2, 50)


@pytest.mark.asyncio
async def test_modal_rejects_non_number(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    auction = await _create(group, channel, monkeypatch)
    modal = BidModal(auction, 10)
    modal.amount._value = "lots"  # type: ignore[attr-defined]
    ix = _interaction(2, channel)

    await modal.on_submit(ix)  # type: ignore[arg-type]

    assert "whole number" in _last(ix)["content"]
    assert await auctions.get_high_bid(auction.id) is None


@pytest.mark.asyncio
async def test_bid_command_reports_insufficient_points(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    auction = await _create(group, channel, monkeypatch)
    await dkp_service.adjust_points(GUILD_ID, 3, 5, "Op", OFFICER)
    ix = _interaction(3, channel)

    await group.bid.callback(group, ix, auction.id, None)  # type: ignore[arg-type]

    msg = _last(ix)
    assert msg["ephemeral"] is True
    assert "only have 5" in msg["content"]


@pytest.mark.asyncio
async def test_close_command_charges_and_announces(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    auction = await _create(group, channel, monkeypatch)
    await dkp_service.adjust_points(GUILD_ID, 1, 100, "Op", OFFICER)
    await auctions.place_bid(GUILD_ID, auction.id, 1, 40)
    ix = _interaction(OFFICER, channel)

    await group.close.callback(group, ix, auction.id)  # type: ignore[arg-type]

    assert await dkp_service.get_balance(GUILD_ID, 1) == 60
    announcement = channel.sent[-1]
    assert "<@1> won **Polaris paint**" in announcement["content"]
    assert [u.id for u in announcement["allowed_mentions"].users] == [1]
    assert channel.edits[-1]["view"] is None


@pytest.mark.asyncio
async def test_cancel_requires_moderator(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    auction = await _create(group, channel, monkeypatch)
    _set_level(monkeypatch, PermissionLevel.USER)
    ix = _interaction(1, channel)

    await group.cancel.callback(group, ix, auction.id)  # type: ignore[arg-type]

    assert (await auctions.get_auction(GUILD_ID, auction.id)).is_open


@pytest.mark.asyncio
async def test_wallet_shows_held_points_and_bid_status(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    auction = await _create(group, channel, monkeypatch)
    await dkp_service.adjust_points(GUILD_ID, 1, 100, "Op", OFFICER)
    await dkp_service.adjust_points(GUILD_ID, 2, 100, "Op", OFFICER)
    await auctions.place_bid(GUILD_ID, auction.id, 1, 30)
    ix = _interaction(1, channel)

    await group.wallet.callback(group, ix)  # type: ignore[arg-type]
    embed = _last(ix)["embed"]
    fields = {f.name: f.value for f in embed.fields}
    assert fields["Balance"] == "100 DKP"
    assert fields["Held by bids"] == "30 DKP"
    assert "70" in fields["Free to bid"]
    assert "🟢 Leading" in embed.description

    await auctions.place_bid(GUILD_ID, auction.id, 2, 40)
    ix = _interaction(1, channel)
    await MyBidsButton().callback(ix)  # type: ignore[arg-type]
    assert "🔴 Outbid (high 40)" in _last(ix)["embed"].description


@pytest.mark.asyncio
async def test_host_role_lets_event_coordinators_run_auctions(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    settings: dict[str, Any] = {}

    async def get_setting(guild_id: int, key: str, default: Any = None) -> Any:
        return settings.get(key, default)

    async def set_setting(guild_id: int, key: str, value: Any) -> None:
        settings[key] = value

    group.bot.services = SimpleNamespace(  # type: ignore[attr-defined]
        config=SimpleNamespace(
            get_guild_setting=get_setting, set_guild_setting=set_setting
        )
    )
    role = SimpleNamespace(id=4242, mention="<@&4242>")

    # A moderator registers the coordinator role.
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    await group.host_role.callback(group, _interaction(OFFICER, channel), role)  # type: ignore[arg-type]
    assert settings[auction_cog.HOST_ROLES_KEY] == [4242]

    # A regular member holding that role can now create an auction.
    _set_level(monkeypatch, PermissionLevel.USER)
    coordinator = _interaction(7, channel)
    coordinator.user.roles = [role]  # type: ignore[attr-defined]
    await group.create.callback(group, coordinator, "Loot", 10, "1h", 1, "", None)  # type: ignore[arg-type]
    assert len(await auctions.list_open_auctions(GUILD_ID)) == 1

    # Without the role they can't.
    outsider = _interaction(8, channel)
    outsider.user.roles = []  # type: ignore[attr-defined]
    await group.create.callback(group, outsider, "Loot 2", 10, "1h", 1, "", None)  # type: ignore[arg-type]
    assert "auction hosts" in _last(outsider)["content"]
    assert len(await auctions.list_open_auctions(GUILD_ID)) == 1

    # Toggling again removes the role.
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    await group.host_role.callback(group, _interaction(OFFICER, channel), role)  # type: ignore[arg-type]
    assert settings[auction_cog.HOST_ROLES_KEY] == []


@pytest.mark.asyncio
async def test_create_with_image_attaches_picture(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(OFFICER, channel)
    image = MagicMock(spec=discord.Attachment)
    image.filename = "Paint.PNG"
    image.size = 1000
    image.to_file = AsyncMock(return_value="FILE")

    ix.response.defer = AsyncMock()
    ix.followup.send = AsyncMock(return_value=SimpleNamespace(id=777, channel=channel))

    await group.create.callback(group, ix, "Paint", 10, "1h", 1, "", None, image)  # type: ignore[arg-type]

    # Deferred first: copying the picture can outlast Discord's 3 seconds
    ix.response.defer.assert_awaited_once_with(ephemeral=False)
    msg = ix.followup.send.await_args.kwargs
    assert msg["file"] == "FILE"
    assert msg["embed"].image.url == "attachment://item.png"
    assert (await auctions.list_open_auctions(GUILD_ID))[0].message_id == 777
    image.to_file.assert_awaited_once_with(filename="item.png")


@pytest.mark.asyncio
async def test_create_rejects_non_image(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(OFFICER, channel)
    doc = MagicMock(spec=discord.Attachment)
    doc.filename = "notes.pdf"
    doc.size = 1000

    await group.create.callback(group, ix, "Paint", 10, "1h", 1, "", None, doc)  # type: ignore[arg-type]

    assert "PNG" in _last(ix)["content"]
    assert await auctions.list_open_auctions(GUILD_ID) == []


@pytest.mark.asyncio
async def test_panel_posts_and_updates_live(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(OFFICER, channel)

    await group.panel.callback(group, ix, None)  # type: ignore[arg-type]

    posted = channel.sent[-1]
    assert posted["embed"].title == "🏛️ Auction House"
    assert "No auctions" in posted["embed"].description
    assert [c.custom_id for c in posted["view"].children] == [
        "dkp_auction:browse",
        "dkp_auction:mine",
    ]
    assert await auctions.get_panel(GUILD_ID) == (CHANNEL_ID, 777)

    # Creating an auction refreshes the panel.
    await group.create.callback(group, ix, "Polaris paint", 10, "2h", 5, "", None)  # type: ignore[arg-type]
    panel_edit = [e for e in channel.edits if e["embed"].title == "🏛️ Auction House"][-1]
    assert "Polaris paint" in panel_edit["embed"].description


@pytest.mark.asyncio
async def test_browse_picker_shows_auction_card(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    auction = await _create(group, channel, monkeypatch)
    ix = _interaction(1, channel)

    await BrowseButton().callback(ix)  # type: ignore[arg-type]
    picker = _last(ix)["view"].children[0]
    assert isinstance(picker, AuctionPicker)
    assert picker.options[0].value == str(auction.id)

    picker._values = [str(auction.id)]  # type: ignore[attr-defined]
    ix2 = _interaction(1, channel)
    await picker.callback(ix2)  # type: ignore[arg-type]
    card = _last(ix2)
    assert card["ephemeral"] is True
    assert "Polaris paint" in card["embed"].title
    assert any(f.name == "Listing" for f in card["embed"].fields)
    assert card["view"].children[0].custom_id == f"dkp_auction:bid:{auction.id}"


@pytest.mark.asyncio
async def test_sweep_closes_due_auctions(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    auction = await _create(group, channel, monkeypatch)
    client = SimpleNamespace(get_channel=lambda cid: channel)

    assert await sweep_due_auctions(client, now=auction.ends_at - 1) == []
    results = await sweep_due_auctions(client, now=auction.ends_at)

    assert [r.auction.status for r in results] == [auctions.STATUS_UNSOLD]
    assert "no valid bids" in channel.sent[-1]["content"]


@pytest.mark.asyncio
async def test_autocomplete_lists_open_auctions(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    channel: FakeChannel,
) -> None:
    auction = await _create(group, channel, monkeypatch)
    ix = _interaction(1, channel)

    choices = await group._open_auction_autocomplete(ix, "polar")  # type: ignore[arg-type]

    assert [c.value for c in choices] == [auction.id]


def test_embed_states() -> None:
    base = {
        "id": 7,
        "guild_id": GUILD_ID,
        "pool_id": 0,
        "item_name": "Loot",
        "description": "",
        "min_bid": 10,
        "increment": 5,
        "created_by": OFFICER,
        "channel_id": None,
        "message_id": None,
        "created_at": 0,
        "ends_at": 100,
        "closed_at": None,
        "closed_by": None,
        "winner_id": None,
        "final_price": None,
        "transaction_id": None,
    }
    open_embed = build_auction_embed(
        auctions.Auction(status="open", **base),  # type: ignore[arg-type]
        [auctions.Bid(user_id=1, amount=20, created_at=0)],
    )
    fields = {f.name: f.value for f in open_embed.fields}
    assert fields["Next bid"] == "25+ DKP"
    assert "<@1>" in fields["High bid"]

    sold = base | {"winner_id": 1, "final_price": 20, "transaction_id": 9}
    sold_embed = build_auction_embed(
        auctions.Auction(status="sold", **sold),  # type: ignore[arg-type]
        [],
    )
    assert sold_embed.title is not None and sold_embed.title.startswith("✅ Sold")
    assert sold_embed.footer.text == "DKP entry #9"


def test_dynamic_item_templates_round_trip() -> None:
    assert AuctionBidButton.__discord_ui_compiled_template__.fullmatch(  # type: ignore[attr-defined]
        AuctionBidButton(42).custom_id
    )
    assert AuctionQuickBidButton.__discord_ui_compiled_template__.fullmatch(  # type: ignore[attr-defined]
        AuctionQuickBidButton(42).custom_id
    )
    for item_cls in (MyBidsButton, BrowseButton):
        assert item_cls.__discord_ui_compiled_template__.fullmatch(  # type: ignore[attr-defined]
            item_cls().custom_id
        )
    assert auction_cog.AuctionEntryButton.__discord_ui_compiled_template__.fullmatch(  # type: ignore[attr-defined]
        auction_cog.AuctionEntryButton(42, "need").custom_id
    )
    for item_cls in (auction_cog.WithdrawButton, auction_cog.PickWinnerButton):
        assert item_cls.__discord_ui_compiled_template__.fullmatch(  # type: ignore[attr-defined]
            item_cls(42).custom_id
        )
    assert len(auction_cog.DYNAMIC_ITEMS) == 7
    assert auction_cog.SWEEP_SECONDS > 0
