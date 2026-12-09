"""Discord-side tests for bid modes: session dropdown, Custom, mode buttons, picks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest

from cogs.dkp import auctions as auction_cog
from cogs.dkp.auctions import (
    AuctionCommands,
    AuctionEntryButton,
    CustomSettingsView,
    NoteModal,
    PickWinnerButton,
    PresetSelect,
    SavePresetModal,
    SessionSetup,
    WithdrawButton,
    auction_view,
    build_auction_embed,
    sweep_due_auctions,
)
from helpers.permissions_helper import PermissionLevel
from services import auction_modes as modes
from services import dkp_auction_service as auctions
from services import dkp_pools, dkp_service
from tests.test_dkp_auction_cog import (
    CHANNEL_ID,
    GUILD_ID,
    OFFICER,
    FakeChannel,
    _interaction,
    _last,
    _set_level,
)


@pytest.fixture
def channel() -> FakeChannel:
    return FakeChannel()


@pytest.fixture
def group(mock_bot: Any) -> AuctionCommands:
    return AuctionCommands(mock_bot)


def _editable(ix: Any) -> AsyncMock:
    ix.response.edit_message = AsyncMock()
    return ix.response.edit_message


async def _setup(channel: FakeChannel, op_id: int | None = None) -> SessionSetup:
    return SessionSetup(
        host_id=OFFICER,
        guild_id=GUILD_ID,
        channel=channel,
        pool=dkp_pools.main_pool(GUILD_ID),
        op_id=op_id,
        config=await auctions.get_pool_config(GUILD_ID, 0),
    )


async def _create_item(
    group: AuctionCommands,
    channel: FakeChannel,
    monkeypatch: pytest.MonkeyPatch,
    min_bid: int = 10,
    **kwargs: Any,
) -> auctions.Auction:
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(OFFICER, channel)
    await group.create.callback(  # type: ignore[call-arg]
        group, ix, "Polaris paint", min_bid, "2h", 5, "", None, None, **kwargs
    )
    msg = _last(ix)
    assert msg.get("embed") is not None, msg
    return (await auctions.list_open_auctions(GUILD_ID))[-1]


# ---------------------------------------------------------------------------
# Session dropdown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_start_shows_preset_dropdown_with_custom_last(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: AuctionCommands, channel
) -> None:
    await auctions.save_preset(
        GUILD_ID, 0, "Loot night", modes.BUILTIN_BY_KEY["roll"].settings, OFFICER
    )
    config = await auctions.get_pool_config(GUILD_ID, 0)
    config.default_preset = "vickrey"
    await auctions.save_pool_config(GUILD_ID, 0, config, OFFICER)
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(OFFICER, channel)

    await group.session_start.callback(group, ix)  # type: ignore[arg-type]

    msg = _last(ix)
    assert msg["ephemeral"] is True
    select = msg["view"].children[0]
    assert isinstance(select, PresetSelect)
    values = [o.value for o in select.options]
    assert values[:7] == [p.key for p in modes.BUILTIN_PRESETS]
    assert values[7] == "custom:Loot night"
    assert values[-1] == auction_cog.CUSTOM_VALUE
    assert [o.value for o in select.options if o.default] == ["vickrey"]


@pytest.mark.asyncio
async def test_session_start_requires_host(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: AuctionCommands, channel
) -> None:
    _set_level(monkeypatch, PermissionLevel.USER)
    ix = _interaction(5, channel)
    await group.session_start.callback(group, ix)  # type: ignore[arg-type]
    assert "Only staff" in _last(ix)["content"]


@pytest.mark.asyncio
async def test_picking_a_preset_starts_session_and_items_use_it(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: AuctionCommands, channel
) -> None:
    select = PresetSelect(await _setup(channel))
    select._values = ["silent"]  # type: ignore[attr-defined]
    ix = _interaction(OFFICER, channel)
    edit = _editable(ix)

    await select.callback(ix)  # type: ignore[arg-type]

    session = await auctions.get_open_session(GUILD_ID, CHANNEL_ID)
    assert session is not None and session.preset == "silent"
    assert "Silent bids" in channel.sent[-1]["embed"].title
    assert "started" in edit.call_args.kwargs["content"]

    auction = await _create_item(group, channel, monkeypatch)
    assert auction.settings == modes.BUILTIN_BY_KEY["silent"].settings
    assert auction.session_id == session.id

    # A single item can still use another mode.
    fixed = await _create_item(group, channel, monkeypatch, 30, mode="fixed")
    assert fixed.settings.winner == modes.WINNER_FIRST_CLAIM
    assert fixed.session_id == session.id


@pytest.mark.asyncio
async def test_custom_settings_view_start_and_save(
    temp_db, channel: FakeChannel
) -> None:
    view = CustomSettingsView(await _setup(channel))
    assert len(view.children) == 6  # four dropdowns + two buttons

    view.choose("visibility", "sealed")
    view.choose("winner", modes.WINNER_COUNCIL)
    assert view.settings.price == modes.PRICE_FIXED  # bid prices don't fit council
    view.choose("price", modes.PRICE_FREE)
    view.choose("who", "new:30")
    assert view.settings == modes.BidSettings(
        sealed=True,
        winner="council",
        price="free",
        eligibility="new",
        new_days=30,
        anti_snipe=False,
    )
    assert "Officers pick" in view.describe()

    ix = _interaction(OFFICER, channel)
    await view._save(ix)  # type: ignore[arg-type]
    modal = ix.response.sent_modal
    assert isinstance(modal, SavePresetModal)
    modal.name._value = "New folks"  # type: ignore[attr-defined]
    ix2 = _interaction(OFFICER, channel)
    _editable(ix2)
    await modal.on_submit(ix2)  # type: ignore[arg-type]

    config = await auctions.get_pool_config(GUILD_ID, 0)
    assert config.presets["New folks"] == view.settings
    session = await auctions.get_open_session(GUILD_ID, CHANNEL_ID)
    assert session is not None and session.preset == "custom:New folks"


@pytest.mark.asyncio
async def test_custom_op_mode_without_op_is_refused(
    temp_db, channel: FakeChannel
) -> None:
    view = CustomSettingsView(await _setup(channel))
    view.choose("who", "op")
    ix = _interaction(OFFICER, channel)
    _editable(ix)
    await view._start(ix)  # type: ignore[arg-type]
    assert "needs an op" in _last(ix)["content"]
    assert await auctions.get_open_session(GUILD_ID, CHANNEL_ID) is None


@pytest.mark.asyncio
async def test_session_end_posts_summary(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: AuctionCommands, channel
) -> None:
    await auctions.start_session(
        guild_id=GUILD_ID,
        channel_id=CHANNEL_ID,
        pool_id=0,
        preset="open",
        settings=modes.BidSettings(),
        started_by=OFFICER,
    )
    await _create_item(group, channel, monkeypatch)
    ix = _interaction(OFFICER, channel)
    await group.session_end.callback(group, ix)  # type: ignore[arg-type]
    embed = _last(ix)["embed"]
    assert "ended" in embed.title
    assert "still open" in embed.description


@pytest.mark.asyncio
async def test_settings_command_sets_default_and_floor(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: AuctionCommands, channel
) -> None:
    _set_level(monkeypatch, PermissionLevel.USER)
    ix = _interaction(5, channel)
    await group.settings_cmd.callback(group, ix, None, "roll", None)  # type: ignore[arg-type]
    assert "Only moderators" in _last(ix)["content"]

    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(OFFICER, channel)
    await group.settings_cmd.callback(group, ix, None, "roll", 15)  # type: ignore[arg-type]
    assert "Need/Greed roll" in _last(ix)["content"]
    config = await auctions.get_pool_config(GUILD_ID, 0)
    assert (config.default_preset, config.min_bid_floor) == ("roll", 15)

    # New items without a session pick up the pool default.
    auction = await _create_item(group, channel, monkeypatch, 20)
    assert auction.settings.winner == modes.WINNER_ROLL


# ---------------------------------------------------------------------------
# Buttons per mode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("preset", "ids"),
    [
        ("open", ["bid:7", "min:7", "mine"]),
        ("silent", ["bid:7", "withdraw:7", "mine"]),
        ("fixed", ["enter:claim:7", "mine"]),
        ("roll", ["enter:need:7", "enter:greed:7", "withdraw:7", "mine"]),
        ("council", ["enter:interest:7", "withdraw:7", "mine"]),
    ],
)
def test_auction_view_buttons_match_mode(preset: str, ids: list[str]) -> None:
    auction = auctions.Auction(
        id=7,
        guild_id=GUILD_ID,
        pool_id=0,
        item_name="Loot",
        description="",
        min_bid=10,
        increment=5,
        status="open",
        created_by=OFFICER,
        channel_id=None,
        message_id=None,
        created_at=0,
        ends_at=100,
        closed_at=None,
        closed_by=None,
        winner_id=None,
        final_price=None,
        transaction_id=None,
        settings=modes.BUILTIN_BY_KEY[preset].settings,
    )
    view = auction_view(auction)
    assert [c.custom_id for c in view.children] == [f"dkp_auction:{i}" for i in ids]


@pytest.mark.asyncio
async def test_sealed_embed_hides_bids_until_close(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: AuctionCommands, channel
) -> None:
    auction = await _create_item(group, channel, monkeypatch, mode="silent")
    await dkp_service.adjust_points(GUILD_ID, 2, 100, "Op", OFFICER)
    await auctions.place_bid(GUILD_ID, auction.id, 2, 40)
    entries = await auctions.get_entries(auction.id)
    top = await auctions.get_top_bids(auction.id)
    auction = await auctions.get_auction(GUILD_ID, auction.id)

    embed = build_auction_embed(auction, top, entries=entries)
    fields = {f.name: f.value for f in embed.fields}
    assert "Sealed bids" in fields
    assert "<@2>" not in str(fields)

    client = type("C", (), {"get_channel": lambda self, cid: channel})()
    [result] = await sweep_due_auctions(client, now=auction.ends_at)
    assert result.winner_id == 2
    assert "Sealed bids: <@2> 40" in channel.sent[-1]["content"]


@pytest.mark.asyncio
async def test_claim_button_wins_and_announces(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: AuctionCommands, channel
) -> None:
    auction = await _create_item(group, channel, monkeypatch, 30, mode="fixed")
    await dkp_service.adjust_points(GUILD_ID, 2, 100, "Op", OFFICER)
    ix = _interaction(2, channel)

    await AuctionEntryButton(auction.id, "claim").callback(ix)  # type: ignore[arg-type]

    assert "You claimed" in _last(ix)["content"]
    assert "won **Polaris paint**" in channel.sent[-1]["content"]
    assert await dkp_service.get_balance(GUILD_ID, 2) == 70


@pytest.mark.asyncio
async def test_need_greed_buttons_and_withdraw(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: AuctionCommands, channel
) -> None:
    auction = await _create_item(group, channel, monkeypatch, 5, mode="roll")
    await dkp_service.adjust_points(GUILD_ID, 2, 100, "Op", OFFICER)
    ix = _interaction(2, channel)
    await AuctionEntryButton(auction.id, "need").callback(ix)  # type: ignore[arg-type]
    assert "Need" in _last(ix)["content"]

    ix = _interaction(2, channel)
    await WithdrawButton(auction.id).callback(ix)  # type: ignore[arg-type]
    assert "You're out" in _last(ix)["content"]
    assert await auctions.get_entries(auction.id) == []


@pytest.mark.asyncio
async def test_council_note_modal_and_officer_pick(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: AuctionCommands, channel
) -> None:
    auction = await _create_item(group, channel, monkeypatch, 25, mode="council")
    await dkp_service.adjust_points(GUILD_ID, 2, 100, "Op", OFFICER)
    ix = _interaction(2, channel)
    await AuctionEntryButton(auction.id, "interest").callback(ix)  # type: ignore[arg-type]
    modal = ix.response.sent_modal
    assert isinstance(modal, NoteModal)
    modal.note._value = "Logi pilot"  # type: ignore[attr-defined]
    await modal.on_submit(_interaction(2, channel))  # type: ignore[arg-type]

    client = type("C", (), {"get_channel": lambda self, cid: channel})()
    await sweep_due_auctions(client, now=auction.ends_at)
    announce = channel.sent[-1]
    assert "Pick winner" in announce["content"]
    assert announce["view"].children[0].custom_id == f"dkp_auction:pick:{auction.id}"

    # Members can't pick.
    _set_level(monkeypatch, PermissionLevel.USER)
    ix = _interaction(2, channel)
    await PickWinnerButton(auction.id).callback(ix)  # type: ignore[arg-type]
    assert "Only staff" in _last(ix)["content"]

    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(OFFICER, channel)
    ix.guild.get_member = lambda uid: None  # type: ignore[attr-defined]
    await PickWinnerButton(auction.id).callback(ix)  # type: ignore[arg-type]
    menu = _last(ix)
    assert "Logi pilot" in menu["embed"].description
    picker = menu["view"].children[0]
    assert [o.value for o in picker.options] == ["2", "none"]

    picker._values = ["2"]  # type: ignore[attr-defined]
    ix = _interaction(OFFICER, channel)
    await picker.callback(ix)  # type: ignore[arg-type]
    assert "won **Polaris paint**" in channel.sent[-1]["content"]
    assert await dkp_service.get_balance(GUILD_ID, 2) == 75


@pytest.mark.asyncio
async def test_new_member_auction_reads_join_date(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: AuctionCommands, channel
) -> None:
    await auctions.save_preset(
        GUILD_ID,
        0,
        "Newbies",
        modes.BidSettings(eligibility="new", new_days=30),
        OFFICER,
    )
    auction = await _create_item(group, channel, monkeypatch, mode="custom:Newbies")
    await dkp_service.adjust_points(GUILD_ID, 2, 100, "Op", OFFICER)
    await dkp_service.adjust_points(GUILD_ID, 3, 100, "Op", OFFICER)

    old = _interaction(3, channel)
    old.user.joined_at = datetime.now(UTC) - timedelta(days=200)
    await auction_cog.submit_bid(old, auction.id, 20)  # type: ignore[arg-type]
    assert "joined in the last 30" in _last(old)["content"]

    new = _interaction(2, channel)
    new.user.joined_at = datetime.now(UTC) - timedelta(days=3)
    await auction_cog.submit_bid(new, auction.id, 20)  # type: ignore[arg-type]
    assert "high bidder" in _last(new)["content"]


@pytest.mark.asyncio
async def test_pool_role_required_to_bid(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: AuctionCommands, channel
) -> None:
    pool = await dkp_pools.create_pool(GUILD_ID, "Ironclad", OFFICER, member_role_id=42)
    auction = await _create_item(group, channel, monkeypatch, pool="Ironclad")
    assert auction.pool_id == pool.id
    await dkp_service.adjust_points(GUILD_ID, 2, 100, "Op", OFFICER, pool_id=pool.id)

    outsider = _interaction(2, channel)
    outsider.user.roles = []
    await auction_cog.submit_bid(outsider, auction.id, 20)  # type: ignore[arg-type]
    assert "not in it" in _last(outsider)["content"]

    member = _interaction(2, channel)
    member.user.roles = [discord.Object(42)]
    await auction_cog.submit_bid(member, auction.id, 20)  # type: ignore[arg-type]
    assert "high bidder" in _last(member)["content"]
