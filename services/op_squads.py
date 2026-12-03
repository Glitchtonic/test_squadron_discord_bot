"""Squads for ops: reusable templates, slot limits and who is in each squad.

A template is a named list of squads with slot counts (for example
"Mining: Lasers 4, Haulers 2, Escort 3"). Applying it to an op creates that
op's squads. Each member can be in one squad per op; assigning them to
another squad moves them. Squads can be tied to a voice channel so officers
can move everyone into place with one command.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from services.db.database import Database
from utils.logging import get_logger

logger = get_logger(__name__)

MAX_SQUADS = 10
MAX_SLOTS = 50
MAX_SQUAD_NAME = 32
MAX_TEMPLATE_NAME = 50
MAX_TEMPLATES = 25

_SPEC_PART = re.compile(r"^(?P<name>.+?)\s*[:=]?\s*(?P<slots>\d+)$")


class SquadError(Exception):
    """Raised when a squad change is rejected."""


@dataclass(slots=True, frozen=True)
class SquadSpec:
    name: str
    slots: int


@dataclass(slots=True)
class Squad:
    id: int
    op_id: int
    name: str
    slots: int
    channel_id: int | None
    position: int
    members: list[int] = field(default_factory=list)

    @property
    def full(self) -> bool:
        return len(self.members) >= self.slots

    @property
    def free(self) -> int:
        return max(self.slots - len(self.members), 0)


@dataclass(slots=True, frozen=True)
class Template:
    id: int
    guild_id: int
    name: str
    squads: tuple[SquadSpec, ...]


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def parse_spec(text: str) -> list[SquadSpec]:
    """Parse "Alpha:4, Bravo 4, Medics:2" into squad specs.

    Separators between name and count can be ``:``, ``=`` or a space.
    Squads are separated by commas or semicolons.

    Raises:
        SquadError: Empty, malformed, too many squads, bad slots or
            duplicate names.
    """
    parts = [p.strip() for p in re.split(r"[,;\n]", text) if p.strip()]
    if not parts:
        raise SquadError('List squads like "Alpha:4, Bravo:4, Medics:2".')
    if len(parts) > MAX_SQUADS:
        raise SquadError(f"An op can have at most {MAX_SQUADS} squads.")
    specs: list[SquadSpec] = []
    seen: set[str] = set()
    for part in parts:
        match = _SPEC_PART.match(part)
        if match is None:
            raise SquadError(f'"{part}" needs a slot count, like "{part}:4".')
        name = " ".join(match.group("name").split()).strip(":=")
        slots = int(match.group("slots"))
        if not name or len(name) > MAX_SQUAD_NAME:
            raise SquadError(f"Squad names must be 1 to {MAX_SQUAD_NAME} characters.")
        if not 1 <= slots <= MAX_SLOTS:
            raise SquadError(f"{name}: slots must be between 1 and {MAX_SLOTS}.")
        if name.casefold() in seen:
            raise SquadError(f'Squad "{name}" is listed twice.')
        seen.add(name.casefold())
        specs.append(SquadSpec(name, slots))
    return specs


def format_spec(specs: list[SquadSpec] | tuple[SquadSpec, ...]) -> str:
    return ", ".join(f"{s.name}:{s.slots}" for s in specs)


def move_plan(
    squads: list[Squad], voice: dict[int, int | None]
) -> list[tuple[int, int]]:
    """Who to move where: ``(user_id, channel_id)`` for members in voice
    whose squad has a channel and who aren't already in it.

    Members not connected to voice can't be moved by a bot, so they're
    left out.
    """
    plan: list[tuple[int, int]] = []
    for squad in squads:
        if squad.channel_id is None:
            continue
        for user_id in squad.members:
            current = voice.get(user_id)
            if current is not None and current != squad.channel_id:
                plan.append((user_id, squad.channel_id))
    return plan


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------


def _template_from_row(row: Any) -> Template:
    raw = json.loads(row[3] or "[]")
    return Template(
        id=int(row[0]),
        guild_id=int(row[1]),
        name=str(row[2]),
        squads=tuple(SquadSpec(str(s["name"]), int(s["slots"])) for s in raw),
    )


async def save_template(
    guild_id: int, name: str, specs: list[SquadSpec], actor_id: int
) -> Template:
    """Create or replace a guild's template by name."""
    cleaned = " ".join(name.split())
    if not cleaned or len(cleaned) > MAX_TEMPLATE_NAME:
        raise SquadError(f"Template names must be 1 to {MAX_TEMPLATE_NAME} characters.")
    if not specs:
        raise SquadError("A template needs at least one squad.")
    payload = json.dumps([{"name": s.name, "slots": s.slots} for s in specs])
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "SELECT id FROM op_templates WHERE guild_id = ? AND name = ? COLLATE NOCASE",
                (guild_id, cleaned),
            )
            existing = await cursor.fetchone()
            if existing:
                await db.execute(
                    "UPDATE op_templates SET name = ?, squads_json = ? WHERE id = ?",
                    (cleaned, payload, int(existing[0])),
                )
                template_id = int(existing[0])
            else:
                cursor = await db.execute(
                    "SELECT COUNT(*) FROM op_templates WHERE guild_id = ?", (guild_id,)
                )
                count = await cursor.fetchone()
                if count and int(count[0]) >= MAX_TEMPLATES:
                    raise SquadError(
                        f"A server can have at most {MAX_TEMPLATES} templates."
                    )
                cursor = await db.execute(
                    "INSERT INTO op_templates (guild_id, name, squads_json, created_by) "
                    "VALUES (?, ?, ?, ?)",
                    (guild_id, cleaned, payload, actor_id),
                )
                template_id = int(cursor.lastrowid or 0)
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return Template(template_id, guild_id, cleaned, tuple(specs))


async def list_templates(guild_id: int) -> list[Template]:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT id, guild_id, name, squads_json FROM op_templates "
            "WHERE guild_id = ? ORDER BY name COLLATE NOCASE",
            (guild_id,),
        )
        rows = await cursor.fetchall()
    return [_template_from_row(r) for r in rows]


async def find_template(guild_id: int, name: str) -> Template | None:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT id, guild_id, name, squads_json FROM op_templates "
            "WHERE guild_id = ? AND name = ? COLLATE NOCASE",
            (guild_id, " ".join(name.split())),
        )
        row = await cursor.fetchone()
    return _template_from_row(row) if row else None


async def delete_template(guild_id: int, name: str) -> bool:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "DELETE FROM op_templates WHERE guild_id = ? AND name = ? COLLATE NOCASE",
            (guild_id, " ".join(name.split())),
        )
        await db.commit()
        return bool(cursor.rowcount)


async def resolve_specs(guild_id: int, text: str) -> tuple[list[SquadSpec], str | None]:
    """Treat ``text`` as a template name if one matches, else as a squad list.

    Returns the specs and the template name used (or None).
    """
    template = await find_template(guild_id, text)
    if template is not None:
        return list(template.squads), template.name
    return parse_spec(text), None


# ---------------------------------------------------------------------------
# An op's squads
# ---------------------------------------------------------------------------


async def set_squads(op_id: int, specs: list[SquadSpec]) -> list[Squad]:
    """Give an op these squads, keeping members of squads whose names stay.

    Raises:
        SquadError: A kept squad would end up over its new slot count.
    """
    if not specs:
        raise SquadError("An op needs at least one squad.")
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            current = await _load_squads(db, op_id)
            by_name = {s.name.casefold(): s for s in current}
            keep: set[int] = set()
            for position, spec in enumerate(specs):
                existing = by_name.get(spec.name.casefold())
                if existing is not None:
                    if len(existing.members) > spec.slots:
                        raise SquadError(
                            f"{existing.name} already has {len(existing.members)} "
                            f"members; remove some before cutting it to {spec.slots}."
                        )
                    await db.execute(
                        "UPDATE op_squads SET name = ?, slots = ?, position = ? WHERE id = ?",
                        (spec.name, spec.slots, position, existing.id),
                    )
                    keep.add(existing.id)
                else:
                    await db.execute(
                        "INSERT INTO op_squads (op_id, name, slots, position) "
                        "VALUES (?, ?, ?, ?)",
                        (op_id, spec.name, spec.slots, position),
                    )
            for squad in current:
                if squad.id not in keep:
                    await db.execute(
                        "DELETE FROM op_squad_members WHERE squad_id = ?", (squad.id,)
                    )
                    await db.execute("DELETE FROM op_squads WHERE id = ?", (squad.id,))
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return await list_squads(op_id)


async def _load_squads(db: Any, op_id: int) -> list[Squad]:
    cursor = await db.execute(
        "SELECT id, op_id, name, slots, channel_id, position FROM op_squads "
        "WHERE op_id = ? ORDER BY position, id",
        (op_id,),
    )
    squads = [
        Squad(
            id=int(r[0]),
            op_id=int(r[1]),
            name=str(r[2]),
            slots=int(r[3]),
            channel_id=int(r[4]) if r[4] is not None else None,
            position=int(r[5]),
        )
        for r in await cursor.fetchall()
    ]
    by_id = {s.id: s for s in squads}
    cursor = await db.execute(
        "SELECT squad_id, user_id FROM op_squad_members WHERE op_id = ? "
        "ORDER BY assigned_at, user_id",
        (op_id,),
    )
    for squad_id, user_id in await cursor.fetchall():
        squad = by_id.get(int(squad_id))
        if squad is not None:
            squad.members.append(int(user_id))
    return squads


async def list_squads(op_id: int) -> list[Squad]:
    async with Database.get_connection() as db:
        return await _load_squads(db, op_id)


def find_squad(squads: list[Squad], name: str) -> Squad:
    wanted = " ".join(name.split()).casefold()
    for squad in squads:
        if squad.name.casefold() == wanted:
            return squad
    names = ", ".join(s.name for s in squads) or "none yet"
    raise SquadError(f'No squad called "{name}". Squads: {names}.')


async def assign(
    op_id: int,
    squad_id: int,
    user_ids: list[int],
    actor_id: int,
    *,
    now: int | None = None,
) -> list[int]:
    """Put members in a squad, moving them out of any other squad.

    Members already in the squad are left alone. Returns the IDs added.

    Raises:
        SquadError: Unknown squad, or not enough free slots for everyone.
    """
    when = now if now is not None else int(time.time())
    unique = list(dict.fromkeys(user_ids))
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            squads = await _load_squads(db, op_id)
            target = next((s for s in squads if s.id == squad_id), None)
            if target is None:
                raise SquadError("That squad no longer exists.")
            adding = [u for u in unique if u not in target.members]
            if len(adding) > target.free:
                raise SquadError(
                    f"{target.name} has {target.free} free slot(s) of {target.slots}; "
                    f"can't add {len(adding)}."
                )
            for user_id in adding:
                await db.execute(
                    """
                    INSERT INTO op_squad_members (op_id, squad_id, user_id, assigned_by, assigned_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(op_id, user_id) DO UPDATE SET
                        squad_id = excluded.squad_id,
                        assigned_by = excluded.assigned_by,
                        assigned_at = excluded.assigned_at
                    """,
                    (op_id, squad_id, user_id, actor_id, when),
                )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return adding


async def set_members(
    op_id: int, squad_id: int, user_ids: list[int], actor_id: int
) -> tuple[list[int], list[int]]:
    """Make a squad hold exactly ``user_ids`` (used by the roster picker).

    Returns (added, removed).

    Raises:
        SquadError: More members than slots, or unknown squad.
    """
    squads = await list_squads(op_id)
    target = next((s for s in squads if s.id == squad_id), None)
    if target is None:
        raise SquadError("That squad no longer exists.")
    wanted = list(dict.fromkeys(user_ids))
    if len(wanted) > target.slots:
        raise SquadError(f"{target.name} only has {target.slots} slots.")
    removed = [u for u in target.members if u not in wanted]
    for user_id in removed:
        await unassign(op_id, user_id)
    added = await assign(op_id, squad_id, wanted, actor_id)
    return added, removed


async def unassign(op_id: int, user_id: int) -> bool:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "DELETE FROM op_squad_members WHERE op_id = ? AND user_id = ?",
            (op_id, user_id),
        )
        await db.commit()
        return bool(cursor.rowcount)


async def set_channel(op_id: int, squad_id: int, channel_id: int | None) -> None:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "UPDATE op_squads SET channel_id = ? WHERE id = ? AND op_id = ?",
            (channel_id, squad_id, op_id),
        )
        await db.commit()
        if not cursor.rowcount:
            raise SquadError("That squad no longer exists.")


async def set_roster_message(op_id: int, channel_id: int, message_id: int) -> None:
    async with Database.get_connection() as db:
        await db.execute(
            "UPDATE ops SET roster_channel_id = ?, roster_message_id = ? WHERE id = ?",
            (channel_id, message_id, op_id),
        )
        await db.commit()


async def get_roster_message(op_id: int) -> tuple[int, int] | None:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT roster_channel_id, roster_message_id FROM ops WHERE id = ?",
            (op_id,),
        )
        row = await cursor.fetchone()
    if row is None or row[0] is None or row[1] is None:
        return None
    return int(row[0]), int(row[1])
