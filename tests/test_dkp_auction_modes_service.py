"""Service tests for swappable bid modes, sessions, presets and bidder filters."""

from __future__ import annotations

import pytest

from services import auction_modes as modes
from services import dkp_auction_service as auctions
from services import dkp_pools, dkp_service
from services.auction_modes import BidSettings
from services.db.database import Database
from services.dkp_auction_service import AuctionError

GUILD = 111
OFFICER = 99
ALICE, BOB, CAROL = 1, 2, 3
T0 = 1_700_000_000
DAY = 86400


async def _fund(user_id: int, amount: int, pool_id: int = 0) -> None:
    await dkp_service.adjust_points(
        GUILD, user_id, amount, "Op pay", OFFICER, pool_id=pool_id
    )


async def _auction(
    preset: str = "open",
    *,
    min_bid: int = 10,
    pool_id: int = 0,
    op_id: int | None = None,
    settings: BidSettings | None = None,
    session_id: int | None = None,
) -> auctions.Auction:
    return await auctions.create_auction(
        guild_id=GUILD,
        item_name="Pure Carinite",
        description="",
        min_bid=min_bid,
        increment=5,
        duration_seconds=3600,
        created_by=OFFICER,
        pool_id=pool_id,
        settings=settings or modes.BUILTIN_BY_KEY[preset].settings,
        op_id=op_id,
        session_id=session_id,
        now=T0,
    )


async def _op_with(users: list[int], started_at: int = T0 - DAY) -> int:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "INSERT INTO ops (guild_id, name, leader_id, channel_ids, created_by, "
            "started_at, status) VALUES (?, 'Escort', ?, '[1]', ?, ?, 'paid')",
            (GUILD, OFFICER, OFFICER, started_at),
        )
        op_id = int(cursor.lastrowid or 0)
        for user in users:
            await db.execute(
                "INSERT INTO op_presence (op_id, user_id, channel_id, joined_at, "
                "left_at) VALUES (?, ?, 1, ?, ?)",
                (op_id, user, started_at, started_at + 3600),
            )
        await db.commit()
    return op_id


# ---------------------------------------------------------------------------
# Modes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_silent_bids_hide_leader_and_hold_every_bid(temp_db) -> None:
    await _fund(ALICE, 100)
    await _fund(BOB, 100)
    auction = await _auction("silent")

    first = await auctions.place_bid(GUILD, auction.id, ALICE, 40, now=T0 + 10)
    assert first.previous_leader_id is None
    # A lower sealed bid is fine: nobody sees the others.
    await auctions.place_bid(GUILD, auction.id, BOB, 20, now=T0 + 20)
    # Alice can lower her bid too; her latest one counts.
    await auctions.place_bid(GUILD, auction.id, ALICE, 15, now=T0 + 30)

    other = await _auction("silent")
    _, held = await auctions.get_available(GUILD, BOB)
    assert held == 20  # sealed bids are always held

    late = await auctions.place_bid(GUILD, other.id, BOB, 10, now=T0 + 3590)
    assert late.extended is False  # no anti-snipe on sealed bids

    result = await auctions.close_auction(GUILD, auction.id, now=T0 + 3600)
    assert (result.winner_id, result.price) == (BOB, 20)


@pytest.mark.asyncio
async def test_vickrey_charges_second_price(temp_db) -> None:
    for user in (ALICE, BOB, CAROL):
        await _fund(user, 200)
    auction = await _auction("vickrey")
    await auctions.place_bid(GUILD, auction.id, ALICE, 90, now=T0 + 1)
    await auctions.place_bid(GUILD, auction.id, BOB, 150, now=T0 + 2)
    await auctions.place_bid(GUILD, auction.id, CAROL, 60, now=T0 + 3)

    result = await auctions.close_auction(GUILD, auction.id, now=T0 + 3600)

    assert (result.winner_id, result.price) == (BOB, 90)
    assert await dkp_service.get_balance(GUILD, BOB) == 110


@pytest.mark.asyncio
async def test_fixed_price_first_claim_closes_at_once(temp_db) -> None:
    await _fund(ALICE, 50)
    await _fund(BOB, 50)
    auction = await _auction("fixed", min_bid=30)

    with pytest.raises(AuctionError):
        await auctions.place_bid(GUILD, auction.id, ALICE, None, kind="need", now=T0)

    result = await auctions.place_bid(GUILD, auction.id, ALICE, None, now=T0 + 5)

    assert result.close is not None
    assert (result.close.winner_id, result.close.price) == (ALICE, 30)
    assert result.auction.status == auctions.STATUS_SOLD
    assert await dkp_service.get_balance(GUILD, ALICE) == 20
    with pytest.raises(AuctionError, match="closed"):
        await auctions.place_bid(GUILD, auction.id, BOB, None, now=T0 + 6)


@pytest.mark.asyncio
async def test_claim_needs_enough_free_points(temp_db) -> None:
    await _fund(ALICE, 20)
    auction = await _auction("fixed", min_bid=30)
    with pytest.raises(AuctionError, match="only have 20"):
        await auctions.place_bid(GUILD, auction.id, ALICE, None, now=T0)


@pytest.mark.asyncio
async def test_priority_queue_highest_balance_wins(temp_db) -> None:
    await _fund(ALICE, 60)
    await _fund(BOB, 300)
    auction = await _auction("priority", min_bid=50)
    await auctions.place_bid(GUILD, auction.id, ALICE, None, now=T0 + 1)
    await auctions.place_bid(GUILD, auction.id, BOB, None, now=T0 + 2)

    result = await auctions.close_auction(GUILD, auction.id, now=T0 + 3600)

    assert (result.winner_id, result.price) == (BOB, 50)


@pytest.mark.asyncio
async def test_roll_records_rolls_and_need_beats_greed(
    temp_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _fund(ALICE, 100)
    await _fund(BOB, 100)
    auction = await _auction(
        settings=BidSettings(winner="roll", price="free"), min_bid=0
    )
    await auctions.place_bid(GUILD, auction.id, ALICE, None, kind="greed", now=T0)
    await auctions.place_bid(GUILD, auction.id, BOB, None, kind="need", now=T0 + 1)
    monkeypatch.setattr(modes, "roll_dice", lambda users: {ALICE: 99, BOB: 3})

    result = await auctions.close_auction(GUILD, auction.id, now=T0 + 3600)

    assert result.winner_id == BOB
    assert result.price == 0
    assert result.transaction_id is None  # free: no ledger entry
    assert await dkp_service.get_balance(GUILD, BOB) == 100
    entries = {e.user_id: e.roll for e in await auctions.get_entries(auction.id)}
    assert entries == {ALICE: 99, BOB: 3}


@pytest.mark.asyncio
async def test_council_waits_for_officer_pick(temp_db) -> None:
    await _fund(ALICE, 100)
    await _fund(BOB, 10)
    auction = await _auction("council", min_bid=40)
    await auctions.place_bid(
        GUILD, auction.id, ALICE, None, note="  I fly   logi ", now=T0
    )

    closed = await auctions.close_auction(GUILD, auction.id, now=T0 + 3600)
    assert closed.auction.status == auctions.STATUS_AWAITING_PICK
    assert [a.id for a in await auctions.list_awaiting_pick(GUILD)] == [auction.id]
    assert (await auctions.get_entries(auction.id))[0].note == "I fly logi"

    with pytest.raises(AuctionError, match="interested"):
        await auctions.pick_winner(GUILD, auction.id, BOB, OFFICER)
    result = await auctions.pick_winner(GUILD, auction.id, ALICE, OFFICER)

    assert (result.winner_id, result.price) == (ALICE, 40)
    assert result.auction.status == auctions.STATUS_SOLD
    assert await dkp_service.get_balance(GUILD, ALICE) == 60


@pytest.mark.asyncio
async def test_council_with_no_entries_closes_unsold(temp_db) -> None:
    auction = await _auction("council")
    result = await auctions.close_auction(GUILD, auction.id, now=T0 + 3600)
    assert result.auction.status == auctions.STATUS_UNSOLD


@pytest.mark.asyncio
async def test_withdraw_sealed_and_interest_but_not_open_bids(temp_db) -> None:
    await _fund(ALICE, 100)
    sealed = await _auction("silent")
    await auctions.place_bid(GUILD, sealed.id, ALICE, 30, now=T0)
    await auctions.withdraw(GUILD, sealed.id, ALICE, now=T0 + 1)
    assert await auctions.get_entries(sealed.id) == []
    assert await auctions.get_available(GUILD, ALICE) == (100, 0)
    with pytest.raises(AuctionError, match="haven't entered"):
        await auctions.withdraw(GUILD, sealed.id, ALICE, now=T0 + 2)

    open_auction = await _auction("open")
    await auctions.place_bid(GUILD, open_auction.id, ALICE, 30, now=T0)
    with pytest.raises(AuctionError, match="can't be withdrawn"):
        await auctions.withdraw(GUILD, open_auction.id, ALICE, now=T0 + 1)


@pytest.mark.asyncio
async def test_holds_across_modes_limit_spending(temp_db) -> None:
    await _fund(ALICE, 100)
    priority = await _auction("priority", min_bid=70)
    await auctions.place_bid(GUILD, priority.id, ALICE, None, now=T0)
    open_auction = await _auction("open")
    with pytest.raises(AuctionError, match="70 is held"):
        await auctions.place_bid(GUILD, open_auction.id, ALICE, 40, now=T0 + 1)
    await auctions.place_bid(GUILD, open_auction.id, ALICE, 30, now=T0 + 2)


# ---------------------------------------------------------------------------
# Pools, floors and bidder filters
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auction_uses_its_pool_balance(temp_db) -> None:
    pool = await dkp_pools.create_pool(GUILD, "Ironclad", OFFICER)
    await _fund(ALICE, 500)  # Main
    await _fund(ALICE, 40, pool_id=pool.id)
    auction = await _auction(pool_id=pool.id)

    with pytest.raises(AuctionError, match="only have 40"):
        await auctions.place_bid(GUILD, auction.id, ALICE, 60, now=T0)
    await auctions.place_bid(GUILD, auction.id, ALICE, 35, now=T0 + 1)
    result = await auctions.close_auction(GUILD, auction.id, now=T0 + 3600)

    assert result.price == 35
    assert await dkp_service.get_balance(GUILD, ALICE, pool_id=pool.id) == 5
    assert await dkp_service.get_balance(GUILD, ALICE) == 500


@pytest.mark.asyncio
async def test_min_bid_floor(temp_db) -> None:
    config = auctions.PoolAuctionConfig(min_bid_floor=25)
    await auctions.save_pool_config(GUILD, 0, config, OFFICER)
    with pytest.raises(AuctionError, match="lowest allowed"):
        await _auction(min_bid=10)
    await _auction(min_bid=25)
    # Free items ignore the floor
    await _auction(settings=BidSettings(winner="roll", price="free"), min_bid=0)


@pytest.mark.asyncio
async def test_only_op_attendees_can_bid(temp_db) -> None:
    await _fund(ALICE, 100)
    await _fund(BOB, 100)
    op_id = await _op_with([ALICE])
    settings = BidSettings(eligibility="op")
    with pytest.raises(AuctionError, match="needs an op"):
        await _auction(settings=settings)
    auction = await _auction(settings=settings, op_id=op_id)

    await auctions.place_bid(GUILD, auction.id, ALICE, 10, now=T0)
    with pytest.raises(AuctionError, match=f"op #{op_id}"):
        await auctions.place_bid(GUILD, auction.id, BOB, 20, now=T0 + 1)

    result = await auctions.close_auction(GUILD, auction.id, now=T0 + 3600)
    tx = await dkp_service.get_transaction(GUILD, result.transaction_id or 0)
    assert tx is not None and tx.amount == -10


@pytest.mark.asyncio
async def test_recent_ops_filter(temp_db) -> None:
    await _fund(ALICE, 100)
    await _fund(BOB, 100)
    await _op_with([ALICE, BOB], started_at=T0 - 2 * DAY)
    await _op_with([ALICE], started_at=T0 - 3 * DAY)
    await _op_with([BOB], started_at=T0 - 45 * DAY)  # too old
    auction = await _auction(settings=BidSettings(eligibility="recent", recent_ops=2))

    await auctions.place_bid(GUILD, auction.id, ALICE, 10, now=T0)
    with pytest.raises(AuctionError, match="you have 1"):
        await auctions.place_bid(GUILD, auction.id, BOB, 20, now=T0 + 1)


@pytest.mark.asyncio
async def test_new_members_only(temp_db) -> None:
    await _fund(ALICE, 100)
    await _fund(BOB, 100)
    auction = await _auction(settings=BidSettings(eligibility="new", new_days=30))
    await auctions.place_bid(GUILD, auction.id, ALICE, 10, joined_at=T0 - DAY, now=T0)
    with pytest.raises(AuctionError, match="joined in the last 30"):
        await auctions.place_bid(
            GUILD, auction.id, BOB, 20, joined_at=T0 - 90 * DAY, now=T0 + 1
        )
    with pytest.raises(AuctionError):
        await auctions.place_bid(GUILD, auction.id, BOB, 20, joined_at=None, now=T0 + 2)


# ---------------------------------------------------------------------------
# Sessions and presets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_lifecycle(temp_db) -> None:
    vickrey = modes.BUILTIN_BY_KEY["vickrey"].settings
    session = await auctions.start_session(
        guild_id=GUILD,
        channel_id=55,
        pool_id=0,
        preset="vickrey",
        settings=vickrey,
        started_by=OFFICER,
        now=T0,
    )
    assert (await auctions.get_open_session(GUILD, 55)) == session
    with pytest.raises(AuctionError, match="already running"):
        await auctions.start_session(
            guild_id=GUILD,
            channel_id=55,
            pool_id=0,
            preset="open",
            settings=BidSettings(),
            started_by=OFFICER,
        )

    await _fund(ALICE, 100)
    sold = await _auction(settings=vickrey, session_id=session.id)
    await auctions.place_bid(GUILD, sold.id, ALICE, 50, now=T0 + 1)
    await auctions.close_auction(GUILD, sold.id, now=T0 + 3600)
    await _auction(settings=vickrey, session_id=session.id)

    ended, listed = await auctions.end_session(
        GUILD, session.id, OFFICER, now=T0 + 4000
    )
    assert not ended.is_open
    assert [a.status for a in listed] == ["sold", "open"]
    assert await auctions.get_open_session(GUILD, 55) is None
    with pytest.raises(AuctionError):
        await auctions.end_session(GUILD, session.id, OFFICER)


@pytest.mark.asyncio
async def test_session_op_mode_needs_op(temp_db) -> None:
    with pytest.raises(AuctionError, match="needs an op"):
        await auctions.start_session(
            guild_id=GUILD,
            channel_id=55,
            pool_id=0,
            preset="custom",
            settings=BidSettings(eligibility="op"),
            started_by=OFFICER,
        )


@pytest.mark.asyncio
async def test_saved_presets_and_default(temp_db) -> None:
    custom = BidSettings(sealed=True, winner="high_bid", price="second_bid")
    name = await auctions.save_preset(GUILD, 0, " Loot  night ", custom, OFFICER)
    assert name == "Loot night"
    config = await auctions.get_pool_config(GUILD, 0)
    assert config.presets == {"Loot night": custom}

    config.default_preset = "custom:Loot night"
    await auctions.save_pool_config(GUILD, 0, config, OFFICER)
    assert (await auctions.get_pool_config(GUILD, 0)).default_preset == (
        "custom:Loot night"
    )

    # Overwriting keeps one entry; deleting resets the default.
    await auctions.save_preset(GUILD, 0, "loot NIGHT", BidSettings(), OFFICER)
    assert list((await auctions.get_pool_config(GUILD, 0)).presets) == ["loot NIGHT"]
    await auctions.delete_preset(GUILD, 0, "Loot Night", OFFICER)
    config = await auctions.get_pool_config(GUILD, 0)
    assert config.presets == {}
    assert config.default_preset == "open"
    with pytest.raises(modes.SettingsError):
        await auctions.delete_preset(GUILD, 0, "gone", OFFICER)


def test_pool_config_ignores_bad_data() -> None:
    config = auctions.PoolAuctionConfig.from_json(
        '{"default_preset": "custom:missing", "min_bid_floor": -5, "presets": []}'
    )
    assert config.default_preset == "open"
    assert config.min_bid_floor == 0
    assert config.presets == {}
