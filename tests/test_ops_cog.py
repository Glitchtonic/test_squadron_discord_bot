"""Tests for the /op cog: buttons, rendering and presence tracking."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs.ops import commands as ops_cog
from cogs.ops.commands import OpsCog, check_embed, is_playing, rules_embed
from helpers.permissions_helper import PermissionLevel
from services import dkp_service, ops_service
from services.ops_rules import OpsRules
from tests.test_helpers import FakeInteraction

GUILD = 123  # FakeInteraction's guild id
T0 = 1_000_000


def _activity(
    name: str, kind: discord.ActivityType = discord.ActivityType.playing
) -> Any:
    return SimpleNamespace(type=kind, name=name)


def _member(
    user_id: int, *, channel_id: int | None = 10, playing: str | None = None
) -> Any:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = False
    member.mention = f"<@{user_id}>"
    member.display_name = f"M{user_id}"
    member.activities = [_activity(playing)] if playing else []
    member.voice = (
        SimpleNamespace(channel=SimpleNamespace(id=channel_id)) if channel_id else None
    )
    member.guild = SimpleNamespace(id=GUILD)
    return member


def _bot() -> Any:
    bot = MagicMock()
    bot.tree = MagicMock()
    return bot


def _interaction(member: Any) -> FakeInteraction:
    ix = FakeInteraction(member)
    ix.guild = SimpleNamespace(id=GUILD, name="TestGuild")
    return ix


def _last(ix: FakeInteraction) -> dict[str, Any]:
    return ix.response._messages[-1]  # type: ignore[no-any-return]


async def _live_op() -> ops_service.Op:
    return await ops_service.start_op(
        guild_id=GUILD,
        name="Escort",
        channel_ids=[10],
        leader_id=1,
        actor_id=99,
        rules=OpsRules(),
        present=[(1, 10)],
        in_game=[],
    )


async def _check(
    op: ops_service.Op, mode: str = "normal", require: bool = False
) -> Any:
    return await ops_service.open_ready_check(
        op=op,
        channel_id=10,
        mode=mode,
        amount=5,
        require_in_game=require,
        window_seconds=60,
        opened_by=99,
        expected=[1],
    )


def test_is_playing_matches_game_name_case_insensitively() -> None:
    assert is_playing(_member(1, playing="star citizen"), "Star Citizen")
    assert not is_playing(_member(1, playing="Elite Dangerous"), "Star Citizen")
    listening = _member(1)
    listening.activities = [_activity("Star Citizen", discord.ActivityType.listening)]
    assert not is_playing(listening, "Star Citizen")


def test_rules_embed_marks_active_modifiers() -> None:
    embed = rules_embed(OpsRules(afk_on=False))
    text = embed.description or ""
    assert "✅ **Op attendance**" in text
    assert "⬜ **AFK penalty**" in text


@pytest.mark.asyncio
async def test_check_embed_trap_wording(temp_db) -> None:
    op = await _live_op()
    check = await _check(op, "trap")
    embed = check_embed(check, op, {}, check.opened_at)
    assert "do NOT press" in (embed.title or "")
    assert "costs **5**" in (embed.description or "")
    assert embed.fields[-1].name == "Waiting on (1)"


@pytest.mark.asyncio
async def test_handle_ready_records_and_replies(temp_db) -> None:
    op = await _live_op()
    check = await _check(op)
    cog = OpsCog(_bot())
    cog.refresh_soon = MagicMock()  # type: ignore[method-assign]
    ix = _interaction(_member(1, playing="Star Citizen"))

    await cog.handle_ready(ix, check.id, "ready")  # type: ignore[arg-type]

    msg = _last(ix)
    assert msg["ephemeral"] is True
    assert "+5" in msg["content"]
    responses = await ops_service.get_responses(check.id)
    assert responses[1].in_game is True
    cog.refresh_soon.assert_called_once_with(check.id)


@pytest.mark.asyncio
async def test_handle_ready_trap_warns(temp_db) -> None:
    op = await _live_op()
    check = await _check(op, "trap")
    cog = OpsCog(_bot())
    cog.refresh_soon = MagicMock()  # type: ignore[method-assign]
    ix = _interaction(_member(1))

    await cog.handle_ready(ix, check.id, "ready")  # type: ignore[arg-type]

    assert "trap" in _last(ix)["content"]
    assert "-5" in _last(ix)["content"]


@pytest.mark.asyncio
async def test_handle_ready_refuses_outside_voice_and_game(temp_db) -> None:
    op = await _live_op()
    cog = OpsCog(_bot())
    cog.refresh_soon = MagicMock()  # type: ignore[method-assign]

    check = await _check(op)
    ix = _interaction(_member(2, channel_id=None))
    await cog.handle_ready(ix, check.id, "ready")  # type: ignore[arg-type]
    assert "Join the op's voice channel" in _last(ix)["content"]

    strict = await _check(op, require=True)
    ix = _interaction(_member(3))
    await cog.handle_ready(ix, strict.id, "ready")  # type: ignore[arg-type]
    assert "Star Citizen" in _last(ix)["content"]
    assert await ops_service.get_responses(strict.id) == {}


@pytest.mark.asyncio
async def test_payout_button_needs_moderator(
    temp_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = await _live_op()
    await ops_service.end_op(op.id, GUILD)
    cog = OpsCog(_bot())

    async def staff(*_a: Any, **_k: Any) -> PermissionLevel:
        return PermissionLevel.STAFF

    monkeypatch.setattr(ops_cog, "get_permission_level", staff)
    ix = _interaction(_member(5))
    await cog.handle_payout(ix, op.id, "confirm")  # type: ignore[arg-type]
    assert "moderators" in _last(ix)["content"]
    assert (await ops_service.get_op(op.id)).status == "ended"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_payout_button_pays_and_disables(
    temp_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = await _live_op()
    await ops_service.end_op(op.id, GUILD, now=op.started_at + 3600)
    cog = OpsCog(_bot())

    async def mod(*_a: Any, **_k: Any) -> PermissionLevel:
        return PermissionLevel.MODERATOR

    monkeypatch.setattr(ops_cog, "get_permission_level", mod)
    ix = _interaction(_member(5))
    ix.response.edit_message = AsyncMock()  # type: ignore[attr-defined]

    await cog.handle_payout(ix, op.id, "confirm")  # type: ignore[arg-type]

    kwargs = ix.response.edit_message.await_args.kwargs  # type: ignore[attr-defined]
    assert "Paid by" in kwargs["content"]
    assert all(child.item.disabled for child in kwargs["view"].children)
    assert await dkp_service.get_balance(GUILD, 1) > 0


@pytest.mark.asyncio
async def test_voice_listener_records_join_and_leave(temp_db) -> None:
    op = await _live_op()
    cog = OpsCog(_bot())
    cog.track(op)
    member = _member(7, playing="Star Citizen")
    outside = SimpleNamespace(channel=None)
    inside = SimpleNamespace(channel=SimpleNamespace(id=10))

    await cog.on_voice_state_update(member, outside, inside)  # type: ignore[arg-type]
    assert (await ops_service.open_presence_users(op.id)).get(7) == 10

    await cog.on_voice_state_update(member, inside, outside)  # type: ignore[arg-type]
    assert 7 not in await ops_service.open_presence_users(op.id)
    reports = await ops_service.build_report(op)
    assert any(r.user_id == 7 and r.in_game for r in reports)


def test_dynamic_items_round_trip_custom_ids() -> None:
    button = ops_cog.ReadyButton(42, "not")
    assert button.item.custom_id == "ops:rc:42:not"
    pay = ops_cog.PayoutButton(9, "confirm")
    assert pay.item.custom_id == "ops:pay:9:confirm"
    assert ops_cog.ReadyButton.__discord_ui_compiled_template__.fullmatch(
        "ops:rc:42:ready"
    )
