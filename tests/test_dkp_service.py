"""Tests for the DKP ledger service."""

from __future__ import annotations

import asyncio

import pytest

from services import dkp_service
from services.db.database import Database
from services.dkp_service import DkpError, InsufficientPointsError

GUILD = 111
OTHER_GUILD = 222
ALICE = 1
BOB = 2
CAROL = 3
OFFICER = 99


@pytest.mark.asyncio
async def test_award_creates_balance_and_ledger(temp_db) -> None:
    """Awarding points to a new member starts from zero and logs the change."""
    # Act
    result = await dkp_service.adjust_points(GUILD, ALICE, 50, "Raid night", OFFICER)

    # Assert
    assert result.balance_before == 0
    assert result.balance_after == 50
    assert await dkp_service.get_balance(GUILD, ALICE) == 50
    history = await dkp_service.get_history(GUILD, ALICE)
    assert len(history) == 1
    assert history[0].amount == 50
    assert history[0].reason == "Raid night"
    assert history[0].actor_id == OFFICER
    assert history[0].balance_after == 50


@pytest.mark.asyncio
async def test_subtract_reduces_balance(temp_db) -> None:
    """Subtracting lowers the balance and records a negative entry."""
    # Arrange
    await dkp_service.adjust_points(GUILD, ALICE, 50, "Raid", OFFICER)

    # Act
    result = await dkp_service.adjust_points(GUILD, ALICE, -20, "Bought loot", OFFICER)

    # Assert
    assert result.balance_before == 50
    assert result.balance_after == 30
    history = await dkp_service.get_history(GUILD, ALICE)
    assert [h.amount for h in history] == [-20, 50]


@pytest.mark.asyncio
async def test_subtract_below_zero_is_rejected_and_not_logged(temp_db) -> None:
    """A subtraction that would go negative fails and changes nothing."""
    # Arrange
    await dkp_service.adjust_points(GUILD, ALICE, 10, "Raid", OFFICER)

    # Act / Assert
    with pytest.raises(InsufficientPointsError) as exc_info:
        await dkp_service.adjust_points(GUILD, ALICE, -11, "Too much", OFFICER)

    assert exc_info.value.balance == 10
    assert await dkp_service.get_balance(GUILD, ALICE) == 10
    assert len(await dkp_service.get_history(GUILD, ALICE)) == 1


@pytest.mark.asyncio
async def test_allow_negative_permits_debt(temp_db) -> None:
    """allow_negative lets a balance go below zero."""
    result = await dkp_service.adjust_points(
        GUILD, ALICE, -5, "Penalty", OFFICER, allow_negative=True
    )
    assert result.balance_after == -5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("amount", "reason"),
    [
        (0, "zero"),
        (dkp_service.MAX_ADJUSTMENT + 1, "too big"),
        (5, "   "),
        (5, "x" * (dkp_service.MAX_REASON_LENGTH + 1)),
    ],
)
async def test_invalid_adjustments_rejected(temp_db, amount: int, reason: str) -> None:
    """Zero, oversized amounts and blank/long reasons are refused."""
    with pytest.raises(DkpError):
        await dkp_service.adjust_points(GUILD, ALICE, amount, reason, OFFICER)
    assert await dkp_service.get_balance(GUILD, ALICE) == 0


@pytest.mark.asyncio
async def test_balances_are_per_guild(temp_db) -> None:
    """Points in one guild don't show up in another."""
    await dkp_service.adjust_points(GUILD, ALICE, 40, "Raid", OFFICER)
    assert await dkp_service.get_balance(OTHER_GUILD, ALICE) == 0
    assert await dkp_service.get_history(OTHER_GUILD, ALICE) == []


@pytest.mark.asyncio
async def test_leaderboard_orders_and_ties(temp_db) -> None:
    """Leaderboard is highest first, ties share a rank, zero balances hidden."""
    # Arrange
    await dkp_service.adjust_points(GUILD, ALICE, 30, "r", OFFICER)
    await dkp_service.adjust_points(GUILD, BOB, 50, "r", OFFICER)
    await dkp_service.adjust_points(GUILD, CAROL, 30, "r", OFFICER)
    await dkp_service.adjust_points(GUILD, 4, 5, "r", OFFICER)
    await dkp_service.adjust_points(GUILD, 4, -5, "r", OFFICER)

    # Act
    board = await dkp_service.get_leaderboard(GUILD, limit=10)

    # Assert
    assert [(e.user_id, e.rank, e.balance) for e in board] == [
        (BOB, 1, 50),
        (ALICE, 2, 30),
        (CAROL, 2, 30),
    ]
    assert await dkp_service.get_rank(GUILD, BOB) == 1
    assert await dkp_service.get_rank(GUILD, CAROL) == 2
    assert await dkp_service.get_rank(GUILD, 12345) is None


@pytest.mark.asyncio
async def test_concurrent_subtractions_cannot_overdraw(temp_db) -> None:
    """Two simultaneous subtractions can't both spend the same points."""
    # Arrange
    await dkp_service.adjust_points(GUILD, ALICE, 10, "Raid", OFFICER)

    # Act
    results = await asyncio.gather(
        dkp_service.adjust_points(GUILD, ALICE, -10, "a", OFFICER),
        dkp_service.adjust_points(GUILD, ALICE, -10, "b", OFFICER),
        return_exceptions=True,
    )

    # Assert
    failures = [r for r in results if isinstance(r, InsufficientPointsError)]
    assert len(failures) == 1
    assert await dkp_service.get_balance(GUILD, ALICE) == 0


@pytest.mark.asyncio
async def test_ledger_matches_balance(temp_db) -> None:
    """Sum of ledger amounts always equals the stored balance."""
    for amount in (10, 25, -5, 40, -70):
        await dkp_service.adjust_points(GUILD, ALICE, amount, "r", OFFICER)

    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT SUM(amount) FROM dkp_transactions WHERE guild_id=? AND user_id=?",
            (GUILD, ALICE),
        )
        row = await cursor.fetchone()
    assert row[0] == await dkp_service.get_balance(GUILD, ALICE) == 0


@pytest.mark.asyncio
async def test_bulk_award_pays_each_member_once(temp_db) -> None:
    """Bulk award pays every listed member, collapsing duplicates."""
    results = await dkp_service.adjust_points_bulk(
        GUILD, [ALICE, BOB, ALICE], 15, "Op attendance", OFFICER
    )
    assert [r.user_id for r in results] == [ALICE, BOB]
    assert await dkp_service.get_balance(GUILD, ALICE) == 15
    assert await dkp_service.get_balance(GUILD, BOB) == 15


@pytest.mark.asyncio
async def test_bulk_is_all_or_nothing(temp_db) -> None:
    """If one member can't afford a bulk subtraction, nobody is charged."""
    await dkp_service.adjust_points(GUILD, ALICE, 20, "r", OFFICER)
    await dkp_service.adjust_points(GUILD, BOB, 5, "r", OFFICER)

    with pytest.raises(InsufficientPointsError):
        await dkp_service.adjust_points_bulk(GUILD, [ALICE, BOB], -10, "x", OFFICER)

    assert await dkp_service.get_balance(GUILD, ALICE) == 20
    assert await dkp_service.get_balance(GUILD, BOB) == 5


@pytest.mark.asyncio
async def test_bulk_requires_members(temp_db) -> None:
    """An empty member list is refused."""
    with pytest.raises(DkpError):
        await dkp_service.adjust_points_bulk(GUILD, [], 5, "x", OFFICER)


@pytest.mark.asyncio
async def test_undo_reverses_once(temp_db) -> None:
    """Undo writes an opposite entry, keeps the original, and can't repeat."""
    # Arrange
    award = await dkp_service.adjust_points(GUILD, ALICE, 25, "Raid", OFFICER)

    # Act
    original, reversal = await dkp_service.undo_transaction(
        GUILD, award.transaction_id, OFFICER
    )

    # Assert
    assert original.amount == 25
    assert reversal.amount == -25
    assert reversal.balance_after == 0
    history = await dkp_service.get_history(GUILD, ALICE)
    assert [h.amount for h in history] == [-25, 25]
    assert history[0].reason == "Undo #1: Raid"

    with pytest.raises(DkpError, match="already undone"):
        await dkp_service.undo_transaction(GUILD, award.transaction_id, OFFICER)
    with pytest.raises(DkpError, match="itself an undo"):
        await dkp_service.undo_transaction(GUILD, reversal.transaction_id, OFFICER)


@pytest.mark.asyncio
async def test_undo_unknown_or_other_guild(temp_db) -> None:
    """Undo can't touch entries that don't exist or belong to another guild."""
    award = await dkp_service.adjust_points(OTHER_GUILD, ALICE, 5, "r", OFFICER)
    with pytest.raises(DkpError, match="No DKP entry"):
        await dkp_service.undo_transaction(GUILD, award.transaction_id, OFFICER)
    with pytest.raises(DkpError, match="No DKP entry"):
        await dkp_service.undo_transaction(GUILD, 9999, OFFICER)


@pytest.mark.asyncio
async def test_undo_award_already_spent_is_refused(temp_db) -> None:
    """Undoing an award the member already spent would go negative: refused."""
    award = await dkp_service.adjust_points(GUILD, ALICE, 10, "r", OFFICER)
    await dkp_service.adjust_points(GUILD, ALICE, -8, "loot", OFFICER)

    with pytest.raises(InsufficientPointsError):
        await dkp_service.undo_transaction(GUILD, award.transaction_id, OFFICER)
    assert await dkp_service.get_balance(GUILD, ALICE) == 2
