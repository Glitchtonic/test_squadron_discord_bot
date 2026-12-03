"""Tests for the DKP auction house service."""

from __future__ import annotations

import asyncio

import pytest

from services import dkp_auction_service as auctions
from services import dkp_service
from services.dkp_auction_service import AuctionError

GUILD = 111
OTHER_GUILD = 222
OFFICER = 99
ALICE = 1
BOB = 2
CAROL = 3
T0 = 1_700_000_000


async def _fund(user_id: int, amount: int, guild: int = GUILD) -> None:
    await dkp_service.adjust_points(guild, user_id, amount, "Op pay", OFFICER)


async def _auction(
    min_bid: int = 10,
    increment: int = 5,
    duration: int = 3600,
    guild: int = GUILD,
    name: str = "Polaris paint",
) -> auctions.Auction:
    return await auctions.create_auction(
        guild_id=guild,
        item_name=name,
        description="From the Jumptown op",
        min_bid=min_bid,
        increment=increment,
        duration_seconds=duration,
        created_by=OFFICER,
        now=T0,
    )


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("30m", 1800),
        ("2h", 7200),
        ("1d", 86400),
        ("1d12h", 129600),
        ("1h 30m", 5400),
        ("45", 2700),
    ],
)
def test_parse_duration(text: str, seconds: int) -> None:
    assert auctions.parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "abc", "2x", "0m", "15d", "1h2"])
def test_parse_duration_rejects_bad_input(text: str) -> None:
    with pytest.raises(AuctionError):
        auctions.parse_duration(text)


@pytest.mark.asyncio
async def test_create_auction_validates(temp_db) -> None:
    with pytest.raises(AuctionError):
        await _auction(min_bid=0)
    with pytest.raises(AuctionError):
        await _auction(duration=10)
    with pytest.raises(AuctionError):
        await auctions.create_auction(
            guild_id=GUILD,
            item_name="   ",
            description="",
            min_bid=1,
            increment=1,
            duration_seconds=3600,
            created_by=OFFICER,
        )


@pytest.mark.asyncio
async def test_create_and_list(temp_db) -> None:
    first = await _auction(duration=7200, name="Later")
    second = await _auction(duration=3600, name="Sooner")
    await _auction(guild=OTHER_GUILD)

    listed = await auctions.list_open_auctions(GUILD)

    assert [a.id for a in listed] == [second.id, first.id]
    assert first.ends_at == T0 + 7200
    assert first.is_open


@pytest.mark.asyncio
async def test_first_bid_must_meet_minimum_then_increment(temp_db) -> None:
    await _fund(ALICE, 100)
    await _fund(BOB, 100)
    auction = await _auction(min_bid=10, increment=5)

    with pytest.raises(AuctionError, match="at least 10"):
        await auctions.place_bid(GUILD, auction.id, ALICE, 9, now=T0)
    result = await auctions.place_bid(GUILD, auction.id, ALICE, 10, now=T0)
    assert result.previous_leader_id is None

    with pytest.raises(AuctionError, match="at least 15"):
        await auctions.place_bid(GUILD, auction.id, BOB, 14, now=T0)
    result = await auctions.place_bid(GUILD, auction.id, BOB, 15, now=T0)
    assert result.previous_leader_id == ALICE
    assert result.previous_amount == 10


@pytest.mark.asyncio
async def test_minimum_bid_when_amount_omitted(temp_db) -> None:
    await _fund(ALICE, 100)
    await _fund(BOB, 100)
    auction = await _auction(min_bid=10, increment=5)

    first = await auctions.place_bid(GUILD, auction.id, ALICE, None, now=T0)
    second = await auctions.place_bid(GUILD, auction.id, BOB, None, now=T0)

    assert (first.amount, second.amount) == (10, 15)


@pytest.mark.asyncio
async def test_cannot_bid_more_than_balance(temp_db) -> None:
    await _fund(ALICE, 20)
    auction = await _auction(min_bid=10)

    with pytest.raises(AuctionError, match="only have 20"):
        await auctions.place_bid(GUILD, auction.id, ALICE, 21, now=T0)
    assert await auctions.get_high_bid(auction.id) is None


@pytest.mark.asyncio
async def test_leading_bids_hold_points_across_auctions(temp_db) -> None:
    """You can't promise the same DKP on two auctions at once."""
    await _fund(ALICE, 50)
    await _fund(BOB, 100)
    first = await _auction(min_bid=10, increment=1)
    second = await _auction(min_bid=10, increment=1, name="Second")

    await auctions.place_bid(GUILD, first.id, ALICE, 40, now=T0)
    with pytest.raises(AuctionError, match="40 is held"):
        await auctions.place_bid(GUILD, second.id, ALICE, 11, now=T0)
    assert await auctions.get_available(GUILD, ALICE) == (50, 40)

    # Once outbid, the hold is released.
    await auctions.place_bid(GUILD, first.id, BOB, 41, now=T0)
    await auctions.place_bid(GUILD, second.id, ALICE, 50, now=T0)
    assert await auctions.get_available(GUILD, ALICE) == (50, 50)


@pytest.mark.asyncio
async def test_raising_own_bid_does_not_double_count(temp_db) -> None:
    await _fund(ALICE, 30)
    auction = await _auction(min_bid=10, increment=5)

    await auctions.place_bid(GUILD, auction.id, ALICE, 20, now=T0)
    result = await auctions.place_bid(GUILD, auction.id, ALICE, 30, now=T0)

    assert result.amount == 30


@pytest.mark.asyncio
async def test_lister_cannot_bid(temp_db) -> None:
    await _fund(OFFICER, 100)
    auction = await _auction()
    with pytest.raises(AuctionError, match="you listed"):
        await auctions.place_bid(GUILD, auction.id, OFFICER, 10, now=T0)


@pytest.mark.asyncio
async def test_bids_rejected_after_end_or_in_other_guild(temp_db) -> None:
    await _fund(ALICE, 100)
    auction = await _auction(duration=600)

    with pytest.raises(AuctionError, match="closed"):
        await auctions.place_bid(GUILD, auction.id, ALICE, 10, now=T0 + 600)
    with pytest.raises(AuctionError, match="No auction"):
        await auctions.place_bid(OTHER_GUILD, auction.id, ALICE, 10, now=T0)


@pytest.mark.asyncio
async def test_late_bid_extends_timer(temp_db) -> None:
    await _fund(ALICE, 100)
    auction = await _auction(duration=600)

    early = await auctions.place_bid(GUILD, auction.id, ALICE, 10, now=T0 + 60)
    assert not early.extended
    late = await auctions.place_bid(GUILD, auction.id, ALICE, 20, now=T0 + 590)

    assert late.extended
    assert late.auction.ends_at == T0 + 590 + auctions.SNIPE_WINDOW


@pytest.mark.asyncio
async def test_close_charges_winner_through_ledger(temp_db) -> None:
    await _fund(ALICE, 100)
    await _fund(BOB, 100)
    auction = await _auction(min_bid=10, increment=5)
    await auctions.place_bid(GUILD, auction.id, ALICE, 10, now=T0)
    await auctions.place_bid(GUILD, auction.id, BOB, 30, now=T0)

    result = await auctions.close_auction(GUILD, auction.id, now=T0 + 3600)

    assert result.winner_id == BOB
    assert result.price == 30
    assert result.auction.status == auctions.STATUS_SOLD
    assert await dkp_service.get_balance(GUILD, BOB) == 70
    assert await dkp_service.get_balance(GUILD, ALICE) == 100
    history = await dkp_service.get_history(GUILD, BOB)
    assert history[0].amount == -30
    assert history[0].reason == "Auction #1: Polaris paint"
    assert history[0].actor_id == OFFICER
    assert history[0].id == result.transaction_id


@pytest.mark.asyncio
async def test_close_falls_back_when_winner_cannot_pay(temp_db) -> None:
    """If the leader spent their points elsewhere, the runner-up wins at their bid."""
    await _fund(ALICE, 100)
    await _fund(BOB, 100)
    auction = await _auction(min_bid=10, increment=5)
    await auctions.place_bid(GUILD, auction.id, ALICE, 20, now=T0)
    await auctions.place_bid(GUILD, auction.id, BOB, 60, now=T0)
    await dkp_service.adjust_points(GUILD, BOB, -50, "Penalty", OFFICER)

    result = await auctions.close_auction(GUILD, auction.id, now=T0 + 3600)

    assert result.winner_id == ALICE
    assert result.price == 20
    assert result.skipped_user_ids == (BOB,)
    assert await dkp_service.get_balance(GUILD, BOB) == 50


@pytest.mark.asyncio
async def test_close_without_bids_is_unsold(temp_db) -> None:
    auction = await _auction()
    result = await auctions.close_auction(GUILD, auction.id, closed_by=OFFICER)
    assert result.winner_id is None
    assert result.auction.status == auctions.STATUS_UNSOLD
    with pytest.raises(AuctionError, match="already unsold"):
        await auctions.close_auction(GUILD, auction.id)


@pytest.mark.asyncio
async def test_cancel_charges_nobody_and_releases_holds(temp_db) -> None:
    await _fund(ALICE, 50)
    auction = await _auction()
    await auctions.place_bid(GUILD, auction.id, ALICE, 50, now=T0)

    cancelled = await auctions.cancel_auction(GUILD, auction.id, OFFICER)

    assert cancelled.status == auctions.STATUS_CANCELLED
    assert await auctions.get_available(GUILD, ALICE) == (50, 0)
    with pytest.raises(AuctionError):
        await auctions.place_bid(GUILD, auction.id, ALICE, 50, now=T0)


@pytest.mark.asyncio
async def test_auction_charge_can_be_undone(temp_db) -> None:
    """Refunds go through the normal /dkp undo."""
    await _fund(ALICE, 40)
    auction = await _auction()
    await auctions.place_bid(GUILD, auction.id, ALICE, 25, now=T0)
    result = await auctions.close_auction(GUILD, auction.id, now=T0 + 3600)
    assert result.transaction_id is not None

    await dkp_service.undo_transaction(GUILD, result.transaction_id, OFFICER)

    assert await dkp_service.get_balance(GUILD, ALICE) == 40


@pytest.mark.asyncio
async def test_due_auctions(temp_db) -> None:
    short = await _auction(duration=600)
    await _auction(duration=3600)

    due = await auctions.get_due_auctions(now=T0 + 600)

    assert [a.id for a in due] == [short.id]


@pytest.mark.asyncio
async def test_concurrent_bids_cannot_overcommit(temp_db) -> None:
    """Simultaneous bids on two auctions can't both spend the same points."""
    await _fund(ALICE, 50)
    first = await _auction(min_bid=40)
    second = await _auction(min_bid=40, name="Second")

    results = await asyncio.gather(
        auctions.place_bid(GUILD, first.id, ALICE, 40, now=T0),
        auctions.place_bid(GUILD, second.id, ALICE, 40, now=T0),
        return_exceptions=True,
    )

    assert sum(isinstance(r, AuctionError) for r in results) == 1
    assert await auctions.get_available(GUILD, ALICE) == (50, 40)
