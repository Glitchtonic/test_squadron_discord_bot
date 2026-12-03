"""Tests for op squads: spec parsing, templates, slots, moves and /squad."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs.ops import squads as squads_cog
from cogs.ops.squads import RosterButton, SquadCommands, SquadsCog, roster_embed
from helpers.permissions_helper import PermissionLevel
from services import op_squads, ops_service
from services.op_squads import Squad, SquadError, SquadSpec
from services.ops_rules import OpsRules
from tests.test_helpers import FakeInteraction

GUILD = 123  # FakeInteraction's guild id


async def _op() -> ops_service.Op:
    return await ops_service.start_op(
        guild_id=GUILD,
        name="Mining run",
        channel_ids=[10],
        leader_id=1,
        actor_id=9,
        rules=OpsRules(),
        present=[],
        in_game=[],
    )


# ---------------------------------------------------------------------------
# Parsing and pure helpers
# ---------------------------------------------------------------------------


def test_parse_spec_accepts_common_formats() -> None:
    specs = op_squads.parse_spec("Alpha:4, Bravo 3; Medics=2\nSquad 1:5")
    assert specs == [
        SquadSpec("Alpha", 4),
        SquadSpec("Bravo", 3),
        SquadSpec("Medics", 2),
        SquadSpec("Squad 1", 5),
    ]
    assert op_squads.format_spec(specs[:2]) == "Alpha:4, Bravo:3"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "List squads"),
        ("Alpha", "needs a slot count"),
        ("Alpha:0", "between 1 and"),
        ("Alpha:51", "between 1 and"),
        ("Alpha:2, alpha:3", "listed twice"),
        (", ".join(f"S{i}:1" for i in range(11)), "at most 10"),
    ],
)
def test_parse_spec_rejects_bad_input(text: str, message: str) -> None:
    with pytest.raises(SquadError, match=message):
        op_squads.parse_spec(text)


def test_move_plan_only_moves_connected_members() -> None:
    squads = [
        Squad(1, 1, "A", 4, 100, 0, [1, 2, 3]),
        Squad(2, 1, "B", 4, None, 1, [4]),
    ]
    voice = {1: 50, 2: 100, 3: None, 4: 50}
    assert op_squads.move_plan(squads, voice) == [(1, 100)]


def test_roster_embed_shows_slots_and_channels() -> None:
    op = SimpleNamespace(id=7, name="Escort")
    squads = [Squad(1, 7, "Alpha", 2, 55, 0, [1, 2]), Squad(2, 7, "Bravo", 3, None, 1, [3])]
    embed = roster_embed(op, squads)  # type: ignore[arg-type]
    assert "3/5 slots filled" in (embed.description or "")
    assert embed.fields[0].name == "Alpha (2/2) · full"
    assert "<#55>" in embed.fields[0].value
    assert "*2 open*" in embed.fields[1].value


# ---------------------------------------------------------------------------
# Templates and squads in the database
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_templates_save_replace_and_resolve(temp_db) -> None:
    await op_squads.save_template(GUILD, "Mining", op_squads.parse_spec("Lasers:4"), 1)
    await op_squads.save_template(
        GUILD, "mining", op_squads.parse_spec("Lasers:4, Haulers:2"), 1
    )

    saved = await op_squads.list_templates(GUILD)
    assert len(saved) == 1
    assert saved[0].name == "mining"
    specs, used = await op_squads.resolve_specs(GUILD, "MINING")
    assert used == "mining" and len(specs) == 2
    specs, used = await op_squads.resolve_specs(GUILD, "Alpha:3")
    assert used is None and specs == [SquadSpec("Alpha", 3)]

    assert await op_squads.delete_template(GUILD, "Mining") is True
    assert await op_squads.list_templates(GUILD) == []


@pytest.mark.asyncio
async def test_assign_respects_slots_and_moves_between_squads(temp_db) -> None:
    op = await _op()
    alpha, bravo = await op_squads.set_squads(op.id, op_squads.parse_spec("Alpha:2, Bravo:1"))

    assert await op_squads.assign(op.id, alpha.id, [1, 2], 9) == [1, 2]
    with pytest.raises(SquadError, match="0 free slot"):
        await op_squads.assign(op.id, alpha.id, [3], 9)
    # Moving member 2 to Bravo frees a slot in Alpha
    await op_squads.assign(op.id, bravo.id, [2], 9)
    squads = await op_squads.list_squads(op.id)
    assert [s.members for s in squads] == [[1], [2]]
    # Re-assigning someone already in the squad is a no-op
    assert await op_squads.assign(op.id, bravo.id, [2], 9) == []

    assert await op_squads.unassign(op.id, 1) is True
    assert await op_squads.unassign(op.id, 1) is False


@pytest.mark.asyncio
async def test_set_members_replaces_a_squad(temp_db) -> None:
    op = await _op()
    alpha, bravo = await op_squads.set_squads(op.id, op_squads.parse_spec("Alpha:3, Bravo:3"))
    await op_squads.assign(op.id, alpha.id, [1, 2], 9)
    await op_squads.assign(op.id, bravo.id, [3], 9)

    added, removed = await op_squads.set_members(op.id, alpha.id, [2, 3, 4], 9)

    assert sorted(added) == [3, 4] and removed == [1]
    squads = await op_squads.list_squads(op.id)
    assert sorted(squads[0].members) == [2, 3, 4]
    assert squads[1].members == []
    with pytest.raises(SquadError, match="only has 3"):
        await op_squads.set_members(op.id, alpha.id, [1, 2, 3, 4], 9)


@pytest.mark.asyncio
async def test_set_squads_keeps_members_of_kept_squads(temp_db) -> None:
    op = await _op()
    alpha, bravo = await op_squads.set_squads(op.id, op_squads.parse_spec("Alpha:3, Bravo:3"))
    await op_squads.assign(op.id, alpha.id, [1, 2], 9)
    await op_squads.assign(op.id, bravo.id, [3], 9)
    await op_squads.set_channel(op.id, alpha.id, 77)

    with pytest.raises(SquadError, match="already has 2"):
        await op_squads.set_squads(op.id, op_squads.parse_spec("Alpha:1"))

    squads = await op_squads.set_squads(op.id, op_squads.parse_spec("Charlie:2, alpha:5"))
    assert [(s.name, s.slots) for s in squads] == [("Charlie", 2), ("alpha", 5)]
    assert squads[1].members == [1, 2] and squads[1].channel_id == 77
    # Bravo was dropped, so member 3 is no longer in any squad
    assert all(3 not in s.members for s in squads)


# ---------------------------------------------------------------------------
# Cog
# ---------------------------------------------------------------------------


def _member(user_id: int, channel_id: int | None = None) -> Any:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = False
    member.mention = f"<@{user_id}>"
    member.voice = (
        SimpleNamespace(channel=SimpleNamespace(id=channel_id)) if channel_id else None
    )
    return member


def _interaction(member: Any) -> FakeInteraction:
    ix = FakeInteraction(member)
    ix.guild = SimpleNamespace(id=GUILD, name="TestGuild", get_member=lambda _u: None)
    return ix


def _last(ix: FakeInteraction) -> dict[str, Any]:
    return ix.response._messages[-1]  # type: ignore[no-any-return]


@pytest.fixture
def cog(monkeypatch: pytest.MonkeyPatch) -> SquadsCog:
    async def staff(*_a: Any, **_k: Any) -> PermissionLevel:
        return PermissionLevel.STAFF

    monkeypatch.setattr("helpers.decorators.get_permission_level", staff)
    monkeypatch.setattr(squads_cog, "get_permission_level", staff)
    bot = MagicMock()
    bot.get_guild.return_value = None
    bot.get_channel.return_value = None
    instance = SquadsCog(bot)
    instance.post_roster = AsyncMock()  # type: ignore[method-assign]
    return instance


@pytest.mark.asyncio
async def test_setup_from_template_posts_roster(temp_db, cog: SquadsCog) -> None:
    op = await _op()
    await op_squads.save_template(GUILD, "Mining", op_squads.parse_spec("Lasers:4"), 1)
    group: SquadCommands = cog.group
    ix = _interaction(_member(9))

    await group.setup.callback(group, ix, "mining", None)  # type: ignore[arg-type]

    assert "from template **Mining**" in _last(ix)["content"]
    squads = await op_squads.list_squads(op.id)
    assert [s.name for s in squads] == ["Lasers"]
    cog.post_roster.assert_awaited_once()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_assign_command_and_full_squad(temp_db, cog: SquadsCog) -> None:
    op = await _op()
    await op_squads.set_squads(op.id, op_squads.parse_spec("Alpha:1"))
    group = cog.group

    ix = _interaction(_member(9))
    await group.assign.callback(group, ix, _member(5), "alpha", None)  # type: ignore[arg-type]
    assert "is in **Alpha**" in _last(ix)["content"]

    ix = _interaction(_member(9))
    await group.assign.callback(group, ix, _member(6), "Alpha", None)  # type: ignore[arg-type]
    assert "free slot" in _last(ix)["content"]

    ix = _interaction(_member(9))
    await group.assign.callback(group, ix, _member(6), "Zulu", None)  # type: ignore[arg-type]
    assert 'No squad called "Zulu"' in _last(ix)["content"]


@pytest.mark.asyncio
async def test_join_and_leave_buttons(temp_db, cog: SquadsCog) -> None:
    op = await _op()
    (alpha,) = await op_squads.set_squads(op.id, op_squads.parse_spec("Alpha:1"))

    ix = _interaction(_member(5))
    await cog.handle_roster_button(ix, op.id, "join")  # type: ignore[arg-type]
    view = _last(ix)["view"]
    assert isinstance(view, squads_cog.JoinPicker)
    assert [o.value for o in view.select.options] == [str(alpha.id)]

    await op_squads.assign(op.id, alpha.id, [5], 5)
    ix = _interaction(_member(6))
    await cog.handle_roster_button(ix, op.id, "join")  # type: ignore[arg-type]
    assert "Every squad is full" in _last(ix)["content"]

    ix = _interaction(_member(5))
    await cog.handle_roster_button(ix, op.id, "leave")  # type: ignore[arg-type]
    assert "left your squad" in _last(ix)["content"]
    assert (await op_squads.list_squads(op.id))[0].members == []


@pytest.mark.asyncio
async def test_manage_button_needs_staff(
    temp_db, cog: SquadsCog, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = await _op()
    await op_squads.set_squads(op.id, op_squads.parse_spec("Alpha:2"))

    async def user(*_a: Any, **_k: Any) -> PermissionLevel:
        return PermissionLevel.USER

    monkeypatch.setattr(squads_cog, "get_permission_level", user)
    ix = _interaction(_member(5))
    await cog.handle_roster_button(ix, op.id, "manage")  # type: ignore[arg-type]
    assert "Only staff" in _last(ix)["content"]


@pytest.mark.asyncio
async def test_buttons_lock_after_op_ends(temp_db, cog: SquadsCog) -> None:
    op = await _op()
    await ops_service.end_op(op.id, GUILD)
    ix = _interaction(_member(5))
    await cog.handle_roster_button(ix, op.id, "join")  # type: ignore[arg-type]
    assert "locked" in _last(ix)["content"]


def test_roster_button_custom_id_round_trip() -> None:
    button = RosterButton(12, "manage")
    assert button.item.custom_id == "ops:sq:12:manage"
    assert RosterButton.__discord_ui_compiled_template__.fullmatch("ops:sq:12:join")
