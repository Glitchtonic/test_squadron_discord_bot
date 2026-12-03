"""DKP rules (modifiers) that decide what an op pays.

Rules are stored per guild as JSON in ``guild_settings`` under ``dkp.rules``.
Each op copies the rules in force when it starts, so changing a rule later
never changes an old op's payout.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from typing import Any

from services.db.database import Database
from utils.logging import get_logger

logger = get_logger(__name__)

RULES_KEY = "dkp.rules"


@dataclass(slots=True)
class OpsRules:
    """Every DKP modifier an op payout can use.

    AI Notes:
        A modifier is "active" when its ``*_on`` flag is True. Amounts are
        kept even when a modifier is off, so turning it back on restores the
        last value. Add new fields with a default so stored JSON from older
        versions still loads.
    """

    # Earning
    attend_on: bool = True
    attend_amount: int = 10
    attend_threshold_pct: int = 50
    partial_on: bool = True
    ready_on: bool = True
    ready_amount: int = 5
    leader_on: bool = True
    leader_amount: int = 5
    in_game_on: bool = True
    in_game_amount: int = 3
    hourly_on: bool = False
    hourly_amount: int = 2
    # Penalties
    trap_on: bool = True
    afk_on: bool = False
    afk_amount: int = 2
    # Limits and checks
    require_voice_on: bool = True
    cap_on: bool = False
    cap_amount: int = 500
    game_name: str = "Star Citizen"

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> OpsRules:
        """Build rules from stored data, ignoring unknown or mistyped keys."""
        rules = cls()
        if not data:
            return rules
        for f in fields(cls):
            if f.name not in data:
                continue
            current = getattr(rules, f.name)
            value = data[f.name]
            if isinstance(current, bool):
                if isinstance(value, bool):
                    setattr(rules, f.name, value)
            elif isinstance(current, int):
                if isinstance(value, int) and not isinstance(value, bool):
                    setattr(rules, f.name, value)
            elif isinstance(current, str) and isinstance(value, str) and value.strip():
                setattr(rules, f.name, value.strip()[:100])
        return rules

    @classmethod
    def from_json(cls, raw: str | None) -> OpsRules:
        try:
            data = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            data = None
        return cls.from_dict(data if isinstance(data, dict) else None)


@dataclass(slots=True, frozen=True)
class Modifier:
    """Display metadata for one modifier (used by /op rules and the dashboard)."""

    key: str
    label: str
    flag: str
    amount: str | None
    describe: str


MODIFIERS: tuple[Modifier, ...] = (
    Modifier(
        "attend",
        "Op attendance",
        "attend_on",
        "attend_amount",
        "+{attend_amount} if present for {attend_threshold_pct}% of the op",
    ),
    Modifier(
        "partial",
        "Late join / early leave",
        "partial_on",
        None,
        "Pro-rata attendance below the threshold",
    ),
    Modifier(
        "ready",
        "Ready check response",
        "ready_on",
        "ready_amount",
        "Normal checks pay their amount (default +{ready_amount})",
    ),
    Modifier(
        "leader",
        "Op leader bonus",
        "leader_on",
        "leader_amount",
        "+{leader_amount} for the op leader",
    ),
    Modifier(
        "in_game",
        "In-game verified",
        "in_game_on",
        "in_game_amount",
        "+{in_game_amount} if Discord showed {game_name} during the op",
    ),
    Modifier(
        "hourly",
        "Time in voice",
        "hourly_on",
        "hourly_amount",
        "+{hourly_amount} per full hour in the op channels",
    ),
    Modifier(
        "trap",
        "Trap ready checks",
        "trap_on",
        None,
        "Pressing Ready on a trap check costs its amount",
    ),
    Modifier(
        "afk",
        "AFK penalty",
        "afk_on",
        "afk_amount",
        "-{afk_amount} for each normal check ignored while in voice",
    ),
    Modifier(
        "require_voice",
        "Must be in voice to ready up",
        "require_voice_on",
        None,
        "The Ready button refuses anyone not in the op's channels",
    ),
    Modifier(
        "cap", "Balance cap", "cap_on", "cap_amount", "Balances stop at {cap_amount}"
    ),
)

MODIFIER_BY_KEY = {m.key: m for m in MODIFIERS}


def describe(rules: OpsRules, modifier: Modifier) -> str:
    return modifier.describe.format(**asdict(rules))


def is_active(rules: OpsRules, modifier: Modifier) -> bool:
    return bool(getattr(rules, modifier.flag))


def apply_change(
    rules: OpsRules, key: str, enabled: bool | None, amount: int | None
) -> OpsRules:
    """Return a copy of ``rules`` with one modifier switched and/or re-priced.

    Raises:
        ValueError: Unknown modifier, or an amount for one that has none.
    """
    modifier = MODIFIER_BY_KEY.get(key)
    if modifier is None:
        raise ValueError(f"Unknown modifier '{key}'.")
    updated = OpsRules.from_dict(asdict(rules))
    if enabled is not None:
        setattr(updated, modifier.flag, enabled)
    if amount is not None:
        if modifier.amount is None:
            raise ValueError(f"'{modifier.label}' has no amount to set.")
        if not 0 <= amount <= 100_000:
            raise ValueError("Amount must be between 0 and 100,000.")
        setattr(updated, modifier.amount, amount)
    return updated


async def get_rules(guild_id: int) -> OpsRules:
    """Load a guild's rules, falling back to defaults."""
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT value FROM guild_settings WHERE guild_id = ? AND key = ?",
            (guild_id, RULES_KEY),
        )
        row = await cursor.fetchone()
    return OpsRules.from_json(row[0] if row else None)


async def save_rules(guild_id: int, rules: OpsRules, actor_id: int) -> None:
    """Store a guild's rules and record the change in the settings audit log."""
    new_value = rules.to_json()
    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT value FROM guild_settings WHERE guild_id = ? AND key = ?",
            (guild_id, RULES_KEY),
        )
        row = await cursor.fetchone()
        old_value = row[0] if row else None
        await db.execute(
            """
            INSERT INTO guild_settings (guild_id, key, value) VALUES (?, ?, ?)
            ON CONFLICT(guild_id, key) DO UPDATE SET value = excluded.value
            """,
            (guild_id, RULES_KEY, new_value),
        )
        await db.execute(
            """
            INSERT INTO guild_settings_audit
                (guild_id, key, old_value, new_value, changed_by_user_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (guild_id, RULES_KEY, old_value, new_value, actor_id),
        )
        await db.commit()
    logger.info("DKP rules updated", extra={"guild_id": guild_id, "actor_id": actor_id})
