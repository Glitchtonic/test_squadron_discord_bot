"""Tests for pool-aware /dkp and /op commands and the weekly job scheduler."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import discord
import pytest

from cogs.dkp.commands import DkpCog, DkpCommands
from cogs.ops.commands import OpsCog
from helpers.permissions_helper import PermissionLevel
from services import dkp_jobs, dkp_pools, dkp_service, ops_rules
from services.ops_rules import OpsRules
from tests.test_helpers import FakeInteraction

GUILD = 123  # FakeInteraction's guild id
OFFICER_ROLE = 4242


def _member(user_id: int, *roles: int) -> Any:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = False
    member.display_name = f"M{user_id}"
    member.mention = f"<@{user_id}>"
    member.roles = [SimpleNamespace(id=r) for r in roles]
    return member


def _interaction(user: Any) -> FakeInteraction:
    ix = FakeInteraction(user)
    ix.guild = SimpleNamespace(id=GUILD, name="TestGuild")
    return ix


def _set_level(monkeypatch: pytest.MonkeyPatch, level: PermissionLevel) -> None:
    async def fake_level(*_a: Any, **_k: Any) -> PermissionLevel:
        return level

    for target in (
        "helpers.decorators.get_permission_level",
        "cogs.dkp.commands.get_permission_level",
        "cogs.dkp.access.get_permission_level",
        "cogs.ops.commands.get_permission_level",
    ):
        monkeypatch.setattr(target, fake_level)


def _last(ix: FakeInteraction) -> dict[str, Any]:
    return ix.response._messages[-1]  # type: ignore[no-any-return]


@pytest.fixture
def group(mock_bot: Any) -> DkpCommands:
    return DkpCommands(mock_bot)


async def _pool() -> dkp_pools.Pool:
    return await dkp_pools.create_pool(
        GUILD, "Ironclad", 1, officer_role_id=OFFICER_ROLE
    )


@pytest.mark.asyncio
async def test_pool_create_copies_main_rules(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    _set_level(monkeypatch, PermissionLevel.DISCORD_MANAGER)
    await ops_rules.save_rules(GUILD, OpsRules(ready_amount=9), 1)
    ix = _interaction(_member(1))
    role = SimpleNamespace(id=OFFICER_ROLE)

    await group.pool_create.callback(group, ix, "Ironclad", "", None, role, None)  # type: ignore[arg-type]

    assert "Created the **Ironclad** pool" in _last(ix)["content"]
    pool = await dkp_pools.find_pool(GUILD, "ironclad")
    assert pool.officer_role_id == OFFICER_ROLE
    assert (await ops_rules.get_rules(GUILD, pool.id)).ready_amount == 9


@pytest.mark.asyncio
async def test_pool_create_needs_manager(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(_member(1))

    await group.pool_create.callback(group, ix, "Ironclad", "", None, None, None)  # type: ignore[arg-type]

    assert len(await dkp_pools.list_pools(GUILD)) == 1


@pytest.mark.asyncio
async def test_officer_awards_in_own_pool_only(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    _set_level(monkeypatch, PermissionLevel.USER)
    pool = await _pool()
    officer = _member(50, OFFICER_ROLE)

    ix = _interaction(officer)
    await group.award.callback(group, ix, _member(7), 25, "Escort", "Ironclad")  # type: ignore[arg-type]
    assert "Ironclad pool" in _last(ix)["embed"].title
    assert await dkp_service.get_balance(GUILD, 7, pool_id=pool.id) == 25

    ix = _interaction(officer)
    await group.award.callback(group, ix, _member(7), 25, "Escort", None)  # type: ignore[arg-type]
    assert "permission" in _last(ix)["content"]
    assert await dkp_service.get_balance(GUILD, 7) == 0

    ix = _interaction(_member(51))
    await group.subtract.callback(group, ix, _member(7), 5, "x", "Ironclad")  # type: ignore[arg-type]
    assert "permission" in _last(ix)["content"]


@pytest.mark.asyncio
async def test_unknown_pool_is_an_error(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction(_member(1))

    await group.award.callback(group, ix, _member(7), 5, "x", "Nope")  # type: ignore[arg-type]

    assert "no DKP pool called 'Nope'" in _last(ix)["content"]


@pytest.mark.asyncio
async def test_officer_can_undo_own_pool_entry(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    _set_level(monkeypatch, PermissionLevel.USER)
    pool = await _pool()
    entry = await dkp_service.adjust_points(GUILD, 7, 10, "x", 1, pool_id=pool.id)
    main_entry = await dkp_service.adjust_points(GUILD, 7, 10, "x", 1)
    officer = _member(50, OFFICER_ROLE)

    ix = _interaction(officer)
    await group.undo.callback(group, ix, main_entry.transaction_id)  # type: ignore[arg-type]
    assert "permission" in _last(ix)["content"]

    ix = _interaction(officer)
    await group.undo.callback(group, ix, entry.transaction_id)  # type: ignore[arg-type]
    assert "Undid entry" in _last(ix)["embed"].title
    assert await dkp_service.get_balance(GUILD, 7, pool_id=pool.id) == 0


@pytest.mark.asyncio
async def test_balance_lists_every_pool_with_points(
    temp_db, group: DkpCommands
) -> None:
    pool = await _pool()
    await dkp_pools.create_pool(GUILD, "Empty", 1)
    await dkp_service.adjust_points(GUILD, 7, 40, "x", 1)
    await dkp_service.adjust_points(GUILD, 7, 15, "x", 1, pool_id=pool.id)
    ix = _interaction(_member(7))

    await group.balance.callback(group, ix, None, None)  # type: ignore[arg-type]

    text = _last(ix)["content"]
    assert "**Main**: 40" in text
    assert "**Ironclad**: 15" in text
    assert "Empty" not in text

    ix = _interaction(_member(7))
    await group.balance.callback(group, ix, None, "Ironclad")  # type: ignore[arg-type]
    assert "**15** DKP (rank #1) · Ironclad pool" in _last(ix)["content"]


@pytest.mark.asyncio
async def test_leaderboard_and_history_by_pool(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    _set_level(monkeypatch, PermissionLevel.USER)
    pool = await _pool()
    await dkp_service.adjust_points(GUILD, 7, 15, "fleet op", 1, pool_id=pool.id)
    await dkp_service.adjust_points(GUILD, 7, 3, "main op", 1)

    ix = _interaction(_member(7))
    await group.leaderboard.callback(group, ix, "Ironclad")  # type: ignore[arg-type]
    assert "Ironclad pool" in _last(ix)["embed"].title
    assert "**15**" in _last(ix)["embed"].description

    ix = _interaction(_member(7))
    await group.history.callback(group, ix, None, None)  # type: ignore[arg-type]
    description = _last(ix)["embed"].description
    assert "[Ironclad] fleet op" in description
    assert "[Main] main op" in description


@pytest.mark.asyncio
async def test_rules_shows_weekly_section(temp_db, group: DkpCommands) -> None:
    pool = await _pool()
    await ops_rules.save_rules(GUILD, OpsRules(decay_on=True), 1, pool.id)
    ix = _interaction(_member(7))

    await group.rules.callback(group, ix, "Ironclad")  # type: ignore[arg-type]

    embed = _last(ix)["embed"]
    assert "Ironclad pool" in embed.title
    assert "**Weekly**" in embed.description
    assert "✅ **Weekly decay**" in embed.description
    assert "⬜ **Weekly activity allowance**" in embed.description


@pytest.mark.asyncio
async def test_schedule_run_now_applies_decay(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    _set_level(monkeypatch, PermissionLevel.DISCORD_MANAGER)
    await ops_rules.save_rules(GUILD, OpsRules(decay_on=True, decay_pct=10), 1)
    await dkp_service.adjust_points(GUILD, 7, 100, "x", 1)
    guild = MagicMock()
    ix = _interaction(_member(1))
    ix.guild = SimpleNamespace(id=GUILD, name="TestGuild", get_role=guild.get_role)

    await group.schedule.callback(group, ix, None, True)  # type: ignore[arg-type]

    embed = _last(ix)["embed"]
    assert "decay changed 1 balance(s) (-10)" in embed.description
    assert "last <t:" in embed.description
    assert await dkp_service.get_balance(GUILD, 7) == 90


@pytest.mark.asyncio
async def test_schedule_run_now_needs_access(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    await ops_rules.save_rules(GUILD, OpsRules(decay_on=True), 1)
    await dkp_service.adjust_points(GUILD, 7, 100, "x", 1)
    ix = _interaction(_member(1))

    await group.schedule.callback(group, ix, None, True)  # type: ignore[arg-type]

    assert "permission" in _last(ix)["content"]
    assert await dkp_service.get_balance(GUILD, 7) == 100


@pytest.mark.asyncio
async def test_scheduler_starts_clocks_for_enabled_pools(temp_db) -> None:
    pool = await _pool()
    await ops_rules.save_rules(GUILD, OpsRules(allowance_on=True), 1, pool.id)
    bot = MagicMock()
    bot.user = SimpleNamespace(id=999)
    bot.guilds = [SimpleNamespace(id=GUILD, get_role=lambda _rid: None)]
    cog = DkpCog(bot)

    await cog.run_due_jobs(now=5_000)

    assert await dkp_jobs.last_runs(GUILD, pool.id) == {"allowance": 5_000}
    assert await dkp_jobs.last_runs(GUILD, 0) == {}


@pytest.mark.asyncio
async def test_op_rule_by_pool_officer(
    temp_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_level(monkeypatch, PermissionLevel.USER)
    pool = await _pool()
    bot = MagicMock()
    cog = OpsCog(bot)
    officer = _member(50, OFFICER_ROLE)
    choice = SimpleNamespace(name="Weekly decay", value="decay")

    ix = _interaction(officer)
    await cog.group.rule.callback(cog.group, ix, choice, True, 15, "Ironclad")  # type: ignore[arg-type]
    assert "Updated" in _last(ix)["content"]
    rules = await ops_rules.get_rules(GUILD, pool.id)
    assert rules.decay_on and rules.decay_pct == 15

    ix = _interaction(officer)
    await cog.group.rule.callback(cog.group, ix, choice, True, 15, None)  # type: ignore[arg-type]
    assert "Only Discord managers" in _last(ix)["content"]
    assert not (await ops_rules.get_rules(GUILD)).decay_on
