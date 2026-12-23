"""Squads for ops: reusable templates, slot limits and who is in each squad.

A template is a named list of squads with slot counts (for example
"Mining: Lasers 4, Haulers 2, Escort 3"). Applying it to an op creates that
op's squads. Each member can be in one squad per op; assigning them to
another squad moves them. Squads can be tied to a voice channel so officers
can move everyone into place with one command.

Any squad can have roles with caps: "Alpha [Medic, Rifle x3]" gives Alpha
one Medic and three Rifle spots, and each member fills one spot. Any squad
can also be put on a ship by name ("Bravo on Polaris [Pilot, Gunner x2]"),
so several squads can share one big ship. Members pick a squad or role
themselves, or let ``autofill`` place them in the emptiest open spot.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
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

KIND_SQUAD = "squad"
KIND_SHIP = "ship"
DEFAULT_SEAT = "Crew"
MAX_ROLE_NAME = 24

_SPEC_PART = re.compile(r"^(?P<name>.+?)\s*[:=]?\s*(?P<slots>\d+)$")
_SHIP_PART = re.compile(
    r"^(?P<name>.+?)\s*(?:[:=]?\s*(?P<slots>\d+))?\s*\[(?P<roles>[^\]]*)\]$"
)
_ON_SHIP = re.compile(r"\s+on\s+|\s*@\s*", re.IGNORECASE)
_ROLE_PART = re.compile(r"^(?P<role>.+?)(?:\s*[x×*]\s*(?P<count>\d+))?$")


class SquadError(Exception):
    """Raised when a squad change is rejected."""


@dataclass(slots=True, frozen=True)
class SquadSpec:
    """A squad (``roles`` empty) or a ship whose seats are ``roles``."""

    name: str
    slots: int
    roles: tuple[str, ...] = ()
    ship: str | None = None

    @property
    def kind(self) -> str:
        return KIND_SHIP if self.ship else KIND_SQUAD


@dataclass(slots=True)
class Squad:
    id: int
    op_id: int
    name: str
    slots: int
    channel_id: int | None
    position: int
    members: list[int] = field(default_factory=list)
    roles: tuple[str, ...] = ()
    seats: dict[int, str] = field(default_factory=dict)
    ship: str | None = None

    @property
    def label(self) -> str:
        """The name, plus " · <ship>" for a squad on a ship."""
        return f"{self.name} · {self.ship}" if self.ship else self.name

    @property
    def has_roles(self) -> bool:
        return bool(self.roles)

    @property
    def kind(self) -> str:
        return KIND_SHIP if self.ship else KIND_SQUAD

    @property
    def full(self) -> bool:
        return len(self.members) >= self.slots

    @property
    def free(self) -> int:
        return max(self.slots - len(self.members), 0)

    def open_seats(self) -> dict[str, int]:
        """Free seats per role, in the ship's seat order (empty for squads)."""
        taken = Counter(self.seats.get(u) for u in self.members)
        free: dict[str, int] = {}
        for role, total in Counter(self.roles).items():
            left = total - taken.get(role, 0)
            if left > 0:
                free[role] = left
        return free

    def match_role(self, text: str) -> str | None:
        wanted = " ".join(text.split()).casefold()
        return next((r for r in self.roles if r.casefold() == wanted), None)


@dataclass(slots=True, frozen=True)
class Template:
    id: int
    guild_id: int
    name: str
    squads: tuple[SquadSpec, ...]


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _split_parts(text: str) -> list[str]:
    """Split on commas, semicolons and newlines that aren't inside [...]."""
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for char in text:
        if char == "[":
            depth += 1
        elif char == "]":
            depth = max(depth - 1, 0)
        if char in ",;\n" and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return [p.strip() for p in parts if p.strip()]


def parse_roles(name: str, text: str, slots: int | None) -> tuple[str, ...]:
    """Expand "Pilot, Gunner x4" into one seat per role.

    When ``slots`` is more than the roles listed, the rest are Crew seats.
    """
    seats: list[str] = []
    for chunk in (c.strip() for c in text.split(",")):
        if not chunk:
            continue
        match = _ROLE_PART.match(chunk)
        assert match is not None  # the pattern matches any non-empty text
        role = " ".join(match.group("role").split())
        count = int(match.group("count") or 1)
        if len(role) > MAX_ROLE_NAME:
            raise SquadError(
                f"{name}: seat names must be up to {MAX_ROLE_NAME} characters."
            )
        if count < 1:
            raise SquadError(f"{name}: {role} needs at least 1 seat.")
        existing = next((r for r in seats if r.casefold() == role.casefold()), role)
        seats.extend([existing] * count)
    if slots is not None:
        if slots < len(seats):
            raise SquadError(f"{name} lists {len(seats)} seats but only {slots} slots.")
        seats.extend([DEFAULT_SEAT] * (slots - len(seats)))
    if not seats:
        raise SquadError(f'{name}: list its seats, like "{name} [Pilot, Gunner x2]".')
    return tuple(seats)


def _split_ship(raw: str) -> tuple[str, str | None]:
    """ "Alpha on Polaris" -> ("Alpha", "Polaris")."""
    name = " ".join(raw.split()).strip(":=")
    pieces = _ON_SHIP.split(name, maxsplit=1)
    if len(pieces) == 2 and pieces[0].strip() and pieces[1].strip():
        ship = pieces[1].strip()
        if len(ship) > MAX_SQUAD_NAME:
            raise SquadError(f"Ship names must be up to {MAX_SQUAD_NAME} characters.")
        return pieces[0].strip(), ship
    return name, None


def _parse_part(part: str) -> SquadSpec:
    seated = _SHIP_PART.match(part)
    if seated is not None:
        name, ship = _split_ship(seated.group("name"))
        slots = int(seated.group("slots")) if seated.group("slots") else None
        roles = parse_roles(name or part, seated.group("roles"), slots)
        return SquadSpec(name, len(roles), roles, ship)
    match = _SPEC_PART.match(part)
    if match is None:
        raise SquadError(
            f'"{part}" needs a slot count, like "{part}:4", '
            f'or seats, like "{part} [Pilot, Gunner x2]".'
        )
    name, ship = _split_ship(match.group("name"))
    return SquadSpec(name, int(match.group("slots")), ship=ship)


def parse_spec(text: str) -> list[SquadSpec]:
    """Parse "Alpha:4, Bravo 4, Polaris [Pilot, Gunner x4]" into specs.

    Squads: separators between name and count can be ``:``, ``=`` or a
    space. Ships: seats in brackets, "Role xN" for several of one role; an
    optional count before the brackets pads the rest with Crew seats.
    Groups are separated by commas, semicolons or new lines.

    Raises:
        SquadError: Empty, malformed, too many squads, bad slots or
            duplicate names.
    """
    parts = _split_parts(text)
    if not parts:
        raise SquadError('List squads like "Alpha:4, Bravo:4, Medics:2".')
    if len(parts) > MAX_SQUADS:
        raise SquadError(f"An op can have at most {MAX_SQUADS} squads.")
    specs: list[SquadSpec] = []
    seen: set[str] = set()
    for part in parts:
        spec = _parse_part(part)
        name, slots = spec.name, spec.slots
        if not name or len(name) > MAX_SQUAD_NAME:
            raise SquadError(f"Squad names must be 1 to {MAX_SQUAD_NAME} characters.")
        if not 1 <= slots <= MAX_SLOTS:
            raise SquadError(f"{name}: slots must be between 1 and {MAX_SLOTS}.")
        if name.casefold() in seen:
            raise SquadError(f'Squad "{name}" is listed twice.')
        seen.add(name.casefold())
        specs.append(spec)
    return specs


def format_roles(roles: tuple[str, ...] | list[str]) -> str:
    """A seat list as "Pilot, Gunner x4" (keeps first-seen order)."""
    return ", ".join(
        f"{role} x{count}" if count > 1 else role
        for role, count in Counter(roles).items()
    )


def format_spec(specs: list[SquadSpec] | tuple[SquadSpec, ...]) -> str:
    def one(spec: SquadSpec) -> str:
        name = f"{spec.name} on {spec.ship}" if spec.ship else spec.name
        return (
            f"{name} [{format_roles(spec.roles)}]"
            if spec.roles
            else f"{name}:{spec.slots}"
        )

    return ", ".join(one(s) for s in specs)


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
        squads=tuple(
            SquadSpec(
                str(s["name"]),
                int(s["slots"]),
                tuple(s.get("roles") or ()),
                s.get("ship") or None,
            )
            for s in raw
        ),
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
    payload = json.dumps(
        [
            {
                "name": s.name,
                "slots": s.slots,
                **({"roles": list(s.roles)} if s.roles else {}),
                **({"ship": s.ship} if s.ship else {}),
            }
            for s in specs
        ]
    )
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
                        "UPDATE op_squads SET name = ?, slots = ?, position = ?, "
                        "kind = ?, roles_json = ?, ship = ? WHERE id = ?",
                        (
                            spec.name,
                            spec.slots,
                            position,
                            spec.kind,
                            _roles_json(spec.roles),
                            spec.ship,
                            existing.id,
                        ),
                    )
                    keep.add(existing.id)
                    existing.roles = spec.roles
                    await _reseat(db, existing)
                else:
                    await db.execute(
                        "INSERT INTO op_squads "
                        "(op_id, name, slots, position, kind, roles_json, ship) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            op_id,
                            spec.name,
                            spec.slots,
                            position,
                            spec.kind,
                            _roles_json(spec.roles),
                            spec.ship,
                        ),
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


def _roles_json(roles: tuple[str, ...]) -> str | None:
    return json.dumps(list(roles)) if roles else None


async def _reseat(db: Any, squad: Squad) -> None:
    """Fit a kept group's members to its (possibly new) seats.

    Members keep their seat while that role still has room; the rest take
    the first free seats in order. Plain squads clear seats.
    """
    if not squad.roles:
        await db.execute(
            "UPDATE op_squad_members SET role = NULL WHERE squad_id = ?", (squad.id,)
        )
        squad.seats = {}
        return
    room = Counter(squad.roles)
    seats: dict[int, str] = {}
    for user_id in squad.members:
        role = squad.match_role(squad.seats.get(user_id) or "")
        if role is not None and room[role] > 0:
            seats[user_id] = role
            room[role] -= 1
    for user_id in squad.members:
        if user_id in seats:
            continue
        role = next(r for r in squad.roles if room[r] > 0)
        seats[user_id] = role
        room[role] -= 1
    for user_id, role in seats.items():
        await db.execute(
            "UPDATE op_squad_members SET role = ? WHERE squad_id = ? AND user_id = ?",
            (role, squad.id, user_id),
        )
    squad.seats = seats


async def _load_squads(db: Any, op_id: int) -> list[Squad]:
    cursor = await db.execute(
        "SELECT id, op_id, name, slots, channel_id, position, roles_json, ship "
        "FROM op_squads "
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
            roles=tuple(json.loads(r[6])) if r[6] else (),
            ship=str(r[7]) if r[7] else None,
        )
        for r in await cursor.fetchall()
    ]
    by_id = {s.id: s for s in squads}
    cursor = await db.execute(
        "SELECT squad_id, user_id, role FROM op_squad_members WHERE op_id = ? "
        "ORDER BY assigned_at, user_id",
        (op_id,),
    )
    for squad_id, user_id, role in await cursor.fetchall():
        squad = by_id.get(int(squad_id))
        if squad is not None:
            squad.members.append(int(user_id))
            if squad.roles and role:
                squad.seats[int(user_id)] = str(role)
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
    raise SquadError(f'No squad or ship called "{name}". Groups: {names}.')


async def assign(
    op_id: int,
    squad_id: int,
    user_ids: list[int],
    actor_id: int,
    *,
    role: str | None = None,
    now: int | None = None,
) -> list[int]:
    """Put members in a squad or ship, moving them out of any other group.

    On a ship each member takes a seat: ``role`` picks it (members already
    aboard switch seats), otherwise they get the first free seats. Members
    already in the group with no new seat asked are left alone. Returns the
    IDs added or moved to a new seat.

    Raises:
        SquadError: Unknown squad, unknown seat, or not enough free slots
            or seats for everyone.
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
            seats = _pick_seats(target, unique, adding, role)
            changed = [u for u in unique if u in adding or u in seats]
            for user_id in changed:
                await db.execute(
                    """
                    INSERT INTO op_squad_members
                        (op_id, squad_id, user_id, assigned_by, assigned_at, role)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(op_id, user_id) DO UPDATE SET
                        squad_id = excluded.squad_id,
                        assigned_by = excluded.assigned_by,
                        assigned_at = excluded.assigned_at,
                        role = excluded.role
                    """,
                    (op_id, squad_id, user_id, actor_id, when, seats.get(user_id)),
                )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return changed


def _pick_seats(
    target: Squad, unique: list[int], adding: list[int], role: str | None
) -> dict[int, str]:
    """Seats for members joining (or switching seats on) a ship."""
    if not target.roles:
        if role:
            raise SquadError(
                f'{target.name} has no roles; give it some like "{target.name} [Medic, Rifle x3]".'
            )
        return {}
    free = target.open_seats()
    if role is None:
        seats: dict[int, str] = {}
        for user_id in adding:
            pick = next(r for r, n in free.items() if n > 0)
            seats[user_id] = pick
            free[pick] -= 1
        return seats
    wanted = target.match_role(role)
    if wanted is None:
        raise SquadError(
            f'{target.name} has no "{role}" role. Roles: {format_roles(target.roles)}.'
        )
    moving = [u for u in unique if target.seats.get(u) != wanted]
    if len(moving) > free.get(wanted, 0):
        raise SquadError(
            f"{target.name} has {free.get(wanted, 0)} free {wanted} spot(s); "
            f"can't add {len(moving)}."
        )
    return dict.fromkeys(moving, wanted)


def plan_autofill(
    squads: list[Squad],
    user_ids: list[int],
    *,
    role: str | None = None,
    squad_id: int | None = None,
) -> list[tuple[int, int, str | None]]:
    """Where auto-fill would put each member: ``(user_id, squad_id, role)``.

    Members already in a squad are skipped. Each goes to the open squad with
    the most free spots (ties go to the earlier squad), taking ``role`` if
    asked, else that squad's first open role. Members who don't fit are left
    out.
    """
    placed = {u for s in squads for u in s.members}
    free = {s.id: s.free for s in squads}
    open_roles = {s.id: Counter(s.open_seats()) for s in squads if s.roles}
    plan: list[tuple[int, int, str | None]] = []
    for user_id in dict.fromkeys(user_ids):
        if user_id in placed:
            continue
        best: tuple[int, int, str | None] | None = None
        best_score = (0, 0)
        for position, squad in enumerate(squads):
            if free[squad.id] <= 0 or (squad_id is not None and squad.id != squad_id):
                continue
            seat: str | None = None
            if squad.roles:
                left = open_roles[squad.id]
                if role is not None:
                    seat = squad.match_role(role)
                    if seat is None or left[seat] <= 0:
                        continue
                else:
                    seat = next((r for r in squad.roles if left[r] > 0), None)
                    if seat is None:
                        continue
            elif role is not None:
                continue
            score = (free[squad.id], -position)
            if best is None or score > best_score:
                best, best_score = (user_id, squad.id, seat), score
        if best is None:
            continue
        plan.append(best)
        free[best[1]] -= 1
        if best[2] is not None:
            open_roles[best[1]][best[2]] -= 1
        placed.add(user_id)
    return plan


async def autofill(
    op_id: int,
    user_ids: list[int],
    actor_id: int,
    *,
    role: str | None = None,
    squad_id: int | None = None,
) -> list[tuple[int, int, str | None]]:
    """Place members in open spots (see :func:`plan_autofill`).

    Returns the placements made; members who didn't fit, or whose spot was
    taken by someone else in the meantime, are not in it.
    """
    squads = await list_squads(op_id)
    placed: list[tuple[int, int, str | None]] = []
    for user_id, target, seat in plan_autofill(
        squads, user_ids, role=role, squad_id=squad_id
    ):
        try:
            await assign(op_id, target, [user_id], actor_id, role=seat)
        except SquadError:
            continue
        placed.append((user_id, target, seat))
    return placed


async def switch(
    op_id: int, user_id: int, *, role: str | None = None
) -> tuple[int, str | None]:
    """Move a member to the best open spot, keeping their old one if none fits.

    Returns the squad ID and role they ended up in.

    Raises:
        SquadError: No open spot (nothing changes).
    """
    squads = await list_squads(op_id)
    for squad in squads:
        if user_id in squad.members:
            squad.members.remove(user_id)
            squad.seats.pop(user_id, None)
    plan = plan_autofill(squads, [user_id], role=role)
    if not plan:
        raise SquadError(
            f"No open {role} spot left." if role else "Every squad is full."
        )
    _user, squad_id, seat = plan[0]
    await assign(op_id, squad_id, [user_id], user_id, role=seat)
    return squad_id, seat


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


async def rename_squad(op_id: int, squad_id: int, new_name: str) -> Squad:
    """Rename one of an op's squads or ships.

    Raises:
        SquadError: Bad or duplicate name, or unknown squad.
    """
    name, ship = _split_ship(new_name)
    if not name or len(name) > MAX_SQUAD_NAME:
        raise SquadError(f"Squad names must be 1 to {MAX_SQUAD_NAME} characters.")
    squads = await list_squads(op_id)
    target = next((s for s in squads if s.id == squad_id), None)
    if target is None:
        raise SquadError("That squad no longer exists.")
    if any(s.id != squad_id and s.name.casefold() == name.casefold() for s in squads):
        raise SquadError(f'There is already a squad called "{name}".')
    async with Database.get_connection() as db:
        await db.execute(
            "UPDATE op_squads SET name = ?, ship = COALESCE(?, ship) WHERE id = ?",
            (name, ship, squad_id),
        )
        await db.commit()
    target.name = name
    target.ship = ship or target.ship
    return target


async def set_ship(op_id: int, squad_id: int, ship: str | None) -> None:
    """Put a squad on a ship by name, or take it off (``None``)."""
    cleaned = " ".join(ship.split()) if ship else None
    if cleaned is not None and len(cleaned) > MAX_SQUAD_NAME:
        raise SquadError(f"Ship names must be up to {MAX_SQUAD_NAME} characters.")
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "UPDATE op_squads SET ship = ? WHERE id = ? AND op_id = ?",
            (cleaned or None, squad_id, op_id),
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


# ---------------------------------------------------------------------------
# DM preferences
# ---------------------------------------------------------------------------


async def set_dms(guild_id: int, user_id: int, *, enabled: bool) -> None:
    """Turn squad DMs on or off for a member (they're on by default)."""
    async with Database.get_connection() as db:
        if enabled:
            await db.execute(
                "DELETE FROM op_dm_optout WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
        else:
            await db.execute(
                "INSERT OR IGNORE INTO op_dm_optout (guild_id, user_id) VALUES (?, ?)",
                (guild_id, user_id),
            )
        await db.commit()


async def dm_opted_out(guild_id: int) -> set[int]:
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT user_id FROM op_dm_optout WHERE guild_id = ?", (guild_id,)
        )
        return {int(r[0]) for r in await cursor.fetchall()}
