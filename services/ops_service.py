"""Ops: live play sessions with ready checks, voice attendance and DKP payouts.

Lifecycle: ``live`` -> ``ended`` -> ``paid`` (or ``cancelled``). While an op
is live the ops cog records who is in its voice channels (``op_presence``),
who Discord shows playing the tracked game (``op_in_game``) and every ready
check answer. Ending the op freezes attendance; an officer then confirms the
payout, which writes one ledger entry per member through ``dkp_service``.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from services import dkp_service
from services.db.database import Database
from services.dkp_service import DkpAdjustment, DkpEntry
from services.ops_rules import OpsRules
from utils.logging import get_logger

logger = get_logger(__name__)

MAX_OP_NAME = 100
CHECK_MODES = ("normal", "trap", "roll")
STATUS_LIVE = "live"
STATUS_ENDED = "ended"
STATUS_PAID = "paid"
STATUS_CANCELLED = "cancelled"


class OpsError(Exception):
    """Raised when an op action is not allowed (wrong state, bad input)."""


@dataclass(slots=True)
class Op:
    id: int
    guild_id: int
    name: str
    leader_id: int
    channel_ids: list[int]
    text_channel_id: int | None
    card_message_id: int | None
    status: str
    rules: OpsRules
    created_by: int
    started_at: int
    ended_at: int | None
    pool_id: int = 0


@dataclass(slots=True)
class ReadyCheck:
    id: int
    op_id: int
    channel_id: int
    message_id: int | None
    mode: str
    amount: int
    require_in_game: bool
    opened_by: int
    opened_at: int
    closes_at: int
    closed: bool
    expected: list[int]


@dataclass(slots=True, frozen=True)
class Response:
    user_id: int
    response: str  # "ready" or "not"
    in_voice: bool
    in_game: bool
    responded_at: int


@dataclass(slots=True)
class MemberReport:
    """One member's attendance and payout for an op."""

    user_id: int
    seconds: int = 0
    attended: bool = False
    ready_count: int = 0
    trap_presses: int = 0
    ignored: int = 0
    in_game: bool = False
    items: list[tuple[str, int]] = field(default_factory=list)

    @property
    def minutes(self) -> int:
        return self.seconds // 60

    @property
    def total(self) -> int:
        return sum(amount for _, amount in self.items)


# ---------------------------------------------------------------------------
# Pure payout maths (no I/O, unit tested directly)
# ---------------------------------------------------------------------------


def merged_seconds(
    intervals: list[tuple[int, int | None]], start: int, end: int
) -> int:
    """Total seconds covered by ``intervals`` inside [start, end], overlaps counted once."""
    clipped = sorted(
        (max(a, start), min(b if b is not None else end, end)) for a, b in intervals
    )
    total = 0
    cur_start: int | None = None
    cur_end = 0
    for a, b in clipped:
        if b <= a:
            continue
        if cur_start is None or a > cur_end:
            if cur_start is not None:
                total += cur_end - cur_start
            cur_start, cur_end = a, b
        else:
            cur_end = max(cur_end, b)
    if cur_start is not None:
        total += cur_end - cur_start
    return total


def compute_payout(
    *,
    rules: OpsRules,
    started_at: int,
    ended_at: int,
    leader_id: int,
    presence: dict[int, list[tuple[int, int | None]]],
    checks: list[ReadyCheck],
    responses: dict[int, dict[int, Response]],
    in_game: set[int],
) -> list[MemberReport]:
    """Work out each member's attendance and DKP for an op.

    AI Notes:
        Members are everyone with voice presence or a ready answer. A trap
        check costs its amount whether or not ``ready_on`` is set; it only
        depends on ``trap_on``. Roll calls never pay or cost anything.
        Results are sorted by total (highest first), then user ID.
    """
    length = max(ended_at - started_at, 0)
    threshold = length * max(min(rules.attend_threshold_pct, 100), 0) / 100
    users: set[int] = set(presence)
    for answers in responses.values():
        users.update(answers)

    reports: list[MemberReport] = []
    for user_id in users:
        r = MemberReport(user_id=user_id)
        r.seconds = merged_seconds(presence.get(user_id, []), started_at, ended_at)
        present = r.seconds > 0
        r.attended = present and (threshold == 0 or r.seconds >= threshold)
        r.in_game = user_id in in_game

        if rules.attend_on and present:
            if r.attended:
                r.items.append(("Attendance", rules.attend_amount))
            elif rules.partial_on:
                partial = round(rules.attend_amount * r.seconds / threshold)
                if partial > 0:
                    r.items.append(("Partial attendance", partial))

        for number, check in enumerate(checks, start=1):
            answer = responses.get(check.id, {}).get(user_id)
            if check.mode == "normal":
                if answer is not None and answer.response == "ready":
                    r.ready_count += 1
                    if rules.ready_on and check.amount:
                        r.items.append((f"Ready check {number}", check.amount))
                elif answer is None and user_id in check.expected:
                    r.ignored += 1
                    if rules.afk_on and rules.afk_amount:
                        r.items.append((f"Ignored check {number}", -rules.afk_amount))
            elif check.mode == "trap":
                if answer is not None and answer.response == "ready":
                    r.trap_presses += 1
                    if rules.trap_on and check.amount:
                        r.items.append((f"Trap check {number}", -abs(check.amount)))
            elif answer is not None and answer.response == "ready":
                r.ready_count += 1

        if rules.leader_on and user_id == leader_id and present:
            r.items.append(("Op leader", rules.leader_amount))
        if rules.in_game_on and r.in_game and present:
            r.items.append((f"In {rules.game_name}", rules.in_game_amount))
        if rules.hourly_on and r.seconds >= 3600:
            r.items.append(("Voice time", (r.seconds // 3600) * rules.hourly_amount))

        r.items = [(label, amount) for label, amount in r.items if amount]
        reports.append(r)

    reports.sort(key=lambda rep: (-rep.total, rep.user_id))
    return reports


def ready_decision(
    *,
    check: ReadyCheck,
    rules: OpsRules,
    now: int,
    already: bool,
    in_voice: bool,
    in_game: bool,
) -> str:
    """Decide what happens when someone presses a ready-check button.

    Returns one of: ``ok``, ``closed``, ``already``, ``not_in_voice``,
    ``not_in_game``.
    """
    if check.closed or now >= check.closes_at:
        return "closed"
    if already:
        return "already"
    if rules.require_voice_on and not in_voice:
        return "not_in_voice"
    if check.require_in_game and not in_game:
        return "not_in_game"
    return "ok"


# ---------------------------------------------------------------------------
# Database access
# ---------------------------------------------------------------------------

_OP_COLUMNS = (
    "id, guild_id, name, leader_id, channel_ids, text_channel_id, card_message_id, "
    "status, rules_json, created_by, started_at, ended_at, pool_id"
)
_CHECK_COLUMNS = (
    "id, op_id, channel_id, message_id, mode, amount, require_in_game, opened_by, "
    "opened_at, closes_at, closed, expected_json"
)


def _now() -> int:
    return int(time.time())


def _op_from_row(row: Any) -> Op:
    return Op(
        id=int(row[0]),
        guild_id=int(row[1]),
        name=str(row[2]),
        leader_id=int(row[3]),
        channel_ids=[int(c) for c in json.loads(row[4] or "[]")],
        text_channel_id=int(row[5]) if row[5] is not None else None,
        card_message_id=int(row[6]) if row[6] is not None else None,
        status=str(row[7]),
        rules=OpsRules.from_json(row[8]),
        created_by=int(row[9]),
        started_at=int(row[10]),
        ended_at=int(row[11]) if row[11] is not None else None,
        pool_id=int(row[12] or 0),
    )


def _check_from_row(row: Any) -> ReadyCheck:
    return ReadyCheck(
        id=int(row[0]),
        op_id=int(row[1]),
        channel_id=int(row[2]),
        message_id=int(row[3]) if row[3] is not None else None,
        mode=str(row[4]),
        amount=int(row[5]),
        require_in_game=bool(row[6]),
        opened_by=int(row[7]),
        opened_at=int(row[8]),
        closes_at=int(row[9]),
        closed=bool(row[10]),
        expected=[int(u) for u in json.loads(row[11] or "[]")],
    )


async def start_op(
    *,
    guild_id: int,
    name: str,
    channel_ids: list[int],
    leader_id: int,
    actor_id: int,
    rules: OpsRules,
    present: list[tuple[int, int]],
    in_game: list[int],
    text_channel_id: int | None = None,
    now: int | None = None,
    pool_id: int = 0,
) -> Op:
    """Create a live op and record who is already in its channels.

    Args:
        present: ``(user_id, channel_id)`` for everyone in the channels now.
        in_game: Users Discord shows playing the tracked game right now.
        pool_id: DKP pool the op pays into (0 = Main). ``rules`` should be
            that pool's rules.

    Raises:
        OpsError: Bad name, no channels, or a channel already in a live op.
    """
    cleaned = name.strip()
    if not cleaned or len(cleaned) > MAX_OP_NAME:
        raise OpsError(f"Op name must be 1 to {MAX_OP_NAME} characters.")
    channels = list(dict.fromkeys(channel_ids))
    if not channels:
        raise OpsError("An op needs at least one voice channel.")
    started = now if now is not None else _now()

    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "SELECT id, name, channel_ids FROM ops WHERE guild_id = ? AND status = ?",
                (guild_id, STATUS_LIVE),
            )
            for op_id, op_name, raw in await cursor.fetchall():
                if set(json.loads(raw or "[]")) & set(channels):
                    raise OpsError(
                        f"That voice channel is already in live op #{op_id} ({op_name}). "
                        "End it first."
                    )
            cursor = await db.execute(
                """
                INSERT INTO ops (guild_id, name, leader_id, channel_ids, text_channel_id,
                                 status, rules_json, created_by, started_at, pool_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    guild_id,
                    cleaned,
                    leader_id,
                    json.dumps(channels),
                    text_channel_id,
                    STATUS_LIVE,
                    rules.to_json(),
                    actor_id,
                    started,
                    pool_id,
                ),
            )
            op_id = int(cursor.lastrowid or 0)
            for user_id, channel_id in present:
                await db.execute(
                    "INSERT INTO op_presence (op_id, user_id, channel_id, joined_at) "
                    "VALUES (?, ?, ?, ?)",
                    (op_id, user_id, channel_id, started),
                )
            for user_id in in_game:
                await db.execute(
                    "INSERT OR IGNORE INTO op_in_game (op_id, user_id, seen_at) VALUES (?, ?, ?)",
                    (op_id, user_id, started),
                )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    logger.info(
        "Op started", extra={"guild_id": guild_id, "op_id": op_id, "actor_id": actor_id}
    )
    op = await get_op(op_id)
    assert op is not None
    return op


async def get_op(op_id: int, guild_id: int | None = None) -> Op | None:
    async with Database.get_connection() as db:
        if guild_id is None:
            cursor = await db.execute(
                f"SELECT {_OP_COLUMNS} FROM ops WHERE id = ?", (op_id,)
            )
        else:
            cursor = await db.execute(
                f"SELECT {_OP_COLUMNS} FROM ops WHERE id = ? AND guild_id = ?",
                (op_id, guild_id),
            )
        row = await cursor.fetchone()
    return _op_from_row(row) if row else None


async def list_ops(
    guild_id: int | None = None,
    statuses: tuple[str, ...] = (STATUS_LIVE,),
    limit: int = 50,
) -> list[Op]:
    """Ops in the given states, newest first (all guilds when ``guild_id`` is None)."""
    marks = ",".join("?" for _ in statuses)
    params: list[object] = list(statuses)
    where = f"status IN ({marks})"
    if guild_id is not None:
        where += " AND guild_id = ?"
        params.append(guild_id)
    params.append(limit)
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"SELECT {_OP_COLUMNS} FROM ops WHERE {where} ORDER BY started_at DESC, id DESC LIMIT ?",
            tuple(params),
        )
        rows = await cursor.fetchall()
    return [_op_from_row(r) for r in rows]


async def set_card_message(op_id: int, channel_id: int, message_id: int) -> None:
    async with Database.get_connection() as db:
        await db.execute(
            "UPDATE ops SET text_channel_id = ?, card_message_id = ? WHERE id = ?",
            (channel_id, message_id, op_id),
        )
        await db.commit()


async def record_join(
    op_id: int, user_id: int, channel_id: int, now: int | None = None
) -> None:
    """Open a presence stint, closing any stint still open (a channel move)."""
    ts = now if now is not None else _now()
    async with Database.get_connection() as db:
        await db.execute(
            "UPDATE op_presence SET left_at = ? WHERE op_id = ? AND user_id = ? AND left_at IS NULL",
            (ts, op_id, user_id),
        )
        await db.execute(
            "INSERT INTO op_presence (op_id, user_id, channel_id, joined_at) VALUES (?, ?, ?, ?)",
            (op_id, user_id, channel_id, ts),
        )
        await db.commit()


async def record_leave(op_id: int, user_id: int, now: int | None = None) -> None:
    ts = now if now is not None else _now()
    async with Database.get_connection() as db:
        await db.execute(
            "UPDATE op_presence SET left_at = ? WHERE op_id = ? AND user_id = ? AND left_at IS NULL",
            (ts, op_id, user_id),
        )
        await db.commit()


async def open_presence_users(op_id: int) -> dict[int, int]:
    """Users with an open stint, mapped to the channel they are in."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT user_id, channel_id FROM op_presence WHERE op_id = ? AND left_at IS NULL",
            (op_id,),
        )
        rows = await cursor.fetchall()
    return {int(u): int(c) for u, c in rows}


async def reconcile_presence(
    op_id: int, present: dict[int, int], now: int | None = None
) -> None:
    """Bring stored presence in line with who is in the channels now.

    Used after a bot restart, when joins and leaves may have been missed.
    """
    ts = now if now is not None else _now()
    stored = await open_presence_users(op_id)
    for user_id, channel_id in stored.items():
        if present.get(user_id) != channel_id:
            await record_leave(op_id, user_id, ts)
    for user_id, channel_id in present.items():
        if stored.get(user_id) != channel_id:
            await record_join(op_id, user_id, channel_id, ts)


async def mark_in_game(op_id: int, user_id: int, now: int | None = None) -> None:
    ts = now if now is not None else _now()
    async with Database.get_connection() as db:
        await db.execute(
            "INSERT OR IGNORE INTO op_in_game (op_id, user_id, seen_at) VALUES (?, ?, ?)",
            (op_id, user_id, ts),
        )
        await db.commit()


async def open_ready_check(
    *,
    op: Op,
    channel_id: int,
    mode: str,
    amount: int,
    require_in_game: bool,
    window_seconds: int,
    opened_by: int,
    expected: list[int],
    now: int | None = None,
) -> ReadyCheck:
    """Record a new ready check. ``expected`` is who was in voice when it opened."""
    if op.status != STATUS_LIVE:
        raise OpsError("Ready checks can only run while the op is live.")
    if mode not in CHECK_MODES:
        raise OpsError(f"Unknown ready check mode '{mode}'.")
    if not 0 <= amount <= 1000:
        raise OpsError("Ready check amount must be between 0 and 1,000.")
    if not 10 <= window_seconds <= 900:
        raise OpsError("The window must be between 10 seconds and 15 minutes.")
    opened = now if now is not None else _now()
    async with Database.get_connection() as db:
        cursor = await db.execute(
            """
            INSERT INTO op_ready_checks (op_id, channel_id, mode, amount, require_in_game,
                                         opened_by, opened_at, closes_at, expected_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                op.id,
                channel_id,
                mode,
                amount,
                int(require_in_game),
                opened_by,
                opened,
                opened + window_seconds,
                json.dumps(sorted(set(expected))),
            ),
        )
        check_id = int(cursor.lastrowid or 0)
        await db.commit()
    check = await get_check(check_id)
    assert check is not None
    return check


async def get_check(check_id: int) -> ReadyCheck | None:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"SELECT {_CHECK_COLUMNS} FROM op_ready_checks WHERE id = ?", (check_id,)
        )
        row = await cursor.fetchone()
    return _check_from_row(row) if row else None


async def list_checks(op_id: int) -> list[ReadyCheck]:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"SELECT {_CHECK_COLUMNS} FROM op_ready_checks WHERE op_id = ? ORDER BY id",
            (op_id,),
        )
        rows = await cursor.fetchall()
    return [_check_from_row(r) for r in rows]


async def list_open_checks() -> list[ReadyCheck]:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"SELECT {_CHECK_COLUMNS} FROM op_ready_checks WHERE closed = 0 ORDER BY id"
        )
        rows = await cursor.fetchall()
    return [_check_from_row(r) for r in rows]


async def set_check_message(check_id: int, message_id: int) -> None:
    async with Database.get_connection() as db:
        await db.execute(
            "UPDATE op_ready_checks SET message_id = ? WHERE id = ?",
            (message_id, check_id),
        )
        await db.commit()


async def close_check(check_id: int) -> None:
    async with Database.get_connection() as db:
        await db.execute(
            "UPDATE op_ready_checks SET closed = 1 WHERE id = ?", (check_id,)
        )
        await db.commit()


async def get_responses(check_id: int) -> dict[int, Response]:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT user_id, response, in_voice, in_game, responded_at "
            "FROM op_ready_responses WHERE check_id = ?",
            (check_id,),
        )
        rows = await cursor.fetchall()
    return {
        int(r[0]): Response(int(r[0]), str(r[1]), bool(r[2]), bool(r[3]), int(r[4]))
        for r in rows
    }


async def respond(
    *,
    check_id: int,
    user_id: int,
    response: str,
    in_voice: bool,
    in_game: bool,
    now: int | None = None,
) -> tuple[str, ReadyCheck | None, Op | None]:
    """Record a button press if the rules allow it.

    Returns the decision from ``ready_decision`` (or ``missing``), the
    check and its op. Only an ``ok`` press is stored; the first stored
    answer is final, so a trap can't be taken back.
    """
    if response not in ("ready", "not"):
        raise OpsError("Unknown response.")
    check = await get_check(check_id)
    if check is None:
        return "missing", None, None
    op = await get_op(check.op_id)
    if op is None:
        return "missing", check, None
    ts = now if now is not None else _now()
    existing = await get_responses(check_id)
    decision = ready_decision(
        check=check,
        rules=op.rules,
        now=ts,
        already=user_id in existing,
        in_voice=in_voice,
        # "Not ready" is always accepted, or members who can't get in game
        # would be charged the AFK penalty with no way to answer
        in_game=in_game or response == "not",
    )
    if op.status != STATUS_LIVE and decision == "ok":
        decision = "closed"
    if decision != "ok":
        return decision, check, op
    async with Database.get_connection() as db:
        cursor = await db.execute(
            """
            INSERT OR IGNORE INTO op_ready_responses
                (check_id, user_id, response, in_voice, in_game, responded_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (check_id, user_id, response, int(in_voice), int(in_game), ts),
        )
        inserted = cursor.rowcount
        await db.commit()
    if not inserted:
        return "already", check, op
    if in_game:
        await mark_in_game(op.id, user_id, ts)
    return "ok", check, op


async def _load_presence(op_id: int) -> dict[int, list[tuple[int, int | None]]]:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT user_id, joined_at, left_at FROM op_presence WHERE op_id = ?",
            (op_id,),
        )
        rows = await cursor.fetchall()
    presence: dict[int, list[tuple[int, int | None]]] = defaultdict(list)
    for user_id, joined, left in rows:
        presence[int(user_id)].append(
            (int(joined), int(left) if left is not None else None)
        )
    return dict(presence)


async def _load_in_game(op_id: int) -> set[int]:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT user_id FROM op_in_game WHERE op_id = ?", (op_id,)
        )
        rows = await cursor.fetchall()
    return {int(r[0]) for r in rows}


async def build_report(op: Op, now: int | None = None) -> list[MemberReport]:
    """Attendance and payout for an op (live ops are measured up to now)."""
    end = (
        op.ended_at if op.ended_at is not None else (now if now is not None else _now())
    )
    checks = await list_checks(op.id)
    responses = {c.id: await get_responses(c.id) for c in checks}
    return compute_payout(
        rules=op.rules,
        started_at=op.started_at,
        ended_at=end,
        leader_id=op.leader_id,
        presence=await _load_presence(op.id),
        checks=checks,
        responses=responses,
        in_game=await _load_in_game(op.id),
    )


async def end_op(op_id: int, guild_id: int, now: int | None = None) -> Op:
    """Stop tracking: close open stints and checks, freeze the end time."""
    ts = now if now is not None else _now()
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "SELECT status FROM ops WHERE id = ? AND guild_id = ?",
                (op_id, guild_id),
            )
            row = await cursor.fetchone()
            if row is None:
                raise OpsError(f"No op #{op_id} in this server.")
            if row[0] != STATUS_LIVE:
                raise OpsError(f"Op #{op_id} is already {row[0]}.")
            await db.execute(
                "UPDATE op_presence SET left_at = ? WHERE op_id = ? AND left_at IS NULL",
                (ts, op_id),
            )
            await db.execute(
                "UPDATE op_ready_checks SET closed = 1 WHERE op_id = ?", (op_id,)
            )
            await db.execute(
                "UPDATE ops SET status = ?, ended_at = ? WHERE id = ?",
                (STATUS_ENDED, ts, op_id),
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    logger.info("Op ended", extra={"guild_id": guild_id, "op_id": op_id})
    op = await get_op(op_id)
    assert op is not None
    return op


async def cancel_op(op_id: int, guild_id: int, now: int | None = None) -> Op:
    """Cancel a live or ended op without paying anyone."""
    ts = now if now is not None else _now()
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "SELECT status FROM ops WHERE id = ? AND guild_id = ?",
                (op_id, guild_id),
            )
            row = await cursor.fetchone()
            if row is None:
                raise OpsError(f"No op #{op_id} in this server.")
            if row[0] not in (STATUS_LIVE, STATUS_ENDED):
                raise OpsError(f"Op #{op_id} is already {row[0]}.")
            await db.execute(
                "UPDATE op_presence SET left_at = ? WHERE op_id = ? AND left_at IS NULL",
                (ts, op_id),
            )
            await db.execute(
                "UPDATE op_ready_checks SET closed = 1 WHERE op_id = ?", (op_id,)
            )
            await db.execute(
                "UPDATE ops SET status = ?, ended_at = COALESCE(ended_at, ?) WHERE id = ?",
                (STATUS_CANCELLED, ts, op_id),
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    op = await get_op(op_id)
    assert op is not None
    return op


async def confirm_payout(
    op_id: int, guild_id: int, actor_id: int, now: int | None = None
) -> tuple[Op, list[MemberReport], list[DkpAdjustment]]:
    """Pay an ended op: one ledger entry per member, tagged with the op.

    AI Notes:
        The status change and every ledger entry are one transaction, so two
        officers pressing Confirm at once can't both pay, and a crash or an
        error halfway leaves the op unpaid and ready to retry.
    """
    ts = now if now is not None else _now()
    # Attendance is frozen once an op has ended, so it's safe to read first
    current = await get_op(op_id, guild_id)
    reports = await build_report(current) if current is not None else []
    adjustments: list[DkpAdjustment] = []
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "SELECT status FROM ops WHERE id = ? AND guild_id = ?",
                (op_id, guild_id),
            )
            row = await cursor.fetchone()
            if row is None:
                raise OpsError(f"No op #{op_id} in this server.")
            if row[0] == STATUS_LIVE:
                raise OpsError("End the op before paying it out.")
            if row[0] != STATUS_ENDED:
                raise OpsError(f"Op #{op_id} is already {row[0]}.")
            assert current is not None
            if current.status != STATUS_ENDED:
                # It ended between our read and this lock: numbers may be stale
                raise OpsError(f"Op #{op_id} only just ended. Try again.")
            adjustments = await dkp_service.apply_entries_in_tx(
                db,
                guild_id,
                [
                    DkpEntry(r.user_id, r.total, _payout_reason(current, r))
                    for r in reports
                ],
                actor_id,
                op_id=op_id,
                balance_cap=current.rules.cap_amount if current.rules.cap_on else None,
                pool_id=current.pool_id,
            )
            await db.execute(
                "UPDATE ops SET status = ?, paid_at = ?, paid_by = ? WHERE id = ?",
                (STATUS_PAID, ts, actor_id, op_id),
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    op = await get_op(op_id)
    assert op is not None
    logger.info(
        "Op paid",
        extra={
            "guild_id": guild_id,
            "op_id": op_id,
            "actor_id": actor_id,
            "entries": len(adjustments),
        },
    )
    return op, reports, adjustments


def _payout_reason(op: Op, report: MemberReport) -> str:
    parts = ", ".join(f"{label} {amount:+d}" for label, amount in report.items)
    reason = f"Op #{op.id} {op.name}: {parts}"
    limit = dkp_service.MAX_REASON_LENGTH
    return reason if len(reason) <= limit else reason[: limit - 1] + "…"


def _csv_cell(value: object) -> object:
    """Stop spreadsheet apps treating names like '=cmd()' as formulas."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def report_csv(op: Op, reports: list[MemberReport], names: dict[int, str]) -> str:
    """Attendance report as CSV text (opens in Excel or Google Sheets)."""
    import csv
    import io

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "op_id",
            "op_name",
            "user_id",
            "name",
            "minutes",
            "attended",
            "ready_checks",
            "trap_presses",
            "ignored_checks",
            "in_game",
            "dkp",
            "breakdown",
        ]
    )
    for r in reports:
        writer.writerow(
            [
                _csv_cell(v)
                for v in [
                    op.id,
                    op.name,
                    r.user_id,
                    names.get(r.user_id, str(r.user_id)),
                    r.minutes,
                    "yes" if r.attended else ("partial" if r.seconds else "no"),
                    r.ready_count,
                    r.trap_presses,
                    r.ignored,
                    "yes" if r.in_game else "no",
                    r.total,
                    "; ".join(f"{label} {amount:+d}" for label, amount in r.items),
                ]
            ]
        )
    return buf.getvalue()
