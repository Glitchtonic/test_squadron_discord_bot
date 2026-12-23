"""Tests for choosing a channel's settings after claiming it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import pytest_asyncio

from cogs.voice.commands import VoiceCommands
from helpers.permissions_helper import store_permit_reject_in_db
from helpers.views import ClaimSettingsView
from helpers.voice_repo import snapshot_user_voice_settings
from helpers.voice_utils import set_voice_feature_setting, update_channel_settings
from services.db.repository import BaseRepository
from tests.voice_test_helpers import (
    create_voice_service_with_bot,
    shutdown_voice_service_with_bot,
)
from utils.types import VoiceChannelResult

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

GUILD_ID = 1
JTC_ID = 2
CHANNEL_ID = 50
OLD_OWNER_ID = 10
CLAIMER_ID = 11
FRIEND_ID = 12
RIVAL_ID = 13


def _member(user_id: int, guild: Any) -> Any:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.display_name = f"user{user_id}"
    member.guild = guild
    member.roles = []
    return member


@pytest_asyncio.fixture
async def env(temp_db: str) -> AsyncIterator[SimpleNamespace]:
    """A channel whose owner left, claimed by someone with their own settings."""
    service, _, config_service = await create_voice_service_with_bot()

    guild = MagicMock()
    guild.id = GUILD_ID
    guild.default_role = MagicMock(spec=discord.Role)
    members = {
        user_id: _member(user_id, guild)
        for user_id in (OLD_OWNER_ID, CLAIMER_ID, FRIEND_ID, RIVAL_ID)
    }
    guild.me = _member(99, guild)
    guild.get_member.side_effect = members.get

    category = MagicMock()
    category.permissions_for.return_value = discord.Permissions.all()
    jtc = MagicMock(spec=discord.VoiceChannel)
    jtc.user_limit = 7
    jtc.overwrites = {guild.default_role: discord.PermissionOverwrite(stream=False)}

    channel = MagicMock(spec=discord.VoiceChannel)
    channel.id = CHANNEL_ID
    channel.guild = guild
    channel.category = category
    channel.mention = f"<#{CHANNEL_ID}>"
    channel.members = [members[CLAIMER_ID]]
    # What the previous owner left behind.
    channel.overwrites = {
        members[FRIEND_ID]: discord.PermissionOverwrite(connect=False),
    }
    guild.fetch_channel = AsyncMock()
    guild.get_channel.side_effect = {JTC_ID: jtc, CHANNEL_ID: channel}.get
    claimer = members[CLAIMER_ID]
    claimer.voice.channel = channel

    await BaseRepository.execute(
        "INSERT INTO voice_channels (guild_id, jtc_channel_id, owner_id, "
        "voice_channel_id) VALUES (?, ?, ?, ?)",
        (GUILD_ID, JTC_ID, OLD_OWNER_ID, CHANNEL_ID),
    )
    await update_channel_settings(
        OLD_OWNER_ID, GUILD_ID, JTC_ID, channel_name="Old", user_limit=2, lock=1
    )
    await store_permit_reject_in_db(
        OLD_OWNER_ID, FRIEND_ID, "user", "reject", GUILD_ID, JTC_ID
    )

    yield SimpleNamespace(
        service=service, guild=guild, channel=channel, claimer=claimer, members=members
    )
    await shutdown_voice_service_with_bot(service, config_service)


async def _save_claimer_settings() -> None:
    await update_channel_settings(
        CLAIMER_ID, GUILD_ID, JTC_ID, channel_name="Mine", user_limit=4
    )
    await store_permit_reject_in_db(
        CLAIMER_ID, RIVAL_ID, "user", "reject", GUILD_ID, JTC_ID
    )
    await set_voice_feature_setting(
        "soundboard", CLAIMER_ID, RIVAL_ID, "user", False, GUILD_ID, JTC_ID
    )


async def _claim(env: SimpleNamespace) -> Any:
    result = await env.service.claim_voice_channel(GUILD_ID, CLAIMER_ID, env.claimer)
    assert result.success
    env.channel.edit.reset_mock()
    return result


async def _claimer_settings() -> Any:
    return await snapshot_user_voice_settings(GUILD_ID, JTC_ID, CLAIMER_ID)


def _edits(env: SimpleNamespace) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for call in env.channel.edit.await_args_list:
        merged.update(call.kwargs)
    return merged


@pytest.mark.asyncio
async def test_claim_returns_settings_saved_before_the_transfer(
    env: SimpleNamespace,
) -> None:
    await _save_claimer_settings()
    before = await _claimer_settings()

    result = await _claim(env)

    assert result.metadata == {"saved_settings": before}
    # The claim itself still hands over the previous owner's settings.
    assert (await _claimer_settings())["channel_settings"][0]["channel_name"] == "Old"


@pytest.mark.asyncio
async def test_saved_settings_replace_the_previous_owners(env: SimpleNamespace) -> None:
    await _save_claimer_settings()
    before = await _claimer_settings()
    saved = (await _claim(env)).metadata["saved_settings"]

    result = await env.service.replace_claimed_channel_settings(
        CHANNEL_ID, env.claimer, saved
    )

    assert result.success
    assert await _claimer_settings() == before
    edits = _edits(env)
    assert (edits["name"], edits["user_limit"]) == ("Mine", 4)
    overwrites = edits["overwrites"]
    assert env.members[FRIEND_ID] not in overwrites
    assert overwrites[env.members[RIVAL_ID]].connect is False
    assert overwrites[env.members[RIVAL_ID]].use_soundboard is False
    assert overwrites[env.guild.default_role].connect is True


@pytest.mark.asyncio
async def test_reset_returns_channel_to_defaults(env: SimpleNamespace) -> None:
    await _claim(env)

    result = await env.service.replace_claimed_channel_settings(
        CHANNEL_ID, env.claimer, {}
    )

    assert result.success
    assert await _claimer_settings() == {}
    edits = _edits(env)
    assert (edits["name"], edits["user_limit"]) == ("user11's Channel", 7)
    assert set(edits["overwrites"]) == {
        env.guild.default_role,
        env.guild.me,
        env.claimer,
    }
    everyone = edits["overwrites"][env.guild.default_role]
    assert (everyone.connect, everyone.stream) == (True, False)
    assert edits["overwrites"][env.guild.me].manage_channels is True


@pytest.mark.asyncio
async def test_former_owner_cannot_change_settings(env: SimpleNamespace) -> None:
    await _claim(env)

    result = await env.service.replace_claimed_channel_settings(
        CHANNEL_ID, env.members[OLD_OWNER_ID], {}
    )

    assert result.error == "NOT_OWNER"
    env.channel.edit.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_bot_permission_is_reported(env: SimpleNamespace) -> None:
    await _claim(env)
    env.channel.edit.side_effect = discord.Forbidden(
        MagicMock(status=403, reason="Forbidden"), "no"
    )

    result = await env.service.replace_claimed_channel_settings(
        CHANNEL_ID, env.claimer, {}
    )

    assert result.error == "BOT_PERMISSION"


def _labels(view: ClaimSettingsView) -> list[str | None]:
    return [getattr(item, "label", None) for item in view.children]


@pytest.mark.asyncio
async def test_prompt_offers_saved_settings_only_when_there_are_some() -> None:
    saved = {"channel_settings": [{"channel_name": "Mine"}]}
    assert _labels(ClaimSettingsView(MagicMock(), 1, saved)) == [
        "Keep as is",
        "Use my saved settings",
        "Reset to defaults",
    ]
    assert _labels(ClaimSettingsView(MagicMock(), 1, {})) == [
        "Keep as is",
        "Reset to defaults",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [(None, "reset to defaults"), ("NOT_OWNER", "Not your channel")],
)
async def test_reset_button_reports_the_result(
    error: str | None, expected: str
) -> None:
    bot = MagicMock()
    replace = AsyncMock(return_value=VoiceChannelResult(error is None, error=error))
    bot.services.voice.replace_claimed_channel_settings = replace
    interaction = MagicMock()
    interaction.response.edit_message = AsyncMock()
    interaction.edit_original_response = AsyncMock()

    await ClaimSettingsView(bot, CHANNEL_ID, {}).reset_callback(interaction)

    replace.assert_awaited_once_with(CHANNEL_ID, interaction.user, {})
    reply = interaction.edit_original_response.await_args.kwargs["content"]
    assert expected in reply


@pytest.mark.asyncio
async def test_claim_command_shows_the_prompt() -> None:
    bot = MagicMock()
    bot.services.voice.claim_voice_channel = AsyncMock(
        return_value=VoiceChannelResult(
            True,
            channel_id=CHANNEL_ID,
            channel_mention="<#50>",
            metadata={"saved_settings": {}},
        )
    )
    interaction = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    cog: Any = VoiceCommands(bot)
    await cog.claim_channel.callback(cog, interaction)

    sent = interaction.followup.send.await_args.kwargs
    assert "Channel claimed" in sent["content"]
    assert isinstance(sent["view"], ClaimSettingsView)
