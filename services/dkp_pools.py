"""DKP pools: separate point balances (and rules) per TEST sub-group.

Pool 0 is every guild's built-in **Main** pool. It has no row in
``dkp_pools`` and can't be renamed or archived, so a guild that never
creates a pool keeps working exactly as before. Extra pools are rows in
``dkp_pools``; each can name a member role (who belongs to the group, used
for the weekly allowance) and an officer role (who may award, subtract and
change rules in that pool without being a server moderator).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from services.db.database import Database
from services.dkp_service import MAIN_POOL_ID, DkpError
from utils.logging import get_logger

logger = get_logger(__name__)

MAIN_POOL_NAME = "Main"
MAX_POOL_NAME = 32
MAX_POOL_DESCRIPTION = 200
MAX_POOLS = 25  # Discord autocomplete and select menus show at most 25


@dataclass(slots=True, frozen=True)
class Pool:
    """One DKP pool."""

    id: int
    guild_id: int
    name: str
    description: str = ""
    member_role_id: int | None = None
    officer_role_id: int | None = None
    active: bool = True

    @property
    def is_main(self) -> bool:
        return self.id == MAIN_POOL_ID


def main_pool(guild_id: int) -> Pool:
    return Pool(
        id=MAIN_POOL_ID,
        guild_id=guild_id,
        name=MAIN_POOL_NAME,
        description="Server-wide points",
    )


def _row_to_pool(row: Any) -> Pool:
    return Pool(
        id=int(row[0]),
        guild_id=int(row[1]),
        name=str(row[2]),
        description=str(row[3] or ""),
        member_role_id=int(row[4]) if row[4] is not None else None,
        officer_role_id=int(row[5]) if row[5] is not None else None,
        active=bool(row[6]),
    )


_COLUMNS = "id, guild_id, name, description, member_role_id, officer_role_id, active"


def _clean_name(name: str) -> str:
    cleaned = " ".join(name.split())
    if not cleaned:
        raise DkpError("A pool needs a name.")
    if len(cleaned) > MAX_POOL_NAME:
        raise DkpError(f"Pool names can be at most {MAX_POOL_NAME} characters.")
    if cleaned.casefold() == MAIN_POOL_NAME.casefold():
        raise DkpError(f"'{MAIN_POOL_NAME}' is the built-in pool's name.")
    return cleaned


def _clean_description(description: str) -> str:
    cleaned = description.strip()
    if len(cleaned) > MAX_POOL_DESCRIPTION:
        raise DkpError(
            f"Descriptions can be at most {MAX_POOL_DESCRIPTION} characters."
        )
    return cleaned


async def list_pools(guild_id: int, *, include_archived: bool = False) -> list[Pool]:
    """Return the Main pool followed by the guild's other pools, by name."""
    query = f"SELECT {_COLUMNS} FROM dkp_pools WHERE guild_id = ?"
    if not include_archived:
        query += " AND active = 1"
    query += " ORDER BY name COLLATE NOCASE"
    async with Database.get_connection() as db:
        cursor = await db.execute(query, (guild_id,))
        rows = await cursor.fetchall()
    return [main_pool(guild_id), *(_row_to_pool(r) for r in rows)]


async def get_pool(guild_id: int, pool_id: int) -> Pool | None:
    """Return a pool by ID (including archived ones), or None."""
    if pool_id == MAIN_POOL_ID:
        return main_pool(guild_id)
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"SELECT {_COLUMNS} FROM dkp_pools WHERE guild_id = ? AND id = ?",
            (guild_id, pool_id),
        )
        row = await cursor.fetchone()
    return _row_to_pool(row) if row else None


async def find_pool(guild_id: int, name: str | None) -> Pool:
    """Resolve a pool by name (case-insensitive); ``None`` or blank means Main.

    Raises:
        DkpError: No active pool has that name.
    """
    if name is None or not name.strip():
        return main_pool(guild_id)
    wanted = " ".join(name.split())
    if wanted.casefold() == MAIN_POOL_NAME.casefold():
        return main_pool(guild_id)
    async with Database.get_connection() as db:
        cursor = await db.execute(
            f"SELECT {_COLUMNS} FROM dkp_pools "
            "WHERE guild_id = ? AND name = ? COLLATE NOCASE AND active = 1",
            (guild_id, wanted),
        )
        row = await cursor.fetchone()
    if row is None:
        raise DkpError(f"There's no DKP pool called '{wanted}'.")
    return _row_to_pool(row)


async def create_pool(
    guild_id: int,
    name: str,
    actor_id: int,
    *,
    description: str = "",
    member_role_id: int | None = None,
    officer_role_id: int | None = None,
) -> Pool:
    """Create a pool.

    Raises:
        DkpError: Bad name, duplicate name, or too many pools.
    """
    cleaned = _clean_name(name)
    desc = _clean_description(description)
    async with Database.get_connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM dkp_pools WHERE guild_id = ? AND active = 1",
                (guild_id,),
            )
            row = await cursor.fetchone()
            if row and int(row[0]) >= MAX_POOLS - 1:
                raise DkpError(f"A server can have at most {MAX_POOLS} pools.")
            try:
                cursor = await db.execute(
                    """
                    INSERT INTO dkp_pools
                        (guild_id, name, description, member_role_id,
                         officer_role_id, created_by)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        guild_id,
                        cleaned,
                        desc,
                        member_role_id,
                        officer_role_id,
                        actor_id,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise DkpError(
                    f"A pool called '{cleaned}' already exists (it may be archived)."
                ) from exc
            pool_id = int(cursor.lastrowid or 0)
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    logger.info(
        "DKP pool created",
        extra={"guild_id": guild_id, "pool_id": pool_id, "actor_id": actor_id},
    )
    return Pool(
        id=pool_id,
        guild_id=guild_id,
        name=cleaned,
        description=desc,
        member_role_id=member_role_id,
        officer_role_id=officer_role_id,
    )


_UNSET: Any = object()


async def update_pool(
    guild_id: int,
    pool_id: int,
    actor_id: int,
    *,
    name: str | None = None,
    description: str | None = None,
    member_role_id: int | None = _UNSET,
    officer_role_id: int | None = _UNSET,
    active: bool | None = None,
) -> Pool:
    """Change a pool's name, description, roles or archived state.

    Role arguments left out are kept; pass ``None`` to clear a role.

    Raises:
        DkpError: Main pool, unknown pool, or bad/duplicate name.
    """
    if pool_id == MAIN_POOL_ID:
        raise DkpError(f"The {MAIN_POOL_NAME} pool can't be changed.")
    current = await get_pool(guild_id, pool_id)
    if current is None:
        raise DkpError("That pool doesn't exist.")
    updated = Pool(
        id=current.id,
        guild_id=guild_id,
        name=_clean_name(name) if name is not None else current.name,
        description=(
            _clean_description(description)
            if description is not None
            else current.description
        ),
        member_role_id=(
            current.member_role_id if member_role_id is _UNSET else member_role_id
        ),
        officer_role_id=(
            current.officer_role_id if officer_role_id is _UNSET else officer_role_id
        ),
        active=current.active if active is None else active,
    )
    async with Database.get_connection() as db:
        if updated.active and not current.active:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM dkp_pools WHERE guild_id = ? AND active = 1",
                (guild_id,),
            )
            row = await cursor.fetchone()
            if row and int(row[0]) >= MAX_POOLS - 1:
                raise DkpError(f"A server can have at most {MAX_POOLS} pools.")
        try:
            await db.execute(
                """
                UPDATE dkp_pools SET name = ?, description = ?, member_role_id = ?,
                    officer_role_id = ?, active = ?
                WHERE guild_id = ? AND id = ?
                """,
                (
                    updated.name,
                    updated.description,
                    updated.member_role_id,
                    updated.officer_role_id,
                    int(updated.active),
                    guild_id,
                    pool_id,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise DkpError(f"A pool called '{updated.name}' already exists.") from exc
        if not updated.active:
            # A restored pool starts a fresh week instead of decaying at once
            await db.execute(
                "DELETE FROM dkp_pool_jobs WHERE guild_id = ? AND pool_id = ?",
                (guild_id, pool_id),
            )
        await db.commit()
    logger.info(
        "DKP pool updated",
        extra={"guild_id": guild_id, "pool_id": pool_id, "actor_id": actor_id},
    )
    return updated


async def pool_names(guild_id: int) -> dict[int, str]:
    """Map every pool ID (archived too) to its name, for history displays."""
    pools = await list_pools(guild_id, include_archived=True)
    return {p.id: p.name for p in pools}
