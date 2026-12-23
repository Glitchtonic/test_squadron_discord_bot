"""Weekly DKP jobs per pool: decay, inactivity decay and the activity allowance.

Each job runs at most once a week per pool. The first time a job is seen
switched on, its clock starts without paying or charging anything, so
turning decay on never takes points immediately. Switching a job off clears
its clock, so the same holds when it is switched back on later.

Activity comes from the metrics database (voice sessions, game sessions and
message counts in 3-minute buckets, never message content). If metrics are
off, the allowance and chat bonus pay nothing.

AI Notes:
    A run is claimed (``dkp_pool_jobs.last_run_at`` moved forward with a
    compare-and-set) before any points move, so two schedulers can't pay
    the same week twice. If the ledger write fails, the claim is rolled back.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from services import dkp_service
from services.db.database import Database
from services.db.metrics_db import MetricsDatabase
from services.dkp_service import DkpAdjustment, DkpEntry
from services.ops_service import merged_seconds
from utils.logging import get_logger

if TYPE_CHECKING:
    from services.ops_rules import OpsRules

logger = get_logger(__name__)

WEEK_SECONDS = 7 * 24 * 3600
DAY_SECONDS = 24 * 3600
JOB_DECAY = "decay"
JOB_ALLOWANCE = "allowance"
JOBS = (JOB_DECAY, JOB_ALLOWANCE)


@dataclass(slots=True)
class Activity:
    """One member's tracked activity over a period."""

    voice_game_seconds: int = 0
    chat_slots: int = 0

    @property
    def voice_game_minutes(self) -> int:
        return self.voice_game_seconds // 60


@dataclass(slots=True)
class JobRun:
    """What one call to ``run_pool_jobs`` did."""

    decay: list[DkpAdjustment] = field(default_factory=list)
    allowance: list[DkpAdjustment] = field(default_factory=list)
    started: list[str] = field(default_factory=list)
    ran: list[str] = field(default_factory=list)


def job_enabled(rules: OpsRules, job: str) -> bool:
    if job == JOB_DECAY:
        return rules.decay_on or rules.inactive_on
    return rules.allowance_on or rules.chat_on


# ---------------------------------------------------------------------------
# Pure calculations
# ---------------------------------------------------------------------------


def compute_decay(
    balances: dict[int, int],
    rules: OpsRules,
    last_earned: dict[int, int],
    now: int,
) -> list[DkpEntry]:
    """Work out each member's weekly decay.

    Members who haven't earned anything for ``inactive_days`` lose the
    inactivity percentage on top of the normal decay. Amounts round down,
    so tiny balances may lose nothing.
    """
    cutoff = now - max(rules.inactive_days, 1) * DAY_SECONDS
    entries: list[DkpEntry] = []
    for user_id, balance in sorted(balances.items()):
        if balance <= 0:
            continue
        pct = 0
        parts: list[str] = []
        if rules.decay_on and rules.decay_pct > 0:
            pct += rules.decay_pct
            parts.append(f"decay {rules.decay_pct}%")
        if (
            rules.inactive_on
            and rules.inactive_pct > 0
            and last_earned.get(user_id, 0) < cutoff
        ):
            pct += rules.inactive_pct
            parts.append(f"inactive {rules.inactive_days}d +{rules.inactive_pct}%")
        pct = min(pct, 100)
        amount = balance * pct // 100
        if amount <= 0:
            continue
        entries.append(DkpEntry(user_id, -amount, "Weekly " + ", ".join(parts)))
    return entries


def compute_allowance(
    activity: dict[int, Activity],
    rules: OpsRules,
    eligible: set[int] | None,
) -> list[DkpEntry]:
    """Work out each member's weekly allowance and chat bonus.

    Args:
        activity: Tracked activity per member for the week.
        eligible: Members of the pool's group, or None when anyone counts.
    """
    entries: list[DkpEntry] = []
    for user_id, act in sorted(activity.items()):
        if eligible is not None and user_id not in eligible:
            continue
        amount = 0
        parts: list[str] = []
        if (
            rules.allowance_on
            and act.voice_game_minutes >= rules.allowance_minutes
            and rules.allowance_amount > 0
        ):
            amount += rules.allowance_amount
            parts.append(f"{act.voice_game_minutes} min in voice in game")
        if (
            rules.chat_on
            and act.chat_slots >= rules.chat_slots
            and rules.chat_amount > 0
        ):
            amount += rules.chat_amount
            parts.append(f"chat in {act.chat_slots} slots in game")
        if amount:
            entries.append(
                DkpEntry(user_id, amount, "Weekly allowance: " + ", ".join(parts))
            )
    return entries


def _overlap_seconds(
    a: list[tuple[int, int]], b: list[tuple[int, int]], start: int, end: int
) -> int:
    """Seconds inside [start, end] covered by both interval sets."""
    if not a or not b:
        return 0
    covered_a = merged_seconds(list(a), start, end)
    covered_b = merged_seconds(list(b), start, end)
    covered_any = merged_seconds([*a, *b], start, end)
    return max(0, covered_a + covered_b - covered_any)


# ---------------------------------------------------------------------------
# Activity from the metrics database
# ---------------------------------------------------------------------------


async def gather_activity(
    guild_id: int, since: int, until: int, game_name: str
) -> dict[int, Activity]:
    """Read voice, game and chat activity for ``[since, until)`` from metrics.

    AI Notes:
        "In game" means Discord showed the member playing ``game_name``
        (case-insensitive). A chat slot counts when the member posted in a
        message bucket that overlaps one of those game sessions.
    """
    if not MetricsDatabase._db_path:
        return {}
    voice: dict[int, list[tuple[int, int]]] = {}
    game: dict[int, list[tuple[int, int]]] = {}
    chat: dict[int, list[tuple[int, int]]] = {}
    async with MetricsDatabase.get_connection() as db:
        cursor = await db.execute(
            """
            SELECT user_id, joined_at, COALESCE(left_at, ?) FROM voice_sessions
            WHERE guild_id = ? AND joined_at < ? AND (left_at IS NULL OR left_at > ?)
            """,
            (until, guild_id, until, since),
        )
        for user_id, start, end in await cursor.fetchall():
            voice.setdefault(int(user_id), []).append((int(start), int(end)))
        cursor = await db.execute(
            """
            SELECT user_id, started_at, COALESCE(ended_at, ?) FROM game_sessions
            WHERE guild_id = ? AND game_name = ? COLLATE NOCASE
              AND started_at < ? AND (ended_at IS NULL OR ended_at > ?)
            """,
            (until, guild_id, game_name, until, since),
        )
        for user_id, start, end in await cursor.fetchall():
            game.setdefault(int(user_id), []).append((int(start), int(end)))
        cursor = await db.execute(
            """
            SELECT user_id, hour_bucket, bucket_seconds FROM message_counts
            WHERE guild_id = ? AND hour_bucket >= ? AND hour_bucket < ?
              AND message_count > 0
            """,
            (guild_id, since, until),
        )
        for user_id, bucket, size in await cursor.fetchall():
            chat.setdefault(int(user_id), []).append(
                (int(bucket), int(bucket) + int(size or 0))
            )

    result: dict[int, Activity] = {}
    for user_id, sessions in game.items():
        act = Activity()
        act.voice_game_seconds = _overlap_seconds(
            voice.get(user_id, []), sessions, since, until
        )
        act.chat_slots = sum(
            1
            for a, b in chat.get(user_id, [])
            if any(a < g_end and b > g_start for g_start, g_end in sessions)
        )
        if act.voice_game_seconds or act.chat_slots:
            result[user_id] = act
    return result


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------


async def last_runs(guild_id: int, pool_id: int) -> dict[str, int]:
    """When each job last ran for a pool (missing = never started)."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT job, last_run_at FROM dkp_pool_jobs WHERE guild_id = ? AND pool_id = ?",
            (guild_id, pool_id),
        )
        rows = await cursor.fetchall()
    return {str(r[0]): int(r[1]) for r in rows}


async def _claim(
    guild_id: int, pool_id: int, job: str, previous: int | None, now: int
) -> bool:
    """Move a job's clock from ``previous`` to ``now``; False if someone else did."""
    async with Database.get_connection() as db:
        if previous is None:
            cursor = await db.execute(
                """
                INSERT OR IGNORE INTO dkp_pool_jobs (guild_id, pool_id, job, last_run_at)
                VALUES (?, ?, ?, ?)
                """,
                (guild_id, pool_id, job, now),
            )
        else:
            cursor = await db.execute(
                """
                UPDATE dkp_pool_jobs SET last_run_at = ?
                WHERE guild_id = ? AND pool_id = ? AND job = ? AND last_run_at = ?
                """,
                (now, guild_id, pool_id, job, previous),
            )
        await db.commit()
        return bool(cursor.rowcount == 1)


async def clear_clock(guild_id: int, pool_id: int, job: str) -> None:
    """Forget when a job last ran, so it starts a fresh week when next on."""
    async with Database.get_connection() as db:
        await db.execute(
            "DELETE FROM dkp_pool_jobs WHERE guild_id = ? AND pool_id = ? AND job = ?",
            (guild_id, pool_id, job),
        )
        await db.commit()


async def _unclaim(
    guild_id: int, pool_id: int, job: str, previous: int | None, now: int
) -> None:
    async with Database.get_connection() as db:
        if previous is None:
            await db.execute(
                "DELETE FROM dkp_pool_jobs WHERE guild_id = ? AND pool_id = ? "
                "AND job = ? AND last_run_at = ?",
                (guild_id, pool_id, job, now),
            )
        else:
            await db.execute(
                "UPDATE dkp_pool_jobs SET last_run_at = ? WHERE guild_id = ? "
                "AND pool_id = ? AND job = ? AND last_run_at = ?",
                (previous, guild_id, pool_id, job, now),
            )
        await db.commit()


async def run_pool_jobs(
    guild_id: int,
    pool_id: int,
    rules: OpsRules,
    actor_id: int,
    *,
    eligible: set[int] | None = None,
    now: int | None = None,
    force: bool = False,
) -> JobRun:
    """Run whichever of a pool's weekly jobs are switched on and due.

    Args:
        actor_id: Who the ledger shows as making the change (the bot).
        eligible: Members of the pool's group for the allowance, or None.
        force: Run enabled jobs now even if a week hasn't passed (and even
            on first sight). Used by the manual "run now" command.
    """
    current = now if now is not None else int(time.time())
    runs = await last_runs(guild_id, pool_id)
    result = JobRun()
    for job in JOBS:
        if not job_enabled(rules, job):
            if job in runs:
                await clear_clock(guild_id, pool_id, job)
            continue
        previous = runs.get(job)
        if previous is None and not force:
            if await _claim(guild_id, pool_id, job, None, current):
                result.started.append(job)
            continue
        if not force and previous is not None and current - previous < WEEK_SECONDS:
            continue
        if not await _claim(guild_id, pool_id, job, previous, current):
            continue
        try:
            if job == JOB_DECAY:
                result.decay = await _run_decay(
                    guild_id, pool_id, rules, actor_id, current
                )
            else:
                since = previous if previous is not None else current - WEEK_SECONDS
                result.allowance = await _run_allowance(
                    guild_id,
                    pool_id,
                    rules,
                    actor_id,
                    since=since,
                    until=current,
                    eligible=eligible,
                )
        except Exception:
            await _unclaim(guild_id, pool_id, job, previous, current)
            raise
        result.ran.append(job)
    if result.ran or result.started:
        logger.info(
            "DKP pool jobs ran",
            extra={
                "guild_id": guild_id,
                "pool_id": pool_id,
                "ran": result.ran,
                "started": result.started,
                "decayed": len(result.decay),
                "paid": len(result.allowance),
            },
        )
    return result


async def _run_decay(
    guild_id: int, pool_id: int, rules: OpsRules, actor_id: int, now: int
) -> list[DkpAdjustment]:
    balances = await dkp_service.get_pool_balances(guild_id, pool_id)
    last_earned = await dkp_service.get_last_earned(guild_id, pool_id)
    entries = compute_decay(balances, rules, last_earned, now)
    if not entries:
        return []
    return await dkp_service.apply_entries(guild_id, entries, actor_id, pool_id=pool_id)


async def _run_allowance(
    guild_id: int,
    pool_id: int,
    rules: OpsRules,
    actor_id: int,
    *,
    since: int,
    until: int,
    eligible: set[int] | None,
) -> list[DkpAdjustment]:
    activity = await gather_activity(guild_id, since, until, rules.game_name)
    entries = compute_allowance(activity, rules, eligible)
    if not entries:
        return []
    return await dkp_service.apply_entries(
        guild_id,
        entries,
        actor_id,
        pool_id=pool_id,
        balance_cap=rules.cap_amount if rules.cap_on else None,
    )
