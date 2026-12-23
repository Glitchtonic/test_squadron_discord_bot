"""Saved voice feature settings must reach Discord as real allow/deny bits."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from helpers.voice_permissions import _apply_voice_feature_settings
from helpers.voice_utils import set_voice_feature_setting

if TYPE_CHECKING:
    import discord


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize(
    ("feature", "permission", "allowed_when_enabled"),
    [
        ("priority_speaker", "priority_speaker", True),
        ("soundboard", "use_soundboard", True),
        ("ptt", "use_voice_activation", False),
    ],
)
async def test_saved_feature_sets_permission_bit(
    temp_db: str,
    feature: str,
    permission: str,
    allowed_when_enabled: bool,
    enabled: bool,
) -> None:
    """SQLite's 0/1 must not be handed to PermissionOverwrite, which ignores it."""
    await set_voice_feature_setting(feature, 3, 4, "user", enabled, 1, 2)
    member = object()
    guild = MagicMock()
    guild.get_member.return_value = member
    overwrites: dict[Any, discord.PermissionOverwrite] = {}

    await _apply_voice_feature_settings(overwrites, guild, 3, 1, 2)

    allow, deny = overwrites[member].pair()
    expected = allow if enabled == allowed_when_enabled else deny
    assert getattr(expected, permission) is True
