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


def test_parse_spec_ships_with_seats() -> None:
    specs = op_squads.parse_spec(
        "Polaris [Pilot, Gunner x2, Engineer], Alpha:4; Cutty:3 [Pilot]"
    )
    assert specs[0] == SquadSpec(
        "Polaris", 4, ("Pilot", "Gunner", "Gunner", "Engineer")
    )
    assert specs[0].kind == "squad" and specs[0].roles  # roles, but no ship
    assert specs[2].roles == ("Pilot", "Crew", "Crew")
    assert (
        op_squads.format_spec(specs)
        == "Polaris [Pilot, Gunner x2, Engineer], Alpha:4, Cutty [Pilot, Crew x2]"
    )
    assert op_squads.parse_spec(op_squads.format_spec(specs)) == specs


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("Polaris []", "list its seats"),
        ("Cutty:1 [Pilot, Gunner]", "only 1 slots"),
        ("Polaris [Gunner x0]", "at least 1 seat"),
    ],
)
def test_parse_spec_rejects_bad_ships(text: str, message: str) -> None:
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
    squads = [
        Squad(1, 7, "Alpha", 2, 55, 0, [1, 2]),
        Squad(2, 7, "Bravo", 3, None, 1, [3]),
    ]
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
    alpha, bravo = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Alpha:2, Bravo:1")
    )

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
    alpha, bravo = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Alpha:3, Bravo:3")
    )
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
    alpha, bravo = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Alpha:3, Bravo:3")
    )
    await op_squads.assign(op.id, alpha.id, [1, 2], 9)
    await op_squads.assign(op.id, bravo.id, [3], 9)
    await op_squads.set_channel(op.id, alpha.id, 77)

    with pytest.raises(SquadError, match="already has 2"):
        await op_squads.set_squads(op.id, op_squads.parse_spec("Alpha:1"))

    squads = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Charlie:2, alpha:5")
    )
    assert [(s.name, s.slots) for s in squads] == [("Charlie", 2), ("alpha", 5)]
    assert squads[1].members == [1, 2] and squads[1].channel_id == 77
    # Bravo was dropped, so member 3 is no longer in any squad
    assert all(3 not in s.members for s in squads)


@pytest.mark.asyncio
async def test_ship_seats(temp_db) -> None:
    op = await _op()
    (ship,) = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Polaris [Pilot, Gunner x2]")
    )

    await op_squads.assign(op.id, ship.id, [1], 9, role="gunner")
    await op_squads.assign(op.id, ship.id, [2], 9)  # first free seat
    (ship,) = await op_squads.list_squads(op.id)
    assert ship.has_roles and ship.seats == {1: "Gunner", 2: "Pilot"}
    assert ship.open_seats() == {"Gunner": 1}

    with pytest.raises(SquadError, match='no "Medic" role'):
        await op_squads.assign(op.id, ship.id, [3], 9, role="Medic")
    with pytest.raises(SquadError, match="0 free Pilot"):
        await op_squads.assign(op.id, ship.id, [3], 9, role="Pilot")
    # Switching seats aboard the same ship
    assert await op_squads.assign(op.id, ship.id, [2], 9, role="Gunner") == [2]
    (ship,) = await op_squads.list_squads(op.id)
    assert ship.open_seats() == {"Pilot": 1}


@pytest.mark.asyncio
async def test_resizing_a_ship_reseats_its_crew(temp_db) -> None:
    op = await _op()
    (ship,) = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Polaris [Pilot, Gunner x2]")
    )
    await op_squads.assign(op.id, ship.id, [1], 9, role="Pilot")
    await op_squads.assign(op.id, ship.id, [2, 3], 9, role="Gunner")

    (ship,) = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Polaris [Pilot, Gunner, Engineer]")
    )
    assert ship.seats == {1: "Pilot", 2: "Gunner", 3: "Engineer"}
    (squad,) = await op_squads.set_squads(op.id, op_squads.parse_spec("Polaris:3"))
    assert not squad.has_roles and squad.seats == {} and squad.members == [1, 2, 3]


@pytest.mark.asyncio
async def test_ship_template_round_trip(temp_db) -> None:
    specs = op_squads.parse_spec("Polaris [Pilot, Gunner x2], Alpha:2")
    await op_squads.save_template(GUILD, "Fleet", specs, 1)
    loaded, used = await op_squads.resolve_specs(GUILD, "fleet")
    assert used == "Fleet" and loaded == specs


def test_roster_embed_lists_seats() -> None:
    op = SimpleNamespace(id=7, name="Escort")
    ship = Squad(
        1, 7, "Polaris", 3, None, 0, [5], ("Pilot", "Gunner", "Gunner"), {5: "Gunner"}
    )
    embed = roster_embed(op, [ship])  # type: ignore[arg-type]
    assert embed.fields[0].name == "Polaris (1/3)"
    assert "Gunner: <@5>" in embed.fields[0].value
    assert "*Open: Pilot, Gunner*" in embed.fields[0].value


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
    assert 'No squad or ship called "Zulu"' in _last(ix)["content"]


@pytest.mark.asyncio
async def test_join_and_leave_buttons(temp_db, cog: SquadsCog) -> None:
    op = await _op()
    (alpha,) = await op_squads.set_squads(op.id, op_squads.parse_spec("Alpha:1"))

    ix = _interaction(_member(5))
    await cog.handle_roster_button(ix, op.id, "join")  # type: ignore[arg-type]
    view = _last(ix)["view"]
    assert isinstance(view, squads_cog.JoinPicker)
    assert [o.value for o in view.select.options] == ["auto", str(alpha.id)]

    await op_squads.assign(op.id, alpha.id, [5], 5)
    ix = _interaction(_member(6))
    await cog.handle_roster_button(ix, op.id, "join")  # type: ignore[arg-type]
    assert "Every squad is full" in _last(ix)["content"]

    ix = _interaction(_member(5))
    await cog.handle_roster_button(ix, op.id, "leave")  # type: ignore[arg-type]
    assert "left your squad" in _last(ix)["content"]
    assert (await op_squads.list_squads(op.id))[0].members == []


@pytest.mark.asyncio
async def test_join_picker_offers_ship_seats(temp_db, cog: SquadsCog) -> None:
    op = await _op()
    ship, squad = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Polaris [Pilot, Gunner x2], Alpha:1")
    )
    ix = _interaction(_member(5))
    await cog.handle_roster_button(ix, op.id, "join")  # type: ignore[arg-type]
    view = _last(ix)["view"]
    assert [o.value for o in view.select.options] == [
        "auto",
        f"{ship.id}:Pilot",
        f"{ship.id}:Gunner",
        str(squad.id),
    ]
    assert view.select.options[2].label == "Polaris · Gunner (2 open)"


@pytest.mark.asyncio
async def test_assign_command_with_seat(temp_db, cog: SquadsCog) -> None:
    op = await _op()
    await op_squads.set_squads(op.id, op_squads.parse_spec("Polaris [Pilot, Gunner]"))
    group = cog.group
    ix = _interaction(_member(9))
    await group.assign.callback(group, ix, _member(5), "polaris", "gunner", None)  # type: ignore[arg-type]
    assert "is in **Polaris** as **Gunner**" in _last(ix)["content"]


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


def test_parse_spec_squads_on_ships() -> None:
    specs = op_squads.parse_spec(
        "Alpha on Polaris:4, Bravo @ Polaris [Pilot, Gunner x2], Hold on:2"
    )
    assert specs[0] == SquadSpec("Alpha", 4, ship="Polaris")
    assert specs[1].ship == "Polaris" and specs[1].roles == (
        "Pilot",
        "Gunner",
        "Gunner",
    )
    assert specs[2] == SquadSpec("Hold on", 2)
    assert op_squads.format_spec(specs[:2]) == (
        "Alpha on Polaris:4, Bravo on Polaris [Pilot, Gunner x2]"
    )


@pytest.mark.asyncio
async def test_rename_and_put_on_ship(temp_db) -> None:
    op = await _op()
    alpha, _bravo = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Alpha:2, Bravo:2")
    )
    renamed = await op_squads.rename_squad(op.id, alpha.id, "Red Team on Polaris")
    assert renamed.label == "Red Team · Polaris"
    with pytest.raises(SquadError, match="already a squad"):
        await op_squads.rename_squad(op.id, alpha.id, "bravo")
    await op_squads.set_ship(op.id, alpha.id, None)
    squads = await op_squads.list_squads(op.id)
    assert squads[0].name == "Red Team" and squads[0].ship is None
    # set_squads keeps the ship from the spec
    squads = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Red Team on Idris:3")
    )
    assert squads[0].label == "Red Team · Idris"


@pytest.mark.asyncio
async def test_rename_and_ship_commands(temp_db, cog: SquadsCog) -> None:
    op = await _op()
    await op_squads.set_squads(op.id, op_squads.parse_spec("Alpha:2"))
    group = cog.group
    ix = _interaction(_member(9))
    await group.rename.callback(group, ix, "alpha", "Red Team", None)  # type: ignore[arg-type]
    assert "is now **Red Team**" in _last(ix)["content"]
    ix = _interaction(_member(9))
    await group.ship.callback(group, ix, "red team", "Polaris", None)  # type: ignore[arg-type]
    assert "is on **Polaris**" in _last(ix)["content"]
    embed = roster_embed(op, await op_squads.list_squads(op.id))
    assert embed.fields[0].name.startswith("🚀 Red Team · Polaris (0/2)")


def test_plan_autofill_balances_and_respects_roles() -> None:
    squads = [
        Squad(
            1, 7, "Alpha", 3, None, 0, [10], ("Medic", "Rifle", "Rifle"), {10: "Rifle"}
        ),
        Squad(2, 7, "Bravo", 2, None, 1, []),
        Squad(3, 7, "Charlie", 1, None, 2, [11]),
    ]
    plan = op_squads.plan_autofill(squads, [10, 1, 2, 3, 4, 5])
    # 10 is already placed; the emptiest squad goes first, ties to the earlier one
    assert plan == [(1, 1, "Medic"), (2, 2, None), (3, 1, "Rifle"), (4, 2, None)]
    medics = op_squads.plan_autofill(squads, [1, 2], role="medic")
    assert medics == [(1, 1, "Medic")]  # only one Medic spot; 2 doesn't fit


@pytest.mark.asyncio
async def test_auto_fill_button_and_role_pick(temp_db, cog: SquadsCog) -> None:
    op = await _op()
    await op_squads.set_squads(
        op.id,
        op_squads.parse_spec("Alpha [Medic, Rifle], Bravo [Medic, Pilot], C [Medic]"),
    )

    ix = _interaction(_member(5))
    await cog.handle_roster_button(ix, op.id, "auto")  # type: ignore[arg-type]
    assert "You're in **Alpha** as **Medic**" in _last(ix)["content"]
    ix = _interaction(_member(5))
    await cog.handle_roster_button(ix, op.id, "auto")  # type: ignore[arg-type]
    assert "already in **Alpha**" in _last(ix)["content"]

    ix = _interaction(_member(6))
    await cog.handle_roster_button(ix, op.id, "join")  # type: ignore[arg-type]
    view = _last(ix)["view"]
    assert "role:Medic" in [o.value for o in view.select.options]
    view.select._values = ["role:Medic"]  # type: ignore[attr-defined]
    view.select._selected_values = ["role:Medic"]  # type: ignore[attr-defined]
    ix.response.edit_message = AsyncMock()  # type: ignore[attr-defined]
    await view._picked(ix)
    squads = await op_squads.list_squads(op.id)
    assert squads[1].seats == {6: "Medic"}
    assert (
        "**Bravo** as **Medic**" in ix.response.edit_message.call_args.kwargs["content"]
    )


@pytest.mark.asyncio
async def test_autofill_command_places_voice_members(temp_db, cog: SquadsCog) -> None:
    op = await _op()
    await op_squads.set_squads(op.id, op_squads.parse_spec("Alpha:1, Bravo:1"))
    voice = SimpleNamespace(members=[_member(1), _member(2), _member(3)])
    ix = _interaction(_member(9))
    ix.guild.get_channel = lambda _cid: voice  # type: ignore[attr-defined]
    group = cog.group
    await group.autofill.callback(group, ix, None, None)  # type: ignore[arg-type]
    assert "Auto-filled 2 member(s). 1 didn't fit" in _last(ix)["content"]


def _dm_guild(cog: SquadsCog, *ids: int) -> dict[int, Any]:
    """Make the bot's guild return members whose DMs are recorded."""
    members = {}
    for user_id in ids:
        member = _member(user_id)
        member.send = AsyncMock()
        members[user_id] = member
    cog.bot.get_guild.return_value = SimpleNamespace(  # type: ignore[attr-defined]
        id=GUILD, name="TestGuild", get_member=members.get
    )
    return members


@pytest.mark.asyncio
async def test_placed_members_get_a_dm(temp_db, cog: SquadsCog) -> None:
    op = await _op()
    alpha, _ = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Alpha [Medic, Rifle], Bravo:2")
    )
    await op_squads.set_channel(op.id, alpha.id, 55)
    await op_squads.set_roster_message(op.id, 70, 80)
    members = _dm_guild(cog, 5, 6)
    await op_squads.set_dms(GUILD, 6, enabled=False)

    ix = _interaction(_member(9))
    await cog.group.assign.callback(cog.group, ix, members[5], "alpha", "rifle", None)  # type: ignore[arg-type]

    text = members[5].send.call_args.args[0]
    assert "You're in **Alpha** as **Rifle** for **Op #" in text
    assert "<#55>" in text and f"/channels/{GUILD}/70/80" in text
    assert "/squad dms off" in text
    # Opted-out members are skipped
    assert await cog.dm_placed(op, [6]) == 0
    members[6].send.assert_not_awaited()


@pytest.mark.asyncio
async def test_self_join_sends_no_dm(temp_db, cog: SquadsCog) -> None:
    op = await _op()
    await op_squads.set_squads(op.id, op_squads.parse_spec("Alpha:2"))
    members = _dm_guild(cog, 5)
    ix = _interaction(members[5])
    await cog.handle_roster_button(ix, op.id, "auto")  # type: ignore[arg-type]
    assert "You're in **Alpha**" in _last(ix)["content"]
    members[5].send.assert_not_awaited()


@pytest.mark.asyncio
async def test_notify_and_dm_toggle(temp_db, cog: SquadsCog) -> None:
    op = await _op()
    alpha, bravo = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Alpha:2, Bravo:2")
    )
    await op_squads.assign(op.id, alpha.id, [5], 9)
    await op_squads.assign(op.id, bravo.id, [6, 7], 9)
    members = _dm_guild(cog, 5, 6, 7)
    members[7].send.side_effect = discord.Forbidden(MagicMock(status=403), "closed")
    group = cog.group

    ix = _interaction(_member(6))
    await group.dms.callback(group, ix, app_commands_choice("off"))  # type: ignore[arg-type]
    assert "Squad DMs are off" in _last(ix)["content"]

    ix = _interaction(_member(9))
    ix.followup = SimpleNamespace(send=AsyncMock())  # type: ignore[attr-defined]
    ix.response.defer = AsyncMock()  # type: ignore[attr-defined]
    await group.notify.callback(group, ix, "Form up in 5", None, None)  # type: ignore[arg-type]

    assert "Form up in 5" in members[5].send.call_args.args[0]
    members[6].send.assert_not_awaited()
    sent = ix.followup.send.call_args.args[0]  # type: ignore[attr-defined]
    assert (
        sent
        == "📣 Sent to 1 member(s). 2 couldn't be reached (DMs closed or turned off)."
    )


def app_commands_choice(value: str) -> Any:
    from discord import app_commands

    return app_commands.Choice(name=value, value=value)
