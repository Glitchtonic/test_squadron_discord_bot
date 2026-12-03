"""DKP (points) ledger: balances, adjustments, leaderboard and history.

Every change is written as a row in ``dkp_transactions`` and applied to
``dkp_balances`` inside a single transaction, so the ledger and the balance
can never drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from services.db.database import Database
from utils.logging import get_logger

if TYPE_CHECKING:
    import aiosqlite

logger = get_logger(__name__)

MAX_ADJUSTMENT = 1_000_000
MAX_REASON_LENGTH = 200


class DkpError(Exception):
    """Raised when a DKP adjustment is rejected (bad input or balance rule)."""


class InsufficientPointsError(DkpError):
    """Raised when a subtraction would push a balance below zero."""

    def __init__(self, balance: int, requested: int) -> None:
        super().__init__(f"Member only has {balance} DKP, cannot subtract {requested}.")
        self.balance = balance
        self.requested = requested


@dataclass(slots=True, frozen=True)
class DkpAdjustment:
    """Result of a successful point change."""

    guild_id: int
    user_id: int
    amount: int
    balance_before: int
    balance_after: int
    transaction_id: int


@dataclass(slots=True, frozen=True)
class DkpTransaction:
    """One ledger entry."""

    id: int
    user_id: int
    amount: int
    balance_after: int
    reason: str
    actor_id: int
    created_at: int


@dataclass(slots=True, frozen=True)
class LeaderboardEntry:
    """One row of the leaderboard."""

    rank: int
    user_id: int
    balance: int


def _validate(amount: int, reason: str) -> str:
    """Validate an adjustment and return the cleaned reason.

    AI Notes:
        ``amount`` is signed here (negative = subtract); commands pass a
        positive value and the sign is applied by award/subtract.
    """
    if amount == 0:
        raise DkpError("Amount must not be zero.")
    if abs(amount) > MAX_ADJUSTMENT:
        raise DkpError(f"Amount must be at most {MAX_ADJUSTMENT:,}.")
    cleaned = reason.strip()
    if not cleaned:
        raise DkpError("A reason is required.")
    if len(cleaned) > MAX_REASON_LENGTH:
        raise DkpError(f"Reason must be at most {MAX_REASON_LENGTH} characters.")
    return cleaned


async def _apply_in_tx(
    db: aiosqlite.Connection,
    *,
    guild_id: int,
    user_id: int,
    amount: int,
    reason: str,
    actor_id: int,
    allow_negative: bool,
    reverses_id: int | None = None,
    op_id: int | None = None,
) -> DkpAdjustment:
    """Apply one change inside an already-open write transaction."""
    cursor = await db.execute(
        "SELECT balance FROM dkp_balances WHERE guild_id = ? AND user_id = ?",
        (guild_id, user_id),
    )
    row = await cursor.fetchone()
    before = int(row[0]) if row else 0
    after = before + amount

    if after < 0 and not allow_negative:
        raise InsufficientPointsError(before, -amount)

    await db.execute(
        """
        INSERT INTO dkp_balances (guild_id, user_id, balance, updated_at)
        VALUES (?, ?, ?, strftime('%s','now'))
        ON CONFLICT(guild_id, user_id) DO UPDATE SET
            balance = excluded.balance,
            updated_at = excluded.updated_at
        """,
        (guild_id, user_id, after),
    )
    cursor = await db.execute(
        """
        INSERT INTO dkp_transactions
            (guild_id, user_id, amount, balance_after, reason, actor_id,
             reverses_id, op_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (guild_id, user_id, amount, after, reason, actor_id, reverses_id, op_id),
    )
    return DkpAdjustment(
        guild_id=guild_id,
        user_id=user_id,
        amount=amount,
        balance_before=before,
        balance_after=after,
        transaction_id=int(cursor.lastrowid or 0),
    )


async def adjust_points(
    guild_id: int,
    user_id: int,
    amount: int,
    reason: str,
    actor_id: int,
    *,
    allow_negative: bool = False,
) -> DkpAdjustment:
    """Apply a signed point change and record it in the ledger.

    Args:
        guild_id: Guild the points belong to.
        user_id: Member receiving or losing points.
        amount: Signed change (positive awards, negative subtracts).
        reason: Why the change was made (required, shown in history).
        actor_id: Staff member who issued the change.
        allow_negative: Permit the balance to drop below zero.

    Returns:
        The applied adjustment with before/after balances.

    Raises:
        DkpError: Invalid amount or reason.
        InsufficientPointsError: Subtraction would go below zero.
    """
    results = await adjust_points_bulk(
        guild_id,
        [user_id],
        amount,
        reason,
        actor_id,
        allow_negative=allow_negative,
    )
    return results[0]


async def adjust_points_bulk(
    guild_id: int,
    user_ids: list[int],
    amount: int,
    reason: str,
    actor_id: int,
    *,
    allow_negative: bool = False,
) -> list[DkpAdjustment]:
    """Apply the same change to several members in one all-or-nothing transaction.

    AI Notes:
        BEGIN IMMEDIATE takes SQLite's write lock before any balance is read,
        so two concurrent subtractions can't both pass the balance check.
        Duplicate user IDs are collapsed so nobody is paid twice.
    """
    cleaned_reason = _validate(amount, reason)
    unique_ids = list(dict.fromkeys(user_ids))
    if not unique_ids:
        raise DkpError("No members to adjust.")

    results: list[DkpAdjustment] = []
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            for user_id in unique_ids:
                results.append(
                    await _apply_in_tx(
                        db,
                        guild_id=guild_id,
                        user_id=user_id,
                        amount=amount,
                        reason=cleaned_reason,
                        actor_id=actor_id,
                        allow_negative=allow_negative,
                    )
                )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    logger.info(
        "DKP adjusted",
        extra={
            "guild_id": guild_id,
            "user_ids": unique_ids,
            "actor_id": actor_id,
            "amount": amount,
        },
    )
    return results


@dataclass(slots=True, frozen=True)
class DkpEntry:
    """One member's change in a batch payout (see ``apply_entries``)."""

    user_id: int
    amount: int
    reason: str


async def apply_entries(
    guild_id: int,
    entries: list[DkpEntry],
    actor_id: int,
    *,
    op_id: int | None = None,
    balance_cap: int | None = None,
) -> list[DkpAdjustment]:
    """Apply different signed changes to several members in one transaction.

    Used for op payouts, where each member earns a different amount.

    AI Notes:
        Penalties never push a balance below zero: a negative entry is
        clamped to what the member holds, and skipped if that is nothing.
        With ``balance_cap`` set, awards are clamped so the balance stops at
        the cap. Zero-amount entries are skipped, so the result can be
        shorter than ``entries``. Each member may appear once.
    """
    seen: set[int] = set()
    cleaned: list[tuple[DkpEntry, str]] = []
    for entry in entries:
        if entry.user_id in seen:
            raise DkpError(f"Member {entry.user_id} appears twice in one payout.")
        seen.add(entry.user_id)
        if entry.amount == 0:
            continue
        cleaned.append((entry, _validate(entry.amount, entry.reason)))

    results: list[DkpAdjustment] = []
    if not cleaned:
        return results
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            for entry, reason in cleaned:
                cursor = await db.execute(
                    "SELECT balance FROM dkp_balances WHERE guild_id = ? AND user_id = ?",
                    (guild_id, entry.user_id),
                )
                row = await cursor.fetchone()
                before = int(row[0]) if row else 0
                amount = entry.amount
                if amount < 0:
                    amount = -min(-amount, max(before, 0))
                elif balance_cap is not None:
                    amount = max(0, min(amount, balance_cap - before))
                if amount == 0:
                    continue
                results.append(
                    await _apply_in_tx(
                        db,
                        guild_id=guild_id,
                        user_id=entry.user_id,
                        amount=amount,
                        reason=reason,
                        actor_id=actor_id,
                        allow_negative=False,
                        op_id=op_id,
                    )
                )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    logger.info(
        "DKP batch applied",
        extra={
            "guild_id": guild_id,
            "actor_id": actor_id,
            "op_id": op_id,
            "entries": len(results),
        },
    )
    return results


async def undo_transaction(
    guild_id: int, transaction_id: int, actor_id: int
) -> tuple[DkpTransaction, DkpAdjustment]:
    """Reverse a ledger entry by writing an equal and opposite entry.

    The original entry is kept; the reversal points at it through
    ``reverses_id`` so each entry can be undone once only.

    Returns:
        The original transaction and the reversing adjustment.

    Raises:
        DkpError: Unknown ID, already undone, or itself an undo.
        InsufficientPointsError: Undoing an award the member already spent.
    """
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                """
                SELECT id, user_id, amount, balance_after, reason, actor_id,
                       created_at, reverses_id
                FROM dkp_transactions WHERE id = ? AND guild_id = ?
                """,
                (transaction_id, guild_id),
            )
            row = await cursor.fetchone()
            if row is None:
                raise DkpError(f"No DKP entry #{transaction_id} in this server.")
            if row[7] is not None:
                raise DkpError(f"Entry #{transaction_id} is itself an undo.")
            cursor = await db.execute(
                "SELECT id FROM dkp_transactions WHERE reverses_id = ?",
                (transaction_id,),
            )
            existing = await cursor.fetchone()
            if existing is not None:
                raise DkpError(
                    f"Entry #{transaction_id} was already undone by #{existing[0]}."
                )

            original = DkpTransaction(
                id=int(row[0]),
                user_id=int(row[1]),
                amount=int(row[2]),
                balance_after=int(row[3]),
                reason=str(row[4]),
                actor_id=int(row[5]),
                created_at=int(row[6]),
            )
            reason = f"Undo #{original.id}: {original.reason}"[:MAX_REASON_LENGTH]
            adjustment = await _apply_in_tx(
                db,
                guild_id=guild_id,
                user_id=original.user_id,
                amount=-original.amount,
                reason=reason,
                actor_id=actor_id,
                allow_negative=False,
                reverses_id=original.id,
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    logger.info(
        "DKP transaction undone",
        extra={
            "guild_id": guild_id,
            "transaction_id": transaction_id,
            "actor_id": actor_id,
        },
    )
    return original, adjustment


async def get_balance(guild_id: int, user_id: int) -> int:
    """Return a member's balance (0 if they have never had points)."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT balance FROM dkp_balances WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        row = await cursor.fetchone()
    return int(row[0]) if row else 0


async def get_rank(guild_id: int, user_id: int) -> int | None:
    """Return a member's leaderboard position, or None if they have no entry."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT balance FROM dkp_balances WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        cursor = await db.execute(
            "SELECT COUNT(*) FROM dkp_balances WHERE guild_id = ? AND balance > ?",
            (guild_id, int(row[0])),
        )
        count_row = await cursor.fetchone()
    return int(count_row[0]) + 1 if count_row else 1


async def get_leaderboard(guild_id: int, limit: int = 10) -> list[LeaderboardEntry]:
    """Return the top balances for a guild, highest first.

    AI Notes:
        Ties share a rank (standard competition ranking: 1, 2, 2, 4).
        Members whose balance is exactly zero are left out.
    """
    async with Database.get_connection() as db:
        cursor = await db.execute(
            """
            SELECT user_id, balance FROM dkp_balances
            WHERE guild_id = ? AND balance != 0
            ORDER BY balance DESC, updated_at ASC
            LIMIT ?
            """,
            (guild_id, limit),
        )
        rows = await cursor.fetchall()

    entries: list[LeaderboardEntry] = []
    previous_balance: int | None = None
    rank = 0
    for position, (user_id, balance) in enumerate(rows, start=1):
        if balance != previous_balance:
            rank = position
            previous_balance = balance
        entries.append(
            LeaderboardEntry(rank=rank, user_id=int(user_id), balance=int(balance))
        )
    return entries


async def get_history(
    guild_id: int, user_id: int, limit: int = 10
) -> list[DkpTransaction]:
    """Return a member's most recent ledger entries, newest first."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            """
            SELECT id, user_id, amount, balance_after, reason, actor_id, created_at
            FROM dkp_transactions
            WHERE guild_id = ? AND user_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (guild_id, user_id, limit),
        )
        rows = await cursor.fetchall()
    return [
        DkpTransaction(
            id=int(r[0]),
            user_id=int(r[1]),
            amount=int(r[2]),
            balance_after=int(r[3]),
            reason=str(r[4]),
            actor_id=int(r[5]),
            created_at=int(r[6]),
        )
        for r in rows
    ]
