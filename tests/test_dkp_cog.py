"""Tests for the /dkp slash command group."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import discord
import pytest

from cogs.dkp.commands import DkpCommands
from helpers.permissions_helper import PermissionLevel
from services import dkp_service
from tests.test_helpers import FakeInteraction

GUILD_ID = 123  # FakeInteraction's guild id


def _member(user_id: int, name: str = "Member", bot: bool = False) -> Any:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.display_name = name
    member.mention = f"<@{user_id}>"
    member.bot = bot
    return member


def _interaction(user_id: int = 99) -> FakeInteraction:
    ix = FakeInteraction(_member(user_id, "Officer"))  # type: ignore[arg-type]
    ix.guild = SimpleNamespace(id=GUILD_ID, name="TestGuild")
    return ix


def _set_level(monkeypatch: pytest.MonkeyPatch, level: PermissionLevel) -> None:
    async def fake_level(*_args: Any, **_kwargs: Any) -> PermissionLevel:
        return level

    monkeypatch.setattr("helpers.decorators.get_permission_level", fake_level)
    monkeypatch.setattr("cogs.dkp.commands.get_permission_level", fake_level)
    monkeypatch.setattr("cogs.dkp.access.get_permission_level", fake_level)


def _last(ix: FakeInteraction) -> dict[str, Any]:
    return ix.response._messages[-1]  # type: ignore[no-any-return]


@pytest.fixture
def group(mock_bot: Any) -> DkpCommands:
    return DkpCommands(mock_bot)


@pytest.mark.asyncio
async def test_award_posts_public_embed(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    """Moderators can award; the channel sees the change."""
    # Arrange
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction()
    target = _member(1, "Alice")

    # Act
    await group.award.callback(group, ix, target, 40, "Raid night")  # type: ignore[arg-type]

    # Assert
    msg = _last(ix)
    assert msg["ephemeral"] is False
    assert "+40" in msg["embed"].title
    assert msg["allowed_mentions"].users is False
    assert await dkp_service.get_balance(GUILD_ID, 1) == 40


@pytest.mark.asyncio
async def test_award_denied_for_regular_users(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    """Members below moderator can't award points."""
    _set_level(monkeypatch, PermissionLevel.STAFF)
    ix = _interaction()

    await group.award.callback(group, ix, _member(1), 40, "Raid")  # type: ignore[arg-type]

    assert _last(ix)["ephemeral"] is True
    assert await dkp_service.get_balance(GUILD_ID, 1) == 0


@pytest.mark.asyncio
async def test_award_rejects_bots(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    """Bots can't hold DKP."""
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    ix = _interaction()

    await group.award.callback(group, ix, _member(5, bot=True), 10, "x")  # type: ignore[arg-type]

    assert "Bots" in _last(ix)["content"]
    assert await dkp_service.get_balance(GUILD_ID, 5) == 0


@pytest.mark.asyncio
async def test_subtract_insufficient_is_ephemeral_error(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    """Subtracting more than the balance shows a private error."""
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    await dkp_service.adjust_points(GUILD_ID, 1, 5, "seed", 99)
    ix = _interaction()

    await group.subtract.callback(group, ix, _member(1), 10, "Loot")  # type: ignore[arg-type]

    msg = _last(ix)
    assert msg["ephemeral"] is True
    assert "only has 5" in msg["content"]
    assert await dkp_service.get_balance(GUILD_ID, 1) == 5


@pytest.mark.asyncio
async def test_award_voice_pays_humans_in_channel(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    """Everyone (except bots) in the voice channel gets the points."""
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    channel = SimpleNamespace(
        id=500,
        mention="#ops",
        members=[_member(1), _member(2), _member(3, bot=True)],
    )
    ix = _interaction()

    await group.award_voice.callback(group, ix, channel, 10, "Op attendance")  # type: ignore[arg-type]

    assert "2 member" in _last(ix)["embed"].title
    assert await dkp_service.get_balance(GUILD_ID, 1) == 10
    assert await dkp_service.get_balance(GUILD_ID, 2) == 10
    assert await dkp_service.get_balance(GUILD_ID, 3) == 0


@pytest.mark.asyncio
async def test_award_voice_empty_channel(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    """An empty channel gives a private error."""
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    channel = SimpleNamespace(id=500, mention="#ops", members=[])
    ix = _interaction()

    await group.award_voice.callback(group, ix, channel, 10, "Op")  # type: ignore[arg-type]

    assert _last(ix)["ephemeral"] is True
    assert "Nobody" in _last(ix)["content"]


@pytest.mark.asyncio
async def test_undo_command_reverses_entry(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    """/dkp undo reverses an entry publicly."""
    _set_level(monkeypatch, PermissionLevel.MODERATOR)
    award = await dkp_service.adjust_points(GUILD_ID, 1, 30, "Oops", 99)
    ix = _interaction()

    await group.undo.callback(group, ix, award.transaction_id)  # type: ignore[arg-type]

    assert f"#{award.transaction_id}" in _last(ix)["embed"].title
    assert await dkp_service.get_balance(GUILD_ID, 1) == 0


@pytest.mark.asyncio
async def test_balance_defaults_to_self(temp_db, group: DkpCommands) -> None:
    """With no member given, balance shows the caller's points privately."""
    await dkp_service.adjust_points(GUILD_ID, 99, 12, "seed", 1)
    ix = _interaction(99)

    await group.balance.callback(group, ix)  # type: ignore[arg-type]

    msg = _last(ix)
    assert msg["ephemeral"] is True
    assert "You have **12** DKP (rank #1)" in msg["content"]


@pytest.mark.asyncio
async def test_leaderboard_lists_top(temp_db, group: DkpCommands) -> None:
    """Leaderboard shows members highest first."""
    await dkp_service.adjust_points(GUILD_ID, 1, 10, "r", 99)
    await dkp_service.adjust_points(GUILD_ID, 2, 30, "r", 99)
    ix = _interaction()

    await group.leaderboard.callback(group, ix)  # type: ignore[arg-type]

    lines = _last(ix)["embed"].description.splitlines()
    assert lines[0].startswith("🥇 <@2>")
    assert lines[1].startswith("🥈 <@1>")


@pytest.mark.asyncio
async def test_leaderboard_empty(temp_db, group: DkpCommands) -> None:
    """Empty leaderboard gives a friendly note."""
    ix = _interaction()
    await group.leaderboard.callback(group, ix)  # type: ignore[arg-type]
    assert "No one" in _last(ix)["content"]


@pytest.mark.asyncio
async def test_history_of_others_needs_staff(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    """Regular members can't read other members' history."""
    _set_level(monkeypatch, PermissionLevel.USER)
    await dkp_service.adjust_points(GUILD_ID, 1, 10, "Raid", 99)
    ix = _interaction(2)

    await group.history.callback(group, ix, _member(1))  # type: ignore[arg-type]

    assert "only view your own" in _last(ix)["content"]


@pytest.mark.asyncio
async def test_history_staff_can_view_others(
    temp_db, monkeypatch: pytest.MonkeyPatch, group: DkpCommands
) -> None:
    """Staff can read anyone's history, with entry numbers and reasons."""
    _set_level(monkeypatch, PermissionLevel.STAFF)
    await dkp_service.adjust_points(GUILD_ID, 1, 10, "Raid night", 99)
    ix = _interaction(2)

    await group.history.callback(group, ix, _member(1, "Alice"))  # type: ignore[arg-type]

    desc = _last(ix)["embed"].description
    assert "`#1`" in desc
    assert "Raid night" in desc
