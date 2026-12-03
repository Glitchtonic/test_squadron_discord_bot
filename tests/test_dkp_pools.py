"""Tests for DKP pools: pool records, per-pool balances and rules, migration."""

from __future__ import annotations

import aiosqlite
import pytest

from services import dkp_pools, dkp_service, ops_rules, ops_service
from services.db.database import Database
from services.dkp_service import DkpError
from services.ops_rules import OpsRules

GUILD = 777
OFFICER = 900


@pytest.mark.asyncio
async def test_main_pool_always_listed_first(temp_db) -> None:
    await dkp_pools.create_pool(GUILD, "Zeta", OFFICER)
    await dkp_pools.create_pool(GUILD, "alpha", OFFICER)

    pools = await dkp_pools.list_pools(GUILD)

    assert [p.name for p in pools] == ["Main", "alpha", "Zeta"]
    assert pools[0].id == dkp_service.MAIN_POOL_ID
    assert all(p.id > 0 for p in pools[1:])


@pytest.mark.asyncio
async def test_pool_names_are_unique_and_main_is_reserved(temp_db) -> None:
    await dkp_pools.create_pool(GUILD, "Ironclad", OFFICER)

    with pytest.raises(DkpError, match="already exists"):
        await dkp_pools.create_pool(GUILD, "ironclad", OFFICER)
    with pytest.raises(DkpError, match="built-in"):
        await dkp_pools.create_pool(GUILD, " main ", OFFICER)
    with pytest.raises(DkpError, match="name"):
        await dkp_pools.create_pool(GUILD, "   ", OFFICER)
    # Another guild may reuse the name
    other = await dkp_pools.create_pool(GUILD + 1, "Ironclad", OFFICER)
    assert other.guild_id == GUILD + 1


@pytest.mark.asyncio
async def test_find_pool_by_name_and_default(temp_db) -> None:
    created = await dkp_pools.create_pool(
        GUILD, "Ironclad  Fleet", OFFICER, member_role_id=5, officer_role_id=6
    )

    assert (await dkp_pools.find_pool(GUILD, None)).is_main
    assert (await dkp_pools.find_pool(GUILD, "MAIN")).is_main
    found = await dkp_pools.find_pool(GUILD, "ironclad fleet")
    assert found == created
    assert found.name == "Ironclad Fleet"
    with pytest.raises(DkpError, match="no DKP pool"):
        await dkp_pools.find_pool(GUILD, "Nope")


@pytest.mark.asyncio
async def test_update_and_archive_pool(temp_db) -> None:
    pool = await dkp_pools.create_pool(GUILD, "Ironclad", OFFICER, officer_role_id=6)

    updated = await dkp_pools.update_pool(
        GUILD, pool.id, OFFICER, name="Ironclad Navy", member_role_id=8
    )
    assert updated.name == "Ironclad Navy"
    assert updated.member_role_id == 8
    assert updated.officer_role_id == 6  # left out = kept

    cleared = await dkp_pools.update_pool(GUILD, pool.id, OFFICER, officer_role_id=None)
    assert cleared.officer_role_id is None

    await dkp_pools.update_pool(GUILD, pool.id, OFFICER, active=False)
    assert [p.name for p in await dkp_pools.list_pools(GUILD)] == ["Main"]
    with pytest.raises(DkpError):
        await dkp_pools.find_pool(GUILD, "Ironclad Navy")
    names = await dkp_pools.pool_names(GUILD)
    assert names[pool.id] == "Ironclad Navy"

    with pytest.raises(DkpError, match="can't be changed"):
        await dkp_pools.update_pool(GUILD, 0, OFFICER, name="X")


@pytest.mark.asyncio
async def test_balances_are_separate_per_pool(temp_db) -> None:
    pool = await dkp_pools.create_pool(GUILD, "Ironclad", OFFICER)

    await dkp_service.adjust_points(GUILD, 1, 50, "main", OFFICER)
    await dkp_service.adjust_points(GUILD, 1, 20, "fleet", OFFICER, pool_id=pool.id)
    await dkp_service.adjust_points(GUILD, 2, 30, "fleet", OFFICER, pool_id=pool.id)

    assert await dkp_service.get_balance(GUILD, 1) == 50
    assert await dkp_service.get_balance(GUILD, 1, pool_id=pool.id) == 20
    assert await dkp_service.get_balances(GUILD, 1) == {0: 50, pool.id: 20}
    assert await dkp_service.get_rank(GUILD, 1, pool_id=pool.id) == 2
    board = await dkp_service.get_leaderboard(GUILD, pool_id=pool.id)
    assert [(e.user_id, e.balance) for e in board] == [(2, 30), (1, 20)]
    assert [e.user_id for e in await dkp_service.get_leaderboard(GUILD)] == [1]

    # Can't spend another pool's points
    with pytest.raises(dkp_service.InsufficientPointsError):
        await dkp_service.adjust_points(GUILD, 1, -30, "x", OFFICER, pool_id=pool.id)

    history = await dkp_service.get_history(GUILD, 1)
    assert {e.pool_id for e in history} == {0, pool.id}
    only_pool = await dkp_service.get_history(GUILD, 1, pool_id=pool.id)
    assert [e.reason for e in only_pool] == ["fleet"]


@pytest.mark.asyncio
async def test_undo_reverses_in_the_original_pool(temp_db) -> None:
    pool = await dkp_pools.create_pool(GUILD, "Ironclad", OFFICER)
    await dkp_service.adjust_points(GUILD, 1, 50, "main", OFFICER)
    entry = await dkp_service.adjust_points(
        GUILD, 1, 20, "fleet", OFFICER, pool_id=pool.id
    )

    original, result = await dkp_service.undo_transaction(
        GUILD, entry.transaction_id, OFFICER
    )

    assert original.pool_id == pool.id
    assert result.balance_after == 0
    assert await dkp_service.get_balance(GUILD, 1) == 50
    fetched = await dkp_service.get_transaction(GUILD, entry.transaction_id)
    assert fetched is not None and fetched.pool_id == pool.id
    assert await dkp_service.get_transaction(GUILD + 1, entry.transaction_id) is None


@pytest.mark.asyncio
async def test_last_earned_ignores_penalties_and_undos(temp_db) -> None:
    await dkp_service.adjust_points(GUILD, 1, 10, "a", OFFICER)
    penalty = await dkp_service.adjust_points(GUILD, 1, -5, "b", OFFICER)
    # Undoing a penalty is a positive entry, but it isn't "earning"
    await dkp_service.undo_transaction(GUILD, penalty.transaction_id, OFFICER)
    await dkp_service.adjust_points(GUILD, 2, 10, "c", OFFICER)
    await dkp_service.adjust_points(GUILD, 2, -10, "d", OFFICER)
    fine = await dkp_service.adjust_points(
        GUILD, 3, -5, "fine", OFFICER, allow_negative=True
    )
    await dkp_service.undo_transaction(GUILD, fine.transaction_id, OFFICER)

    earned = await dkp_service.get_last_earned(GUILD, 0)

    assert set(earned) == {1, 2}
    history = await dkp_service.get_history(GUILD, 1)
    award = next(e for e in history if e.reason == "a")
    assert earned[1] == award.created_at


@pytest.mark.asyncio
async def test_rules_are_stored_per_pool(temp_db) -> None:
    pool = await dkp_pools.create_pool(GUILD, "Ironclad", OFFICER)
    custom = ops_rules.apply_change(OpsRules(), "decay", True, 20)

    await ops_rules.save_rules(GUILD, custom, OFFICER, pool.id)

    assert (await ops_rules.get_rules(GUILD, pool.id)).decay_pct == 20
    assert (await ops_rules.get_rules(GUILD, pool.id)).decay_on is True
    assert (await ops_rules.get_rules(GUILD)).decay_on is False
    assert ops_rules.rules_key(0) == "dkp.rules"
    assert ops_rules.rules_key(pool.id) == f"dkp.rules.{pool.id}"


def test_percent_modifiers_cap_at_100() -> None:
    with pytest.raises(ValueError, match="between 0 and 100"):
        ops_rules.apply_change(OpsRules(), "decay", True, 101)
    weekly = [m.key for m in ops_rules.MODIFIERS if m.weekly]
    assert weekly == ["decay", "inactive", "allowance", "chat"]


@pytest.mark.asyncio
async def test_op_pays_into_its_pool(temp_db) -> None:
    pool = await dkp_pools.create_pool(GUILD, "Ironclad", OFFICER)
    op = await ops_service.start_op(
        guild_id=GUILD,
        name="Escort",
        channel_ids=[10],
        leader_id=1,
        actor_id=OFFICER,
        rules=OpsRules(),
        present=[(1, 10)],
        in_game=[],
        now=1_000_000,
        pool_id=pool.id,
    )
    assert op.pool_id == pool.id
    await ops_service.end_op(op.id, GUILD, now=op.started_at + 3600)

    await ops_service.confirm_payout(op.id, GUILD, OFFICER)

    assert await dkp_service.get_balance(GUILD, 1) == 0
    assert await dkp_service.get_balance(GUILD, 1, pool_id=pool.id) > 0


@pytest.mark.asyncio
async def test_old_balances_migrate_into_main_pool(tmp_path) -> None:
    db_file = tmp_path / "old.db"
    async with aiosqlite.connect(db_file) as db:
        await db.execute(
            """
            CREATE TABLE dkp_balances (
                guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                balance INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                PRIMARY KEY (guild_id, user_id)
            )
            """
        )
        await db.execute(
            "INSERT INTO dkp_balances (guild_id, user_id, balance) VALUES (?, ?, ?)",
            (GUILD, 1, 42),
        )
        await db.commit()

    orig_path, orig_init = Database._db_path, Database._initialized
    Database._initialized = False
    Database._db_path = None  # type: ignore[assignment]
    try:
        await Database.initialize(str(db_file))
        assert await dkp_service.get_balance(GUILD, 1) == 42
        pool = await dkp_pools.create_pool(GUILD, "Ironclad", OFFICER)
        await dkp_service.adjust_points(GUILD, 1, 5, "x", OFFICER, pool_id=pool.id)
        assert await dkp_service.get_balances(GUILD, 1) == {0: 42, pool.id: 5}
    finally:
        Database._db_path = orig_path
        Database._initialized = orig_init
