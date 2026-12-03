"""Tests for ops: payout maths, ready check rules, and the op lifecycle."""

from __future__ import annotations

import pytest

from services import dkp_service, ops_rules, ops_service
from services.dkp_service import DkpEntry, DkpError
from services.ops_rules import OpsRules
from services.ops_service import OpsError, ReadyCheck, Response

GUILD = 555
OFFICER = 900
T0 = 1_000_000


def _check(
    check_id: int,
    mode: str = "normal",
    amount: int = 5,
    expected: list[int] | None = None,
) -> ReadyCheck:
    return ReadyCheck(
        id=check_id,
        op_id=1,
        channel_id=10,
        message_id=None,
        mode=mode,
        amount=amount,
        require_in_game=False,
        opened_by=OFFICER,
        opened_at=T0,
        closes_at=T0 + 120,
        closed=False,
        expected=expected or [],
    )


def _ready(user_id: int, response: str = "ready") -> Response:
    return Response(user_id, response, True, False, T0)


# ---------------------------------------------------------------------------
# Pure maths
# ---------------------------------------------------------------------------


def test_merged_seconds_counts_overlaps_once_and_clips() -> None:
    """Overlapping stints count once; time outside the op is ignored."""
    intervals = [(T0 - 100, T0 + 60), (T0 + 30, T0 + 120), (T0 + 500, None)]
    assert ops_service.merged_seconds(intervals, T0, T0 + 600) == 120 + 100


def test_compute_payout_full_attendance_ready_leader_in_game() -> None:
    """A full-length leader who answered and was in game gets every bonus."""
    rules = OpsRules()
    reports = ops_service.compute_payout(
        rules=rules,
        started_at=T0,
        ended_at=T0 + 3600,
        leader_id=1,
        presence={1: [(T0, None)]},
        checks=[_check(11, amount=5)],
        responses={11: {1: _ready(1)}},
        in_game={1},
    )
    (r,) = reports
    assert r.attended and r.minutes == 60
    assert dict(r.items) == {
        "Attendance": 10,
        "Ready check 1": 5,
        "Op leader": 5,
        "In Star Citizen": 3,
    }
    assert r.total == 23


def test_compute_payout_partial_and_threshold() -> None:
    """Below the threshold pays pro-rata; turning partial off pays nothing."""
    kwargs = {
        "started_at": T0,
        "ended_at": T0 + 4000,
        "leader_id": 0,
        "presence": {2: [(T0, T0 + 1000)]},
        "checks": [],
        "responses": {},
        "in_game": set(),
    }
    (r,) = ops_service.compute_payout(rules=OpsRules(), **kwargs)  # type: ignore[arg-type]
    assert not r.attended
    assert r.items == [("Partial attendance", 5)]

    rules = OpsRules(partial_on=False)
    (r,) = ops_service.compute_payout(rules=rules, **kwargs)  # type: ignore[arg-type]
    assert r.total == 0


def test_compute_payout_trap_afk_and_roll_call() -> None:
    """Trap presses cost points, ignored checks cost points with AFK on, roll call is free."""
    rules = OpsRules(afk_on=True, afk_amount=2, attend_on=False, in_game_on=False)
    checks = [
        _check(1, "trap", 5),
        _check(2, "normal", 5, expected=[3, 4]),
        _check(3, "roll", 0),
    ]
    responses = {
        1: {3: _ready(3)},
        2: {4: _ready(4)},
        3: {3: _ready(3), 4: _ready(4)},
    }
    reports = ops_service.compute_payout(
        rules=rules,
        started_at=T0,
        ended_at=T0 + 600,
        leader_id=0,
        presence={3: [(T0, None)], 4: [(T0, None)]},
        checks=checks,
        responses=responses,
        in_game=set(),
    )
    by_user = {r.user_id: r for r in reports}
    assert by_user[3].trap_presses == 1 and by_user[3].ignored == 1
    assert by_user[3].total == -5 - 2
    assert by_user[4].total == 5
    assert by_user[4].ready_count == 2  # normal + roll call


def test_compute_payout_trap_off_costs_nothing() -> None:
    rules = OpsRules(trap_on=False, attend_on=False, in_game_on=False)
    (r,) = ops_service.compute_payout(
        rules=rules,
        started_at=T0,
        ended_at=T0 + 60,
        leader_id=0,
        presence={5: [(T0, None)]},
        checks=[_check(1, "trap", 5)],
        responses={1: {5: _ready(5)}},
        in_game=set(),
    )
    assert r.trap_presses == 1 and r.total == 0


def test_compute_payout_hourly() -> None:
    rules = OpsRules(hourly_on=True, hourly_amount=2, attend_on=False, in_game_on=False)
    (r,) = ops_service.compute_payout(
        rules=rules,
        started_at=T0,
        ended_at=T0 + 3 * 3600,
        leader_id=0,
        presence={6: [(T0, T0 + 2 * 3600 + 100)]},
        checks=[],
        responses={},
        in_game=set(),
    )
    assert r.items == [("Voice time", 4)]


@pytest.mark.parametrize(
    ("closed", "now", "already", "in_voice", "in_game", "require", "expected"),
    [
        (True, T0, False, True, True, False, "closed"),
        (False, T0 + 120, False, True, True, False, "closed"),
        (False, T0, True, True, True, False, "already"),
        (False, T0, False, False, True, False, "not_in_voice"),
        (False, T0, False, True, False, True, "not_in_game"),
        (False, T0, False, True, False, False, "ok"),
    ],
)
def test_ready_decision(  # noqa: PLR0917
    closed: bool,
    now: int,
    already: bool,
    in_voice: bool,
    in_game: bool,
    require: bool,
    expected: str,
) -> None:
    check = _check(1)
    check.closed = closed
    check.require_in_game = require
    decision = ops_service.ready_decision(
        check=check,
        rules=OpsRules(),
        now=now,
        already=already,
        in_voice=in_voice,
        in_game=in_game,
    )
    assert decision == expected


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


def test_rules_from_json_ignores_bad_values() -> None:
    rules = OpsRules.from_json(
        '{"attend_amount": 20, "trap_on": "yes", "ready_amount": true, "bogus": 1}'
    )
    assert rules.attend_amount == 20
    assert rules.trap_on is True  # default kept, string ignored
    assert rules.ready_amount == 5  # bool is not an int here
    assert OpsRules.from_json("not json") == OpsRules()


def test_apply_change_toggles_and_prices() -> None:
    updated = ops_rules.apply_change(OpsRules(), "afk", True, 4)
    assert updated.afk_on is True and updated.afk_amount == 4
    with pytest.raises(ValueError):
        ops_rules.apply_change(OpsRules(), "trap", None, 3)
    with pytest.raises(ValueError):
        ops_rules.apply_change(OpsRules(), "nope", True, None)


@pytest.mark.asyncio
async def test_rules_round_trip_with_audit(temp_db) -> None:
    assert await ops_rules.get_rules(GUILD) == OpsRules()
    await ops_rules.save_rules(GUILD, OpsRules(cap_on=True), OFFICER)
    assert (await ops_rules.get_rules(GUILD)).cap_on is True

    from services.db.database import Database

    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT changed_by_user_id FROM guild_settings_audit WHERE key = ?",
            (ops_rules.RULES_KEY,),
        )
        rows = await cursor.fetchall()
    assert [r[0] for r in rows] == [OFFICER]


# ---------------------------------------------------------------------------
# Ledger batch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_apply_entries_clamps_penalty_and_cap(temp_db) -> None:
    await dkp_service.adjust_points(GUILD, 1, 3, "seed", OFFICER)
    await dkp_service.adjust_points(GUILD, 2, 95, "seed", OFFICER)
    results = await dkp_service.apply_entries(
        GUILD,
        [DkpEntry(1, -10, "trap"), DkpEntry(2, 10, "op"), DkpEntry(3, 0, "nothing")],
        OFFICER,
        op_id=7,
        balance_cap=100,
    )
    assert [(r.user_id, r.amount) for r in results] == [(1, -3), (2, 5)]
    assert await dkp_service.get_balance(GUILD, 1) == 0
    assert await dkp_service.get_balance(GUILD, 2) == 100


@pytest.mark.asyncio
async def test_apply_entries_rejects_duplicates(temp_db) -> None:
    with pytest.raises(DkpError):
        await dkp_service.apply_entries(
            GUILD, [DkpEntry(1, 1, "a"), DkpEntry(1, 2, "b")], OFFICER
        )


# ---------------------------------------------------------------------------
# Lifecycle against the database
# ---------------------------------------------------------------------------


async def _start(
    channels: list[int] | None = None, rules: OpsRules | None = None
) -> ops_service.Op:
    return await ops_service.start_op(
        guild_id=GUILD,
        name="Escort run",
        channel_ids=channels or [10],
        leader_id=1,
        actor_id=OFFICER,
        rules=rules or OpsRules(),
        present=[(1, 10), (2, 10)],
        in_game=[1],
        now=T0,
    )


@pytest.mark.asyncio
async def test_full_op_lifecycle_pays_ledger(temp_db) -> None:
    """Start, join/leave, ready check, end and confirm write tagged ledger entries."""
    op = await _start()
    await ops_service.record_join(op.id, 3, 10, now=T0 + 3000)  # late joiner
    await ops_service.record_leave(op.id, 2, now=T0 + 600)  # early leaver

    check = await ops_service.open_ready_check(
        op=op,
        channel_id=10,
        mode="normal",
        amount=5,
        require_in_game=False,
        window_seconds=60,
        opened_by=OFFICER,
        expected=[1, 3],
        now=T0 + 3100,
    )
    decision, _, _ = await ops_service.respond(
        check_id=check.id,
        user_id=1,
        response="ready",
        in_voice=True,
        in_game=True,
        now=T0 + 3110,
    )
    assert decision == "ok"
    decision, _, _ = await ops_service.respond(
        check_id=check.id,
        user_id=1,
        response="not",
        in_voice=True,
        in_game=True,
        now=T0 + 3111,
    )
    assert decision == "already"
    decision, _, _ = await ops_service.respond(
        check_id=check.id,
        user_id=2,
        response="ready",
        in_voice=False,
        in_game=False,
        now=T0 + 3112,
    )
    assert decision == "not_in_voice"

    ended = await ops_service.end_op(op.id, GUILD, now=T0 + 3600)
    assert ended.status == "ended"
    with pytest.raises(OpsError):
        await ops_service.end_op(op.id, GUILD)

    _, reports, adjustments = await ops_service.confirm_payout(
        op.id, GUILD, OFFICER, now=T0 + 4000
    )
    by_user = {r.user_id: r.total for r in reports}
    assert by_user[1] == 10 + 5 + 5 + 3  # attend, ready, leader, in game
    assert by_user[2] == round(10 * 600 / 1800)  # partial
    assert by_user[3] == round(10 * 600 / 1800)  # joined for the last 10 minutes
    assert await dkp_service.get_balance(GUILD, 1) == 23
    assert len(adjustments) == 3

    from services.db.database import Database

    async with Database.get_connection() as db:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM dkp_transactions WHERE op_id = ?", (op.id,)
        )
        (count,) = await cursor.fetchone()
    assert count == 3

    with pytest.raises(OpsError):
        await ops_service.confirm_payout(op.id, GUILD, OFFICER)


@pytest.mark.asyncio
async def test_confirm_requires_ended_op(temp_db) -> None:
    op = await _start()
    with pytest.raises(OpsError, match="End the op"):
        await ops_service.confirm_payout(op.id, GUILD, OFFICER)


@pytest.mark.asyncio
async def test_channel_cannot_be_in_two_live_ops(temp_db) -> None:
    await _start([10, 11])
    with pytest.raises(OpsError, match="already in live op"):
        await _start([11])


@pytest.mark.asyncio
async def test_closed_check_refuses_presses(temp_db) -> None:
    op = await _start()
    check = await ops_service.open_ready_check(
        op=op,
        channel_id=10,
        mode="trap",
        amount=5,
        require_in_game=False,
        window_seconds=30,
        opened_by=OFFICER,
        expected=[1],
        now=T0,
    )
    decision, _, _ = await ops_service.respond(
        check_id=check.id,
        user_id=1,
        response="ready",
        in_voice=True,
        in_game=False,
        now=T0 + 31,
    )
    assert decision == "closed"


@pytest.mark.asyncio
async def test_reconcile_presence_after_restart(temp_db) -> None:
    op = await _start()
    # User 2 left and user 4 joined while the bot was down.
    await ops_service.reconcile_presence(op.id, {1: 10, 4: 10}, now=T0 + 500)
    assert await ops_service.open_presence_users(op.id) == {1: 10, 4: 10}


@pytest.mark.asyncio
async def test_cancel_pays_nothing(temp_db) -> None:
    op = await _start()
    cancelled = await ops_service.cancel_op(op.id, GUILD)
    assert cancelled.status == "cancelled"
    with pytest.raises(OpsError):
        await ops_service.confirm_payout(op.id, GUILD, OFFICER)
    assert await dkp_service.get_balance(GUILD, 1) == 0


@pytest.mark.asyncio
async def test_open_check_validation(temp_db) -> None:
    op = await _start()
    with pytest.raises(OpsError):
        await ops_service.open_ready_check(
            op=op,
            channel_id=10,
            mode="weird",
            amount=5,
            require_in_game=False,
            window_seconds=60,
            opened_by=OFFICER,
            expected=[],
        )
    with pytest.raises(OpsError):
        await ops_service.open_ready_check(
            op=op,
            channel_id=10,
            mode="normal",
            amount=5,
            require_in_game=False,
            window_seconds=5,
            opened_by=OFFICER,
            expected=[],
        )


def test_report_csv_escapes_formula_names() -> None:
    op = ops_service.Op(
        id=1,
        guild_id=GUILD,
        name="Op",
        leader_id=1,
        channel_ids=[10],
        text_channel_id=None,
        card_message_id=None,
        status="ended",
        rules=OpsRules(),
        created_by=OFFICER,
        started_at=T0,
        ended_at=T0 + 60,
    )
    report = ops_service.MemberReport(
        user_id=1, seconds=60, attended=True, items=[("Attendance", 10)]
    )
    text = ops_service.report_csv(op, [report], {1: "=HYPERLINK()"})
    assert "'=HYPERLINK()" in text
    assert text.splitlines()[0].startswith("op_id,op_name,user_id")
