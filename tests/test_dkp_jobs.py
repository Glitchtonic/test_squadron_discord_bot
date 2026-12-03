"""Tests for the weekly DKP jobs: decay, inactivity decay, allowance, chat bonus."""

from __future__ import annotations

import pytest
import pytest_asyncio

from services import dkp_jobs, dkp_pools, dkp_service
from services.db.metrics_db import MetricsDatabase
from services.dkp_jobs import WEEK_SECONDS, Activity
from services.ops_rules import OpsRules

GUILD = 321
BOT = 1
NOW = 10_000_000
DAY = 86_400


def _rules(**changes: object) -> OpsRules:
    return OpsRules.from_dict(changes)


@pytest_asyncio.fixture()
async def metrics_db(tmp_path):
    orig_path, orig_init = MetricsDatabase._db_path, MetricsDatabase._initialized
    MetricsDatabase._initialized = False
    MetricsDatabase._db_path = None
    await MetricsDatabase.initialize(str(tmp_path / "metrics.db"))
    yield
    MetricsDatabase._db_path = orig_path
    MetricsDatabase._initialized = orig_init


# ---------------------------------------------------------------------------
# Pure maths
# ---------------------------------------------------------------------------


def test_decay_takes_percent_rounded_down() -> None:
    rules = _rules(decay_on=True, decay_pct=10)
    entries = dkp_jobs.compute_decay({1: 100, 2: 9, 3: 0}, rules, {1: NOW, 2: NOW}, NOW)
    assert [(e.user_id, e.amount) for e in entries] == [(1, -10)]
    assert entries[0].reason == "Weekly decay 10%"


def test_inactivity_adds_to_decay_and_caps_at_100() -> None:
    rules = _rules(
        decay_on=True, decay_pct=10, inactive_on=True, inactive_pct=25, inactive_days=30
    )
    last = {1: NOW - 5 * DAY, 2: NOW - 31 * DAY}  # 3 never earned
    entries = dkp_jobs.compute_decay({1: 100, 2: 100, 3: 100}, rules, last, NOW)
    assert [(e.user_id, e.amount) for e in entries] == [(1, -10), (2, -35), (3, -35)]
    assert "inactive 30d" in entries[1].reason

    harsh = _rules(decay_on=True, decay_pct=90, inactive_on=True, inactive_pct=90)
    assert dkp_jobs.compute_decay({1: 50}, harsh, {}, NOW)[0].amount == -50


def test_inactivity_alone_spares_active_members() -> None:
    rules = _rules(inactive_on=True, inactive_pct=50, inactive_days=14)
    entries = dkp_jobs.compute_decay(
        {1: 100, 2: 100}, rules, {1: NOW - DAY, 2: NOW - 15 * DAY}, NOW
    )
    assert [(e.user_id, e.amount) for e in entries] == [(2, -50)]


def test_allowance_needs_minutes_and_respects_group() -> None:
    rules = _rules(
        allowance_on=True,
        allowance_amount=10,
        allowance_minutes=60,
        chat_on=True,
        chat_amount=5,
        chat_slots=3,
    )
    activity = {
        1: Activity(voice_game_seconds=3600, chat_slots=3),
        2: Activity(voice_game_seconds=3599, chat_slots=4),
        3: Activity(voice_game_seconds=7200),
        4: Activity(voice_game_seconds=10),
    }
    entries = dkp_jobs.compute_allowance(activity, rules, eligible=None)
    assert [(e.user_id, e.amount) for e in entries] == [(1, 15), (2, 5), (3, 10)]

    only_group = dkp_jobs.compute_allowance(activity, rules, eligible={2, 3})
    assert [e.user_id for e in only_group] == [2, 3]


def test_overlap_counts_time_in_both() -> None:
    voice = [(0, 100), (200, 300)]
    game = [(50, 250)]
    assert dkp_jobs._overlap_seconds(voice, game, 0, 1000) == 100
    assert dkp_jobs._overlap_seconds(voice, [], 0, 1000) == 0
    assert dkp_jobs._overlap_seconds(voice, game, 60, 220) == 60


# ---------------------------------------------------------------------------
# Metrics reads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gather_activity_reads_voice_game_and_chat(metrics_db) -> None:
    since, until = NOW - WEEK_SECONDS, NOW
    async with MetricsDatabase.get_connection() as db:
        await db.executemany(
            "INSERT INTO voice_sessions (guild_id, user_id, channel_id, joined_at, left_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (GUILD, 1, 9, since + 100, since + 100 + 7200),
                (GUILD, 2, 9, since + 100, since + 100 + 7200),
                (GUILD + 1, 1, 9, since, until),
            ],
        )
        await db.executemany(
            "INSERT INTO game_sessions (guild_id, user_id, game_name, started_at, ended_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (GUILD, 1, "star citizen", since + 100 + 1800, None),
                (GUILD, 2, "Elite Dangerous", since, until),
            ],
        )
        await db.executemany(
            "INSERT INTO message_counts (guild_id, user_id, hour_bucket, bucket_seconds, "
            "message_count) VALUES (?, ?, ?, ?, ?)",
            [
                (GUILD, 1, since + 2000, 180, 3),  # while playing
                (GUILD, 1, since + 50, 180, 1),  # before playing
                (GUILD, 2, since + 2000, 180, 2),  # wrong game
            ],
        )
        await db.commit()

    activity = await dkp_jobs.gather_activity(GUILD, since, until, "Star Citizen")

    assert set(activity) == {1}
    assert activity[1].voice_game_minutes == 90
    assert activity[1].chat_slots == 1


@pytest.mark.asyncio
async def test_gather_activity_without_metrics_is_empty() -> None:
    orig = MetricsDatabase._db_path
    MetricsDatabase._db_path = None
    try:
        assert await dkp_jobs.gather_activity(GUILD, 0, NOW, "Star Citizen") == {}
    finally:
        MetricsDatabase._db_path = orig


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_first_sight_starts_clock_without_charging(temp_db) -> None:
    await dkp_service.adjust_points(GUILD, 5, 100, "seed", BOT)
    rules = _rules(decay_on=True, decay_pct=10)

    first = await dkp_jobs.run_pool_jobs(GUILD, 0, rules, BOT, now=NOW)
    assert first.started == ["decay"] and first.ran == []
    assert await dkp_service.get_balance(GUILD, 5) == 100

    early = await dkp_jobs.run_pool_jobs(GUILD, 0, rules, BOT, now=NOW + DAY)
    assert early.ran == []

    due = await dkp_jobs.run_pool_jobs(GUILD, 0, rules, BOT, now=NOW + WEEK_SECONDS)
    assert due.ran == ["decay"]
    assert await dkp_service.get_balance(GUILD, 5) == 90
    assert (await dkp_jobs.last_runs(GUILD, 0))["decay"] == NOW + WEEK_SECONDS

    again = await dkp_jobs.run_pool_jobs(GUILD, 0, rules, BOT, now=NOW + WEEK_SECONDS)
    assert again.ran == []
    assert await dkp_service.get_balance(GUILD, 5) == 90


@pytest.mark.asyncio
async def test_jobs_are_per_pool_and_force_runs_now(temp_db) -> None:
    pool = await dkp_pools.create_pool(GUILD, "Ironclad", BOT)
    await dkp_service.adjust_points(GUILD, 5, 100, "main", BOT)
    await dkp_service.adjust_points(GUILD, 5, 100, "pool", BOT, pool_id=pool.id)
    rules = _rules(decay_on=True, decay_pct=50)

    result = await dkp_jobs.run_pool_jobs(
        GUILD, pool.id, rules, BOT, now=NOW, force=True
    )

    assert result.ran == ["decay"]
    assert [a.amount for a in result.decay] == [-50]
    assert await dkp_service.get_balance(GUILD, 5, pool_id=pool.id) == 50
    assert await dkp_service.get_balance(GUILD, 5) == 100
    assert await dkp_jobs.last_runs(GUILD, 0) == {}


@pytest.mark.asyncio
async def test_disabled_jobs_do_nothing(temp_db) -> None:
    result = await dkp_jobs.run_pool_jobs(
        GUILD, 0, OpsRules(), BOT, now=NOW, force=True
    )
    assert result.ran == [] and result.started == []


@pytest.mark.asyncio
async def test_allowance_pays_eligible_members_with_cap(temp_db, metrics_db) -> None:
    rules = _rules(
        allowance_on=True,
        allowance_amount=10,
        allowance_minutes=60,
        cap_on=True,
        cap_amount=105,
    )
    await dkp_service.adjust_points(GUILD, 2, 100, "seed", BOT)
    since = NOW
    later = NOW + WEEK_SECONDS
    async with MetricsDatabase.get_connection() as db:
        for user in (1, 2, 3):
            await db.execute(
                "INSERT INTO voice_sessions (guild_id, user_id, channel_id, joined_at, "
                "left_at) VALUES (?, ?, 9, ?, ?)",
                (GUILD, user, since + 10, since + 10 + 3 * 3600),
            )
            await db.execute(
                "INSERT INTO game_sessions (guild_id, user_id, game_name, started_at, "
                "ended_at) VALUES (?, ?, 'Star Citizen', ?, ?)",
                (GUILD, user, since + 10, since + 10 + 3 * 3600),
            )
        await db.commit()

    await dkp_jobs.run_pool_jobs(GUILD, 0, rules, BOT, now=since)  # start clock
    result = await dkp_jobs.run_pool_jobs(
        GUILD, 0, rules, BOT, now=later, eligible={1, 2}
    )

    assert result.ran == ["allowance"]
    assert {a.user_id: a.amount for a in result.allowance} == {1: 10, 2: 5}
    assert await dkp_service.get_balance(GUILD, 3) == 0
    history = await dkp_service.get_history(GUILD, 1)
    assert history[0].reason.startswith("Weekly allowance: 180 min")
    assert history[0].actor_id == BOT


@pytest.mark.asyncio
async def test_failed_run_releases_claim(temp_db, monkeypatch) -> None:
    await dkp_service.adjust_points(GUILD, 5, 100, "seed", BOT)
    rules = _rules(decay_on=True)

    async def boom(*_a: object, **_k: object) -> list[object]:
        raise RuntimeError("db down")

    monkeypatch.setattr(dkp_service, "apply_entries", boom)
    with pytest.raises(RuntimeError):
        await dkp_jobs.run_pool_jobs(GUILD, 0, rules, BOT, now=NOW, force=True)
    assert await dkp_jobs.last_runs(GUILD, 0) == {}
