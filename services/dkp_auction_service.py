"""DKP auction house: hosts list items, members bid or enter, the winner pays.

How bidding works is set per auction by its :class:`BidSettings`
(``services.auction_modes``): open or sealed bids, highest bid, first claim,
highest balance, Need/Greed roll or officers pick, paying their own bid,
the second-highest bid, a set price or nothing. A host usually picks the
settings once for a whole *auction session* from a preset dropdown.

Points model (soft holds):

* DKP is not taken while bidding. Each open auction holds part of a member's
  balance (see ``auction_modes.hold_for``), so nobody can promise the same
  points twice: ``available = balance - held``.
* Open highest-bid auctions extend when someone bids in the last
  ``SNIPE_WINDOW`` seconds.
* At close the winner is charged through the normal DKP ledger of the
  auction's pool (so ``/dkp history`` shows it and ``/dkp undo`` can refund
  it). Members who can no longer pay are skipped and the next in line wins.
* Officers-pick auctions close into ``awaiting_pick`` until a host picks.

AI Notes:
    A member's entry is their *latest* row in ``dkp_auction_bids``. Open
    bids can only go up, so that is also their highest. Sealed bids, rolls
    and interest can be changed, which just adds a newer row.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from services import auction_modes as modes
from services import dkp_service
from services.auction_modes import BidSettings, Entry
from services.db.database import Database
from services.dkp_service import MAX_ADJUSTMENT, MAX_REASON_LENGTH, DkpError
from utils.logging import get_logger

if TYPE_CHECKING:
    import aiosqlite

logger = get_logger(__name__)

MAX_ITEM_NAME_LENGTH = 100
MAX_DESCRIPTION_LENGTH = 500
MAX_NOTE_LENGTH = 200
MIN_DURATION_SECONDS = 60
MAX_DURATION_SECONDS = 14 * 24 * 3600
SNIPE_WINDOW = 120
MAIN_POOL_ID = 0
DAY_SECONDS = 24 * 3600

STATUS_OPEN = "open"
STATUS_AWAITING_PICK = "awaiting_pick"
STATUS_SOLD = "sold"
STATUS_UNSOLD = "unsold"
STATUS_CANCELLED = "cancelled"

SESSION_OPEN = "open"
SESSION_ENDED = "ended"

POOL_CONFIG_KEY = "dkp.auction"

_AUCTION_COLUMNS = (
    "id, guild_id, pool_id, item_name, description, min_bid, increment, status, "
    "created_by, channel_id, message_id, created_at, ends_at, closed_at, "
    "closed_by, winner_id, final_price, transaction_id, image_filename, "
    "settings_json, session_id, op_id"
)
_SESSION_COLUMNS = (
    "id, guild_id, pool_id, op_id, channel_id, preset, settings_json, status, "
    "started_by, started_at, ended_at, ended_by, message_id"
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
    settings: BidSettings = field(default_factory=BidSettings)
    session_id: int | None = None
    op_id: int | None = None

    @property
    def is_open(self) -> bool:
        return self.status == STATUS_OPEN

    @property
    def awaiting_pick(self) -> bool:
        return self.status == STATUS_AWAITING_PICK

    @property
    def price(self) -> int:
        """The set price (fixed-price modes) or 0 when free."""
        return modes.set_price(self.settings, self.min_bid)


@dataclass(slots=True, frozen=True)
class Bid:
    """One member's current entry on an auction."""

    user_id: int
    amount: int
    created_at: int
    kind: str = modes.KIND_BID
    note: str = ""
    roll: int | None = None


@dataclass(slots=True, frozen=True)
class BidResult:
    """Outcome of a successful bid or entry."""

    auction: Auction
    amount: int
    previous_leader_id: int | None
    previous_amount: int | None
    extended: bool
    available_before: int
    kind: str = modes.KIND_BID
    close: CloseResult | None = None


@dataclass(slots=True, frozen=True)
class CloseResult:
    """Outcome of closing an auction."""

    auction: Auction
    winner_id: int | None
    price: int | None
    transaction_id: int | None
    skipped_user_ids: tuple[int, ...]
    rolls: dict[int, int] | None = None


@dataclass(slots=True, frozen=True)
class Session:
    """An auction session: one bid mode for a loot night in one channel."""

    id: int
    guild_id: int
    pool_id: int
    op_id: int | None
    channel_id: int
    preset: str
    settings: BidSettings
    status: str
    started_by: int
    started_at: int
    ended_at: int | None
    ended_by: int | None
    message_id: int | None

    @property
    def is_open(self) -> bool:
        return self.status == SESSION_OPEN


@dataclass(slots=True)
class PoolAuctionConfig:
    """A pool's auction defaults: default preset, saved presets, bid floor."""

    default_preset: str = modes.DEFAULT_PRESET
    presets: dict[str, BidSettings] = field(default_factory=dict)
    min_bid_floor: int = 0

    def to_json(self) -> str:
        return json.dumps(
            {
                "default_preset": self.default_preset,
                "presets": {k: v.to_dict() for k, v in self.presets.items()},
                "min_bid_floor": self.min_bid_floor,
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str | None) -> PoolAuctionConfig:
        config = cls()
        try:
            data = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            data = None
        if not isinstance(data, dict):
            return config
        if isinstance(data.get("presets"), dict):
            config.presets = {
                str(name)[: modes.MAX_PRESET_NAME]: BidSettings.from_dict(value)
                for name, value in data["presets"].items()
                if isinstance(value, dict)
            }
        default = data.get("default_preset")
        if isinstance(default, str) and default:
            try:
                modes.resolve_preset(default, config.presets)
                config.default_preset = default
            except modes.SettingsError:
                pass
        floor = data.get("min_bid_floor")
        if isinstance(floor, int) and not isinstance(floor, bool):
            config.min_bid_floor = max(0, min(floor, MAX_ADJUSTMENT))
        return config


# ---------------------------------------------------------------------------
# Row helpers
# ---------------------------------------------------------------------------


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
        settings=BidSettings.from_json(row[19]),
        session_id=None if row[20] is None else int(row[20]),
        op_id=None if row[21] is None else int(row[21]),
    )


def _row_to_session(row: tuple[Any, ...]) -> Session:
    return Session(
        id=int(row[0]),
        guild_id=int(row[1]),
        pool_id=int(row[2] or 0),
        op_id=None if row[3] is None else int(row[3]),
        channel_id=int(row[4]),
        preset=str(row[5]),
        settings=BidSettings.from_json(row[6]),
        status=str(row[7]),
        started_by=int(row[8]),
        started_at=int(row[9]),
        ended_at=None if row[10] is None else int(row[10]),
        ended_by=None if row[11] is None else int(row[11]),
        message_id=None if row[12] is None else int(row[12]),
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
    """Smallest amount that would be accepted as the next bid.

    Sealed auctions only need the minimum bid; open ones must beat the
    current high bid by the increment.
    """
    if high_bid is None or auction.settings.sealed:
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


_LATEST_ENTRIES_SQL = """
    SELECT b.user_id, b.kind, b.amount, b.id, COALESCE(b.note, ''), b.created_at,
           b.roll
    FROM dkp_auction_bids b
    WHERE b.auction_id = ?
      AND b.id = (SELECT MAX(id) FROM dkp_auction_bids
                  WHERE auction_id = b.auction_id AND user_id = b.user_id)
      AND b.kind != 'withdrawn'
    ORDER BY b.id ASC
"""


async def _entries(db: aiosqlite.Connection, auction_id: int) -> list[Entry]:
    """Every member's current entry, oldest first."""
    cursor = await db.execute(_LATEST_ENTRIES_SQL, (auction_id,))
    return [
        Entry(
            user_id=int(r[0]),
            kind=str(r[1]),
            amount=int(r[2]),
            order=int(r[3]),
            note=str(r[4]),
        )
        for r in await cursor.fetchall()
    ]


async def _bids(db: aiosqlite.Connection, auction_id: int) -> list[Bid]:
    cursor = await db.execute(_LATEST_ENTRIES_SQL, (auction_id,))
    return [
        Bid(
            user_id=int(r[0]),
            amount=int(r[2]),
            created_at=int(r[5]),
            kind=str(r[1]),
            note=str(r[4]),
            roll=None if r[6] is None else int(r[6]),
        )
        for r in await cursor.fetchall()
    ]


async def _high_bid(db: aiosqlite.Connection, auction_id: int) -> Bid | None:
    cursor = await db.execute(
        """
        SELECT user_id, amount, created_at FROM dkp_auction_bids
        WHERE auction_id = ? AND kind = 'bid' ORDER BY amount DESC, id ASC LIMIT 1
        """,
        (auction_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    return Bid(user_id=int(row[0]), amount=int(row[1]), created_at=int(row[2]))


async def _hold_on(
    db: aiosqlite.Connection, auction: Auction, user_id: int
) -> tuple[int, Entry | None]:
    """What this auction holds of a member's balance, and their entry."""
    entries = await _entries(db, auction.id)
    mine = next((e for e in entries if e.user_id == user_id), None)
    leader_id: int | None = None
    if auction.settings.takes_amounts and entries:
        leader_id = modes.rank_entries(auction.settings, entries, {})[0].user_id
    hold = modes.hold_for(
        auction.settings,
        min_bid=auction.min_bid,
        my_entry=mine,
        leader_id=leader_id,
        user_id=user_id,
    )
    return hold, mine


async def _committed(
    db: aiosqlite.Connection,
    guild_id: int,
    pool_id: int,
    user_id: int,
    exclude_auction_id: int | None = None,
) -> int:
    """Points held by the member's entries on other open auctions in the pool."""
    cursor = await db.execute(
        f"""
        SELECT {_AUCTION_COLUMNS} FROM dkp_auctions a
        WHERE guild_id = ? AND pool_id = ? AND status IN ('open', 'awaiting_pick')
          AND id IS NOT ?
          AND EXISTS (SELECT 1 FROM dkp_auction_bids
                      WHERE auction_id = a.id AND user_id = ?)
        """,
        (guild_id, pool_id, exclude_auction_id, user_id),
    )
    total = 0
    for row in await cursor.fetchall():
        hold, _ = await _hold_on(db, _row_to_auction(tuple(row)), user_id)
        total += hold
    return total


async def _balance(
    db: aiosqlite.Connection, guild_id: int, user_id: int, pool_id: int = MAIN_POOL_ID
) -> int:
    return await dkp_service._balance_in_tx(db, guild_id, pool_id, user_id)


# ---------------------------------------------------------------------------
# Pool auction settings (default preset, saved presets, bid floor)
# ---------------------------------------------------------------------------


def pool_config_key(pool_id: int) -> str:
    return f"{POOL_CONFIG_KEY}.{pool_id}"


async def get_pool_config(guild_id: int, pool_id: int) -> PoolAuctionConfig:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT value FROM guild_settings WHERE guild_id = ? AND key = ?",
            (guild_id, pool_config_key(pool_id)),
        )
        row = await cursor.fetchone()
    return PoolAuctionConfig.from_json(row[0] if row else None)


async def save_pool_config(
    guild_id: int, pool_id: int, config: PoolAuctionConfig, actor_id: int
) -> None:
    """Store a pool's auction config and record it in the settings audit log."""
    key = pool_config_key(pool_id)
    new_value = config.to_json()
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT value FROM guild_settings WHERE guild_id = ? AND key = ?",
            (guild_id, key),
        )
        row = await cursor.fetchone()
        await db.execute(
            """
            INSERT INTO guild_settings (guild_id, key, value) VALUES (?, ?, ?)
            ON CONFLICT(guild_id, key) DO UPDATE SET value = excluded.value
            """,
            (guild_id, key, new_value),
        )
        await db.execute(
            """
            INSERT INTO guild_settings_audit
                (guild_id, key, old_value, new_value, changed_by_user_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (guild_id, key, row[0] if row else None, new_value, actor_id),
        )
        await db.commit()


async def save_preset(
    guild_id: int, pool_id: int, name: str, settings: BidSettings, actor_id: int
) -> str:
    """Save (or overwrite) a named custom preset for a pool.

    Raises:
        SettingsError: Bad name or settings, or too many saved presets.
    """
    cleaned = modes.clean_preset_name(name)
    settings.validate()
    config = await get_pool_config(guild_id, pool_id)
    existing = next(
        (k for k in config.presets if k.casefold() == cleaned.casefold()), None
    )
    if existing is None and len(config.presets) >= modes.MAX_SAVED_PRESETS:
        raise modes.SettingsError(
            f"A pool can save at most {modes.MAX_SAVED_PRESETS} presets. "
            "Delete one first."
        )
    if existing is not None:
        del config.presets[existing]
    config.presets[cleaned] = settings
    await save_pool_config(guild_id, pool_id, config, actor_id)
    return cleaned


async def delete_preset(guild_id: int, pool_id: int, name: str, actor_id: int) -> str:
    """Delete a saved preset. If it was the pool default, the default resets.

    Raises:
        SettingsError: No saved preset by that name.
    """
    config = await get_pool_config(guild_id, pool_id)
    existing = next(
        (k for k in config.presets if k.casefold() == name.strip().casefold()), None
    )
    if existing is None:
        raise modes.SettingsError(f"There's no saved preset called '{name.strip()}'.")
    del config.presets[existing]
    if config.default_preset.casefold() == f"custom:{existing}".casefold():
        config.default_preset = modes.DEFAULT_PRESET
    await save_pool_config(guild_id, pool_id, config, actor_id)
    return existing


# ---------------------------------------------------------------------------
# Who may take part
# ---------------------------------------------------------------------------


async def attended_op(op_id: int, user_id: int) -> bool:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT 1 FROM op_presence WHERE op_id = ? AND user_id = ? LIMIT 1",
            (op_id, user_id),
        )
        return await cursor.fetchone() is not None


async def recent_op_count(guild_id: int, user_id: int, now: int) -> int:
    """Ops the member was in voice for in the last 30 days (cancelled excluded)."""
    since = now - modes.RECENT_WINDOW_DAYS * DAY_SECONDS
    async with Database.get_connection() as db:
        cursor = await db.execute(
            """
            SELECT COUNT(DISTINCT p.op_id) FROM op_presence p
            JOIN ops o ON o.id = p.op_id
            WHERE o.guild_id = ? AND p.user_id = ? AND o.started_at >= ?
              AND o.status != 'cancelled'
            """,
            (guild_id, user_id, since),
        )
        row = await cursor.fetchone()
    return int(row[0]) if row else 0


async def check_eligible(
    auction: Auction, user_id: int, *, joined_at: int | None, now: int
) -> None:
    """Raise AuctionError if the member may not take part in this auction."""
    settings = auction.settings
    if settings.eligibility == modes.ELIGIBLE_OP:
        if auction.op_id is None:
            return
        if not await attended_op(auction.op_id, user_id):
            raise AuctionError(
                f"Only members who were at op #{auction.op_id} can bid on this item."
            )
    elif settings.eligibility == modes.ELIGIBLE_RECENT:
        count = await recent_op_count(auction.guild_id, user_id, now)
        if count < settings.recent_ops:
            raise AuctionError(
                f"You need {settings.recent_ops} ops in the last "
                f"{modes.RECENT_WINDOW_DAYS} days to bid on this item "
                f"(you have {count})."
            )
    elif settings.eligibility == modes.ELIGIBLE_NEW:
        if joined_at is None or now - joined_at > settings.new_days * DAY_SECONDS:
            raise AuctionError(
                f"This item is for members who joined in the last "
                f"{settings.new_days} days."
            )


# ---------------------------------------------------------------------------
# Creating and reading auctions
# ---------------------------------------------------------------------------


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
    settings: BidSettings | None = None,
    session_id: int | None = None,
    op_id: int | None = None,
    now: int | None = None,
) -> Auction:
    """List a new item for auction.

    ``min_bid`` is the opening bid for highest-bid auctions and the set
    price for fixed-price ones.

    Raises:
        AuctionError: Bad name, description, amounts, length or settings.
    """
    chosen = settings or BidSettings()
    try:
        chosen.validate()
    except modes.SettingsError as exc:
        raise AuctionError(str(exc)) from exc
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
    lowest = 0 if chosen.price == modes.PRICE_FREE else 1
    if not lowest <= min_bid <= MAX_ADJUSTMENT:
        raise AuctionError(
            f"The {'price' if chosen.uses_set_price else 'minimum bid'} must be "
            f"between {lowest} and {MAX_ADJUSTMENT:,}."
        )
    if not 1 <= increment <= MAX_ADJUSTMENT:
        raise AuctionError(f"Bid increment must be between 1 and {MAX_ADJUSTMENT:,}.")
    if not MIN_DURATION_SECONDS <= duration_seconds <= MAX_DURATION_SECONDS:
        raise AuctionError("An auction must run between 1 minute and 14 days.")
    if chosen.eligibility == modes.ELIGIBLE_OP and op_id is None:
        raise AuctionError(
            "'This op's attendees' needs an op: pass the op, or start the "
            "session with one."
        )
    config = await get_pool_config(guild_id, pool_id)
    if (
        chosen.price != modes.PRICE_FREE
        and config.min_bid_floor
        and min_bid < config.min_bid_floor
    ):
        raise AuctionError(
            f"This pool's lowest allowed bid or price is {config.min_bid_floor:,} DKP."
        )

    started = int(time.time()) if now is None else now
    async with Database.get_connection() as db:
        cursor = await db.execute(
            """
            INSERT INTO dkp_auctions
                (guild_id, pool_id, item_name, description, min_bid, increment,
                 status, created_by, channel_id, created_at, ends_at,
                 image_filename, settings_json, session_id, op_id)
            VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?)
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
                chosen.to_json(),
                session_id,
                op_id,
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


async def list_awaiting_pick(guild_id: int, limit: int = 25) -> list[Auction]:
    """Officers-pick auctions that closed and still need a winner."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"""
            SELECT {_AUCTION_COLUMNS} FROM dkp_auctions
            WHERE guild_id = ? AND status = 'awaiting_pick'
            ORDER BY closed_at ASC LIMIT ?
            """,
            (guild_id, limit),
        )
        rows = await cursor.fetchall()
    return [_row_to_auction(tuple(r)) for r in rows]


async def get_entries(auction_id: int) -> list[Bid]:
    """Every member's current entry on an auction, oldest first."""
    async with Database.get_connection() as db:
        return await _bids(db, auction_id)


async def get_top_bids(auction_id: int, limit: int = 5) -> list[Bid]:
    """Each bidder's current bid, highest first (earliest wins ties)."""
    entries = await get_entries(auction_id)
    bids = [b for b in entries if b.kind == modes.KIND_BID]
    bids.sort(key=lambda b: (-b.amount, b.created_at))
    return bids[:limit]


async def get_high_bid(auction_id: int) -> Bid | None:
    """Current leading bid, or None."""
    top = await get_top_bids(auction_id, 1)
    return top[0] if top else None


async def get_available(
    guild_id: int, user_id: int, pool_id: int = MAIN_POOL_ID
) -> tuple[int, int]:
    """Return ``(balance, held)`` for a member in a pool."""
    async with Database.get_connection() as db:
        balance = await _balance(db, guild_id, user_id, pool_id)
        committed = await _committed(db, guild_id, pool_id, user_id)
    return balance, committed


# ---------------------------------------------------------------------------
# Bidding
# ---------------------------------------------------------------------------


async def place_bid(
    guild_id: int,
    auction_id: int,
    user_id: int,
    amount: int | None,
    *,
    kind: str | None = None,
    note: str = "",
    joined_at: int | None = None,
    now: int | None = None,
) -> BidResult:
    """Place a bid or entry on an auction.

    Args:
        amount: DKP to bid (highest-bid auctions). ``None`` bids the minimum.
        kind: Entry kind for other modes: ``claim``, ``need``, ``greed`` or
            ``interest``. Defaults to the auction's only kind.
        note: Optional note (officers-pick auctions show it to the officers).
        joined_at: When the member joined the server (new-member auctions).

    Raises:
        AuctionError: Closed, not allowed to take part, too low, or not
            enough free DKP.

    AI Notes:
        BEGIN IMMEDIATE serialises entries so two members can't both pass
        the "beats the high bid" check or both claim a fixed-price item.
        Eligibility reads other tables, so it runs before the transaction.
    """
    current = int(time.time()) if now is None else now
    auction = await get_auction(guild_id, auction_id)
    settings = auction.settings
    allowed = modes.entry_kinds(settings)
    entry_kind = kind or allowed[0]
    if entry_kind not in allowed:
        raise AuctionError("That isn't how this auction takes entries.")
    if auction.is_open and user_id != auction.created_by:
        await check_eligible(auction, user_id, joined_at=joined_at, now=current)
    clean_note = " ".join(note.split())[:MAX_NOTE_LENGTH]

    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            auction = await _fetch_auction(db, guild_id, auction_id)
            if not auction.is_open or current >= auction.ends_at:
                raise AuctionError(f"Auction #{auction_id} is closed.")
            if user_id == auction.created_by:
                raise AuctionError("You can't bid on an auction you listed.")

            high = await _high_bid(db, auction_id) if settings.takes_amounts else None
            if settings.takes_amounts:
                minimum = next_minimum_bid(auction, high.amount if high else None)
                bid_amount = minimum if amount is None else amount
                if bid_amount < minimum:
                    raise AuctionError(f"Bid must be at least {minimum:,} DKP.")
                if bid_amount > MAX_ADJUSTMENT:
                    raise AuctionError(f"Bid must be at most {MAX_ADJUSTMENT:,} DKP.")
            else:
                bid_amount = auction.price

            balance = await _balance(db, guild_id, user_id, auction.pool_id)
            committed = await _committed(
                db, guild_id, auction.pool_id, user_id, exclude_auction_id=auction_id
            )
            available = balance - committed
            if bid_amount > available:
                held = (
                    f" ({committed:,} is held by your other bids)" if committed else ""
                )
                verb = "bid" if settings.takes_amounts else "enter at"
                raise AuctionError(
                    f"You only have {max(available, 0):,} DKP available{held}; "
                    f"can't {verb} {bid_amount:,}."
                )

            await db.execute(
                "INSERT INTO dkp_auction_bids "
                "(auction_id, user_id, amount, created_at, kind, note) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (auction_id, user_id, bid_amount, current, entry_kind, clean_note),
            )
            extended = False
            if (
                settings.extends_on_late_bids
                and auction.ends_at - current < SNIPE_WINDOW
            ):
                await db.execute(
                    "UPDATE dkp_auctions SET ends_at = ? WHERE id = ?",
                    (current + SNIPE_WINDOW, auction_id),
                )
                extended = True
            close: CloseResult | None = None
            if settings.winner == modes.WINNER_FIRST_CLAIM:
                close = await _finish_in_tx(
                    db, auction, user_id, bid_amount, auction.created_by, current
                )
            updated = await _fetch_auction(db, guild_id, auction_id)
            if close is not None:
                close = CloseResult(
                    auction=updated,
                    winner_id=close.winner_id,
                    price=close.price,
                    transaction_id=close.transaction_id,
                    skipped_user_ids=(),
                )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    logger.info(
        "DKP auction entry",
        extra={
            "guild_id": guild_id,
            "auction_id": auction_id,
            "user_id": user_id,
            "amount": bid_amount,
            "kind": entry_kind,
        },
    )
    return BidResult(
        auction=updated,
        amount=bid_amount,
        previous_leader_id=high.user_id if high and not settings.sealed else None,
        previous_amount=high.amount if high and not settings.sealed else None,
        extended=extended,
        available_before=available,
        kind=entry_kind,
        close=close,
    )


async def withdraw(
    guild_id: int, auction_id: int, user_id: int, *, now: int | None = None
) -> Auction:
    """Take back a sealed bid, a roll or an interest entry.

    Open bids can't be withdrawn: others bid against them.

    Raises:
        AuctionError: Closed, open bidding, or nothing to withdraw.
    """
    current = int(time.time()) if now is None else now
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            auction = await _fetch_auction(db, guild_id, auction_id)
            if not auction.is_open or current >= auction.ends_at:
                raise AuctionError(f"Auction #{auction_id} is closed.")
            if auction.settings.takes_amounts and not auction.settings.sealed:
                raise AuctionError("Open bids can't be withdrawn.")
            entries = await _entries(db, auction_id)
            if not any(e.user_id == user_id for e in entries):
                raise AuctionError("You haven't entered this auction.")
            await db.execute(
                "INSERT INTO dkp_auction_bids "
                "(auction_id, user_id, amount, created_at, kind) "
                "VALUES (?, ?, 0, ?, 'withdrawn')",
                (auction_id, user_id, current),
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return auction


# ---------------------------------------------------------------------------
# Closing
# ---------------------------------------------------------------------------


async def _finish_in_tx(  # noqa: PLR0917
    db: aiosqlite.Connection,
    auction: Auction,
    winner_id: int | None,
    price: int | None,
    actor_id: int,
    now: int,
    *,
    closed_by: int | None = None,
) -> CloseResult:
    """Charge the winner (if any, and if the price isn't 0) and mark it closed."""
    transaction_id: int | None = None
    if winner_id is not None and price:
        reason = f"Auction #{auction.id}: {auction.item_name}"[:MAX_REASON_LENGTH]
        adjustment = await dkp_service._apply_in_tx(
            db,
            guild_id=auction.guild_id,
            user_id=winner_id,
            amount=-price,
            reason=reason,
            actor_id=actor_id,
            allow_negative=False,
            pool_id=auction.pool_id,
            op_id=auction.op_id,
        )
        transaction_id = adjustment.transaction_id
    status = STATUS_SOLD if winner_id is not None else STATUS_UNSOLD
    await db.execute(
        """
        UPDATE dkp_auctions SET status = ?, closed_at = ?, closed_by = ?,
            winner_id = ?, final_price = ?, transaction_id = ?
        WHERE id = ?
        """,
        (status, now, closed_by, winner_id, price, transaction_id, auction.id),
    )
    return CloseResult(
        auction=auction,
        winner_id=winner_id,
        price=price,
        transaction_id=transaction_id,
        skipped_user_ids=(),
    )


async def close_auction(
    guild_id: int,
    auction_id: int,
    *,
    closed_by: int | None = None,
    now: int | None = None,
) -> CloseResult:
    """End an auction and charge the winner through the DKP ledger.

    Officers-pick auctions move to ``awaiting_pick`` instead (unless nobody
    entered), and :func:`pick_winner` finishes them.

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
                    f"Auction #{auction_id} is already {auction.status.replace('_', ' ')}."
                )
            settings = auction.settings
            entries = await _entries(db, auction_id)
            balances = {
                e.user_id: await _balance(db, guild_id, e.user_id, auction.pool_id)
                for e in entries
            }
            rolls = None
            if settings.winner == modes.WINNER_ROLL and entries:
                rolls = modes.roll_dice([e.user_id for e in entries])
                for e in entries:
                    await db.execute(
                        "UPDATE dkp_auction_bids SET roll = ? WHERE id = ?",
                        (rolls[e.user_id], e.order),
                    )

            if settings.winner == modes.WINNER_COUNCIL and entries:
                await db.execute(
                    "UPDATE dkp_auctions SET status = ?, closed_at = ?, closed_by = ? "
                    "WHERE id = ?",
                    (STATUS_AWAITING_PICK, current, closed_by, auction_id),
                )
                updated = await _fetch_auction(db, guild_id, auction_id)
                await db.commit()
                return CloseResult(updated, None, None, None, ())

            pick = modes.pick_winner(
                settings, entries, balances, min_bid=auction.min_bid, rolls=rolls
            )
            result = await _finish_in_tx(
                db,
                auction,
                pick.winner_id,
                pick.price,
                closed_by or auction.created_by,
                current,
                closed_by=closed_by,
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
            "winner_id": pick.winner_id,
            "price": pick.price,
        },
    )
    return CloseResult(
        auction=updated,
        winner_id=result.winner_id,
        price=result.price,
        transaction_id=result.transaction_id,
        skipped_user_ids=pick.skipped,
        rolls=rolls,
    )


async def pick_winner(
    guild_id: int,
    auction_id: int,
    winner_id: int | None,
    actor_id: int,
    *,
    now: int | None = None,
) -> CloseResult:
    """Officers pick the winner of a loot council auction (None = nobody).

    Raises:
        AuctionError: Not waiting for a pick, the member didn't enter, or
            they can't pay the price.
    """
    current = int(time.time()) if now is None else now
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            auction = await _fetch_auction(db, guild_id, auction_id)
            if not auction.awaiting_pick:
                raise AuctionError(f"Auction #{auction_id} isn't waiting for a pick.")
            price: int | None = None
            if winner_id is not None:
                entries = await _entries(db, auction_id)
                if not any(e.user_id == winner_id for e in entries):
                    raise AuctionError("Pick someone who said they're interested.")
                price = auction.price
                balance = await _balance(db, guild_id, winner_id, auction.pool_id)
                if balance < price:
                    raise AuctionError(
                        f"<@{winner_id}> only has {balance:,} DKP; the price is "
                        f"{price:,}."
                    )
            result = await _finish_in_tx(
                db, auction, winner_id, price, actor_id, current, closed_by=actor_id
            )
            updated = await _fetch_auction(db, guild_id, auction_id)
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    logger.info(
        "DKP auction picked",
        extra={"auction_id": auction_id, "winner_id": winner_id, "actor_id": actor_id},
    )
    return CloseResult(
        updated, result.winner_id, result.price, result.transaction_id, ()
    )


async def cancel_auction(
    guild_id: int, auction_id: int, actor_id: int, *, now: int | None = None
) -> Auction:
    """Cancel an open (or awaiting-pick) auction. Nobody is charged."""
    current = int(time.time()) if now is None else now
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            auction = await _fetch_auction(db, guild_id, auction_id)
            if not (auction.is_open or auction.awaiting_pick):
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
    """A member's standing on one open auction they have entered."""

    auction: Auction
    my_bid: int
    high_bid: int
    leading: bool
    kind: str = modes.KIND_BID
    hold: int = 0


async def get_member_bids(guild_id: int, user_id: int) -> list[MemberBid]:
    """Open auctions the member has entered, ending soonest first."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"""
            SELECT {_AUCTION_COLUMNS} FROM dkp_auctions a
            WHERE a.guild_id = ? AND a.status IN ('open', 'awaiting_pick')
              AND EXISTS (SELECT 1 FROM dkp_auction_bids
                          WHERE auction_id = a.id AND user_id = ?)
            ORDER BY a.ends_at ASC
            """,
            (guild_id, user_id),
        )
        rows = await cursor.fetchall()
        results: list[MemberBid] = []
        for row in rows:
            auction = _row_to_auction(tuple(row))
            hold, mine = await _hold_on(db, auction, user_id)
            if mine is None:
                continue
            high = await _high_bid(db, auction.id)
            leading = (
                auction.settings.takes_amounts
                and not auction.settings.sealed
                and high is not None
                and high.user_id == user_id
            )
            results.append(
                MemberBid(
                    auction=auction,
                    my_bid=mine.amount,
                    high_bid=high.amount if high else 0,
                    leading=leading,
                    kind=mine.kind,
                    hold=hold,
                )
            )
    return results


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


async def start_session(
    *,
    guild_id: int,
    channel_id: int,
    pool_id: int,
    preset: str,
    settings: BidSettings,
    started_by: int,
    op_id: int | None = None,
    now: int | None = None,
) -> Session:
    """Start an auction session in a channel (one open session per channel).

    Raises:
        AuctionError: A session is already open there, or bad settings.
    """
    try:
        settings.validate()
    except modes.SettingsError as exc:
        raise AuctionError(str(exc)) from exc
    if settings.eligibility == modes.ELIGIBLE_OP and op_id is None:
        raise AuctionError("'This op's attendees' needs an op for the session.")
    started = int(time.time()) if now is None else now
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "SELECT id FROM dkp_auction_sessions "
                "WHERE guild_id = ? AND channel_id = ? AND status = 'open'",
                (guild_id, channel_id),
            )
            existing = await cursor.fetchone()
            if existing is not None:
                raise AuctionError(
                    f"Auction session #{existing[0]} is already running in this "
                    "channel. End it first."
                )
            cursor = await db.execute(
                """
                INSERT INTO dkp_auction_sessions
                    (guild_id, pool_id, op_id, channel_id, preset, settings_json,
                     status, started_by, started_at)
                VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)
                """,
                (
                    guild_id,
                    pool_id,
                    op_id,
                    channel_id,
                    preset,
                    settings.to_json(),
                    started_by,
                    started,
                ),
            )
            session_id = int(cursor.lastrowid or 0)
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    session = await get_session(guild_id, session_id)
    assert session is not None
    logger.info(
        "DKP auction session started",
        extra={"guild_id": guild_id, "session_id": session_id, "preset": preset},
    )
    return session


async def get_session(guild_id: int, session_id: int) -> Session | None:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"SELECT {_SESSION_COLUMNS} FROM dkp_auction_sessions "
            "WHERE guild_id = ? AND id = ?",
            (guild_id, session_id),
        )
        row = await cursor.fetchone()
    return _row_to_session(tuple(row)) if row else None


async def get_open_session(guild_id: int, channel_id: int) -> Session | None:
    """The session running in a channel, if any."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"SELECT {_SESSION_COLUMNS} FROM dkp_auction_sessions "
            "WHERE guild_id = ? AND channel_id = ? AND status = 'open'",
            (guild_id, channel_id),
        )
        row = await cursor.fetchone()
    return _row_to_session(tuple(row)) if row else None


async def list_open_sessions(guild_id: int) -> list[Session]:
    """Every session still running in a guild, oldest first."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"SELECT {_SESSION_COLUMNS} FROM dkp_auction_sessions "
            "WHERE guild_id = ? AND status = 'open' ORDER BY id ASC",
            (guild_id,),
        )
        rows = await cursor.fetchall()
    return [_row_to_session(tuple(r)) for r in rows]


async def move_session(session_id: int, channel_id: int) -> None:
    """Point a session at another channel (its own thread)."""
    async with Database.get_connection() as db:
        await db.execute(
            "UPDATE dkp_auction_sessions SET channel_id = ? WHERE id = ?",
            (channel_id, session_id),
        )
        await db.commit()


async def set_session_message(session_id: int, message_id: int) -> None:
    async with Database.get_connection() as db:
        await db.execute(
            "UPDATE dkp_auction_sessions SET message_id = ? WHERE id = ?",
            (message_id, session_id),
        )
        await db.commit()


async def session_auctions(session_id: int) -> list[Auction]:
    """Every auction listed in a session, in listing order."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"SELECT {_AUCTION_COLUMNS} FROM dkp_auctions "
            "WHERE session_id = ? ORDER BY id ASC",
            (session_id,),
        )
        rows = await cursor.fetchall()
    return [_row_to_auction(tuple(r)) for r in rows]


async def end_session(
    guild_id: int, session_id: int, actor_id: int, *, now: int | None = None
) -> tuple[Session, list[Auction]]:
    """End a session. Its open auctions keep running until they close.

    Raises:
        AuctionError: Unknown or already ended.
    """
    current = int(time.time()) if now is None else now
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "UPDATE dkp_auction_sessions SET status = 'ended', ended_at = ?, "
            "ended_by = ? WHERE guild_id = ? AND id = ? AND status = 'open'",
            (current, actor_id, guild_id, session_id),
        )
        await db.commit()
        if cursor.rowcount == 0:
            raise AuctionError(f"Auction session #{session_id} isn't running.")
    session = await get_session(guild_id, session_id)
    assert session is not None
    return session, await session_auctions(session_id)


# ---------------------------------------------------------------------------
# Panel
# ---------------------------------------------------------------------------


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
