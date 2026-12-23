"""/op slash commands: live ops with ready checks, voice attendance and payouts.

Flow: ``/op start`` -> ``/op readycheck`` (any number) -> ``/op end`` ->
an officer presses **Confirm payout** on the report.

AI Notes:
    No ``from __future__ import annotations`` here: commands use
    ``@require_permission_level`` and discord.py resolves string annotations
    against the decorator module's globals (see the /dkp cog).
    Ready-check and payout buttons are DynamicItems, so they keep working
    after a restart without re-sending messages.
"""

import asyncio
import io
import re
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.dkp.access import (
    can_manage_pool,
    is_pool_officer,
    pool_autocomplete,
    pool_label,
    rules_embed,
)
from helpers.decorators import require_permission_level
from helpers.permissions_helper import PermissionLevel, get_permission_level
from services import dkp_pools, ops_rules, ops_service
from services.dkp_service import DkpError
from services.ops_rules import MODIFIERS
from services.ops_service import MemberReport, Op, OpsError, ReadyCheck
from utils.log_context import get_interaction_extra
from utils.logging import get_logger

logger = get_logger(__name__)

OPS_COLOR = 0x5B63D6
TRAP_COLOR = 0xC23B42
DONE_COLOR = 0x2FA86B
NO_PINGS = discord.AllowedMentions.none()
REFRESH_DELAY = 1.5
REPORT_LINES = 40

MODE_CHOICES = [
    app_commands.Choice(name="Normal: pressing Ready pays", value="normal"),
    app_commands.Choice(name="Trap: pressing Ready costs points", value="trap"),
    app_commands.Choice(name="Roll call: headcount only, no points", value="roll"),
]
MODIFIER_CHOICES = [app_commands.Choice(name=m.label, value=m.key) for m in MODIFIERS]

DECISION_TEXT = {
    "closed": "⌛ This ready check has closed.",
    "already": "You already answered this check. The first answer counts.",
    "not_in_voice": "🔇 Join the op's voice channel first, then press Ready.",
    "not_in_game": (
        "🎮 This check needs Discord to show you playing {game}. Launch the game "
        "and turn on activity sharing, then try again."
    ),
    "missing": "❌ This ready check no longer exists.",
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def is_playing(member: discord.Member, game_name: str) -> bool:
    """True if Discord shows ``member`` playing ``game_name`` right now."""
    wanted = game_name.casefold()
    for activity in getattr(member, "activities", ()) or ():
        if getattr(activity, "type", None) != discord.ActivityType.playing:
            continue
        name = getattr(activity, "name", None) or ""
        if name.casefold() == wanted:
            return True
    return False


def voice_members(
    guild: discord.Guild, channel_ids: list[int]
) -> list[tuple[discord.Member, int]]:
    """Non-bot members currently in any of the channels, with their channel."""
    found: list[tuple[discord.Member, int]] = []
    for channel_id in channel_ids:
        channel = guild.get_channel(channel_id)
        for member in getattr(channel, "members", []) or []:
            if not member.bot:
                found.append((member, channel_id))
    return found


def _signed(amount: int) -> str:
    return f"+{amount}" if amount > 0 else str(amount)


def _mentions(user_ids: list[int], limit: int = 1000) -> str:
    if not user_ids:
        return "—"
    text = ", ".join(f"<@{u}>" for u in user_ids)
    if len(text) > limit:
        text = text[:limit].rsplit(",", 1)[0] + ", …"
    return text


def check_embed(
    check: ReadyCheck, op: Op, responses: dict[int, Any], now: int
) -> discord.Embed:
    """Render a ready check's current state."""
    live = not check.closed and now < check.closes_at
    game = op.rules.game_name
    if check.mode == "trap":
        title = "⚠️ Ready check: do NOT press Ready"
        desc = (
            "If you're paying attention, **don't press Ready**. "
            f"Pressing it costs **{check.amount}** DKP."
        )
        color = TRAP_COLOR
    elif check.mode == "roll":
        title = "📋 Roll call"
        desc = "Press **Ready** so we know you're here. No points for this one."
        color = OPS_COLOR
    else:
        title = "✅ Ready check"
        pays = (
            f" Pays **+{check.amount}** DKP."
            if check.amount and op.rules.ready_on
            else ""
        )
        desc = f"Press **Ready** if you're set.{pays}"
        color = OPS_COLOR
    if check.require_in_game:
        desc += f"\nYou must be shown playing **{game}** to answer."
    desc += f"\n{'Closes' if live else 'Closed'} <t:{check.closes_at}:R>."
    embed = discord.Embed(
        title=title, description=desc, color=color if live else DONE_COLOR
    )
    ready = [u for u, r in responses.items() if r.response == "ready"]
    not_ready = [u for u, r in responses.items() if r.response == "not"]
    waiting = [u for u in check.expected if u not in responses]
    embed.add_field(name=f"Ready ({len(ready)})", value=_mentions(ready), inline=False)
    if not_ready:
        embed.add_field(
            name=f"Not ready ({len(not_ready)})",
            value=_mentions(not_ready),
            inline=False,
        )
    embed.add_field(
        name=f"{'Waiting on' if live else 'No answer'} ({len(waiting)})",
        value=_mentions(waiting),
        inline=False,
    )
    embed.set_footer(text=f"Op #{op.id} {op.name} · check #{check.id}")
    return embed


def check_view(check_id: int, *, disabled: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for choice in ("ready", "not"):
        button = ReadyButton(check_id, choice)
        button.item.disabled = disabled
        view.add_item(button)
    return view


def report_embed(
    op: Op, reports: list[MemberReport], *, paid: bool = False
) -> discord.Embed:
    minutes = ((op.ended_at or int(time.time())) - op.started_at) // 60
    attended = sum(1 for r in reports if r.attended)
    total = sum(r.total for r in reports)
    state = {
        "paid": "Paid",
        "ended": "Ended, payout pending",
        "live": "Live",
        "cancelled": "Cancelled",
    }.get(op.status, op.status)
    lines = []
    for r in reports[:REPORT_LINES]:
        bits = [f"{r.minutes} min"]
        if r.ready_count:
            bits.append(f"ready {r.ready_count}")
        if r.trap_presses:
            bits.append(f"trap {r.trap_presses}")
        if r.ignored:
            bits.append(f"ignored {r.ignored}")
        if r.in_game:
            bits.append("in game")
        lines.append(f"`{_signed(r.total):>5}` <@{r.user_id}> · " + " · ".join(bits))
    if len(reports) > REPORT_LINES:
        lines.append(f"…and {len(reports) - REPORT_LINES} more in the CSV.")
    embed = discord.Embed(
        title=f"📊 Op #{op.id}: {op.name}",
        description="\n".join(lines) or "Nobody was recorded in the op's channels.",
        color=DONE_COLOR if paid or op.status == "paid" else OPS_COLOR,
    )
    embed.add_field(name="Status", value=state, inline=True)
    embed.add_field(name="Length", value=f"{minutes} min", inline=True)
    embed.add_field(
        name="Attended",
        value=f"{attended} of {len(reports)} (≥{op.rules.attend_threshold_pct}%)",
        inline=True,
    )
    embed.add_field(name="Total DKP", value=_signed(total), inline=True)
    embed.add_field(name="Leader", value=f"<@{op.leader_id}>", inline=True)
    return embed


def report_file(
    op: Op, reports: list[MemberReport], guild: discord.Guild | None
) -> discord.File:
    names: dict[int, str] = {}
    if guild is not None:
        for r in reports:
            member = guild.get_member(r.user_id)
            if member is not None:
                names[r.user_id] = member.display_name
    data = ops_service.report_csv(op, reports, names).encode("utf-8")
    return discord.File(io.BytesIO(data), filename=f"op-{op.id}-attendance.csv")


def payout_view(op_id: int, *, disabled: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for action in ("confirm", "cancel"):
        button = PayoutButton(op_id, action)
        button.item.disabled = disabled
        view.add_item(button)
    return view


def _cog(interaction: discord.Interaction) -> "OpsCog | None":
    get_cog = getattr(interaction.client, "get_cog", None)
    cog = get_cog("OpsCog") if get_cog else None
    return cog if isinstance(cog, OpsCog) else None


# ---------------------------------------------------------------------------
# Persistent buttons
# ---------------------------------------------------------------------------


class ReadyButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"ops:rc:(?P<check>[0-9]+):(?P<choice>ready|not)",
):
    """Ready / Not ready button on a ready check (survives restarts)."""

    def __init__(self, check_id: int, choice: str) -> None:
        ready = choice == "ready"
        super().__init__(
            discord.ui.Button(
                label="Ready" if ready else "Not ready",
                style=discord.ButtonStyle.success
                if ready
                else discord.ButtonStyle.secondary,
                custom_id=f"ops:rc:{check_id}:{choice}",
            )
        )
        self.check_id = check_id
        self.choice = choice

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> "ReadyButton":
        return cls(int(match["check"]), match["choice"])

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = _cog(interaction)
        if cog is None:
            await interaction.response.send_message(
                "❌ Ops are not loaded right now.", ephemeral=True
            )
            return
        await cog.handle_ready(interaction, self.check_id, self.choice)


class PayoutButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"ops:pay:(?P<op>[0-9]+):(?P<action>confirm|cancel)",
):
    """Confirm payout / Cancel op buttons on an op report (moderator+)."""

    def __init__(self, op_id: int, action: str) -> None:
        confirm = action == "confirm"
        super().__init__(
            discord.ui.Button(
                label="Confirm payout" if confirm else "Cancel op (no points)",
                style=discord.ButtonStyle.success
                if confirm
                else discord.ButtonStyle.danger,
                custom_id=f"ops:pay:{op_id}:{action}",
            )
        )
        self.op_id = op_id
        self.action = action

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
    ) -> "PayoutButton":
        return cls(int(match["op"]), match["action"])

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = _cog(interaction)
        if cog is None:
            await interaction.response.send_message(
                "❌ Ops are not loaded right now.", ephemeral=True
            )
            return
        await cog.handle_payout(interaction, self.op_id, self.action)


# ---------------------------------------------------------------------------
# Slash commands
# ---------------------------------------------------------------------------


class OpsCommands(app_commands.Group):
    """The /op command group."""

    def __init__(self, cog: "OpsCog") -> None:
        super().__init__(
            name="op", description="Run ops: ready checks, attendance, DKP payouts"
        )
        self.cog = cog
        self.bot = cog.bot

    async def _resolve(
        self,
        interaction: discord.Interaction,
        op_id: int | None,
        *,
        live_only: bool = True,
    ) -> Op | None:
        """Find the op a command means, or explain why it can't."""
        guild = interaction.guild
        assert guild is not None
        if op_id is not None:
            op = await ops_service.get_op(op_id, guild.id)
            if op is None:
                await interaction.response.send_message(
                    f"❌ No op #{op_id} in this server.", ephemeral=True
                )
                return None
            if live_only and op.status != ops_service.STATUS_LIVE:
                await interaction.response.send_message(
                    f"❌ Op #{op_id} is {op.status}.", ephemeral=True
                )
                return None
            return op
        live = await ops_service.list_ops(guild.id)
        member = interaction.user
        voice = getattr(member, "voice", None)
        if voice and voice.channel:
            for op in live:
                if voice.channel.id in op.channel_ids:
                    return op
        if len(live) == 1:
            return live[0]
        if not live:
            await interaction.response.send_message(
                "❌ No live op. Start one with `/op start`.", ephemeral=True
            )
        else:
            names = ", ".join(f"#{o.id} {o.name}" for o in live[:10])
            await interaction.response.send_message(
                f"❌ Several ops are live ({names}). Add the `op` option, or run this from the op's voice channel.",
                ephemeral=True,
            )
        return None

    @app_commands.command(name="start", description="Start an op in a voice channel")
    @app_commands.describe(
        name="Op name, e.g. Escort run",
        channel="Main voice channel for the op",
        leader="Op leader (defaults to you)",
        extra_channel="Another voice channel that counts for attendance",
        pool="DKP pool the op pays into (defaults to Main)",
    )
    @app_commands.autocomplete(pool=pool_autocomplete)
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.STAFF)
    async def start(  # noqa: PLR0917
        self,
        interaction: discord.Interaction,
        name: app_commands.Range[str, 1, 100],
        channel: discord.VoiceChannel,
        leader: discord.Member | None = None,
        extra_channel: discord.VoiceChannel | None = None,
        pool: str | None = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        try:
            target_pool = await dkp_pools.find_pool(guild.id, pool)
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        channel_ids = [channel.id] + ([extra_channel.id] if extra_channel else [])
        rules = await ops_rules.get_rules(guild.id, target_pool.id)
        present = voice_members(guild, channel_ids)
        leader_id = (leader or interaction.user).id
        try:
            op = await ops_service.start_op(
                guild_id=guild.id,
                name=name,
                channel_ids=channel_ids,
                leader_id=leader_id,
                actor_id=interaction.user.id,
                rules=rules,
                present=[(m.id, cid) for m, cid in present],
                in_game=[m.id for m, _ in present if is_playing(m, rules.game_name)],
                pool_id=target_pool.id,
            )
        except OpsError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        self.cog.track(op)

        embed = discord.Embed(
            title=f"🛰️ Op #{op.id}: {op.name} is live",
            description=(
                f"Leader: <@{leader_id}>\nChannels: "
                + ", ".join(f"<#{c}>" for c in channel_ids)
                + f"\nStarted <t:{op.started_at}:t> with {len(present)} in voice."
                + f"\nPays into: **{pool_label(target_pool)}**"
            ),
            color=OPS_COLOR,
        )
        active = [m.label for m in MODIFIERS if ops_rules.is_active(rules, m)]
        embed.add_field(
            name="Rules", value=", ".join(active) or "None active", inline=False
        )
        embed.set_footer(text="Officers: /op readycheck · /op end")
        await interaction.response.send_message(f"Op #{op.id} started.", ephemeral=True)
        card = await self.cog.post_in(channel, interaction.channel, embed=embed)
        if card is not None:
            await ops_service.set_card_message(op.id, card.channel.id, card.id)

    @app_commands.command(
        name="readycheck", description="Post a ready check to everyone in the op"
    )
    @app_commands.describe(
        mode="Normal pays, trap costs points if pressed, roll call is a headcount",
        amount="Points for this check (defaults to the rules' ready check amount)",
        window="Seconds the buttons stay open (default 120)",
        require_in_game="Only members Discord shows in game can answer",
        op="Op number (only needed when several ops are live)",
    )
    @app_commands.choices(mode=MODE_CHOICES)
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.STAFF)
    async def readycheck(  # noqa: PLR0917
        self,
        interaction: discord.Interaction,
        mode: app_commands.Choice[str] | None = None,
        amount: app_commands.Range[int, 0, 1000] | None = None,
        window: app_commands.Range[int, 10, 900] = 120,
        require_in_game: bool = False,
        op: int | None = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        target = await self._resolve(interaction, op)
        if target is None:
            return
        mode_value = mode.value if mode else "normal"
        check_amount = amount if amount is not None else target.rules.ready_amount
        if mode_value == "roll":
            check_amount = 0
        expected = [m.id for m, _ in voice_members(guild, target.channel_ids)]
        post_channel = guild.get_channel(target.channel_ids[0]) or interaction.channel
        try:
            check = await ops_service.open_ready_check(
                op=target,
                channel_id=getattr(post_channel, "id", 0),
                mode=mode_value,
                amount=check_amount,
                require_in_game=require_in_game,
                window_seconds=window,
                opened_by=interaction.user.id,
                expected=expected,
            )
        except OpsError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"Ready check #{check.id} posted in {getattr(post_channel, 'mention', 'the op channel')}.",
            ephemeral=True,
        )
        embed = check_embed(check, target, {}, int(time.time()))
        content = _mentions(expected, limit=1900) if expected else None
        message = await self.cog.post_in(
            post_channel,
            interaction.channel,
            content=content,
            embed=embed,
            view=check_view(check.id),
            allowed_mentions=discord.AllowedMentions(
                users=True, roles=False, everyone=False
            ),
        )
        if message is None:
            await ops_service.close_check(check.id)
            return
        if message.channel.id != check.channel_id:
            check.channel_id = message.channel.id
        await ops_service.set_check_message(check.id, message.id)
        check.message_id = message.id
        self.cog.schedule_close(check, message.channel.id)

    @app_commands.command(
        name="end", description="End an op and post the attendance report"
    )
    @app_commands.describe(op="Op number (only needed when several ops are live)")
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.STAFF)
    async def end(
        self, interaction: discord.Interaction, op: int | None = None
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        target = await self._resolve(interaction, op)
        if target is None:
            return
        try:
            ended = await ops_service.end_op(target.id, guild.id)
        except OpsError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        self.cog.untrack(ended)
        for check in await ops_service.list_checks(ended.id):
            self.cog.refresh_soon(check.id, delay=0)
        reports = await ops_service.build_report(ended)
        await interaction.response.send_message(
            content="Check the numbers, then a moderator confirms the payout. Points are not paid until then.",
            embed=report_embed(ended, reports),
            file=report_file(ended, reports, guild),
            view=payout_view(ended.id),
            allowed_mentions=NO_PINGS,
        )

    @app_commands.command(
        name="report", description="Show an op's attendance report and CSV"
    )
    @app_commands.describe(op="Op number")
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.STAFF)
    async def report(self, interaction: discord.Interaction, op: int) -> None:
        guild = interaction.guild
        assert guild is not None
        target = await self._resolve(interaction, op, live_only=False)
        if target is None:
            return
        reports = await ops_service.build_report(target)
        view = (
            payout_view(target.id)
            if target.status == ops_service.STATUS_ENDED
            else discord.utils.MISSING
        )
        await interaction.response.send_message(
            embed=report_embed(target, reports),
            file=report_file(target, reports, guild),
            view=view,
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )

    @app_commands.command(name="status", description="Who is in the live op so far")
    @app_commands.describe(op="Op number (only needed when several ops are live)")
    @app_commands.guild_only()
    async def status(
        self, interaction: discord.Interaction, op: int | None = None
    ) -> None:
        target = await self._resolve(interaction, op)
        if target is None:
            return
        reports = await ops_service.build_report(target)
        await interaction.response.send_message(
            embed=report_embed(target, reports),
            ephemeral=True,
            allowed_mentions=NO_PINGS,
        )

    @app_commands.command(name="list", description="Recent ops in this server")
    @app_commands.guild_only()
    async def list_ops(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        assert guild is not None
        ops = await ops_service.list_ops(
            guild.id,
            statuses=(
                ops_service.STATUS_LIVE,
                ops_service.STATUS_ENDED,
                ops_service.STATUS_PAID,
                ops_service.STATUS_CANCELLED,
            ),
            limit=15,
        )
        if not ops:
            await interaction.response.send_message("No ops yet.", ephemeral=True)
            return
        lines = [
            f"**#{o.id}** {o.name} · {o.status} · <t:{o.started_at}:d>" for o in ops
        ]
        embed = discord.Embed(
            title="Recent ops", description="\n".join(lines), color=OPS_COLOR
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="rules", description="Show which DKP modifiers are active"
    )
    @app_commands.describe(pool="DKP pool (defaults to Main)")
    @app_commands.autocomplete(pool=pool_autocomplete)
    @app_commands.guild_only()
    async def rules(
        self, interaction: discord.Interaction, pool: str | None = None
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        try:
            target = await dkp_pools.find_pool(guild.id, pool)
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        current = await ops_rules.get_rules(guild.id, target.id)
        await interaction.response.send_message(
            embed=rules_embed(current, pool=target), ephemeral=True
        )

    @app_commands.command(
        name="rule", description="Turn a DKP modifier on or off, or change its amount"
    )
    @app_commands.describe(
        modifier="Which modifier",
        enabled="Turn it on or off",
        amount="New amount, or percent for decay (for modifiers that have one)",
        pool="DKP pool (defaults to Main)",
    )
    @app_commands.choices(modifier=MODIFIER_CHOICES)
    @app_commands.autocomplete(pool=pool_autocomplete)
    @app_commands.guild_only()
    async def rule(
        self,
        interaction: discord.Interaction,
        modifier: app_commands.Choice[str],
        enabled: bool | None = None,
        amount: app_commands.Range[int, 0, 100000] | None = None,
        pool: str | None = None,
    ) -> None:
        """Change one modifier in a pool's rules.

        AI Notes:
            Discord managers change any pool; a pool's officer role may
            change that pool's rules (never Main's).
        """
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "❌ This command can only be used in a server.", ephemeral=True
            )
            return
        try:
            target = await dkp_pools.find_pool(guild.id, pool)
        except DkpError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        if not await can_manage_pool(
            self.cog.bot, member, guild, target, PermissionLevel.DISCORD_MANAGER
        ):
            await interaction.response.send_message(
                f"❌ Only Discord managers or the {pool_label(target)} officers can "
                "change these rules.",
                ephemeral=True,
            )
            return
        if enabled is None and amount is None:
            await interaction.response.send_message(
                "❌ Give `enabled`, `amount`, or both.", ephemeral=True
            )
            return
        current = await ops_rules.get_rules(guild.id, target.id)
        try:
            updated = ops_rules.apply_change(current, modifier.value, enabled, amount)
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await ops_rules.save_rules(guild.id, updated, member.id, target.id)
        await interaction.response.send_message(
            content="Updated. Ops already running keep the rules they started with.",
            embed=rules_embed(updated, title=f"Updated: {modifier.name}", pool=target),
        )

    @app_commands.command(
        name="cancel", description="Cancel an op without paying anyone"
    )
    @app_commands.describe(op="Op number")
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.MODERATOR)
    async def cancel(self, interaction: discord.Interaction, op: int) -> None:
        guild = interaction.guild
        assert guild is not None
        try:
            cancelled = await ops_service.cancel_op(op, guild.id)
        except OpsError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        self.cog.untrack(cancelled)
        await interaction.response.send_message(
            f"Op #{op} ({cancelled.name}) cancelled. No points were paid."
        )
        for check in await ops_service.list_checks(cancelled.id):
            self.cog.refresh_soon(check.id, delay=0)


# ---------------------------------------------------------------------------
# Cog: listeners, timers, button handlers
# ---------------------------------------------------------------------------


class OpsCog(commands.Cog):
    """Tracks live ops and handles their buttons."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.group = OpsCommands(self)
        self._live: dict[int, list[Op]] = {}
        self._close_tasks: dict[int, asyncio.Task[None]] = {}
        self._refresh_tasks: dict[int, asyncio.Task[None]] = {}
        self._restore_task: asyncio.Task[None] | None = None

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self.group)
        self.bot.add_dynamic_items(ReadyButton, PayoutButton)
        self._restore_task = asyncio.create_task(self._restore())
        self.scan_in_game.start()
        logger.info("Loaded OpsCommands")

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self.group.name)
        self.bot.remove_dynamic_items(ReadyButton, PayoutButton)
        self.scan_in_game.cancel()
        for task in [*self._close_tasks.values(), *self._refresh_tasks.values()]:
            task.cancel()
        if self._restore_task:
            self._restore_task.cancel()
        logger.info("Unloaded OpsCommands")

    # -- live op cache -----------------------------------------------------

    def track(self, op: Op) -> None:
        ops = [o for o in self._live.get(op.guild_id, []) if o.id != op.id]
        ops.append(op)
        self._live[op.guild_id] = ops

    def untrack(self, op: Op) -> None:
        self._live[op.guild_id] = [
            o for o in self._live.get(op.guild_id, []) if o.id != op.id
        ]

    def live_ops(self, guild_id: int) -> list[Op]:
        return self._live.get(guild_id, [])

    async def _restore(self) -> None:
        """After (re)start: reload live ops, fix presence, re-arm check timers."""
        try:
            await self.bot.wait_until_ready()
            for op in await ops_service.list_ops():
                self.track(op)
                guild = self.bot.get_guild(op.guild_id)
                if guild is None:
                    continue
                present = voice_members(guild, op.channel_ids)
                await ops_service.reconcile_presence(
                    op.id, {m.id: cid for m, cid in present}
                )
                for member, _ in present:
                    if is_playing(member, op.rules.game_name):
                        await ops_service.mark_in_game(op.id, member.id)
            for check in await ops_service.list_open_checks():
                self.schedule_close(check, check.channel_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Restoring live ops failed", exc_info=exc)

    # -- helpers ---------------------------------------------------------------

    async def post_in(
        self, preferred: Any, fallback: Any, **kwargs: Any
    ) -> discord.Message | None:
        """Send to the voice channel's chat, falling back to the command channel."""
        for target in (preferred, fallback):
            if target is None or not hasattr(target, "send"):
                continue
            try:
                message: discord.Message = await target.send(**kwargs)
                return message
            except discord.HTTPException as exc:
                logger.warning("Couldn't post op message", extra={"error": str(exc)})
        return None

    def schedule_close(self, check: ReadyCheck, channel_id: int) -> None:
        old = self._close_tasks.pop(check.id, None)
        if old:
            old.cancel()
        self._close_tasks[check.id] = asyncio.create_task(
            self._close_later(check.id, check.closes_at)
        )

    async def _close_later(self, check_id: int, closes_at: int) -> None:
        try:
            await asyncio.sleep(max(0.0, closes_at - time.time()))
            await ops_service.close_check(check_id)
            await self._refresh(check_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(
                "Closing ready check failed", extra={"check_id": check_id}, exc_info=exc
            )
        finally:
            self._close_tasks.pop(check_id, None)

    def refresh_soon(self, check_id: int, delay: float = REFRESH_DELAY) -> None:
        """Re-render a check message, batching rapid button presses."""
        if check_id in self._refresh_tasks:
            return

        async def runner() -> None:
            try:
                try:
                    await asyncio.sleep(delay)
                finally:
                    # Presses from here on need a refresh of their own
                    self._refresh_tasks.pop(check_id, None)
                await self._refresh(check_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Ready check refresh failed",
                    extra={"check_id": check_id, "error": str(exc)},
                )

        self._refresh_tasks[check_id] = asyncio.create_task(runner())

    async def _refresh(self, check_id: int) -> None:
        check = await ops_service.get_check(check_id)
        if check is None or check.message_id is None:
            return
        op = await ops_service.get_op(check.op_id)
        channel = self.bot.get_channel(check.channel_id)
        if op is None or channel is None or not hasattr(channel, "get_partial_message"):
            return
        now = int(time.time())
        responses = await ops_service.get_responses(check.id)
        closed = check.closed or now >= check.closes_at
        await channel.get_partial_message(check.message_id).edit(
            embed=check_embed(check, op, responses, now),
            view=check_view(check.id, disabled=closed),
            allowed_mentions=NO_PINGS,
        )

    # -- button handlers -------------------------------------------------------

    async def handle_ready(
        self, interaction: discord.Interaction, check_id: int, choice: str
    ) -> None:
        member = interaction.user
        check = await ops_service.get_check(check_id)
        op = await ops_service.get_op(check.op_id) if check else None
        if check is None or op is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                DECISION_TEXT["missing"], ephemeral=True
            )
            return
        voice = member.voice
        in_voice = bool(voice and voice.channel and voice.channel.id in op.channel_ids)
        in_game = is_playing(member, op.rules.game_name)
        try:
            decision, check, op = await ops_service.respond(
                check_id=check_id,
                user_id=member.id,
                response=choice,
                in_voice=in_voice,
                in_game=in_game,
            )
        except Exception as exc:
            logger.exception(
                "Ready check answer failed",
                extra=get_interaction_extra(interaction),
                exc_info=exc,
            )
            await interaction.response.send_message(
                "❌ Couldn't record that. Try again.", ephemeral=True
            )
            return
        if decision != "ok" or check is None or op is None:
            text = DECISION_TEXT.get(decision, DECISION_TEXT["missing"])
            await interaction.response.send_message(
                text.format(game=op.rules.game_name if op else "the game"),
                ephemeral=True,
            )
            return
        if choice == "not":
            text = "Marked **not ready**."
        elif check.mode == "trap":
            text = (
                f"⚠️ That was a trap check: it said not to press Ready. "
                f"**-{check.amount}** DKP when the op is paid."
                if op.rules.trap_on and check.amount
                else "⚠️ That was a trap check. No points this time."
            )
        elif check.mode == "roll":
            text = "📋 Counted as here."
        else:
            text = (
                f"✅ You're ready. **+{check.amount}** DKP when the op is paid."
                if op.rules.ready_on and check.amount
                else "✅ You're ready."
            )
        await interaction.response.send_message(text, ephemeral=True)
        self.refresh_soon(check.id)

    async def _officer_of_op_pool(
        self, member: discord.Member, guild_id: int, op_id: int
    ) -> bool:
        """True if the member is an officer of the (non-Main) pool the op pays."""
        op = await ops_service.get_op(op_id, guild_id)
        if op is None or op.pool_id == 0:
            return False
        pool = await dkp_pools.get_pool(guild_id, op.pool_id)
        return pool is not None and is_pool_officer(member, pool)

    async def handle_payout(
        self, interaction: discord.Interaction, op_id: int, action: str
    ) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "❌ This only works in a server.", ephemeral=True
            )
            return
        level = await get_permission_level(self.bot, member, guild)
        if level < PermissionLevel.MODERATOR and not await self._officer_of_op_pool(
            member, guild.id, op_id
        ):
            await interaction.response.send_message(
                "❌ Only moderators and the pool's officers can pay out ops.",
                ephemeral=True,
            )
            return
        try:
            if action == "cancel":
                op = await ops_service.cancel_op(op_id, guild.id)
                self.untrack(op)
                await interaction.response.edit_message(
                    content=f"Op #{op_id} cancelled by {member.mention}. No points were paid.",
                    view=payout_view(op_id, disabled=True),
                    allowed_mentions=NO_PINGS,
                )
                return
            op, reports, adjustments = await ops_service.confirm_payout(
                op_id, guild.id, member.id
            )
        except (OpsError, DkpError) as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        except Exception as exc:
            logger.exception(
                "Op payout failed",
                extra=get_interaction_extra(interaction, op_id=op_id),
                exc_info=exc,
            )
            await interaction.response.send_message(
                "❌ Payout failed. Nothing was paid; try again.", ephemeral=True
            )
            return
        total = sum(a.amount for a in adjustments)
        entries = (
            f"#{adjustments[0].transaction_id}–#{adjustments[-1].transaction_id}"
            if adjustments
            else "none"
        )
        await interaction.response.edit_message(
            content=(
                f"💰 Paid by {member.mention}: {len(adjustments)} ledger entries ({entries}), "
                f"{_signed(total)} DKP in total. Undo any entry with `/dkp undo`."
            ),
            embed=report_embed(op, reports, paid=True),
            view=payout_view(op_id, disabled=True),
            allowed_mentions=NO_PINGS,
        )

    # -- listeners -------------------------------------------------------------

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.bot or not self.live_ops(member.guild.id):
            return
        before_id = before.channel.id if before.channel else None
        after_id = after.channel.id if after.channel else None
        if before_id == after_id:
            return
        for op in self.live_ops(member.guild.id):
            was_in = before_id in op.channel_ids
            now_in = after_id in op.channel_ids
            try:
                if now_in and after_id is not None:
                    await ops_service.record_join(op.id, member.id, after_id)
                    if is_playing(member, op.rules.game_name):
                        await ops_service.mark_in_game(op.id, member.id)
                elif was_in:
                    await ops_service.record_leave(op.id, member.id)
            except Exception as exc:
                logger.exception(
                    "Op presence update failed", extra={"op_id": op.id}, exc_info=exc
                )

    @commands.Cog.listener()
    async def on_presence_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        if after.bot or not self.live_ops(after.guild.id):
            return
        voice = after.voice
        if not voice or not voice.channel:
            return
        for op in self.live_ops(after.guild.id):
            if (
                voice.channel.id in op.channel_ids
                and is_playing(after, op.rules.game_name)
                and not is_playing(before, op.rules.game_name)
            ):
                try:
                    await ops_service.mark_in_game(op.id, after.id)
                except Exception as exc:
                    logger.warning(
                        "Marking in-game failed",
                        extra={"op_id": op.id, "error": str(exc)},
                    )

    @tasks.loop(minutes=5)
    async def scan_in_game(self) -> None:
        """Catch members who were already in game before joining voice.

        Also drops ops that were cancelled from the dashboard.
        """
        for guild_id, ops in list(self._live.items()):
            guild = self.bot.get_guild(guild_id)
            if guild is None or not ops:
                continue
            still_live = {o.id for o in await ops_service.list_ops(guild_id)}
            for op in list(ops):
                if op.id not in still_live:
                    self.untrack(op)
                    continue
                for member, _ in voice_members(guild, op.channel_ids):
                    if is_playing(member, op.rules.game_name):
                        await ops_service.mark_in_game(op.id, member.id)

    @scan_in_game.before_loop
    async def _before_scan(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(OpsCog(bot))
