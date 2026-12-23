"""
Mute members in, and clear restrictions from, bot-managed voice channels.

These helpers call Discord directly instead of going through the task queue:
the queue swallows permission errors, and callers need to know the change
landed before reconnecting a member or telling the owner that it worked.
"""

import discord

from helpers.voice_repo import delete_permission_entry
from utils.logging import get_logger

logger = get_logger(__name__)


async def reconnect_member(
    member: discord.Member, channel: discord.VoiceChannel
) -> bool:
    """
    Move a member out of a channel and back so speak changes apply now.

    Discord only re-evaluates the speak permission when someone joins. The
    detour is a short-lived private channel, because moving someone through an
    existing one could disturb its members or trigger Join-to-Create.

    Args:
        member: The member to reconnect
        channel: The voice channel they are in

    Returns:
        True if the member ended up back in the channel, False if they were not
        reconnected (the new permission then applies the next time they join)
    """
    if member not in channel.members:
        return False
    # An empty managed channel is deleted, so never move the last member out.
    if len(channel.members) < 2:
        return False

    guild = channel.guild
    try:
        detour = await guild.create_voice_channel(
            name="Applying voice change",
            category=channel.category,
            overwrites={
                guild.default_role: discord.PermissionOverwrite(connect=False),
                guild.me: discord.PermissionOverwrite(
                    view_channel=True, connect=True, move_members=True
                ),
            },
            reason="Apply a speak permission change",
        )
    except discord.HTTPException as e:
        logger.warning("Could not create detour channel in %s: %s", guild.id, e)
        return False

    try:
        await member.move_to(detour, reason="Apply a speak permission change")
        await member.move_to(channel, reason="Apply a speak permission change")
        return True
    except discord.HTTPException as e:
        logger.warning(
            "Could not reconnect member %s to channel %s: %s",
            member.id,
            channel.id,
            e,
        )
        return False
    finally:
        try:
            await detour.delete(reason="Speak permission change applied")
        except discord.HTTPException as e:
            logger.warning("Could not delete detour channel %s: %s", detour.id, e)


async def mute_member(channel: discord.VoiceChannel, member: discord.Member) -> bool:
    """
    Deny a member the speak permission in a channel, effective immediately.

    The mute belongs to the channel, so it ends when the channel is deleted.

    Args:
        channel: The voice channel to mute the member in
        member: The member to mute

    Returns:
        True if the member was in the channel and is muted now, False if the
        mute applies the next time they join

    Raises:
        discord.HTTPException: If Discord rejects the permission change
    """
    overwrite = channel.overwrites_for(member)
    overwrite.update(speak=False)
    await channel.set_permissions(member, overwrite=overwrite)
    return await reconnect_member(member, channel)


async def remove_restrictions(
    channel: discord.VoiceChannel,
    target: discord.Member | discord.Role,
    owner_id: int,
    guild_id: int,
    jtc_channel_id: int,
) -> bool:
    """
    Clear a permit, reject or mute without granting anything in its place.

    Connect and speak go back to what the channel started with, which is the
    Join-to-Create channel's own setting for the target, if it has one. Other
    settings for the target (PTT, soundboard, ...) are left alone.

    Args:
        channel: The voice channel to update
        target: The member or role to clear
        owner_id: The channel owner's user ID
        guild_id: The guild ID
        jtc_channel_id: The Join-to-Create channel the channel came from

    Returns:
        True if something was removed, False if there was nothing to remove

    Raises:
        discord.HTTPException: If Discord rejects the permission change
    """
    # These entries keep the channel working; @everyone is Lock/Unlock's job.
    if target in (channel.guild.me, channel.guild.default_role):
        return False

    inherited = discord.PermissionOverwrite()
    jtc_channel = channel.guild.get_channel(jtc_channel_id)
    if jtc_channel is not None:
        inherited = jtc_channel.overwrites_for(target)

    overwrite = channel.overwrites_for(target)
    before = (overwrite.connect, overwrite.speak)
    overwrite.update(speak=inherited.speak)
    # The owner always keeps connect, but may have been muted before claiming.
    if target.id != owner_id:
        overwrite.update(connect=inherited.connect)
    changed = (overwrite.connect, overwrite.speak) != before

    if changed:
        await channel.set_permissions(
            target, overwrite=None if overwrite.is_empty() else overwrite
        )

    target_type = "role" if isinstance(target, discord.Role) else "user"
    deleted = await delete_permission_entry(
        owner_id, target.id, target_type, guild_id, jtc_channel_id
    )

    was_unmuted = before[1] is False and overwrite.speak is not False
    if was_unmuted and isinstance(target, discord.Member):
        await reconnect_member(target, channel)

    return changed or deleted
