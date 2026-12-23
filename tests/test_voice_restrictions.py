"""Tests for muting members and clearing restrictions in voice channels."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs.voice.commands import VoiceCommands
from helpers.permissions_helper import (
    fetch_permit_reject_entries,
    store_permit_reject_in_db,
)
from helpers.views import ChannelSettingsView, SelectUserView
from helpers.voice_restrictions import (
    mute_member,
    reconnect_member,
    remove_restrictions,
)

GUILD_ID = 1
JTC_ID = 2
OWNER_ID = 3
TARGET_ID = 4


def _forbidden() -> discord.Forbidden:
    return discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "no")


def _make_member(user_id: int, *, administrator: bool = False) -> Any:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.mention = f"<@{user_id}>"
    member.guild_permissions = discord.Permissions(administrator=administrator)
    member.move_to = AsyncMock()
    return member


class FakeChannel:
    """Voice channel that applies set_permissions like Discord does."""

    def __init__(self, guild: Any, members: list[Any]) -> None:
        self.id = 50
        self.guild = guild
        self.members = members
        self.category = MagicMock()
        self.mention = "<#50>"
        self.overwrites: dict[Any, discord.PermissionOverwrite] = {}
        self.set_permissions = AsyncMock(side_effect=self._set_permissions)

    def overwrites_for(self, target: Any) -> discord.PermissionOverwrite:
        existing = self.overwrites.get(target, discord.PermissionOverwrite())
        return discord.PermissionOverwrite.from_pair(*existing.pair())

    async def _set_permissions(self, target: Any, *, overwrite: Any) -> None:
        if overwrite is None:
            del self.overwrites[target]
        else:
            self.overwrites[target] = overwrite


@pytest.fixture
def env() -> SimpleNamespace:
    owner = _make_member(OWNER_ID)
    target = _make_member(TARGET_ID)
    guild = MagicMock()
    guild.id = GUILD_ID
    detour = MagicMock()
    detour.delete = AsyncMock()
    guild.create_voice_channel = AsyncMock(return_value=detour)
    jtc = FakeChannel(guild, [])
    guild.get_channel.side_effect = {JTC_ID: jtc}.get
    channel = FakeChannel(guild, [owner, target])
    return SimpleNamespace(
        owner=owner,
        target=target,
        guild=guild,
        detour=detour,
        jtc=jtc,
        channel=channel,
    )


async def _remove(env: SimpleNamespace, target: Any) -> bool:
    return await remove_restrictions(env.channel, target, OWNER_ID, GUILD_ID, JTC_ID)


async def _save(target_id: int, action: str, target_type: str = "user") -> None:
    await store_permit_reject_in_db(
        OWNER_ID, target_id, target_type, action, GUILD_ID, JTC_ID
    )


async def _saved() -> list[tuple[Any, ...]]:
    rows = await fetch_permit_reject_entries(OWNER_ID, GUILD_ID, JTC_ID)
    return [tuple(row) for row in rows]


class TestMute:
    @pytest.mark.asyncio
    async def test_denies_speak_then_reconnects(self, env: SimpleNamespace) -> None:
        env.channel.overwrites[env.target] = discord.PermissionOverwrite(connect=True)

        assert await mute_member(env.channel, env.target) is True

        overwrite = env.channel.overwrites[env.target]
        assert overwrite.speak is False
        assert overwrite.connect is True
        destinations = [c.args[0] for c in env.target.move_to.await_args_list]
        assert destinations == [env.detour, env.channel]
        env.detour.delete.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_member_elsewhere_is_not_moved(self, env: SimpleNamespace) -> None:
        env.channel.members.remove(env.target)

        assert await mute_member(env.channel, env.target) is False

        assert env.channel.overwrites[env.target].speak is False
        env.target.move_to.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_last_member_is_not_moved_out(self, env: SimpleNamespace) -> None:
        """Emptying a managed channel would delete it."""
        env.channel.members.remove(env.owner)

        assert await reconnect_member(env.target, env.channel) is False

        env.guild.create_voice_channel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_failed_move_still_deletes_detour(self, env: SimpleNamespace) -> None:
        env.target.move_to.side_effect = _forbidden()

        assert await mute_member(env.channel, env.target) is False

        env.detour.delete.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_rejected_permission_change_is_raised(
        self, env: SimpleNamespace
    ) -> None:
        env.channel.set_permissions.side_effect = _forbidden()

        with pytest.raises(discord.Forbidden):
            await mute_member(env.channel, env.target)

        env.target.move_to.assert_not_awaited()


class TestRemoveRestrictions:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", ["permit", "reject"])
    async def test_leaves_no_overwrite_or_row(
        self, temp_db: str, env: SimpleNamespace, action: str
    ) -> None:
        await _save(TARGET_ID, action)
        await _save(99, "reject")
        env.channel.overwrites[env.target] = discord.PermissionOverwrite(
            connect=action == "permit"
        )

        assert await _remove(env, env.target) is True

        assert env.target not in env.channel.overwrites
        assert await _saved() == [(99, "user", "reject")]
        env.target.move_to.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unmute_reconnects_and_keeps_other_settings(
        self, temp_db: str, env: SimpleNamespace
    ) -> None:
        env.channel.overwrites[env.target] = discord.PermissionOverwrite(
            speak=False, use_soundboard=False
        )

        assert await _remove(env, env.target) is True

        assert env.channel.overwrites[env.target] == discord.PermissionOverwrite(
            use_soundboard=False
        )
        assert env.target.move_to.await_count == 2

    @pytest.mark.asyncio
    async def test_role_goes_back_to_join_to_create_setting(
        self, temp_db: str, env: SimpleNamespace
    ) -> None:
        role = MagicMock(spec=discord.Role)
        role.id = 77
        await _save(role.id, "reject", "role")
        env.jtc.overwrites[role] = discord.PermissionOverwrite(
            connect=True, speak=False
        )
        env.channel.overwrites[role] = discord.PermissionOverwrite(
            connect=False, speak=False
        )

        assert await _remove(env, role) is True

        assert env.channel.overwrites[role] == env.jtc.overwrites[role]
        assert await _saved() == []

    @pytest.mark.asyncio
    async def test_nothing_to_remove(self, temp_db: str, env: SimpleNamespace) -> None:
        assert await _remove(env, env.target) is False
        env.channel.set_permissions.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_owner_is_unmuted_but_keeps_connect(
        self, temp_db: str, env: SimpleNamespace
    ) -> None:
        env.channel.overwrites[env.owner] = discord.PermissionOverwrite(
            connect=True, speak=False
        )

        assert await _remove(env, env.owner) is True

        assert env.channel.overwrites[env.owner] == discord.PermissionOverwrite(
            connect=True
        )

    @pytest.mark.asyncio
    async def test_bot_and_everyone_are_left_alone(
        self, temp_db: str, env: SimpleNamespace
    ) -> None:
        for target in (env.guild.me, env.guild.default_role):
            env.channel.overwrites[target] = discord.PermissionOverwrite(connect=True)
            assert await _remove(env, target) is False
        env.channel.set_permissions.assert_not_awaited()


class TestCommands:
    @pytest.fixture
    def cog(self, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Any:
        bot = MagicMock()
        bot.services.voice.get_jtc_for_owned_channel = AsyncMock(return_value=JTC_ID)
        monkeypatch.setattr(
            "cogs.voice.commands.get_user_channel",
            AsyncMock(return_value=env.channel),
        )
        return VoiceCommands(bot)

    @pytest.fixture
    def interaction(self, env: SimpleNamespace) -> Any:
        interaction = MagicMock()
        interaction.guild_id = GUILD_ID
        interaction.user = env.owner
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()
        return interaction

    @staticmethod
    def _reply(interaction: Any) -> str:
        interaction.followup.send.assert_awaited_once()
        return str(interaction.followup.send.await_args.args[0])

    @pytest.mark.asyncio
    async def test_mute_confirms(
        self, cog: Any, interaction: Any, env: SimpleNamespace
    ) -> None:
        await cog.mute_user.callback(cog, interaction, env.target)
        assert "User muted" in self._reply(interaction)

    @pytest.mark.asyncio
    async def test_mute_refuses_administrator_and_self(
        self, cog: Any, interaction: Any, env: SimpleNamespace
    ) -> None:
        for user in (_make_member(9, administrator=True), env.owner):
            interaction.followup.send.reset_mock()
            await cog.mute_user.callback(cog, interaction, user)
            assert "Can't mute" in self._reply(interaction)
        env.channel.set_permissions.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_mute_reports_missing_bot_permission(
        self, cog: Any, interaction: Any, env: SimpleNamespace
    ) -> None:
        env.channel.set_permissions.side_effect = _forbidden()
        await cog.mute_user.callback(cog, interaction, env.target)
        assert "missing permissions" in self._reply(interaction)

    @pytest.mark.asyncio
    async def test_commands_need_an_owned_channel(
        self,
        cog: Any,
        interaction: Any,
        env: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "cogs.voice.commands.get_user_channel", AsyncMock(return_value=None)
        )
        for command in (cog.mute_user, cog.remove_restriction):
            interaction.followup.send.reset_mock()
            await command.callback(cog, interaction, env.target)
            assert "No active channel" in self._reply(interaction)

    @pytest.mark.asyncio
    async def test_remove_confirms_then_has_nothing_left(
        self, temp_db: str, cog: Any, interaction: Any, env: SimpleNamespace
    ) -> None:
        await _save(TARGET_ID, "reject")
        await cog.remove_restriction.callback(cog, interaction, env.target)
        assert "Restriction removed" in self._reply(interaction)

        interaction.followup.send.reset_mock()
        await cog.remove_restriction.callback(cog, interaction, env.target)
        assert "Nothing to remove" in self._reply(interaction)

    @pytest.mark.asyncio
    async def test_remove_needs_a_target(self, cog: Any, interaction: Any) -> None:
        await cog.remove_restriction.callback(cog, interaction)
        assert "Nobody selected" in self._reply(interaction)


class TestMenu:
    @pytest.mark.asyncio
    async def test_menu_offers_remove(self, mock_bot: Any) -> None:
        view = ChannelSettingsView(mock_bot)
        values = [o.value for o in view.channel_permissions_select_2.options]
        assert "remove" in values

    @pytest.mark.asyncio
    async def test_selected_user_is_cleared(
        self, temp_db: str, env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _save(TARGET_ID, "reject")
        monkeypatch.setattr(
            "helpers.views.get_user_channel", AsyncMock(return_value=env.channel)
        )
        monkeypatch.setattr(
            "helpers.views._get_guild_and_jtc_for_user_channel",
            AsyncMock(return_value=(GUILD_ID, JTC_ID)),
        )
        view = SelectUserView(MagicMock(), action="remove")
        view.user_select = MagicMock(values=[env.target, env.owner])
        interaction = MagicMock(user=env.owner)
        interaction.response.edit_message = AsyncMock()
        interaction.edit_original_response = AsyncMock()

        await view.user_select_callback(interaction)

        reply = interaction.edit_original_response.await_args.kwargs["content"]
        assert f"Restrictions removed: <@{TARGET_ID}>" in reply
        assert f"Nothing to remove: <@{OWNER_ID}>" in reply
        assert await _saved() == []
