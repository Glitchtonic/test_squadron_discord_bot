"""Shared pool helpers for the /dkp and /op commands: autocomplete and access."""

import discord
from discord import app_commands
from discord.ext import commands

from helpers.permissions_helper import PermissionLevel, get_permission_level
from services import dkp_pools, ops_rules
from services.dkp_pools import Pool
from services.ops_rules import MODIFIERS, OpsRules
from utils.logging import get_logger

logger = get_logger(__name__)


async def pool_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Suggest active pool names that contain what the member typed."""
    guild = interaction.guild
    if guild is None:
        return []
    try:
        pools = await dkp_pools.list_pools(guild.id)
    except Exception:
        logger.exception("Pool autocomplete failed")
        return []
    needle = current.casefold().strip()
    return [
        app_commands.Choice(name=p.name, value=p.name)
        for p in pools
        if needle in p.name.casefold()
    ][:25]


def is_pool_officer(member: discord.Member, pool: Pool) -> bool:
    """True if the member holds the pool's officer role."""
    if pool.officer_role_id is None:
        return False
    return any(role.id == pool.officer_role_id for role in member.roles)


async def can_manage_pool(
    bot: commands.Bot,
    member: discord.Member,
    guild: discord.Guild,
    pool: Pool,
    min_level: PermissionLevel = PermissionLevel.MODERATOR,
) -> bool:
    """Whether a member may change points or rules in a pool.

    AI Notes:
        Server staff at ``min_level`` or above manage every pool. A pool's
        officer role manages that pool only, never Main.
    """
    if not pool.is_main and is_pool_officer(member, pool):
        return True
    level = await get_permission_level(bot, member, guild)
    return level >= min_level


def pool_label(pool: Pool) -> str:
    """Short label used in embeds, e.g. "Main pool" or "Ironclad pool"."""
    return f"{pool.name} pool"


def fit_lines(lines: list[str], limit: int = 4000) -> str:
    """Join whole lines up to ``limit`` characters, noting how many were cut.

    Discord rejects the whole message when a text is too long, and slicing
    the joined text can cut a mention or link in half.
    """
    text = "\n".join(lines)
    if len(text) <= limit:
        return text
    kept: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > limit - 20:
            break
        kept.append(line)
        used += len(line) + 1
    return "\n".join([*kept, f"…and {len(lines) - len(kept)} more"])


RULES_COLOR = 0x5865F2


def rules_embed(
    rules: OpsRules,
    title: str = "DKP rules in effect",
    pool: Pool | None = None,
) -> discord.Embed:
    """Checklist of every modifier: ✅ active, ⬜ off.

    Op modifiers come first, then the weekly jobs (decay and allowance).
    """
    op_lines: list[str] = []
    weekly_lines: list[str] = []
    for m in MODIFIERS:
        mark = "✅" if ops_rules.is_active(rules, m) else "⬜"
        line = f"{mark} **{m.label}**: {ops_rules.describe(rules, m)}"
        (weekly_lines if m.weekly else op_lines).append(line)
    if pool is not None:
        title = f"{title} · {pool_label(pool)}"
    description = "**Op payouts**\n" + "\n".join(op_lines)
    description += "\n\n**Weekly**\n" + "\n".join(weekly_lines)
    embed = discord.Embed(title=title, description=description, color=RULES_COLOR)
    embed.set_footer(
        text="✅ active · ⬜ off · Managers and pool officers use /op rule"
    )
    return embed
