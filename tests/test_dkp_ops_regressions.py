"""Regression tests for bugs found in the pre-handoff review of DKP, ops and auctions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs.dkp import auctions as auction_cog
from cogs.dkp.access import fit_lines
from cogs.dkp.auctions import AuctionCommands
from cogs.ops.commands import OpsCog
from cogs.ops.squads import JoinPicker, ManagePicker, SquadsCog, roster_embed
from services import auction_modes as modes
from services import (
    dkp_auction_service,
    dkp_jobs,
    dkp_pools,
    dkp_service,
    op_squads,
    ops_service,
)
from services.dkp_service import DkpError
from services.op_squads import Squad, SquadError
from services.ops_rules import OpsRules
from tests.test_helpers import FakeInteraction

GUILD = 123  # FakeInteraction's guild id
OFFICER = 99
CHANNEL = 555
WEEK = dkp_jobs.WEEK_SECONDS
NOW = 1_800_000_000


async def _auction(preset: str, **kwargs: Any) -> dkp_auction_service.Auction:
    return await dkp_auction_service.create_auction(
        guild_id=GUILD,
        item_name="Paint",
        description="",
        min_bid=10,
        increment=1,
        duration_seconds=3600,
        created_by=OFFICER,
        settings=modes.BUILTIN_BY_KEY[preset].settings,
        **kwargs,
    )


async def _op(**kwargs: Any) -> ops_service.Op:
    values: dict[str, Any] = {
        "guild_id": GUILD,
        "name": "Escort",
        "channel_ids": [10],
        "leader_id": 1,
        "actor_id": OFFICER,
        "rules": OpsRules(),
        "present": [(1, 10)],
        "in_game": [],
    }
    return await ops_service.start_op(**(values | kwargs))


def _interaction(user_id: int) -> Any:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = False
    member.mention = f"<@{user_id}>"
    member.roles = []
    ix: Any = FakeInteraction(member)
    ix.client = SimpleNamespace(get_channel=lambda _cid: None)
    ix.response.edit_message = AsyncMock()
    return ix


def _sent(ix: Any) -> dict[str, Any]:
    return ix.response._messages[-1]  # type: ignore[no-any-return]


# -- auctions ---------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("preset", ["silent", "vickrey"])
async def test_sealed_amounts_never_leak_while_open(
    temp_db, mock_bot: Any, preset: str
) -> None:
    auction = await _auction(preset)
    for user, amount in ((2, 4321), (3, 777)):
        await dkp_service.adjust_points(GUILD, user, 5000, "seed", OFFICER)
        await dkp_auction_service.place_bid(GUILD, auction.id, user, amount)

    panel = await auction_cog._panel_embed(GUILD)
    assert "sealed bids" in (panel.description or "")

    listing = _interaction(3)
    group = AuctionCommands(mock_bot)
    await group.list_open.callback(group, listing)  # type: ignore[arg-type]

    browser = _interaction(3)
    await auction_cog.send_browser(browser)
    options = _sent(browser)["view"].children[0].options

    mine = _interaction(3)
    await auction_cog.send_my_bids(mine)
    my_bids = _sent(mine)["embed"].description

    everything = "\n".join(
        [
            panel.description or "",
            _sent(listing)["embed"].description,
            *(o.description or "" for o in options),
            my_bids,
        ]
    )
    assert "4,321" not in everything
    assert "your bid 777" in my_bids
    assert "Outbid" not in my_bids


@pytest.mark.asyncio
async def test_my_bids_does_not_call_a_roll_entry_outbid(temp_db) -> None:
    auction = await _auction("roll")
    await dkp_service.adjust_points(GUILD, 3, 50, "seed", OFFICER)
    await dkp_auction_service.place_bid(GUILD, auction.id, 3, None, kind="need")
    ix = _interaction(3)
    await auction_cog.send_my_bids(ix)
    text = _sent(ix)["embed"].description
    assert "Need" in text
    assert "Outbid" not in text


@pytest.mark.asyncio
async def test_closing_a_council_auction_says_a_pick_is_needed(
    temp_db, mock_bot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(auction_cog, "can_host", AsyncMock(return_value=True))
    auction = await _auction("council")
    await dkp_service.adjust_points(GUILD, 3, 50, "seed", OFFICER)
    await dkp_auction_service.place_bid(GUILD, auction.id, 3, None)
    ix = _interaction(OFFICER)
    group = AuctionCommands(mock_bot)
    await group.close.callback(group, ix, auction.id)  # type: ignore[arg-type]
    assert "Pick the winner" in _sent(ix)["content"]


@pytest.mark.asyncio
async def test_create_rejects_an_op_from_another_server(
    temp_db, mock_bot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(auction_cog, "can_host", AsyncMock(return_value=True))
    elsewhere = await _op(guild_id=GUILD + 1)
    ix = _interaction(OFFICER)
    ix.channel = SimpleNamespace(id=CHANNEL, send=AsyncMock())
    group = AuctionCommands(mock_bot)
    await group.create.callback(group, ix, "Paint", 10, op=elsewhere.id)  # type: ignore[arg-type,call-arg]
    assert f"No op #{elsewhere.id}" in _sent(ix)["content"]
    assert await dkp_auction_service.list_open_auctions(GUILD) == []


@pytest.mark.asyncio
async def test_result_is_posted_in_an_archived_thread(temp_db) -> None:
    auction = await _auction("open", channel_id=CHANNEL)
    message = SimpleNamespace(edit=AsyncMock())

    def thread(*, archived: bool) -> Any:
        made = MagicMock(spec=discord.Thread)
        made.archived = archived
        made.send = AsyncMock()
        made.get_partial_message.return_value = message
        return made

    reopened = thread(archived=False)
    asleep = thread(archived=True)
    asleep.edit = AsyncMock(return_value=reopened)
    client = SimpleNamespace(
        get_channel=lambda _cid: None, fetch_channel=AsyncMock(return_value=asleep)
    )
    await dkp_auction_service.set_message(GUILD, auction.id, CHANNEL, 777)
    result = await dkp_auction_service.close_auction(GUILD, auction.id)
    await auction_cog.announce_close(client, result)

    asleep.edit.assert_awaited_with(archived=False)
    message.edit.assert_awaited()
    reopened.send.assert_awaited_once()


# -- ops --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_payout_changes_nothing_and_can_be_retried(
    temp_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    op = await _op(present=[(1, 10), (2, 10)], now=NOW)
    await ops_service.end_op(op.id, GUILD, now=NOW + 3600)
    real = dkp_service._apply_in_tx
    calls = 0

    async def second_one_fails(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise asyncio.CancelledError  # what a shutdown mid-payout looks like
        return await real(*args, **kwargs)

    monkeypatch.setattr(dkp_service, "_apply_in_tx", second_one_fails)
    with pytest.raises(asyncio.CancelledError):
        await ops_service.confirm_payout(op.id, GUILD, OFFICER)
    monkeypatch.setattr(dkp_service, "_apply_in_tx", real)

    after = await ops_service.get_op(op.id)
    assert after is not None and after.status == ops_service.STATUS_ENDED
    assert await dkp_service.get_balances(GUILD, 1) == {}
    _, _, paid = await ops_service.confirm_payout(op.id, GUILD, OFFICER)
    assert len(paid) == 2


@pytest.mark.asyncio
async def test_not_ready_is_accepted_when_not_in_game(temp_db) -> None:
    op = await _op()
    check = await ops_service.open_ready_check(
        op=op,
        channel_id=10,
        mode="normal",
        amount=5,
        require_in_game=True,
        window_seconds=60,
        opened_by=OFFICER,
        expected=[1],
    )
    answer = {"check_id": check.id, "user_id": 1, "in_voice": True, "in_game": False}
    ready, _, _ = await ops_service.respond(response="ready", **answer)  # type: ignore[arg-type]
    assert ready == "not_in_game"
    not_ready, _, _ = await ops_service.respond(response="not", **answer)  # type: ignore[arg-type]
    assert not_ready == "ok"


@pytest.mark.asyncio
async def test_press_during_a_refresh_queues_another(temp_db) -> None:
    cog = OpsCog(MagicMock())
    rendering, release = asyncio.Event(), asyncio.Event()
    renders = 0

    async def slow_refresh(_check_id: int) -> None:
        nonlocal renders
        renders += 1
        rendering.set()
        await release.wait()

    cog._refresh = slow_refresh  # type: ignore[method-assign]
    cog.refresh_soon(1, delay=0)
    await asyncio.wait_for(rendering.wait(), 1)
    cog.refresh_soon(1, delay=0)
    release.set()
    await asyncio.sleep(0.01)
    assert renders == 2


@pytest.mark.asyncio
async def test_scan_drops_ops_cancelled_from_the_dashboard(temp_db) -> None:
    bot = MagicMock()
    bot.get_guild.return_value.get_channel.return_value = SimpleNamespace(members=[])
    cog = OpsCog(bot)
    op = await _op()
    cog.track(op)
    await ops_service.cancel_op(op.id, GUILD)
    await cog.scan_in_game.coro(cog)
    assert cog.live_ops(GUILD) == []


# -- weekly jobs and pools --------------------------------------------------


@pytest.mark.asyncio
async def test_switching_decay_back_on_starts_a_fresh_week(temp_db) -> None:
    await dkp_service.adjust_points(GUILD, 5, 100, "seed", OFFICER)
    on = OpsRules(decay_on=True)
    await dkp_jobs.run_pool_jobs(GUILD, 0, on, OFFICER, now=NOW)
    await dkp_jobs.run_pool_jobs(GUILD, 0, OpsRules(), OFFICER, now=NOW + 3600)

    back = NOW + 8 * WEEK
    result = await dkp_jobs.run_pool_jobs(GUILD, 0, on, OFFICER, now=back)
    assert result.started == [dkp_jobs.JOB_DECAY]
    assert await dkp_service.get_balance(GUILD, 5) == 100
    await dkp_jobs.run_pool_jobs(GUILD, 0, on, OFFICER, now=back + WEEK)
    assert await dkp_service.get_balance(GUILD, 5) == 90


@pytest.mark.asyncio
async def test_archiving_clears_clock_and_restore_respects_the_limit(temp_db) -> None:
    pool = await dkp_pools.create_pool(GUILD, "Old", OFFICER)
    await dkp_jobs.run_pool_jobs(
        GUILD, pool.id, OpsRules(decay_on=True), OFFICER, now=NOW
    )
    await dkp_pools.update_pool(GUILD, pool.id, OFFICER, active=False)
    assert await dkp_jobs.last_runs(GUILD, pool.id) == {}

    for n in range(dkp_pools.MAX_POOLS - 1):
        await dkp_pools.create_pool(GUILD, f"P{n}", OFFICER)
    with pytest.raises(DkpError, match="at most"):
        await dkp_pools.update_pool(GUILD, pool.id, OFFICER, active=True)


# -- squads -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_role_switch_keeps_the_old_spot(temp_db) -> None:
    op = await _op()
    alpha, bravo = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Alpha:2, Bravo [Medic]")
    )
    await op_squads.assign(op.id, alpha.id, [5], 5)
    await op_squads.assign(op.id, bravo.id, [6], 6)
    with pytest.raises(SquadError, match="No open Medic"):
        await op_squads.switch(op.id, 5, role="Medic")
    assert (await op_squads.list_squads(op.id))[0].members == [5]

    await op_squads.unassign(op.id, 6)
    assert await op_squads.switch(op.id, 5, role="Medic") == (bravo.id, "Medic")


@pytest.mark.asyncio
async def test_join_picker_is_locked_once_the_op_ends(temp_db) -> None:
    op = await _op()
    squads = await op_squads.set_squads(op.id, op_squads.parse_spec("Alpha:2"))
    picker = JoinPicker(SquadsCog(MagicMock()), op, squads)
    picker.select._values = [str(squads[0].id)]
    await ops_service.end_op(op.id, GUILD)
    ix = _interaction(5)
    await picker._picked(ix)
    assert "op is over" in ix.response.edit_message.await_args.kwargs["content"]
    assert (await op_squads.list_squads(op.id))[0].members == []


@pytest.mark.asyncio
async def test_manage_picker_stays_within_discords_limit(temp_db) -> None:
    op = await _op()
    squads = await op_squads.set_squads(op.id, op_squads.parse_spec("Fleet:50"))
    picker = ManagePicker(SquadsCog(MagicMock()), op, squads)
    picker.squad_select._values = [str(squads[0].id)]
    ix = _interaction(OFFICER)
    ix.guild = SimpleNamespace(id=GUILD, get_member=lambda _uid: None)
    await picker._squad_picked(ix)
    view = ix.response.edit_message.await_args.kwargs["view"]
    assert view.children[0].max_values == 25


def test_big_roster_fits_in_one_embed() -> None:
    op: Any = SimpleNamespace(id=1, name="N" * 100)
    base = 100_000_000_000_000_000
    squads = [
        Squad(n, 1, f"S{n}", 50, base, n, [base + n * 50 + i for i in range(50)])
        for n in range(10)
    ]
    embed = roster_embed(op, squads)
    assert len(embed) <= 6000
    for squad_field in embed.fields:
        text = squad_field.value or ""
        assert len(text) <= 1024
        assert text.count("<@") == text.count(">") - 1  # one <#channel>, none cut


def test_fit_lines_cuts_whole_lines() -> None:
    assert fit_lines(["a", "b"]) == "a\nb"
    cut = fit_lines(["x" * 30] * 10, limit=100)
    assert len(cut) <= 100
    assert cut.endswith("…and 8 more")


@pytest.mark.asyncio
async def test_many_templates_fit_in_one_reply(temp_db) -> None:
    for n in range(op_squads.MAX_TEMPLATES):
        specs = op_squads.parse_spec(
            ", ".join(f"Squad {n} {i} {'x' * 20}:4" for i in range(10))
        )
        await op_squads.save_template(GUILD, f"T{n}", specs, OFFICER)
    cog = SquadsCog(MagicMock())
    ix = _interaction(5)
    await cog.group.templates.callback(cog.group, ix)  # type: ignore[arg-type]
    assert len(_sent(ix)["embed"].description) <= 4096
