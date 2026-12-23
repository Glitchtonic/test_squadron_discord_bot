"""/squad commands and the roster card: squads with slots for an op.

Flow: ``/op start`` -> ``/squad setup squads:"Alpha:4, Bravo:4"`` (or a
saved template name) -> members press **Join a squad** on the roster card,
or officers use **Manage roster** / ``/squad assign`` -> ``/squad move``
sends everyone in voice to their squad's channel.

Squads can have capped roles and sit on ships: ``/squad setup squads:"Alpha
[Medic, Rifle x3], Bravo on Polaris [Pilot, Gunner x2]"``. Members pick a
squad or role, or press **Auto-fill me** to take the emptiest open spot;
staff can ``/squad autofill`` everyone in the op's voice channels.

AI Notes:
    No ``from __future__ import annotations``: commands use
    ``@require_permission_level``. Roster buttons are DynamicItems, so they
    keep working after a restart. The pickers they open are ephemeral views
    that only live for a few minutes and need no persistence.
"""

import re
from collections.abc import Callable
from typing import Any, ClassVar

import discord
from discord import app_commands
from discord.ext import commands

from cogs.dkp.access import fit_lines
from helpers.decorators import require_permission_level
from helpers.permissions_helper import PermissionLevel, get_permission_level
from services import op_squads, ops_service
from services.op_squads import Squad, SquadError
from services.ops_service import Op
from utils.logging import get_logger

logger = get_logger(__name__)

SQUAD_COLOR = 0x3BA55C
NO_PINGS = discord.AllowedMentions.none()
PICKER_TIMEOUT = 300
MAX_PICKER_MEMBERS = 25  # Discord's limit for one select menu
MAX_EMBED_TEXT = 5400  # Discord refuses embeds over 6,000 characters in all


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def roster_embed(op: Op, squads: list[Squad]) -> discord.Embed:
    """One field per squad or ship: who's in it, what's open, its channel."""
    filled = sum(len(s.members) for s in squads)
    slots = sum(s.slots for s in squads)
    embed = discord.Embed(
        title=f"🧭 Squads · Op #{op.id}: {op.name}",
        description=(
            f"{filled}/{slots} slots filled. Press **Join a squad** to pick a "
            "squad or role, or **Auto-fill me** to take any open spot."
        ),
        color=SQUAD_COLOR,
    )
    room = min(1024, MAX_EMBED_TEXT // max(len(squads), 1))
    for squad in squads:
        if squad.has_roles:
            order = {role: i for i, role in enumerate(dict.fromkeys(squad.roles))}
            crew = sorted(
                squad.members, key=lambda u: order.get(squad.seats.get(u, ""), 99)
            )
            lines = [
                f"{squad.seats.get(u, op_squads.DEFAULT_SEAT)}: <@{u}>" for u in crew
            ]
            open_seats = squad.open_seats()
            if open_seats:
                lines.append(
                    "*Open: "
                    + ", ".join(
                        f"{r} x{n}" if n > 1 else r for r, n in open_seats.items()
                    )
                    + "*"
                )
        else:
            lines = [f"<@{u}>" for u in squad.members]
            if squad.free:
                lines.append(f"*{squad.free} open*")
        channel = f" · <#{squad.channel_id}>" if squad.channel_id else ""
        icon = "🚀 " if squad.ship else ""
        embed.add_field(
            name=f"{icon}{squad.label} ({len(squad.members)}/{squad.slots}){'' if not squad.full else ' · full'}",
            value=fit_lines(lines, room - len(channel)) + channel,
            inline=True,
        )
    embed.set_footer(text="Officers: Manage roster · /squad assign · /squad move")
    return embed


def roster_view(op_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for action in ("join", "auto", "leave", "manage"):
        view.add_item(RosterButton(op_id, action))
    return view


def _cog(interaction: discord.Interaction) -> "SquadsCog | None":
    get_cog = getattr(interaction.client, "get_cog", None)
    cog = get_cog("SquadsCog") if get_cog else None
    return cog if isinstance(cog, SquadsCog) else None


class RosterButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"ops:sq:(?P<op>[0-9]+):(?P<action>join|auto|leave|manage)",
):
    """Join / Leave / Manage roster buttons on a roster card."""

    LABELS: ClassVar[dict[str, tuple[str, discord.ButtonStyle]]] = {
        "join": ("Join a squad", discord.ButtonStyle.success),
        "auto": ("Auto-fill me", discord.ButtonStyle.secondary),
        "leave": ("Leave my squad", discord.ButtonStyle.secondary),
        "manage": ("Manage roster", discord.ButtonStyle.primary),
    }

    def __init__(self, op_id: int, action: str) -> None:
        label, style = self.LABELS[action]
        super().__init__(
            discord.ui.Button(
                label=label, style=style, custom_id=f"ops:sq:{op_id}:{action}"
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
    ) -> "RosterButton":
        return cls(int(match["op"]), match["action"])

    async def callback(self, interaction: discord.Interaction) -> None:
        cog = _cog(interaction)
        if cog is None:
            await interaction.response.send_message(
                "❌ Squads are not loaded right now.", ephemeral=True
            )
            return
        await cog.handle_roster_button(interaction, self.op_id, self.action)


# ---------------------------------------------------------------------------
# Ephemeral pickers
# ---------------------------------------------------------------------------


def _squad_options(
    squads: list[Squad], *, only_open: bool
) -> list[discord.SelectOption]:
    return [
        discord.SelectOption(
            label=f"{'🚀 ' if s.ship else ''}{s.label} ({len(s.members)}/{s.slots})"[
                :100
            ],
            value=str(s.id),
        )
        for s in squads
        if not (only_open and s.full)
    ][:25]


def _icon(squad: Squad) -> str:
    return "🚀 " if squad.ship else ""


def _join_options(squads: list[Squad]) -> list[discord.SelectOption]:
    """Auto-fill, any squad by role, then each open squad or role spot.

    Values: ``"auto"``, ``"role:<role>"``, ``"<squad id>"`` or
    ``"<squad id>:<role>"``.
    """
    options = [
        discord.SelectOption(
            label="🎲 Auto-fill: put me in any open spot", value="auto"
        )
    ]
    by_role: dict[str, list[int]] = {}
    for squad in squads:
        for role, free in squad.open_seats().items():
            by_role.setdefault(role, []).append(free)
    for role, counts in by_role.items():
        if len(counts) > 1:
            options.append(
                discord.SelectOption(
                    label=f"Any squad as {role} ({sum(counts)} open)"[:100],
                    value=f"role:{role}"[:100],
                )
            )
    for squad in squads:
        if squad.full:
            continue
        if squad.has_roles:
            for role, free in squad.open_seats().items():
                options.append(
                    discord.SelectOption(
                        label=f"{_icon(squad)}{squad.label} · {role} ({free} open)"[
                            :100
                        ],
                        value=f"{squad.id}:{role}"[:100],
                    )
                )
        else:
            options.append(
                discord.SelectOption(
                    label=f"{_icon(squad)}{squad.label} ({squad.free} open)"[:100],
                    value=str(squad.id),
                )
            )
    return options[:25]


def _placed_text(squads: list[Squad], squad_id: int, role: str | None) -> str:
    squad = next((s for s in squads if s.id == squad_id), None)
    name = squad.label if squad else "the squad"
    return f"**{name}**" + (f" as **{role}**" if role else "")


async def _ensure_live(op: Op) -> None:
    """Pickers stay open for minutes; refuse changes once the op is over.

    Raises:
        SquadError: The op has ended or was cancelled.
    """
    current = await ops_service.get_op(op.id, op.guild_id)
    if current is None or current.status != ops_service.STATUS_LIVE:
        raise SquadError("This op is over, so its squads are locked.")


class JoinPicker(discord.ui.View):
    """A member picks a squad with a free slot for themselves."""

    def __init__(self, cog: "SquadsCog", op: Op, squads: list[Squad]) -> None:
        super().__init__(timeout=PICKER_TIMEOUT)
        self.cog = cog
        self.op = op
        select: discord.ui.Select[Any] = discord.ui.Select(
            placeholder="Pick a squad, a role, or auto-fill",
            options=_join_options(squads),
        )
        select.callback = self._picked  # type: ignore[method-assign]
        self.select = select
        self.add_item(select)

    async def _picked(self, interaction: discord.Interaction) -> None:
        value = self.select.values[0]
        user_id = interaction.user.id
        try:
            await _ensure_live(self.op)
            if value == "auto" or value.startswith("role:"):
                wanted = value.removeprefix("role:") if value != "auto" else None
                squad_id, role = await op_squads.switch(
                    self.op.id, user_id, role=wanted
                )
            else:
                raw_id, _, picked = value.partition(":")
                squad_id, role = int(raw_id), picked or None
                await op_squads.assign(
                    self.op.id, squad_id, [user_id], user_id, role=role
                )
        except SquadError as exc:
            await interaction.response.edit_message(content=f"❌ {exc}", view=None)
            return
        squads = await op_squads.list_squads(self.op.id)
        await interaction.response.edit_message(
            content=f"✅ You're in {_placed_text(squads, squad_id, role)}.", view=None
        )
        await self.cog.refresh_roster(self.op, squads)


class ManagePicker(discord.ui.View):
    """Officer picks a squad, then sets exactly who is in it."""

    def __init__(self, cog: "SquadsCog", op: Op, squads: list[Squad]) -> None:
        super().__init__(timeout=PICKER_TIMEOUT)
        self.cog = cog
        self.op = op
        self.squads = {s.id: s for s in squads}
        select: discord.ui.Select[Any] = discord.ui.Select(
            placeholder="Which squad?", options=_squad_options(squads, only_open=False)
        )
        select.callback = self._squad_picked  # type: ignore[method-assign]
        self.squad_select = select
        self.add_item(select)

    async def _squad_picked(self, interaction: discord.Interaction) -> None:
        squad = self.squads[int(self.squad_select.values[0])]
        guild = interaction.guild
        if len(squad.members) > MAX_PICKER_MEMBERS:
            await interaction.response.edit_message(
                content=(
                    f"❌ **{squad.name}** has more than {MAX_PICKER_MEMBERS} members, "
                    "which is all Discord's picker can show. Use `/squad assign` and "
                    "`/squad remove`, or the dashboard."
                ),
                view=None,
            )
            return
        most = min(squad.slots, MAX_PICKER_MEMBERS)
        defaults = [
            m
            for m in (guild.get_member(u) if guild else None for u in squad.members)
            if m
        ]
        members: discord.ui.UserSelect[Any] = discord.ui.UserSelect(
            placeholder=f"Members of {squad.name} (up to {most})",
            min_values=0,
            max_values=most,
            default_values=defaults,
        )

        async def chosen(inner: discord.Interaction) -> None:
            ids = [u.id for u in members.values if not getattr(u, "bot", False)]
            try:
                await _ensure_live(self.op)
                added, removed = await op_squads.set_members(
                    self.op.id, squad.id, ids, inner.user.id
                )
            except SquadError as exc:
                await inner.response.edit_message(content=f"❌ {exc}", view=None)
                return
            seats = (
                " New members took the first free roles; change one with "
                "`/squad assign role:`."
                if squad.has_roles and added
                else ""
            )
            await inner.response.edit_message(
                content=(
                    f"✅ **{squad.name}** updated: {len(added)} added, "
                    f"{len(removed)} removed. Anyone added was moved out of their old squad."
                    f"{seats}"
                ),
                view=None,
            )
            await self.cog.refresh_roster(self.op)
            await self.cog.dm_placed(self.op, [u for u in added if u != inner.user.id])

        members.callback = chosen  # type: ignore[method-assign,assignment]
        view = discord.ui.View(timeout=PICKER_TIMEOUT)
        view.add_item(members)
        await interaction.response.edit_message(
            content=f"Pick everyone who should be in **{squad.name}**.", view=view
        )


# ---------------------------------------------------------------------------
# Slash commands
# ---------------------------------------------------------------------------


class SquadCommands(app_commands.Group):
    """Squads and templates for ops."""

    def __init__(self, cog: "SquadsCog") -> None:
        super().__init__(name="squad", description="Squads with slots for an op")
        self.cog = cog
        self.bot = cog.bot

    async def _op(
        self, interaction: discord.Interaction, op_id: int | None
    ) -> Op | None:
        """The op a command means: by number, by the caller's voice channel,
        or the only live op."""
        guild = interaction.guild
        assert guild is not None
        if op_id is not None:
            op = await ops_service.get_op(op_id, guild.id)
            if op is None or op.status != ops_service.STATUS_LIVE:
                await interaction.response.send_message(
                    f"❌ Op #{op_id} isn't a live op in this server.", ephemeral=True
                )
                return None
            return op
        live = await ops_service.list_ops(guild.id)
        voice = getattr(interaction.user, "voice", None)
        if voice and voice.channel:
            for op in live:
                if voice.channel.id in op.channel_ids:
                    return op
        if len(live) == 1:
            return live[0]
        await interaction.response.send_message(
            "❌ No live op. Start one with `/op start`."
            if not live
            else "❌ Several ops are live. Add the `op` option.",
            ephemeral=True,
        )
        return None

    async def _squad(
        self, interaction: discord.Interaction, op: Op, name: str
    ) -> Squad | None:
        squads = await op_squads.list_squads(op.id)
        try:
            return op_squads.find_squad(squads, name)
        except SquadError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return None

    @app_commands.command(
        name="setup", description="Give the op squads and post the roster"
    )
    @app_commands.describe(
        squads='Template, or squads like "Alpha:4, Bravo [Medic, Rifle x3], Charlie on Polaris:4"',
        op="Op number (only needed when several ops are live)",
    )
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.STAFF)
    async def setup(
        self,
        interaction: discord.Interaction,
        squads: app_commands.Range[str, 1, 500],
        op: int | None = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        target = await self._op(interaction, op)
        if target is None:
            return
        try:
            specs, template = await op_squads.resolve_specs(guild.id, squads)
            created = await op_squads.set_squads(target.id, specs)
        except SquadError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        source = f" from template **{template}**" if template else ""
        await interaction.response.send_message(
            f"Squads set for op #{target.id}{source}.", ephemeral=True
        )
        await self.cog.post_roster(target, created, interaction.channel)

    @app_commands.command(
        name="assign", description="Put a member in a squad (and role)"
    )
    @app_commands.describe(
        member="Member",
        squad="Squad or ship name",
        role="Role, e.g. Medic or Pilot (leave out for the first free role)",
        op="Op number",
    )
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.STAFF)
    async def assign(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        squad: str,
        role: str | None = None,
        op: int | None = None,
    ) -> None:
        target = await self._op(interaction, op)
        if target is None:
            return
        chosen = await self._squad(interaction, target, squad)
        if chosen is None:
            return
        try:
            await op_squads.assign(
                target.id, chosen.id, [member.id], interaction.user.id, role=role
            )
        except SquadError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        placed = op_squads.find_squad(
            await op_squads.list_squads(target.id), chosen.name
        )
        where = placed.seats.get(member.id)
        seat_text = f" as **{where}**" if where else ""
        await interaction.response.send_message(
            f"✅ {member.mention} is in **{chosen.name}**{seat_text}.",
            allowed_mentions=NO_PINGS,
        )
        await self.cog.refresh_roster(target)
        if member.id != interaction.user.id:
            await self.cog.dm_placed(target, [member.id])

    @app_commands.command(name="remove", description="Take a member out of their squad")
    @app_commands.describe(member="Member", op="Op number")
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.STAFF)
    async def remove(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        op: int | None = None,
    ) -> None:
        target = await self._op(interaction, op)
        if target is None:
            return
        removed = await op_squads.unassign(target.id, member.id)
        await interaction.response.send_message(
            f"✅ {member.mention} removed from their squad."
            if removed
            else f"{member.mention} isn't in a squad.",
            ephemeral=not removed,
            allowed_mentions=NO_PINGS,
        )
        if removed:
            await self.cog.refresh_roster(target)

    @app_commands.command(name="channel", description="Tie a squad to a voice channel")
    @app_commands.describe(
        squad="Squad name", channel="Voice channel (leave out to clear)", op="Op number"
    )
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.STAFF)
    async def channel(
        self,
        interaction: discord.Interaction,
        squad: str,
        channel: discord.VoiceChannel | None = None,
        op: int | None = None,
    ) -> None:
        target = await self._op(interaction, op)
        if target is None:
            return
        chosen = await self._squad(interaction, target, squad)
        if chosen is None:
            return
        await op_squads.set_channel(
            target.id, chosen.id, channel.id if channel else None
        )
        await interaction.response.send_message(
            f"✅ **{chosen.name}** → {channel.mention if channel else 'no channel'}.",
            ephemeral=True,
        )
        await self.cog.refresh_roster(target)

    @app_commands.command(
        name="autofill",
        description="Put everyone in the op's voice channels into open squad spots",
    )
    @app_commands.describe(role="Only fill this role, e.g. Medic", op="Op number")
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.STAFF)
    async def autofill(
        self,
        interaction: discord.Interaction,
        role: str | None = None,
        op: int | None = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        target = await self._op(interaction, op)
        if target is None:
            return
        present: list[int] = []
        for channel_id in target.channel_ids:
            channel = guild.get_channel(channel_id)
            present += [m.id for m in getattr(channel, "members", []) if not m.bot]
        squads = await op_squads.list_squads(target.id)
        if not squads:
            await interaction.response.send_message(
                "❌ This op has no squads yet. Add them with `/squad setup`.",
                ephemeral=True,
            )
            return
        placed_before = {u for s in squads for u in s.members}
        waiting = [u for u in dict.fromkeys(present) if u not in placed_before]
        plan = await op_squads.autofill(
            target.id, waiting, interaction.user.id, role=role
        )
        left = len(waiting) - len(plan)
        note = f" {left} didn't fit (no open spot)." if left else ""
        await interaction.response.send_message(
            f"🎲 Auto-filled {len(plan)} member(s).{note}"
            if waiting
            else "Everyone in the op's voice channels already has a squad.",
            ephemeral=True,
        )
        if plan:
            await self.cog.refresh_roster(target)
            await self.cog.dm_placed(target, [u for u, _s, _r in plan])

    @app_commands.command(
        name="notify", description="DM everyone in the op's squads (or one squad)"
    )
    @app_commands.describe(
        message="What to tell them, e.g. Form up at Port Olisar in 5",
        squad="Only this squad",
        op="Op number",
    )
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.STAFF)
    async def notify(
        self,
        interaction: discord.Interaction,
        message: app_commands.Range[str, 1, 1500],
        squad: str | None = None,
        op: int | None = None,
    ) -> None:
        target = await self._op(interaction, op)
        if target is None:
            return
        squads = await op_squads.list_squads(target.id)
        if squad is not None:
            chosen = await self._squad(interaction, target, squad)
            if chosen is None:
                return
            squads = [chosen]
        recipients = [u for s in squads for u in s.members]
        if not recipients:
            await interaction.response.send_message(
                "Nobody is in a squad yet.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        sent, skipped = await self.cog.dm_members(
            target,
            recipients,
            lambda _u: (
                f"📣 **Op #{target.id}: {target.name}** from "
                f"{interaction.user.display_name}:\n{message}"
            ),
        )
        note = (
            f" {skipped} couldn't be reached (DMs closed or turned off)."
            if skipped
            else ""
        )
        await interaction.followup.send(
            f"📣 Sent to {sent} member(s).{note}", ephemeral=True
        )

    @app_commands.command(
        name="dms", description="Turn squad DMs from the bot on or off for yourself"
    )
    @app_commands.describe(setting="on or off")
    @app_commands.choices(
        setting=[
            app_commands.Choice(name="on", value="on"),
            app_commands.Choice(name="off", value="off"),
        ]
    )
    @app_commands.guild_only()
    async def dms(
        self, interaction: discord.Interaction, setting: app_commands.Choice[str]
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        enabled = setting.value == "on"
        await op_squads.set_dms(guild.id, interaction.user.id, enabled=enabled)
        await interaction.response.send_message(
            "🔔 Squad DMs are on."
            if enabled
            else "🔕 Squad DMs are off. Turn them back on with `/squad dms on`.",
            ephemeral=True,
        )

    @app_commands.command(name="rename", description="Rename a squad or ship")
    @app_commands.describe(
        squad="Current name",
        name='New name, e.g. "Red Team" (or "Red Team on Polaris")',
        op="Op number",
    )
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.STAFF)
    async def rename(
        self,
        interaction: discord.Interaction,
        squad: str,
        name: app_commands.Range[str, 1, 70],
        op: int | None = None,
    ) -> None:
        target = await self._op(interaction, op)
        if target is None:
            return
        chosen = await self._squad(interaction, target, squad)
        if chosen is None:
            return
        try:
            renamed = await op_squads.rename_squad(target.id, chosen.id, name)
        except SquadError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"✅ **{chosen.name}** is now **{renamed.label}**.", ephemeral=True
        )
        await self.cog.refresh_roster(target)

    @app_commands.command(name="ship", description="Put a squad on a ship")
    @app_commands.describe(
        squad="Squad name",
        ship="Ship name, e.g. Polaris (leave out to take the squad off its ship)",
        op="Op number",
    )
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.STAFF)
    async def ship(
        self,
        interaction: discord.Interaction,
        squad: str,
        ship: app_commands.Range[str, 1, 32] | None = None,
        op: int | None = None,
    ) -> None:
        target = await self._op(interaction, op)
        if target is None:
            return
        chosen = await self._squad(interaction, target, squad)
        if chosen is None:
            return
        try:
            await op_squads.set_ship(target.id, chosen.id, ship)
        except SquadError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"🚀 **{chosen.name}** is on **{ship}**."
            if ship
            else f"**{chosen.name}** is no longer on a ship.",
            ephemeral=True,
        )
        await self.cog.refresh_roster(target)

    @app_commands.command(
        name="move", description="Move everyone in voice to their squad's channel"
    )
    @app_commands.describe(op="Op number")
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.STAFF)
    async def move(
        self, interaction: discord.Interaction, op: int | None = None
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        target = await self._op(interaction, op)
        if target is None:
            return
        squads = await op_squads.list_squads(target.id)
        voice: dict[int, int | None] = {}
        for squad in squads:
            for user_id in squad.members:
                member = guild.get_member(user_id)
                state = getattr(member, "voice", None)
                voice[user_id] = state.channel.id if state and state.channel else None
        plan = op_squads.move_plan(squads, voice)
        if not plan:
            await interaction.response.send_message(
                "Nobody needs moving: give squads a channel with `/squad channel`, "
                "and members must already be in voice.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        moved, failed = await self.cog.apply_moves(guild, plan)
        note = (
            f" {failed} couldn't be moved (check the bot's Move Members permission)."
            if failed
            else ""
        )
        await interaction.followup.send(
            f"🔀 Moved {moved} member(s).{note}", ephemeral=True
        )

    @app_commands.command(name="roster", description="Post the op's roster card again")
    @app_commands.describe(op="Op number")
    @app_commands.guild_only()
    async def roster(
        self, interaction: discord.Interaction, op: int | None = None
    ) -> None:
        target = await self._op(interaction, op)
        if target is None:
            return
        squads = await op_squads.list_squads(target.id)
        if not squads:
            await interaction.response.send_message(
                "❌ This op has no squads yet. Staff can add them with `/squad setup`.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message("Posting the roster.", ephemeral=True)
        await self.cog.post_roster(target, squads, interaction.channel)

    @app_commands.command(
        name="template-save", description="Save a reusable squad or ship layout"
    )
    @app_commands.describe(
        name="Template name, e.g. Mining",
        squads='Like "Lasers:4, Haulers:2" or "Polaris [Pilot, Gunner x4]"',
    )
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.STAFF)
    async def template_save(
        self,
        interaction: discord.Interaction,
        name: app_commands.Range[str, 1, 50],
        squads: app_commands.Range[str, 1, 500],
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        try:
            specs = op_squads.parse_spec(squads)
            saved = await op_squads.save_template(
                guild.id, name, specs, interaction.user.id
            )
        except SquadError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
        await interaction.response.send_message(
            f"✅ Saved template **{saved.name}**: {op_squads.format_spec(saved.squads)}. "
            f'Use it with `/squad setup squads:"{saved.name}"`.'
        )

    @app_commands.command(name="templates", description="List saved squad layouts")
    @app_commands.guild_only()
    async def templates(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        assert guild is not None
        saved = await op_squads.list_templates(guild.id)
        if not saved:
            await interaction.response.send_message(
                "No templates yet. Staff can save one with `/squad template-save`.",
                ephemeral=True,
            )
            return
        lines = [
            f"**{t.name}**: {op_squads.format_spec(t.squads)} "
            f"({sum(s.slots for s in t.squads)} slots)"
            for t in saved
        ]
        embed = discord.Embed(
            title="Squad templates", description=fit_lines(lines), color=SQUAD_COLOR
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="template-delete", description="Delete a saved squad layout"
    )
    @app_commands.describe(name="Template name")
    @app_commands.guild_only()
    @require_permission_level(PermissionLevel.MODERATOR)
    async def template_delete(
        self, interaction: discord.Interaction, name: str
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        deleted = await op_squads.delete_template(guild.id, name)
        await interaction.response.send_message(
            f"✅ Deleted template **{name}**."
            if deleted
            else f"❌ No template called {name}.",
            ephemeral=True,
        )


# ---------------------------------------------------------------------------
# Cog
# ---------------------------------------------------------------------------


class SquadsCog(commands.Cog):
    """Registers /squad and handles the roster card buttons."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.group = SquadCommands(self)

    async def cog_load(self) -> None:
        self.bot.tree.add_command(self.group)
        self.bot.add_dynamic_items(RosterButton)
        logger.info("Loaded SquadCommands")

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self.group.name)
        self.bot.remove_dynamic_items(RosterButton)
        logger.info("Unloaded SquadCommands")

    async def post_roster(self, op: Op, squads: list[Squad], fallback: Any) -> None:
        """Post the roster card in the op's voice chat (or the command channel)."""
        guild = self.bot.get_guild(op.guild_id)
        preferred = (
            guild.get_channel(op.channel_ids[0]) if guild and op.channel_ids else None
        )
        for target in (preferred, fallback):
            if target is None or not hasattr(target, "send"):
                continue
            try:
                message = await target.send(
                    embed=roster_embed(op, squads),
                    view=roster_view(op.id),
                    allowed_mentions=NO_PINGS,
                )
            except discord.HTTPException as exc:
                logger.warning("Couldn't post roster", extra={"error": str(exc)})
                continue
            await op_squads.set_roster_message(op.id, message.channel.id, message.id)
            return

    async def refresh_roster(self, op: Op, squads: list[Squad] | None = None) -> None:
        """Edit the posted roster card to show the current squads."""
        where = await op_squads.get_roster_message(op.id)
        if where is None:
            return
        channel = self.bot.get_channel(where[0])
        if channel is None or not hasattr(channel, "get_partial_message"):
            return
        current = squads if squads is not None else await op_squads.list_squads(op.id)
        try:
            await channel.get_partial_message(where[1]).edit(
                embed=roster_embed(op, current), allowed_mentions=NO_PINGS
            )
        except discord.HTTPException as exc:
            logger.warning("Couldn't refresh roster", extra={"error": str(exc)})

    async def dm_members(
        self, op: Op, user_ids: list[int], text_for: Callable[[int], str]
    ) -> tuple[int, int]:
        """DM each member ``text_for(user_id)``, skipping anyone who opted out.

        Returns (sent, skipped). Closed DMs count as skipped; nothing raises.
        """
        guild = self.bot.get_guild(op.guild_id)
        opted_out = await op_squads.dm_opted_out(op.guild_id)
        sent = skipped = 0
        for user_id in dict.fromkeys(user_ids):
            member = guild.get_member(user_id) if guild else None
            if member is None or user_id in opted_out or getattr(member, "bot", False):
                skipped += 1
                continue
            try:
                await member.send(
                    text_for(user_id) + "\n-# Turn these off with /squad dms off.",
                    allowed_mentions=NO_PINGS,
                )
                sent += 1
            except discord.HTTPException:
                skipped += 1
        return sent, skipped

    async def dm_placed(self, op: Op, user_ids: list[int]) -> int:
        """Tell members someone else put them in a squad: where, and a roster link."""
        if not user_ids:
            return 0
        squads = await op_squads.list_squads(op.id)
        where = await op_squads.get_roster_message(op.id)
        link = (
            f"\nRoster: https://discord.com/channels/{op.guild_id}/{where[0]}/{where[1]}"
            if where
            else ""
        )
        guild = self.bot.get_guild(op.guild_id)
        server = f" in **{guild.name}**" if guild else ""

        def text(user_id: int) -> str:
            squad = next((s for s in squads if user_id in s.members), None)
            if squad is None:
                return f"You were taken out of your squad for **Op #{op.id}: {op.name}**{server}."
            role = squad.seats.get(user_id)
            voice = f"\nVoice: <#{squad.channel_id}>" if squad.channel_id else ""
            return (
                f"🧭 You're in **{squad.label}**"
                + (f" as **{role}**" if role else "")
                + f" for **Op #{op.id}: {op.name}**{server}.{voice}{link}"
            )

        sent, _skipped = await self.dm_members(op, user_ids, text)
        return sent

    async def apply_moves(
        self, guild: discord.Guild, plan: list[tuple[int, int]]
    ) -> tuple[int, int]:
        moved = failed = 0
        for user_id, channel_id in plan:
            member = guild.get_member(user_id)
            channel = guild.get_channel(channel_id)
            if member is None or channel is None:
                failed += 1
                continue
            try:
                await member.move_to(channel, reason="Squad move")  # type: ignore[arg-type]
                moved += 1
            except discord.HTTPException:
                failed += 1
        return moved, failed

    async def handle_roster_button(
        self, interaction: discord.Interaction, op_id: int, action: str
    ) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "❌ This only works in a server.", ephemeral=True
            )
            return
        op = await ops_service.get_op(op_id, guild.id)
        if op is None or op.status != ops_service.STATUS_LIVE:
            await interaction.response.send_message(
                "⌛ This op is over, so its squads are locked.", ephemeral=True
            )
            return
        squads = await op_squads.list_squads(op.id)
        if action == "leave":
            removed = await op_squads.unassign(op.id, member.id)
            await interaction.response.send_message(
                "👋 You left your squad." if removed else "You're not in a squad.",
                ephemeral=True,
            )
            if removed:
                await self.refresh_roster(op)
            return
        if action == "auto":
            current = next((s for s in squads if member.id in s.members), None)
            if current is not None:
                await interaction.response.send_message(
                    f"You're already in {_placed_text(squads, current.id, current.seats.get(member.id))}. "
                    "Press **Leave my squad** first to be placed again.",
                    ephemeral=True,
                )
                return
            plan = await op_squads.autofill(op.id, [member.id], member.id)
            if not plan:
                await interaction.response.send_message(
                    "Every squad is full.", ephemeral=True
                )
                return
            _user, squad_id, role = plan[0]
            squads = await op_squads.list_squads(op.id)
            await interaction.response.send_message(
                f"🎲 You're in {_placed_text(squads, squad_id, role)}.", ephemeral=True
            )
            await self.refresh_roster(op, squads)
            return
        if action == "join":
            if all(s.full for s in squads):
                await interaction.response.send_message(
                    "Every squad is full.", ephemeral=True
                )
                return
            await interaction.response.send_message(
                "Which squad do you want to join?",
                view=JoinPicker(self, op, squads),
                ephemeral=True,
            )
            return
        level = await get_permission_level(self.bot, member, guild)
        if level < PermissionLevel.STAFF:
            await interaction.response.send_message(
                "❌ Only staff can manage the roster.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            "Pick a squad to edit.", view=ManagePicker(self, op, squads), ephemeral=True
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SquadsCog(bot))
