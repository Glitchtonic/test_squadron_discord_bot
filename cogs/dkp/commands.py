"""/dkp slash commands: points, pools, rules and the weekly decay/allowance jobs.

AI Notes:
    No ``from __future__ import annotations`` here: commands use
    ``@require_permission_level`` and discord.py resolves string annotations
    against the decorator module's globals.
    Award, subtract, award-voice and undo check access by hand (not with the
    decorator) so a pool's officer role can manage that pool without being
    a server moderator.
"""

import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.dkp.access import (
    can_manage_pool,
    pool_autocomplete,
    pool_label,
    rules_embed,
)
from helpers.decorators import require_permission_level
from helpers.permissions_helper import PermissionLevel, get_permission_level
from services import dkp_jobs, dkp_pools, dkp_service, ops_rules
from services.dkp_pools import MAX_POOL_DESCRIPTION, MAX_POOL_NAME, Pool
from services.dkp_service import MAX_ADJUSTMENT, MAX_REASON_LENGTH, DkpError
from utils.log_context import get_interaction_extra
from utils.logging import get_logger

logger = get_logger(__name__)

DKP_COLOR = 0xF1C40F
LEADERBOARD_SIZE = 10
HISTORY_SIZE = 10
JOB_LABELS = {
    dkp_jobs.JOB_DECAY: "Decay (weekly + inactivity)",
    dkp_jobs.JOB_ALLOWANCE: "Activity allowance + chat bonus",
}

# Points never ping anyone; mentions are only for display.
NO_PINGS = discord.AllowedMentions.none()


def _signed(amount: int) -> str:
    return f"+{amount:,}" if amount > 0 else f"{amount:,}"


def _pool_suffix(pool: Pool) -> str:
    """ " · Ironclad pool" for extra pools, nothing for Main (keeps old output)."""
    return "" if pool.is_main else f" · {pool_label(pool)}"


async def _send_error(interaction: discord.Interaction, text: str) -> None:
    await interaction.response.send_message(f"❌ {text}", ephemeral=True)


class DkpCommands(app_commands.Group):
    """Slash command group for the DKP points system."""

    pool_group = app_commands.Group(
        name="pool", description="Separate DKP pools for each group"
    )

    def __init__(self, bot: commands.Bot) -> None:
        super().__init__(name="dkp", description="DKP points: award, check, rank")
        self.bot = bot

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------

    async def _pool_for_write(
        self,
        interaction: discord.Interaction,
        pool_name: str | None,
        min_level: PermissionLevel = PermissionLevel.MODERATOR,
    ) -> Pool | None:
        """Resolve a pool and check the caller may manage it.

        Sends the error reply and returns None when not allowed.
        """
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await _send_error(interaction, "This command can only be used in a server.")
            return None
        try:
            pool = await dkp_pools.find_pool(guild.id, pool_name)
        except DkpError as exc:
            await _send_error(interaction, str(exc))
            return None
        if not await can_manage_pool(self.bot, member, guild, pool, min_level):
            await _send_error(
                interaction,
                "You don't have permission to change points in the "
                f"{pool_label(pool)}.",
            )
            return None
        return pool

    async def _pool_for_read(
        self, interaction: discord.Interaction, pool_name: str | None
    ) -> Pool | None:
        guild = interaction.guild
        if guild is None:
            await _send_error(interaction, "This command can only be used in a server.")
            return None
        try:
            return await dkp_pools.find_pool(guild.id, pool_name)
        except DkpError as exc:
            await _send_error(interaction, str(exc))
            return None

    # ------------------------------------------------------------------
    # Staff and pool officer commands
    # ------------------------------------------------------------------

    @app_commands.command(name="award", description="Award DKP points to a member")
    @app_commands.describe(
        member="Member to award points to",
        amount="Number of points to award",
        reason="Why the points are being awarded",
        pool="DKP pool (defaults to Main)",
    )
    @app_commands.autocomplete(pool=pool_autocomplete)
    @app_commands.guild_only()
    async def award(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        amount: app_commands.Range[int, 1, MAX_ADJUSTMENT],
        reason: app_commands.Range[str, 1, MAX_REASON_LENGTH],
        pool: str | None = None,
    ) -> None:
        """Add points to a member's balance and announce it in the channel."""
        await self._adjust(interaction, member, amount, reason, pool)

    @app_commands.command(
        name="subtract", description="Subtract DKP points from a member"
    )
    @app_commands.describe(
        member="Member to subtract points from",
        amount="Number of points to subtract",
        reason="Why the points are being removed",
        pool="DKP pool (defaults to Main)",
    )
    @app_commands.autocomplete(pool=pool_autocomplete)
    @app_commands.guild_only()
    async def subtract(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        amount: app_commands.Range[int, 1, MAX_ADJUSTMENT],
        reason: app_commands.Range[str, 1, MAX_REASON_LENGTH],
        pool: str | None = None,
    ) -> None:
        """Remove points from a member's balance (never below zero)."""
        await self._adjust(interaction, member, -amount, reason, pool)

    async def _adjust(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        amount: int,
        reason: str,
        pool_name: str | None,
    ) -> None:
        """Shared award/subtract flow.

        AI Notes:
            The confirmation is posted publicly (not ephemeral) so the
            channel sees every point change; errors stay ephemeral.
        """
        target = await self._pool_for_write(interaction, pool_name)
        if target is None:
            return
        guild = interaction.guild
        assert guild is not None
        if member.bot:
            await _send_error(interaction, "Bots can't hold DKP.")
            return

        try:
            result = await dkp_service.adjust_points(
                guild_id=guild.id,
                user_id=member.id,
                amount=amount,
                reason=reason,
                actor_id=interaction.user.id,
                pool_id=target.id,
            )
        except DkpError as exc:
            await _send_error(interaction, str(exc))
            return
        except Exception as exc:
            logger.exception(
                "DKP adjustment failed",
                extra=get_interaction_extra(
                    interaction, target_user_id=str(member.id), amount=amount
                ),
                exc_info=exc,
            )
            await _send_error(
                interaction, "Couldn't update DKP right now. Please try again soon."
            )
            return

        verb = "awarded to" if amount > 0 else "subtracted from"
        embed = discord.Embed(
            title=f"{'🏆' if amount > 0 else '📉'} {_signed(amount)} DKP"
            + _pool_suffix(target),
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
        pool="DKP pool (defaults to Main)",
    )
    @app_commands.autocomplete(pool=pool_autocomplete)
    @app_commands.guild_only()
    async def award_voice(
        self,
        interaction: discord.Interaction,
        channel: discord.VoiceChannel | discord.StageChannel,
        amount: app_commands.Range[int, 1, MAX_ADJUSTMENT],
        reason: app_commands.Range[str, 1, MAX_REASON_LENGTH],
        pool: str | None = None,
    ) -> None:
        """Award the same amount to every non-bot member in a voice channel.

        AI Notes:
            All members are paid in one transaction: either everyone gets
            the points or nobody does.
        """
        target = await self._pool_for_write(interaction, pool)
        if target is None:
            return
        guild = interaction.guild
        assert guild is not None

        members = [m for m in channel.members if not m.bot]
        if not members:
            await _send_error(interaction, f"Nobody is in {channel.mention} right now.")
            return

        try:
            results = await dkp_service.adjust_points_bulk(
                guild_id=guild.id,
                user_ids=[m.id for m in members],
                amount=amount,
                reason=reason,
                actor_id=interaction.user.id,
                pool_id=target.id,
            )
        except DkpError as exc:
            await _send_error(interaction, str(exc))
            return
        except Exception as exc:
            logger.exception(
                "DKP voice award failed",
                extra=get_interaction_extra(
                    interaction, channel_id=channel.id, amount=amount
                ),
                exc_info=exc,
            )
            await _send_error(
                interaction, "Couldn't update DKP right now. Please try again soon."
            )
            return

        names = ", ".join(f"<@{r.user_id}>" for r in results)
        if len(names) > 3500:
            names = names[:3500].rsplit(",", 1)[0] + ", …"
        embed = discord.Embed(
            title=f"🏆 +{amount:,} DKP to {len(results)} member(s)"
            + _pool_suffix(target),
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
    async def undo(
        self,
        interaction: discord.Interaction,
        entry: app_commands.Range[int, 1],
    ) -> None:
        """Write an equal and opposite entry; the original stays in history."""
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await _send_error(interaction, "This command can only be used in a server.")
            return

        existing = await dkp_service.get_transaction(guild.id, entry)
        if existing is None:
            await _send_error(interaction, f"No DKP entry #{entry} in this server.")
            return
        pool = await dkp_pools.get_pool(guild.id, existing.pool_id)
        if pool is None or not await can_manage_pool(self.bot, member, guild, pool):
            await _send_error(
                interaction, "You don't have permission to undo that entry."
            )
            return

        try:
            original, result = await dkp_service.undo_transaction(
                guild.id, entry, member.id
            )
        except DkpError as exc:
            await _send_error(interaction, str(exc))
            return
        except Exception as exc:
            logger.exception(
                "DKP undo failed",
                extra=get_interaction_extra(interaction, transaction_id=entry),
                exc_info=exc,
            )
            await _send_error(interaction, "Couldn't undo that entry right now.")
            return

        embed = discord.Embed(
            title=f"↩️ Undid entry #{original.id}" + _pool_suffix(pool),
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
        embed.add_field(name="By", value=member.mention, inline=True)
        embed.set_footer(text=f"Entry #{result.transaction_id}")
        await interaction.response.send_message(embed=embed, allowed_mentions=NO_PINGS)

    # ------------------------------------------------------------------
    # Member commands
    # ------------------------------------------------------------------

    @app_commands.command(name="balance", description="Show DKP points")
    @app_commands.describe(
        member="Member to check (defaults to you)",
        pool="One pool only (defaults to every pool)",
    )
    @app_commands.autocomplete(pool=pool_autocomplete)
    @app_commands.guild_only()
    async def balance(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
        pool: str | None = None,
    ) -> None:
        """Show a member's balance and rank, in one pool or all of them."""
        guild = interaction.guild
        if guild is None:
            await _send_error(interaction, "This command can only be used in a server.")
            return
        target = member or interaction.user
        who = (
            "You have" if target.id == interaction.user.id else f"{target.mention} has"
        )
        try:
            if pool is not None:
                chosen = await dkp_pools.find_pool(guild.id, pool)
                pools = [chosen]
                balances = {
                    chosen.id: await dkp_service.get_balance(
                        guild.id, target.id, pool_id=chosen.id
                    )
                }
            else:
                pools = await dkp_pools.list_pools(guild.id)
                balances = await dkp_service.get_balances(guild.id, target.id)
            rows: list[tuple[Pool, int, str]] = []
            for p in pools:
                points = balances.get(p.id, 0)
                if not p.is_main and points == 0 and pool is None:
                    continue
                rank = await dkp_service.get_rank(guild.id, target.id, pool_id=p.id)
                rank_text = (
                    f" (rank #{rank})" if rank is not None and points != 0 else ""
                )
                rows.append((p, points, rank_text))
        except DkpError as exc:
            await _send_error(interaction, str(exc))
            return
        except Exception as exc:
            logger.exception(
                "DKP balance lookup failed",
                extra=get_interaction_extra(interaction),
                exc_info=exc,
            )
            await _send_error(interaction, "Couldn't load DKP right now.")
            return

        if len(rows) == 1:
            p, points, rank_text = rows[0]
            text = f"💰 {who} **{points:,}** DKP{rank_text}{_pool_suffix(p)}."
        else:
            listing = "\n".join(
                f"• **{p.name}**: {points:,}{rank_text}"
                for p, points, rank_text in rows
            )
            text = f"💰 {who}:\n{listing}"
        await interaction.response.send_message(
            text, ephemeral=True, allowed_mentions=NO_PINGS
        )

    @app_commands.command(name="leaderboard", description="Show the top DKP holders")
    @app_commands.describe(pool="DKP pool (defaults to Main)")
    @app_commands.autocomplete(pool=pool_autocomplete)
    @app_commands.guild_only()
    async def leaderboard(
        self,
        interaction: discord.Interaction,
        pool: str | None = None,
    ) -> None:
        """Post the top balances in the channel."""
        target = await self._pool_for_read(interaction, pool)
        if target is None:
            return
        guild = interaction.guild
        assert guild is not None
        try:
            entries = await dkp_service.get_leaderboard(
                guild.id, LEADERBOARD_SIZE, pool_id=target.id
            )
        except Exception as exc:
            logger.exception(
                "DKP leaderboard failed",
                extra=get_interaction_extra(interaction),
                exc_info=exc,
            )
            await _send_error(interaction, "Couldn't load the leaderboard right now.")
            return

        if not entries:
            await interaction.response.send_message(
                "No one has any DKP yet"
                + ("." if target.is_main else f" in the {pool_label(target)}."),
                ephemeral=True,
            )
            return

        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = [
            f"{medals.get(e.rank, f'`#{e.rank}`')} <@{e.user_id}> — **{e.balance:,}**"
            for e in entries
        ]
        embed = discord.Embed(
            title="🏆 DKP Leaderboard" + _pool_suffix(target),
            description="\n".join(lines),
            color=DKP_COLOR,
        )
        await interaction.response.send_message(embed=embed, allowed_mentions=NO_PINGS)

    @app_commands.command(name="history", description="Show recent DKP changes")
    @app_commands.describe(
        member="Member to check (defaults to you; others need staff)",
        pool="One pool only (defaults to every pool)",
    )
    @app_commands.autocomplete(pool=pool_autocomplete)
    @app_commands.guild_only()
    async def history(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
        pool: str | None = None,
    ) -> None:
        """Show the last few ledger entries with reasons.

        AI Notes:
            Anyone may view their own history; viewing someone else's
            requires STAFF or higher.
        """
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await _send_error(interaction, "This command can only be used in a server.")
            return

        target = member or interaction.user
        if target.id != interaction.user.id:
            level = await get_permission_level(self.bot, interaction.user, guild)
            if level < PermissionLevel.STAFF:
                await _send_error(
                    interaction, "You can only view your own DKP history."
                )
                return

        try:
            pool_id = (
                (await dkp_pools.find_pool(guild.id, pool)).id
                if pool is not None
                else None
            )
            entries = await dkp_service.get_history(
                guild.id, target.id, HISTORY_SIZE, pool_id=pool_id
            )
            names = await dkp_pools.pool_names(guild.id)
        except DkpError as exc:
            await _send_error(interaction, str(exc))
            return
        except Exception as exc:
            logger.exception(
                "DKP history failed",
                extra=get_interaction_extra(interaction),
                exc_info=exc,
            )
            await _send_error(interaction, "Couldn't load DKP history right now.")
            return

        if not entries:
            await interaction.response.send_message(
                f"{target.mention} has no DKP history yet.",
                ephemeral=True,
                allowed_mentions=NO_PINGS,
            )
            return

        show_pool = any(e.pool_id != dkp_service.MAIN_POOL_ID for e in entries)
        lines = [
            f"`#{e.id}` <t:{e.created_at}:d> **{_signed(e.amount)}** "
            f"→ {e.balance_after:,} · "
            + (f"[{names.get(e.pool_id, '?')}] " if show_pool else "")
            + f"{e.reason} · by <@{e.actor_id}>"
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

    @app_commands.command(
        name="rules", description="Show which DKP modifiers are active in a pool"
    )
    @app_commands.describe(pool="DKP pool (defaults to Main)")
    @app_commands.autocomplete(pool=pool_autocomplete)
    @app_commands.guild_only()
    async def rules(
        self, interaction: discord.Interaction, pool: str | None = None
    ) -> None:
        target = await self._pool_for_read(interaction, pool)
        if target is None:
            return
        current = await ops_rules.get_rules(target.guild_id, target.id)
        await interaction.response.send_message(
            embed=rules_embed(current, pool=target), ephemeral=True
        )

    @app_commands.command(
        name="schedule",
        description="Show (or run now) a pool's weekly decay and allowance",
    )
    @app_commands.describe(
        pool="DKP pool (defaults to Main)",
        run_now="Run the switched-on jobs immediately (managers and pool officers)",
    )
    @app_commands.autocomplete(pool=pool_autocomplete)
    @app_commands.guild_only()
    async def schedule(
        self,
        interaction: discord.Interaction,
        pool: str | None = None,
        run_now: bool = False,
    ) -> None:
        """Show when each weekly job last ran and runs next, or force a run."""
        if run_now:
            target = await self._pool_for_write(
                interaction, pool, PermissionLevel.DISCORD_MANAGER
            )
        else:
            target = await self._pool_for_read(interaction, pool)
        if target is None:
            return
        guild = interaction.guild
        assert guild is not None
        rules = await ops_rules.get_rules(guild.id, target.id)

        ran_text = ""
        if run_now:
            try:
                result = await dkp_jobs.run_pool_jobs(
                    guild.id,
                    target.id,
                    rules,
                    interaction.user.id,
                    eligible=_pool_members(guild, target),
                    force=True,
                )
            except Exception as exc:
                logger.exception(
                    "Manual DKP job run failed",
                    extra=get_interaction_extra(interaction, pool_id=target.id),
                    exc_info=exc,
                )
                await _send_error(interaction, "The run failed. Nothing was changed.")
                return
            if not result.ran:
                ran_text = (
                    "Nothing ran: no weekly job is switched on for this pool.\n\n"
                )
            else:
                ran_text = (
                    f"Ran now: decay changed {len(result.decay)} balance(s) "
                    f"({_signed(sum(a.amount for a in result.decay))}), allowance "
                    f"paid {len(result.allowance)} member(s) "
                    f"({_signed(sum(a.amount for a in result.allowance))}).\n\n"
                )

        runs = await dkp_jobs.last_runs(guild.id, target.id)
        lines: list[str] = []
        for job in dkp_jobs.JOBS:
            enabled = dkp_jobs.job_enabled(rules, job)
            mark = "✅" if enabled else "⬜"
            last = runs.get(job)
            if not enabled:
                when = "off"
            elif last is None:
                when = "starts its weekly clock within the hour"
            else:
                when = f"last <t:{last}:R>, next <t:{last + dkp_jobs.WEEK_SECONDS}:R>"
            lines.append(f"{mark} **{JOB_LABELS[job]}**: {when}")
        embed = discord.Embed(
            title=f"🗓️ Weekly DKP jobs · {pool_label(target)}",
            description=ran_text + "\n".join(lines),
            color=DKP_COLOR,
        )
        embed.set_footer(
            text="Switch jobs on with /op rule (decay, inactive, allowance, chat)"
        )
        await interaction.response.send_message(
            embed=embed, ephemeral=not run_now, allowed_mentions=NO_PINGS
        )

    # ------------------------------------------------------------------
    # /dkp pool ...
    # ------------------------------------------------------------------

    @pool_group.command(name="create", description="Create a DKP pool for a group")
    @app_commands.describe(
        name="Pool name, e.g. Ironclad",
        description="What the pool is for",
        member_role="Role whose members belong to the group (for the allowance)",
        officer_role="Role that may award points and change rules in this pool",
        copy_rules_from="Start with another pool's rules (defaults to Main's)",
    )
    @app_commands.autocomplete(copy_rules_from=pool_autocomplete)
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.DISCORD_MANAGER)
    async def pool_create(  # noqa: PLR0917
        self,
        interaction: discord.Interaction,
        name: app_commands.Range[str, 1, MAX_POOL_NAME],
        description: app_commands.Range[str, 0, MAX_POOL_DESCRIPTION] = "",
        member_role: discord.Role | None = None,
        officer_role: discord.Role | None = None,
        copy_rules_from: str | None = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        try:
            source = await dkp_pools.find_pool(guild.id, copy_rules_from)
            created = await dkp_pools.create_pool(
                guild.id,
                name,
                interaction.user.id,
                description=description,
                member_role_id=member_role.id if member_role else None,
                officer_role_id=officer_role.id if officer_role else None,
            )
        except DkpError as exc:
            await _send_error(interaction, str(exc))
            return
        rules = await ops_rules.get_rules(guild.id, source.id)
        await ops_rules.save_rules(guild.id, rules, interaction.user.id, created.id)
        embed = rules_embed(rules, title="New pool", pool=created)
        embed.insert_field_at(
            0, name="Members", value=_role_text(created.member_role_id)
        )
        embed.insert_field_at(
            1, name="Officers", value=_role_text(created.officer_role_id)
        )
        await interaction.response.send_message(
            content=(
                f"Created the **{created.name}** pool with the {source.name} pool's "
                "rules. Use `pool:` on /op start, /dkp award and /op rule."
            ),
            embed=embed,
            allowed_mentions=NO_PINGS,
        )

    @pool_group.command(name="edit", description="Rename a pool or change its roles")
    @app_commands.describe(
        pool="Pool to change",
        name="New name",
        description="New description",
        member_role="New member role",
        officer_role="New officer role",
        clear_member_role="Remove the member role (anyone counts for the allowance)",
        clear_officer_role="Remove the officer role",
    )
    @app_commands.autocomplete(pool=pool_autocomplete)
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.DISCORD_MANAGER)
    async def pool_edit(  # noqa: PLR0917
        self,
        interaction: discord.Interaction,
        pool: str,
        name: app_commands.Range[str, 1, MAX_POOL_NAME] | None = None,
        description: app_commands.Range[str, 0, MAX_POOL_DESCRIPTION] | None = None,
        member_role: discord.Role | None = None,
        officer_role: discord.Role | None = None,
        clear_member_role: bool = False,
        clear_officer_role: bool = False,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        changes: dict[str, object] = {}
        if name is not None:
            changes["name"] = name
        if description is not None:
            changes["description"] = description
        if clear_member_role:
            changes["member_role_id"] = None
        elif member_role is not None:
            changes["member_role_id"] = member_role.id
        if clear_officer_role:
            changes["officer_role_id"] = None
        elif officer_role is not None:
            changes["officer_role_id"] = officer_role.id
        if not changes:
            await _send_error(interaction, "Nothing to change.")
            return
        try:
            current = await dkp_pools.find_pool(guild.id, pool)
            updated = await dkp_pools.update_pool(
                guild.id,
                current.id,
                interaction.user.id,
                **changes,  # type: ignore[arg-type]
            )
        except DkpError as exc:
            await _send_error(interaction, str(exc))
            return
        await interaction.response.send_message(
            embed=_pool_embed(updated, title="Pool updated"),
            allowed_mentions=NO_PINGS,
        )

    @pool_group.command(
        name="archive",
        description="Archive a pool (balances and history are kept)",
    )
    @app_commands.describe(pool="Pool to archive")
    @app_commands.autocomplete(pool=pool_autocomplete)
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.DISCORD_MANAGER)
    async def pool_archive(self, interaction: discord.Interaction, pool: str) -> None:
        guild = interaction.guild
        assert guild is not None
        try:
            current = await dkp_pools.find_pool(guild.id, pool)
            await dkp_pools.update_pool(
                guild.id, current.id, interaction.user.id, active=False
            )
        except DkpError as exc:
            await _send_error(interaction, str(exc))
            return
        await interaction.response.send_message(
            f"Archived the **{current.name}** pool. Its balances and history are kept, "
            "but it no longer takes points or runs weekly jobs."
        )

    @pool_group.command(name="list", description="List the DKP pools")
    @app_commands.guild_only()
    async def pool_list(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            await _send_error(interaction, "This command can only be used in a server.")
            return
        pools = await dkp_pools.list_pools(guild.id)
        lines: list[str] = []
        for p in pools:
            rules = await ops_rules.get_rules(guild.id, p.id)
            active = sum(
                1 for m in ops_rules.MODIFIERS if ops_rules.is_active(rules, m)
            )
            extra = []
            if p.member_role_id:
                extra.append(f"members <@&{p.member_role_id}>")
            if p.officer_role_id:
                extra.append(f"officers <@&{p.officer_role_id}>")
            extra.append(f"{active} rule(s) on")
            desc = f": {p.description}" if p.description else ""
            lines.append(f"**{p.name}**{desc}\n  " + " · ".join(extra))
        embed = discord.Embed(
            title="💼 DKP pools", description="\n".join(lines), color=DKP_COLOR
        )
        embed.set_footer(text="/dkp rules pool:<name> shows a pool's checklist")
        await interaction.response.send_message(
            embed=embed, ephemeral=True, allowed_mentions=NO_PINGS
        )


def _role_text(role_id: int | None) -> str:
    return f"<@&{role_id}>" if role_id else "Anyone"


def _pool_embed(pool: Pool, title: str) -> discord.Embed:
    embed = discord.Embed(
        title=f"{title}: {pool.name}",
        description=pool.description or None,
        color=DKP_COLOR,
    )
    embed.add_field(name="Members", value=_role_text(pool.member_role_id))
    embed.add_field(name="Officers", value=_role_text(pool.officer_role_id))
    return embed


def _pool_members(guild: discord.Guild, pool: Pool) -> set[int] | None:
    """IDs of the pool's member role, or None when the pool has no role."""
    if pool.member_role_id is None:
        return None
    role = guild.get_role(pool.member_role_id)
    if role is None:
        return set()
    return {m.id for m in role.members if not m.bot}


class DkpCog(commands.Cog):
    """Registers /dkp and runs each pool's weekly decay and allowance."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.group = DkpCommands(bot)

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self.group)
        self.weekly_jobs.start()
        logger.info("Loaded DkpCommands")

    async def cog_unload(self) -> None:
        self.weekly_jobs.cancel()
        self.bot.tree.remove_command(self.group.name)
        logger.info("Unloaded DkpCommands")

    @tasks.loop(hours=1)
    async def weekly_jobs(self) -> None:
        """Hourly check; each job only acts once a week per pool."""
        await self.run_due_jobs()

    @weekly_jobs.before_loop
    async def _wait_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def run_due_jobs(self, now: int | None = None) -> None:
        bot_user = self.bot.user
        if bot_user is None:
            return
        current = now if now is not None else int(time.time())
        for guild in list(self.bot.guilds):
            try:
                pools = await dkp_pools.list_pools(guild.id)
            except Exception:
                logger.exception(
                    "Couldn't list DKP pools", extra={"guild_id": guild.id}
                )
                continue
            for pool in pools:
                try:
                    rules = await ops_rules.get_rules(guild.id, pool.id)
                    if not any(dkp_jobs.job_enabled(rules, j) for j in dkp_jobs.JOBS):
                        continue
                    await dkp_jobs.run_pool_jobs(
                        guild.id,
                        pool.id,
                        rules,
                        bot_user.id,
                        eligible=_pool_members(guild, pool),
                        now=current,
                    )
                except Exception:
                    logger.exception(
                        "Weekly DKP job failed",
                        extra={"guild_id": guild.id, "pool_id": pool.id},
                    )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(DkpCog(bot))
