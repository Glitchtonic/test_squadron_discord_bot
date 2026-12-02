"""/dkp slash commands: award, subtract, balance, leaderboard and history."""

import discord
from discord import app_commands
from discord.ext import commands

from helpers.decorators import require_permission_level
from helpers.permissions_helper import PermissionLevel, get_permission_level
from services import dkp_service
from services.dkp_service import MAX_ADJUSTMENT, MAX_REASON_LENGTH, DkpError
from utils.log_context import get_interaction_extra
from utils.logging import get_logger

logger = get_logger(__name__)

DKP_COLOR = 0xF1C40F
LEADERBOARD_SIZE = 10
HISTORY_SIZE = 10

# Points never ping anyone; mentions are only for display.
NO_PINGS = discord.AllowedMentions.none()


def _signed(amount: int) -> str:
    return f"+{amount:,}" if amount > 0 else f"{amount:,}"


class DkpCommands(app_commands.Group):
    """Slash command group for the DKP points system."""

    def __init__(self, bot: commands.Bot) -> None:
        super().__init__(name="dkp", description="DKP points: award, check, rank")
        self.bot = bot

    # ------------------------------------------------------------------
    # Staff commands
    # ------------------------------------------------------------------

    @app_commands.command(name="award", description="Award DKP points to a member")
    @app_commands.describe(
        member="Member to award points to",
        amount="Number of points to award",
        reason="Why the points are being awarded",
    )
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.MODERATOR)
    async def award(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        amount: app_commands.Range[int, 1, MAX_ADJUSTMENT],
        reason: app_commands.Range[str, 1, MAX_REASON_LENGTH],
    ) -> None:
        """Add points to a member's balance and announce it in the channel."""
        await self._adjust(interaction, member, amount, reason)

    @app_commands.command(
        name="subtract", description="Subtract DKP points from a member"
    )
    @app_commands.describe(
        member="Member to subtract points from",
        amount="Number of points to subtract",
        reason="Why the points are being removed",
    )
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.MODERATOR)
    async def subtract(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        amount: app_commands.Range[int, 1, MAX_ADJUSTMENT],
        reason: app_commands.Range[str, 1, MAX_REASON_LENGTH],
    ) -> None:
        """Remove points from a member's balance (never below zero)."""
        await self._adjust(interaction, member, -amount, reason)

    async def _adjust(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        amount: int,
        reason: str,
    ) -> None:
        """Shared award/subtract flow.

        AI Notes:
            The confirmation is posted publicly (not ephemeral) so the
            channel sees every point change; errors stay ephemeral.
        """
        guild = interaction.guild
        if guild is None:  # pragma: no cover - guarded by decorator
            await interaction.response.send_message(
                "❌ This command can only be used in a server.", ephemeral=True
            )
            return
        if member.bot:
            await interaction.response.send_message(
                "❌ Bots can't hold DKP.", ephemeral=True
            )
            return

        try:
            result = await dkp_service.adjust_points(
                guild_id=guild.id,
                user_id=member.id,
                amount=amount,
                reason=reason,
                actor_id=interaction.user.id,
            )
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        except Exception as exc:
            logger.exception(
                "DKP adjustment failed",
                extra=get_interaction_extra(
                    interaction, target_user_id=str(member.id), amount=amount
                ),
                exc_info=exc,
            )
            await interaction.response.send_message(
                "❌ Couldn't update DKP right now. Please try again soon.",
                ephemeral=True,
            )
            return

        verb = "awarded to" if amount > 0 else "subtracted from"
        embed = discord.Embed(
            title=f"{'🏆' if amount > 0 else '📉'} {_signed(amount)} DKP",
            description=f"**{abs(amount):,}** DKP {verb} {member.mention}",
            color=DKP_COLOR if amount > 0 else 0xE74C3C,
        )
        embed.add_field(name="Reason", value=reason.strip(), inline=False)
        embed.add_field(
            name="New balance",
            value=f"{result.balance_before:,} → **{result.balance_after:,}**",
            inline=True,
        )
        embed.add_field(name="By", value=interaction.user.mention, inline=True)
        embed.set_footer(text=f"Entry #{result.transaction_id} · /dkp undo to reverse")
        await interaction.response.send_message(embed=embed, allowed_mentions=NO_PINGS)

    @app_commands.command(
        name="award-voice",
        description="Award DKP to everyone in a voice channel (op attendance)",
    )
    @app_commands.describe(
        channel="Voice channel whose members get points",
        amount="Points each member gets",
        reason="Why the points are being awarded",
    )
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.MODERATOR)
    async def award_voice(
        self,
        interaction: discord.Interaction,
        channel: discord.VoiceChannel | discord.StageChannel,
        amount: app_commands.Range[int, 1, MAX_ADJUSTMENT],
        reason: app_commands.Range[str, 1, MAX_REASON_LENGTH],
    ) -> None:
        """Award the same amount to every non-bot member in a voice channel.

        AI Notes:
            All members are paid in one transaction: either everyone gets
            the points or nobody does.
        """
        guild = interaction.guild
        if guild is None:  # pragma: no cover - guarded by decorator
            await interaction.response.send_message(
                "❌ This command can only be used in a server.", ephemeral=True
            )
            return

        members = [m for m in channel.members if not m.bot]
        if not members:
            await interaction.response.send_message(
                f"❌ Nobody is in {channel.mention} right now.", ephemeral=True
            )
            return

        try:
            results = await dkp_service.adjust_points_bulk(
                guild_id=guild.id,
                user_ids=[m.id for m in members],
                amount=amount,
                reason=reason,
                actor_id=interaction.user.id,
            )
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        except Exception as exc:
            logger.exception(
                "DKP voice award failed",
                extra=get_interaction_extra(
                    interaction, channel_id=channel.id, amount=amount
                ),
                exc_info=exc,
            )
            await interaction.response.send_message(
                "❌ Couldn't update DKP right now. Please try again soon.",
                ephemeral=True,
            )
            return

        names = ", ".join(f"<@{r.user_id}>" for r in results)
        if len(names) > 3500:
            names = names[:3500].rsplit(",", 1)[0] + ", …"
        embed = discord.Embed(
            title=f"🏆 +{amount:,} DKP to {len(results)} member(s)",
            description=f"Everyone in {channel.mention}\n\n{names}",
            color=DKP_COLOR,
        )
        embed.add_field(name="Reason", value=reason.strip(), inline=False)
        embed.add_field(name="By", value=interaction.user.mention, inline=True)
        first, last = results[0].transaction_id, results[-1].transaction_id
        entries = f"#{first}" if first == last else f"#{first}–#{last}"
        embed.set_footer(text=f"Entries {entries}")
        await interaction.response.send_message(embed=embed, allowed_mentions=NO_PINGS)

    @app_commands.command(name="undo", description="Reverse a DKP entry by its number")
    @app_commands.describe(entry="Entry number (shown in /dkp history)")
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.MODERATOR)
    async def undo(
        self,
        interaction: discord.Interaction,
        entry: app_commands.Range[int, 1],
    ) -> None:
        """Write an equal and opposite entry; the original stays in history."""
        guild = interaction.guild
        if guild is None:  # pragma: no cover - guarded by decorator
            await interaction.response.send_message(
                "❌ This command can only be used in a server.", ephemeral=True
            )
            return

        try:
            original, result = await dkp_service.undo_transaction(
                guild.id, entry, interaction.user.id
            )
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        except Exception as exc:
            logger.exception(
                "DKP undo failed",
                extra=get_interaction_extra(interaction, transaction_id=entry),
                exc_info=exc,
            )
            await interaction.response.send_message(
                "❌ Couldn't undo that entry right now.", ephemeral=True
            )
            return

        embed = discord.Embed(
            title=f"↩️ Undid entry #{original.id}",
            description=(
                f"{_signed(original.amount)} DKP for <@{original.user_id}> "
                f"({original.reason}) has been reversed."
            ),
            color=0x95A5A6,
        )
        embed.add_field(
            name="New balance",
            value=f"{result.balance_before:,} → **{result.balance_after:,}**",
            inline=True,
        )
        embed.add_field(name="By", value=interaction.user.mention, inline=True)
        embed.set_footer(text=f"Entry #{result.transaction_id}")
        await interaction.response.send_message(embed=embed, allowed_mentions=NO_PINGS)

    # ------------------------------------------------------------------
    # Member commands
    # ------------------------------------------------------------------

    @app_commands.command(name="balance", description="Show DKP points")
    @app_commands.describe(member="Member to check (defaults to you)")
    @app_commands.guild_only()
    async def balance(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
    ) -> None:
        """Show a member's balance and leaderboard rank."""
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "❌ This command can only be used in a server.", ephemeral=True
            )
            return
        target = member or interaction.user
        try:
            points = await dkp_service.get_balance(guild.id, target.id)
            rank = await dkp_service.get_rank(guild.id, target.id)
        except Exception as exc:
            logger.exception(
                "DKP balance lookup failed",
                extra=get_interaction_extra(interaction),
                exc_info=exc,
            )
            await interaction.response.send_message(
                "❌ Couldn't load DKP right now.", ephemeral=True
            )
            return

        who = (
            "You have" if target.id == interaction.user.id else f"{target.mention} has"
        )
        rank_text = f" (rank #{rank})" if rank is not None and points != 0 else ""
        await interaction.response.send_message(
            f"💰 {who} **{points:,}** DKP{rank_text}.",
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )

    @app_commands.command(name="leaderboard", description="Show the top DKP holders")
    @app_commands.guild_only()
    async def leaderboard(
        self,
        interaction: discord.Interaction,
    ) -> None:
        """Post the top balances in the channel."""
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "❌ This command can only be used in a server.", ephemeral=True
            )
            return
        try:
            entries = await dkp_service.get_leaderboard(guild.id, LEADERBOARD_SIZE)
        except Exception as exc:
            logger.exception(
                "DKP leaderboard failed",
                extra=get_interaction_extra(interaction),
                exc_info=exc,
            )
            await interaction.response.send_message(
                "❌ Couldn't load the leaderboard right now.", ephemeral=True
            )
            return

        if not entries:
            await interaction.response.send_message(
                "No one has any DKP yet.", ephemeral=True
            )
            return

        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = [
            f"{medals.get(e.rank, f'`#{e.rank}`')} <@{e.user_id}> — **{e.balance:,}**"
            for e in entries
        ]
        embed = discord.Embed(
            title="🏆 DKP Leaderboard",
            description="\n".join(lines),
            color=DKP_COLOR,
        )
        await interaction.response.send_message(embed=embed, allowed_mentions=NO_PINGS)

    @app_commands.command(name="history", description="Show recent DKP changes")
    @app_commands.describe(
        member="Member to check (defaults to you; others need staff)"
    )
    @app_commands.guild_only()
    async def history(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
    ) -> None:
        """Show the last few ledger entries with reasons.

        AI Notes:
            Anyone may view their own history; viewing someone else's
            requires STAFF or higher.
        """
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "❌ This command can only be used in a server.", ephemeral=True
            )
            return

        target = member or interaction.user
        if target.id != interaction.user.id:
            level = await get_permission_level(self.bot, interaction.user, guild)
            if level < PermissionLevel.STAFF:
                await interaction.response.send_message(
                    "❌ You can only view your own DKP history.", ephemeral=True
                )
                return

        try:
            entries = await dkp_service.get_history(guild.id, target.id, HISTORY_SIZE)
        except Exception as exc:
            logger.exception(
                "DKP history failed",
                extra=get_interaction_extra(interaction),
                exc_info=exc,
            )
            await interaction.response.send_message(
                "❌ Couldn't load DKP history right now.", ephemeral=True
            )
            return

        if not entries:
            await interaction.response.send_message(
                f"{target.mention} has no DKP history yet.",
                ephemeral=True,
                allowed_mentions=NO_PINGS,
            )
            return

        lines = [
            f"`#{e.id}` <t:{e.created_at}:d> **{_signed(e.amount)}** "
            f"→ {e.balance_after:,} · "
            f"{e.reason} · by <@{e.actor_id}>"
            for e in entries
        ]
        embed = discord.Embed(
            title=f"📜 DKP history: {target.display_name}",
            description="\n".join(lines),
            color=DKP_COLOR,
        )
        embed.set_footer(text=f"Last {len(entries)} change(s)")
        await interaction.response.send_message(
            embed=embed, ephemeral=True, allowed_mentions=NO_PINGS
        )


class DkpCog(commands.Cog):
    """Cog wrapper that registers the /dkp command group."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.group = DkpCommands(bot)

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self.group)
        logger.info("Loaded DkpCommands")

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self.group.name)
        logger.info("Unloaded DkpCommands")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(DkpCog(bot))
