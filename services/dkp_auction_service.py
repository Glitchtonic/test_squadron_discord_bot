"""DKP auction house: officers list items, members bid DKP, the winner pays.

Model (open ascending auction with soft holds):

* An officer lists an item with a minimum bid, a bid increment and a length.
* Members bid. Each bid must beat the current high bid by the increment.
* DKP is not taken while bidding. Instead, a member's *leading* bids on other
  open auctions count as committed, so nobody can promise the same points
  twice: ``available = balance - committed``.
* Bids in the last ``SNIPE_WINDOW`` seconds push the end time back so the
  others get a chance to answer (anti-snipe).
* When the auction ends, the highest bidder is charged through the normal
  DKP ledger (so ``/dkp history`` shows it and ``/dkp undo`` can refund it).
  If their balance dropped below the bid in the meantime, the next highest
  bidder who can pay wins at their own bid.

AI Notes:
    ``pool_id`` 0 is the Main pool (guild-wide balance), matching the planned
    per-group DKP pools. Held-points checks already filter on it, so a
    pool-aware ``dkp_service`` only needs the balance read and ledger write
    to pass it through.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from services import dkp_service
from services.db.database import Database
from services.dkp_service import MAX_ADJUSTMENT, MAX_REASON_LENGTH, DkpError
from utils.logging import get_logger

if TYPE_CHECKING:
    import aiosqlite

logger = get_logger(__name__)

MAX_ITEM_NAME_LENGTH = 100
MAX_DESCRIPTION_LENGTH = 500
MIN_DURATION_SECONDS = 60
MAX_DURATION_SECONDS = 14 * 24 * 3600
SNIPE_WINDOW = 120
MAIN_POOL_ID = 0  # same id dkp_service uses once pools land

STATUS_OPEN = "open"
STATUS_SOLD = "sold"
STATUS_UNSOLD = "unsold"
STATUS_CANCELLED = "cancelled"

_AUCTION_COLUMNS = (
    "id, guild_id, pool_id, item_name, description, min_bid, increment, status, "
    "created_by, channel_id, message_id, created_at, ends_at, closed_at, "
    "closed_by, winner_id, final_price, transaction_id, image_filename"
)


class AuctionError(DkpError):
    """Raised when an auction action is rejected."""


@dataclass(slots=True, frozen=True)
class Auction:
    """One auction listing."""

    id: int
    guild_id: int
    pool_id: int
    item_name: str
    description: str
    min_bid: int
    increment: int
    status: str
    created_by: int
    channel_id: int | None
    message_id: int | None
    created_at: int
    ends_at: int
    closed_at: int | None
    closed_by: int | None
    winner_id: int | None
    final_price: int | None
    transaction_id: int | None
    image_filename: str | None = None

    @property
    def is_open(self) -> bool:
        return self.status == STATUS_OPEN


@dataclass(slots=True, frozen=True)
class Bid:
    """One member's highest bid on an auction."""

    user_id: int
    amount: int
    created_at: int


@dataclass(slots=True, frozen=True)
class BidResult:
    """Outcome of a successful bid."""

    auction: Auction
    amount: int
    previous_leader_id: int | None
    previous_amount: int | None
    extended: bool
    available_before: int


@dataclass(slots=True, frozen=True)
class CloseResult:
    """Outcome of closing an auction."""

    auction: Auction
    winner_id: int | None
    price: int | None
    transaction_id: int | None
    skipped_user_ids: tuple[int, ...]


def _row_to_auction(row: tuple[Any, ...]) -> Auction:
    return Auction(
        id=int(row[0]),
        guild_id=int(row[1]),
        pool_id=int(row[2] or 0),
        item_name=str(row[3]),
        description=str(row[4] or ""),
        min_bid=int(row[5]),
        increment=int(row[6]),
        status=str(row[7]),
        created_by=int(row[8]),
        channel_id=None if row[9] is None else int(row[9]),
        message_id=None if row[10] is None else int(row[10]),
        created_at=int(row[11]),
        ends_at=int(row[12]),
        closed_at=None if row[13] is None else int(row[13]),
        closed_by=None if row[14] is None else int(row[14]),
        winner_id=None if row[15] is None else int(row[15]),
        final_price=None if row[16] is None else int(row[16]),
        transaction_id=None if row[17] is None else int(row[17]),
        image_filename=None if row[18] is None else str(row[18]),
    )


_DURATION_RE = re.compile(r"(\d+)\s*([dhm])")
_DURATION_UNITS = {"d": 86400, "h": 3600, "m": 60}


def parse_duration(text: str) -> int:
    """Parse '90m', '2h', '1d', '1d12h' (or a bare number of minutes) to seconds.

    Raises:
        AuctionError: Unreadable or out of range.
    """
    cleaned = text.strip().lower().replace(" ", "")
    if cleaned.isdigit():
        seconds = int(cleaned) * 60
    else:
        parts = _DURATION_RE.findall(cleaned)
        if not parts or "".join(n + u for n, u in parts) != cleaned:
            raise AuctionError(
                "Couldn't read that length. Use something like 30m, 2h, 1d or 1d12h."
            )
        seconds = sum(int(n) * _DURATION_UNITS[u] for n, u in parts)
    if seconds < MIN_DURATION_SECONDS:
        raise AuctionError("An auction must run for at least 1 minute.")
    if seconds > MAX_DURATION_SECONDS:
        raise AuctionError("An auction can run for at most 14 days.")
    return seconds


def next_minimum_bid(auction: Auction, high_bid: int | None) -> int:
    """Smallest amount that would be accepted as the next bid."""
    if high_bid is None:
        return auction.min_bid
    return high_bid + auction.increment


async def _fetch_auction(
    db: aiosqlite.Connection, guild_id: int, auction_id: int
) -> Auction:
    cursor = await db.execute(
        f"SELECT {_AUCTION_COLUMNS} FROM dkp_auctions WHERE id = ? AND guild_id = ?",
        (auction_id, guild_id),
    )
    row = await cursor.fetchone()
    if row is None:
        raise AuctionError(f"No auction #{auction_id} in this server.")
    return _row_to_auction(tuple(row))


async def _high_bid(db: aiosqlite.Connection, auction_id: int) -> Bid | None:
    cursor = await db.execute(
        """
        SELECT user_id, amount, created_at FROM dkp_auction_bids
        WHERE auction_id = ? ORDER BY amount DESC, id ASC LIMIT 1
        """,
        (auction_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    return Bid(user_id=int(row[0]), amount=int(row[1]), created_at=int(row[2]))


async def _committed(
    db: aiosqlite.Connection,
    guild_id: int,
    pool_id: int,
    user_id: int,
    exclude_auction_id: int | None = None,
) -> int:
    """Sum of the member's leading bids on open auctions in the same pool."""
    cursor = await db.execute(
        """
        SELECT COALESCE(SUM(b.amount), 0)
        FROM dkp_auctions a
        JOIN dkp_auction_bids b ON b.id = (
            SELECT id FROM dkp_auction_bids
            WHERE auction_id = a.id ORDER BY amount DESC, id ASC LIMIT 1
        )
        WHERE a.guild_id = ? AND a.pool_id = ? AND a.status = 'open'
          AND b.user_id = ? AND a.id IS NOT ?
        """,
        (guild_id, pool_id, user_id, exclude_auction_id),
    )
    row = await cursor.fetchone()
    return int(row[0]) if row else 0


async def _balance(db: aiosqlite.Connection, guild_id: int, user_id: int) -> int:
    cursor = await db.execute(
        "SELECT balance FROM dkp_balances WHERE guild_id = ? AND user_id = ?",
        (guild_id, user_id),
    )
    row = await cursor.fetchone()
    return int(row[0]) if row else 0


async def create_auction(
    *,
    guild_id: int,
    item_name: str,
    description: str,
    min_bid: int,
    increment: int,
    duration_seconds: int,
    created_by: int,
    channel_id: int | None = None,
    pool_id: int = MAIN_POOL_ID,
    image_filename: str | None = None,
    now: int | None = None,
) -> Auction:
    """List a new item for auction.

    Raises:
        AuctionError: Bad name, description, bid amounts or length.
    """
    name = item_name.strip()
    desc = description.strip()
    if not name:
        raise AuctionError("The item needs a name.")
    if len(name) > MAX_ITEM_NAME_LENGTH:
        raise AuctionError(
            f"Item name must be at most {MAX_ITEM_NAME_LENGTH} characters."
        )
    if len(desc) > MAX_DESCRIPTION_LENGTH:
        raise AuctionError(
            f"Description must be at most {MAX_DESCRIPTION_LENGTH} characters."
        )
    if not 1 <= min_bid <= MAX_ADJUSTMENT:
        raise AuctionError(f"Minimum bid must be between 1 and {MAX_ADJUSTMENT:,}.")
    if not 1 <= increment <= MAX_ADJUSTMENT:
        raise AuctionError(f"Bid increment must be between 1 and {MAX_ADJUSTMENT:,}.")
    if not MIN_DURATION_SECONDS <= duration_seconds <= MAX_DURATION_SECONDS:
        raise AuctionError("An auction must run between 1 minute and 14 days.")

    started = int(time.time()) if now is None else now
    async with Database.get_connection() as db:
        cursor = await db.execute(
            """
            INSERT INTO dkp_auctions
                (guild_id, pool_id, item_name, description, min_bid, increment,
                 status, created_by, channel_id, created_at, ends_at,
                 image_filename)
            VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)
            """,
            (
                guild_id,
                pool_id,
                name,
                desc,
                min_bid,
                increment,
                created_by,
                channel_id,
                started,
                started + duration_seconds,
                image_filename,
            ),
        )
        auction_id = int(cursor.lastrowid or 0)
        await db.commit()
        auction = await _fetch_auction(db, guild_id, auction_id)

    logger.info(
        "DKP auction created",
        extra={"guild_id": guild_id, "auction_id": auction_id, "actor_id": created_by},
    )
    return auction


async def set_message(
    guild_id: int, auction_id: int, channel_id: int, message_id: int
) -> None:
    """Remember where the auction's live embed was posted."""
    async with Database.get_connection() as db:
        await db.execute(
            "UPDATE dkp_auctions SET channel_id = ?, message_id = ? "
            "WHERE id = ? AND guild_id = ?",
            (channel_id, message_id, auction_id, guild_id),
        )
        await db.commit()


async def get_auction(guild_id: int, auction_id: int) -> Auction:
    """Return one auction (raises AuctionError if it doesn't exist)."""
    async with Database.get_connection() as db:
        return await _fetch_auction(db, guild_id, auction_id)


async def get_auction_by_id(auction_id: int) -> Auction | None:
    """Return an auction by id regardless of guild (for button handlers)."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"SELECT {_AUCTION_COLUMNS} FROM dkp_auctions WHERE id = ?",
            (auction_id,),
        )
        row = await cursor.fetchone()
    return _row_to_auction(tuple(row)) if row else None


async def list_open_auctions(guild_id: int, limit: int = 25) -> list[Auction]:
    """Open auctions in a guild, ending soonest first."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"""
            SELECT {_AUCTION_COLUMNS} FROM dkp_auctions
            WHERE guild_id = ? AND status = 'open'
            ORDER BY ends_at ASC LIMIT ?
            """,
            (guild_id, limit),
        )
        rows = await cursor.fetchall()
    return [_row_to_auction(tuple(r)) for r in rows]


async def get_top_bids(auction_id: int, limit: int = 5) -> list[Bid]:
    """Each bidder's best bid, highest first (earliest wins ties)."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            """
            SELECT user_id, MAX(amount) AS best, MIN(created_at)
            FROM dkp_auction_bids WHERE auction_id = ?
            GROUP BY user_id
            ORDER BY best DESC, MIN(id) ASC
            LIMIT ?
            """,
            (auction_id, limit),
        )
        rows = await cursor.fetchall()
    return [
        Bid(user_id=int(r[0]), amount=int(r[1]), created_at=int(r[2])) for r in rows
    ]


async def get_high_bid(auction_id: int) -> Bid | None:
    """Current leading bid, or None."""
    async with Database.get_connection() as db:
        return await _high_bid(db, auction_id)


async def get_available(
    guild_id: int, user_id: int, pool_id: int = MAIN_POOL_ID
) -> tuple[int, int]:
    """Return ``(balance, committed)`` for a member.

    ``committed`` is the sum of the bids they are currently leading.
    """
    async with Database.get_connection() as db:
        balance = await _balance(db, guild_id, user_id)
        committed = await _committed(db, guild_id, pool_id, user_id)
    return balance, committed


async def place_bid(
    guild_id: int,
    auction_id: int,
    user_id: int,
    amount: int | None,
    *,
    now: int | None = None,
) -> BidResult:
    """Place a bid. ``amount=None`` bids the next minimum.

    Raises:
        AuctionError: Auction closed/ended, bid too low, own listing, or not
            enough uncommitted DKP.

    AI Notes:
        BEGIN IMMEDIATE serialises bids so two members can't both pass the
        "beats the high bid" check, and one member can't over-commit across
        auctions with simultaneous clicks.
    """
    current = int(time.time()) if now is None else now
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            auction = await _fetch_auction(db, guild_id, auction_id)
            if not auction.is_open or current >= auction.ends_at:
                raise AuctionError(f"Auction #{auction_id} is closed.")
            if user_id == auction.created_by:
                raise AuctionError("You can't bid on an auction you listed.")

            high = await _high_bid(db, auction_id)
            minimum = next_minimum_bid(auction, high.amount if high else None)
            bid_amount = minimum if amount is None else amount
            if bid_amount < minimum:
                raise AuctionError(f"Bid must be at least {minimum:,} DKP.")
            if bid_amount > MAX_ADJUSTMENT:
                raise AuctionError(f"Bid must be at most {MAX_ADJUSTMENT:,} DKP.")

            balance = await _balance(db, guild_id, user_id)
            committed = await _committed(
                db, guild_id, auction.pool_id, user_id, exclude_auction_id=auction_id
            )
            available = balance - committed
            if bid_amount > available:
                held = (
                    f" ({committed:,} is held by bids you're leading)"
                    if committed
                    else ""
                )
                raise AuctionError(
                    f"You only have {max(available, 0):,} DKP available{held}; "
                    f"can't bid {bid_amount:,}."
                )

            await db.execute(
                "INSERT INTO dkp_auction_bids (auction_id, user_id, amount, created_at) "
                "VALUES (?, ?, ?, ?)",
                (auction_id, user_id, bid_amount, current),
            )
            extended = False
            if auction.ends_at - current < SNIPE_WINDOW:
                await db.execute(
                    "UPDATE dkp_auctions SET ends_at = ? WHERE id = ?",
                    (current + SNIPE_WINDOW, auction_id),
                )
                extended = True
            updated = await _fetch_auction(db, guild_id, auction_id)
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    logger.info(
        "DKP auction bid",
        extra={
            "guild_id": guild_id,
            "auction_id": auction_id,
            "user_id": user_id,
            "amount": bid_amount,
        },
    )
    return BidResult(
        auction=updated,
        amount=bid_amount,
        previous_leader_id=high.user_id if high else None,
        previous_amount=high.amount if high else None,
        extended=extended,
        available_before=available,
    )


async def close_auction(
    guild_id: int,
    auction_id: int,
    *,
    closed_by: int | None = None,
    now: int | None = None,
) -> CloseResult:
    """End an auction and charge the winner through the DKP ledger.

    Args:
        closed_by: Officer ending it early, or None when it ran out of time
            (the ledger entry is then attributed to the officer who listed it).

    Raises:
        AuctionError: Unknown auction or not open.
    """
    current = int(time.time()) if now is None else now
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            auction = await _fetch_auction(db, guild_id, auction_id)
            if not auction.is_open:
                raise AuctionError(
                    f"Auction #{auction_id} is already {auction.status}."
                )

            cursor = await db.execute(
                """
                SELECT user_id, MAX(amount) AS best FROM dkp_auction_bids
                WHERE auction_id = ? GROUP BY user_id
                ORDER BY best DESC, MIN(id) ASC
                """,
                (auction_id,),
            )
            candidates = [(int(r[0]), int(r[1])) for r in await cursor.fetchall()]

            winner_id: int | None = None
            price: int | None = None
            transaction_id: int | None = None
            skipped: list[int] = []
            reason = f"Auction #{auction.id}: {auction.item_name}"[:MAX_REASON_LENGTH]
            for user_id, amount in candidates:
                if await _balance(db, guild_id, user_id) < amount:
                    skipped.append(user_id)
                    continue
                adjustment = await dkp_service._apply_in_tx(
                    db,
                    guild_id=guild_id,
                    user_id=user_id,
                    amount=-amount,
                    reason=reason,
                    actor_id=closed_by or auction.created_by,
                    allow_negative=False,
                )
                winner_id, price = user_id, amount
                transaction_id = adjustment.transaction_id
                break

            status = STATUS_SOLD if winner_id is not None else STATUS_UNSOLD
            await db.execute(
                """
                UPDATE dkp_auctions SET status = ?, closed_at = ?, closed_by = ?,
                    winner_id = ?, final_price = ?, transaction_id = ?
                WHERE id = ?
                """,
                (
                    status,
                    current,
                    closed_by,
                    winner_id,
                    price,
                    transaction_id,
                    auction_id,
                ),
            )
            updated = await _fetch_auction(db, guild_id, auction_id)
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    logger.info(
        "DKP auction closed",
        extra={
            "guild_id": guild_id,
            "auction_id": auction_id,
            "winner_id": winner_id,
            "price": price,
        },
    )
    return CloseResult(
        auction=updated,
        winner_id=winner_id,
        price=price,
        transaction_id=transaction_id,
        skipped_user_ids=tuple(skipped),
    )


async def cancel_auction(
    guild_id: int, auction_id: int, actor_id: int, *, now: int | None = None
) -> Auction:
    """Cancel an open auction. Nobody is charged; bids stay for the record."""
    current = int(time.time()) if now is None else now
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            auction = await _fetch_auction(db, guild_id, auction_id)
            if not auction.is_open:
                raise AuctionError(
                    f"Auction #{auction_id} is already {auction.status}."
                )
            await db.execute(
                "UPDATE dkp_auctions SET status = 'cancelled', closed_at = ?, "
                "closed_by = ? WHERE id = ?",
                (current, actor_id, auction_id),
            )
            updated = await _fetch_auction(db, guild_id, auction_id)
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    logger.info(
        "DKP auction cancelled",
        extra={"guild_id": guild_id, "auction_id": auction_id, "actor_id": actor_id},
    )
    return updated


async def get_due_auctions(now: int | None = None) -> list[Auction]:
    """Open auctions (any guild) whose end time has passed."""
    current = int(time.time()) if now is None else now
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"SELECT {_AUCTION_COLUMNS} FROM dkp_auctions "
            "WHERE status = 'open' AND ends_at <= ? ORDER BY ends_at ASC",
            (current,),
        )
        rows = await cursor.fetchall()
    return [_row_to_auction(tuple(r)) for r in rows]


@dataclass(slots=True, frozen=True)
class MemberBid:
    """A member's standing on one open auction they have bid on."""

    auction: Auction
    my_bid: int
    high_bid: int
    leading: bool


async def get_member_bids(guild_id: int, user_id: int) -> list[MemberBid]:
    """Open auctions the member has bid on, ending soonest first."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"""
            SELECT {", ".join("a." + c.strip() for c in _AUCTION_COLUMNS.split(","))},
                   (SELECT MAX(amount) FROM dkp_auction_bids
                     WHERE auction_id = a.id AND user_id = ?)
            FROM dkp_auctions a
            WHERE a.guild_id = ? AND a.status = 'open'
              AND EXISTS (SELECT 1 FROM dkp_auction_bids
                          WHERE auction_id = a.id AND user_id = ?)
            ORDER BY a.ends_at ASC
            """,
            (user_id, guild_id, user_id),
        )
        rows = await cursor.fetchall()
        results: list[MemberBid] = []
        for row in rows:
            auction = _row_to_auction(tuple(row[:-1]))
            high = await _high_bid(db, auction.id)
            results.append(
                MemberBid(
                    auction=auction,
                    my_bid=int(row[-1]),
                    high_bid=high.amount if high else 0,
                    leading=high is not None and high.user_id == user_id,
                )
            )
    return results


async def set_panel(guild_id: int, channel_id: int, message_id: int) -> None:
    """Remember the guild's Auction House panel message (one per guild)."""
    async with Database.get_connection() as db:
        await db.execute(
            "INSERT OR REPLACE INTO dkp_auction_panels (guild_id, channel_id, message_id) "
            "VALUES (?, ?, ?)",
            (guild_id, channel_id, message_id),
        )
        await db.commit()


async def get_panel(guild_id: int) -> tuple[int, int] | None:
    """Return ``(channel_id, message_id)`` of the guild's panel, if any."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT channel_id, message_id FROM dkp_auction_panels WHERE guild_id = ?",
            (guild_id,),
        )
        row = await cursor.fetchone()
    return (int(row[0]), int(row[1])) if row else None


async def clear_panel(guild_id: int) -> None:
    """Forget the guild's panel (e.g. its message was deleted)."""
    async with Database.get_connection() as db:
        await db.execute(
            "DELETE FROM dkp_auction_panels WHERE guild_id = ?", (guild_id,)
        )
        await db.commit()
