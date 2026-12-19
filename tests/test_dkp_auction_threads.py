"""Quick auctions in a session thread, long ones on the board, and the panel split."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs.dkp import auctions as auction_cog
from cogs.dkp.auctions import (
    AuctionCommands,
    PresetSelect,
    SessionSetup,
    build_panel_embed,
    post_bid_feed,
)
from helpers.permissions_helper import PermissionLevel
from services import auction_modes as modes
from services import dkp_auction_service as auctions
from services import dkp_pools
from tests.test_dkp_auction_cog import (
    CHANNEL_ID,
    GUILD_ID,
    OFFICER,
    FakeChannel,
    _interaction,
    _last,
    _set_level,
)

THREAD_ID = 888


def _thread(parent_id: int = CHANNEL_ID) -> Any:
    thread = MagicMock(spec=discord.Thread)
    thread.id = THREAD_ID
    thread.parent_id = parent_id
    thread.mention = f"<#{THREAD_ID}>"
    thread.send = AsyncMock()
    thread.edit = AsyncMock()
    return thread


def _text_channel(thread: Any) -> Any:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = CHANNEL_ID
    channel.mention = f"<#{CHANNEL_ID}>"
    message = MagicMock()
    message.id = 777
    message.channel = channel
    message.create_thread = AsyncMock(return_value=thread)
    channel.send = AsyncMock(return_value=message)
    return channel


@pytest.fixture
def group(mock_bot: Any) -> AuctionCommands:
    return AuctionCommands(mock_bot)


async def _session(channel_id: int = CHANNEL_ID) -> auctions.Session:
    return await auctions.start_session(
        guild_id=GUILD_ID,
        channel_id=channel_id,
        pool_id=0,
        preset="open",
        settings=modes.BidSettings(),
        started_by=OFFICER,
    )


@pytest.mark.asyncio
async def test_session_start_opens_a_thread_and_moves_the_session(
    temp_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread = _thread()
    channel = _text_channel(thread)
    setup = SessionSetup(
        host_id=OFFICER,
        guild_id=GUILD_ID,
        channel=channel,
        pool=dkp_pools.main_pool(GUILD_ID),
        op_id=7,
        config=await auctions.get_pool_config(GUILD_ID, 0),
    )
    select = PresetSelect(setup)
    select._values = ["open"]  # type: ignore[attr-defined]
    ix = _interaction(OFFICER, FakeChannel())
    ix.response.edit_message = AsyncMock()

    await select.callback(ix)  # type: ignore[arg-type]

    banner = channel.send.call_args.kwargs["embed"]
    assert "thread below" in banner.footer.text
    created = channel.send.return_value.create_thread.call_args.kwargs
    assert created["name"].startswith("Loot · Op #7")
    session = await auctions.get_open_session(GUILD_ID, THREAD_ID)
    assert session is not None
    assert await auctions.get_open_session(GUILD_ID, CHANNEL_ID) is None
    assert "Quick auctions" in thread.send.call_args.args[0]
    confirm = ix.response.edit_message.call_args.kwargs["content"]
    assert f"<#{THREAD_ID}>" in confirm and "5m" in confirm


@pytest.mark.asyncio
async def test_thread_can_be_turned_off(temp_db) -> None:
    thread = _thread()
    channel = _text_channel(thread)
    setup = SessionSetup(
        host_id=OFFICER,
        guild_id=GUILD_ID,
        channel=channel,
        pool=dkp_pools.main_pool(GUILD_ID),
        op_id=None,
        config=await auctions.get_pool_config(GUILD_ID, 0),
        use_thread=False,
    )
    select = PresetSelect(setup)
    select._values = ["open"]  # type: ignore[attr-defined]
    ix = _interaction(OFFICER, FakeChannel())
    ix.response.edit_message = AsyncMock()

    await select.callback(ix)  # type: ignore[arg-type]

    channel.send.return_value.create_thread.assert_not_called()
    assert await auctions.get_open_session(GUILD_ID, CHANNEL_ID) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(("in_session", "seconds"), [(True, 300), (False, 86400)])
async def test_default_length_is_quick_in_a_session_and_long_outside(
    temp_db,
    monkeypatch: pytest.MonkeyPatch,
    group: AuctionCommands,
    in_session: bool,
    seconds: int,
) -> None:
    if in_session:
        await _session()
    channel = FakeChannel()
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(OFFICER, channel)
    await group.create.callback(group, ix, "Paint", 10, None, 1, "", None)  # type: ignore[arg-type]
    auction = (await auctions.list_open_auctions(GUILD_ID))[-1]
    assert auction.ends_at - auction.created_at == seconds


@pytest.mark.asyncio
async def test_panel_splits_live_and_long_auctions(temp_db) -> None:
    session = await _session(THREAD_ID)
    quick = await auctions.create_auction(
        guild_id=GUILD_ID,
        item_name="Pure Carinite",
        description="",
        min_bid=10,
        increment=1,
        duration_seconds=300,
        created_by=OFFICER,
        channel_id=THREAD_ID,
        session_id=session.id,
    )
    await auctions.create_auction(
        guild_id=GUILD_ID,
        item_name="Cutlass Black",
        description="",
        min_bid=200,
        increment=10,
        duration_seconds=7 * 86400,
        created_by=OFFICER,
        channel_id=CHANNEL_ID,
    )
    open_auctions = await auctions.list_open_auctions(GUILD_ID)
    text = build_panel_embed(
        open_auctions, {quick.id: 150}, await auctions.list_open_sessions(GUILD_ID)
    ).description
    assert text is not None
    live, long = text.split("**📅 Long auctions**")
    assert "⚡ Live now" in live and f"<#{THREAD_ID}>" in live
    assert "Pure Carinite" in live and "high **150**" in live
    assert "Cutlass Black" in long and "Pure Carinite" not in long

    # With no session running the panel looks as before: one plain list.
    plain = build_panel_embed(open_auctions, {}, []).description
    assert plain is not None and "Live now" not in plain


def _bid_result(
    auction: auctions.Auction, extended: bool = False, outbid: int | None = None
) -> Any:
    return auctions.BidResult(
        auction=auction,
        amount=160,
        previous_leader_id=outbid,
        previous_amount=None,
        extended=extended,
        available_before=500,
    )


@pytest.mark.asyncio
async def test_bid_feed_posts_only_in_session_threads(temp_db) -> None:
    session = await _session(THREAD_ID)
    auction = await auctions.create_auction(
        guild_id=GUILD_ID,
        item_name="Pure Carinite",
        description="",
        min_bid=10,
        increment=1,
        duration_seconds=300,
        created_by=OFFICER,
        channel_id=THREAD_ID,
        session_id=session.id,
    )
    thread = _thread()
    client = SimpleNamespace(get_channel=lambda _cid: thread)

    await post_bid_feed(client, _bid_result(auction, extended=True, outbid=7), 42)
    sent = thread.send.call_args
    line = sent.args[0]
    assert "<@42> bid **160**" in line and "Pure Carinite" in line
    assert "next **161**+" in line
    assert "late bid, now ends" in line
    assert "<@7> you've been outbid" in line
    assert [u.id for u in sent.kwargs["allowed_mentions"].users] == [7]
    button = sent.kwargs["view"].children[0]
    assert button.custom_id == f"dkp_auction:min:{auction.id}"

    # Sealed bids stay hidden.
    thread.send.reset_mock()
    sealed = replace(auction, settings=modes.BUILTIN_BY_KEY["silent"].settings)
    await post_bid_feed(client, _bid_result(sealed), 42)
    thread.send.assert_not_called()

    # A normal channel (long auction) gets no feed.
    # A long auction in a normal channel: no feed line, the outbid member gets a DM.
    loser = SimpleNamespace(send=AsyncMock())
    plain = SimpleNamespace(
        get_channel=lambda _cid: FakeChannel(), get_user=lambda _uid: loser
    )
    await post_bid_feed(plain, _bid_result(auction, outbid=7), 42)
    thread.send.assert_not_called()
    assert "outbid on **#" in loser.send.call_args.args[0]

    # Raising your own bid pings nobody.
    loser.send.reset_mock()
    await post_bid_feed(plain, _bid_result(auction, outbid=42), 42)
    loser.send.assert_not_called()


@pytest.mark.asyncio
async def test_session_end_from_parent_finds_thread_and_archives_it(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: AuctionCommands
) -> None:
    session = await _session(THREAD_ID)
    thread = _thread()
    parent = FakeChannel()
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(OFFICER, parent)
    ix.client = SimpleNamespace(  # type: ignore[attr-defined]
        get_channel=lambda cid: thread if cid == THREAD_ID else parent
    )
    monkeypatch.setattr(auction_cog, "refresh_panel", AsyncMock())

    await group.session_end.callback(group, ix)  # type: ignore[arg-type]

    assert "ended" in _last(ix)["embed"].title
    ended = await auctions.get_session(GUILD_ID, session.id)
    assert ended is not None and not ended.is_open
    assert "ended" in thread.send.call_args.kwargs["embed"].title
    thread.edit.assert_awaited_once_with(archived=True)


@pytest.mark.asyncio
async def test_thread_stays_open_while_items_still_run(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: AuctionCommands
) -> None:
    session = await _session(THREAD_ID)
    await auctions.create_auction(
        guild_id=GUILD_ID,
        item_name="Paint",
        description="",
        min_bid=10,
        increment=1,
        duration_seconds=300,
        created_by=OFFICER,
        channel_id=THREAD_ID,
        session_id=session.id,
    )
    thread = _thread()
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(OFFICER, FakeChannel())
    ix.channel = thread
    ix.client = SimpleNamespace(get_channel=lambda _cid: thread)  # type: ignore[attr-defined]
    monkeypatch.setattr(auction_cog, "refresh_panel", AsyncMock())

    await group.session_end.callback(group, ix)  # type: ignore[arg-type]

    thread.send.assert_not_called()  # the summary was the reply in the thread
    thread.edit.assert_not_called()
