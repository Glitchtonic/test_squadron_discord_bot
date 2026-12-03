"""DKP and ops endpoints for the dashboard.

Read access (pools, rules, leaderboards, ops, reports) needs staff; changing
rules or pools needs discord_manager; confirming an op payout needs
moderator. Any dashboard user can read their own balances via ``/me``.

These routes call the same services the bot uses (``services.dkp_*`` and
``services.ops_*``), so the dashboard and Discord always agree.

AI Notes:
    Confirming a payout here writes the ledger but can't edit the report
    message in Discord; the bot's buttons then answer "already paid".
"""

import asyncio
import csv
import io
import time
from typing import Any

from core.dependencies import (
    InternalAPIClient,
    get_internal_api_client,
    require_discord_manager,
    require_guild_permission,
    require_moderator,
    require_staff,
)
from core.schemas import UserProfile
from core.validation import ensure_active_guild
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from helpers.audit import log_admin_action
from services import dkp_jobs, dkp_pools, dkp_service, op_squads, ops_rules, ops_service
from services.dkp_pools import Pool
from services.dkp_service import DkpError
from services.ops_rules import MODIFIERS, OpsRules
from services.ops_service import Op, OpsError
from utils.logging import get_logger
from web.backend.routes.users import _get_member_with_cache

router = APIRouter()
logger = get_logger(__name__)

NAME_LOOKUP_LIMIT = 100
OP_STATUSES = (
    ops_service.STATUS_LIVE,
    ops_service.STATUS_ENDED,
    ops_service.STATUS_PAID,
    ops_service.STATUS_CANCELLED,
)


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------


class RuleChange(BaseModel):
    enabled: bool | None = None
    amount: int | None = Field(default=None, ge=0, le=100_000)


class PoolCreate(BaseModel):
    name: str = Field(min_length=1, max_length=dkp_pools.MAX_POOL_NAME)
    description: str = Field(default="", max_length=dkp_pools.MAX_POOL_DESCRIPTION)
    member_role_id: str | None = None
    officer_role_id: str | None = None
    copy_rules_from: int = 0


class PoolUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=32)
    description: str | None = Field(default=None, max_length=200)
    member_role_id: str | None = None
    officer_role_id: str | None = None
    clear_member_role: bool = False
    clear_officer_role: bool = False
    active: bool | None = None


class PayoutAction(BaseModel):
    action: str = Field(pattern="^(confirm|cancel)$")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _role_id(raw: str | None) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid role ID") from exc


async def _names(
    internal_api: InternalAPIClient, guild_id: int, user_ids: list[int]
) -> dict[int, str]:
    """Best-effort display names; unknown members fall back to their ID."""
    unique = list(dict.fromkeys(user_ids))[:NAME_LOOKUP_LIMIT]

    async def one(user_id: int) -> tuple[int, str]:
        try:
            data = await _get_member_with_cache(internal_api, guild_id, user_id)
        except Exception:
            return user_id, str(user_id)
        name = (
            data.get("display_name")
            or data.get("global_name")
            or data.get("username")
            or str(user_id)
        )
        return user_id, str(name)

    pairs = await asyncio.gather(*(one(u) for u in unique))
    names = dict(pairs)
    for user_id in user_ids:
        names.setdefault(user_id, str(user_id))
    return names


def _rules_payload(rules: OpsRules) -> list[dict[str, Any]]:
    return [
        {
            "key": m.key,
            "label": m.label,
            "active": ops_rules.is_active(rules, m),
            "amount": getattr(rules, m.amount) if m.amount else None,
            "maximum": m.maximum if m.amount else None,
            "description": ops_rules.describe(rules, m),
            "weekly": m.weekly,
        }
        for m in MODIFIERS
    ]


async def _pool_payload(guild_id: int, pool: Pool) -> dict[str, Any]:
    rules = await ops_rules.get_rules(guild_id, pool.id)
    runs = await dkp_jobs.last_runs(guild_id, pool.id)
    jobs = {}
    for job in dkp_jobs.JOBS:
        last = runs.get(job)
        jobs[job] = {
            "enabled": dkp_jobs.job_enabled(rules, job),
            "last_run": last,
            "next_run": last + dkp_jobs.WEEK_SECONDS if last is not None else None,
        }
    return {
        "id": pool.id,
        "name": pool.name,
        "description": pool.description,
        "member_role_id": str(pool.member_role_id) if pool.member_role_id else None,
        "officer_role_id": str(pool.officer_role_id) if pool.officer_role_id else None,
        "active": pool.active,
        "is_main": pool.is_main,
        "game_name": rules.game_name,
        "rules": _rules_payload(rules),
        "jobs": jobs,
    }


async def _get_pool_or_404(guild_id: int, pool_id: int) -> Pool:
    pool = await dkp_pools.get_pool(guild_id, pool_id)
    if pool is None:
        raise HTTPException(status_code=404, detail="Pool not found")
    return pool


def _op_payload(op: Op, pool_names: dict[int, str]) -> dict[str, Any]:
    return {
        "id": op.id,
        "name": op.name,
        "status": op.status,
        "leader_id": str(op.leader_id),
        "channel_ids": [str(c) for c in op.channel_ids],
        "started_at": op.started_at,
        "ended_at": op.ended_at,
        "pool_id": op.pool_id,
        "pool_name": pool_names.get(op.pool_id, str(op.pool_id)),
    }


async def _get_op_or_404(guild_id: int, op_id: int) -> Op:
    op = await ops_service.get_op(op_id, guild_id)
    if op is None:
        raise HTTPException(status_code=404, detail="Op not found")
    return op


def _csv_response(text: str, filename: str) -> Response:
    return Response(
        content=text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# Pools and rules
# ---------------------------------------------------------------------------


@router.get("/pools")
async def list_pools(
    include_archived: bool = False,
    current_user: UserProfile = Depends(require_staff()),
) -> dict[str, Any]:
    """Every pool with its rules checklist and weekly job schedule."""
    guild_id = ensure_active_guild(current_user)
    pools = await dkp_pools.list_pools(guild_id, include_archived=include_archived)
    return {
        "success": True,
        "items": [await _pool_payload(guild_id, p) for p in pools],
    }


@router.post("/pools")
async def create_pool(
    body: PoolCreate,
    current_user: UserProfile = Depends(require_discord_manager()),
) -> dict[str, Any]:
    guild_id = ensure_active_guild(current_user)
    actor = int(current_user.user_id)
    source = await _get_pool_or_404(guild_id, body.copy_rules_from)
    try:
        pool = await dkp_pools.create_pool(
            guild_id,
            body.name,
            actor,
            description=body.description,
            member_role_id=_role_id(body.member_role_id),
            officer_role_id=_role_id(body.officer_role_id),
        )
    except DkpError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    rules = await ops_rules.get_rules(guild_id, source.id)
    await ops_rules.save_rules(guild_id, rules, actor, pool.id)
    await log_admin_action(
        actor,
        guild_id,
        "DKP_POOL_CREATE",
        details={"pool_id": pool.id, "name": pool.name},
    )
    return {"success": True, "pool": await _pool_payload(guild_id, pool)}


@router.patch("/pools/{pool_id}")
async def update_pool(
    pool_id: int,
    body: PoolUpdate,
    current_user: UserProfile = Depends(require_discord_manager()),
) -> dict[str, Any]:
    guild_id = ensure_active_guild(current_user)
    actor = int(current_user.user_id)
    changes: dict[str, Any] = {}
    if body.name is not None:
        changes["name"] = body.name
    if body.description is not None:
        changes["description"] = body.description
    if body.active is not None:
        changes["active"] = body.active
    if body.clear_member_role:
        changes["member_role_id"] = None
    elif body.member_role_id is not None:
        changes["member_role_id"] = _role_id(body.member_role_id)
    if body.clear_officer_role:
        changes["officer_role_id"] = None
    elif body.officer_role_id is not None:
        changes["officer_role_id"] = _role_id(body.officer_role_id)
    if not changes:
        raise HTTPException(status_code=400, detail="Nothing to change")
    try:
        pool = await dkp_pools.update_pool(guild_id, pool_id, actor, **changes)
    except DkpError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await log_admin_action(
        actor,
        guild_id,
        "DKP_POOL_UPDATE",
        details={"pool_id": pool_id, "fields": sorted(changes)},
    )
    return {"success": True, "pool": await _pool_payload(guild_id, pool)}


@router.put("/pools/{pool_id}/rules/{key}")
async def change_rule(
    pool_id: int,
    key: str,
    body: RuleChange,
    current_user: UserProfile = Depends(require_discord_manager()),
) -> dict[str, Any]:
    """Switch one modifier on or off, or change its amount (or percent)."""
    guild_id = ensure_active_guild(current_user)
    pool = await _get_pool_or_404(guild_id, pool_id)
    if body.enabled is None and body.amount is None:
        raise HTTPException(status_code=400, detail="Give enabled, amount, or both")
    current = await ops_rules.get_rules(guild_id, pool.id)
    try:
        updated = ops_rules.apply_change(current, key, body.enabled, body.amount)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    actor = int(current_user.user_id)
    await ops_rules.save_rules(guild_id, updated, actor, pool.id)
    await log_admin_action(
        actor,
        guild_id,
        "DKP_RULE_CHANGE",
        details={
            "pool_id": pool.id,
            "modifier": key,
            "enabled": body.enabled,
            "amount": body.amount,
        },
    )
    return {"success": True, "pool": await _pool_payload(guild_id, pool)}


@router.get("/pools/{pool_id}/leaderboard")
async def leaderboard(
    pool_id: int,
    limit: int = Query(25, ge=1, le=100),
    current_user: UserProfile = Depends(require_staff()),
    internal_api: InternalAPIClient = Depends(get_internal_api_client),
) -> dict[str, Any]:
    guild_id = ensure_active_guild(current_user)
    pool = await _get_pool_or_404(guild_id, pool_id)
    entries = await dkp_service.get_leaderboard(guild_id, limit, pool_id=pool.id)
    names = await _names(internal_api, guild_id, [e.user_id for e in entries])
    return {
        "success": True,
        "pool_id": pool.id,
        "items": [
            {
                "rank": e.rank,
                "user_id": str(e.user_id),
                "name": names[e.user_id],
                "balance": e.balance,
            }
            for e in entries
        ],
    }


@router.get("/pools/{pool_id}/export")
async def export_pool(
    pool_id: int,
    current_user: UserProfile = Depends(require_staff()),
    internal_api: InternalAPIClient = Depends(get_internal_api_client),
) -> Response:
    """Every non-zero balance in a pool as CSV (opens in Excel or Sheets)."""
    guild_id = ensure_active_guild(current_user)
    pool = await _get_pool_or_404(guild_id, pool_id)
    balances = await dkp_service.get_pool_balances(guild_id, pool.id)
    ordered = sorted(balances.items(), key=lambda kv: (-kv[1], kv[0]))
    names = await _names(internal_api, guild_id, [u for u, _ in ordered])
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["user_id", "name", "balance"])
    for user_id, balance in ordered:
        writer.writerow([str(user_id), ops_service._csv_cell(names[user_id]), balance])
    safe = "".join(ch if ch.isalnum() else "-" for ch in pool.name).strip("-")
    return _csv_response(buf.getvalue(), f"dkp-{safe or pool.id}.csv")


@router.get("/members/{user_id}/history")
async def member_history(
    user_id: int,
    pool_id: int | None = None,
    limit: int = Query(25, ge=1, le=200),
    current_user: UserProfile = Depends(require_staff()),
) -> dict[str, Any]:
    guild_id = ensure_active_guild(current_user)
    entries = await dkp_service.get_history(guild_id, user_id, limit, pool_id=pool_id)
    pool_names = await dkp_pools.pool_names(guild_id)
    return {
        "success": True,
        "balances": {
            str(k): v
            for k, v in (await dkp_service.get_balances(guild_id, user_id)).items()
        },
        "items": [
            {
                "id": e.id,
                "amount": e.amount,
                "balance_after": e.balance_after,
                "reason": e.reason,
                "actor_id": str(e.actor_id),
                "created_at": e.created_at,
                "pool_id": e.pool_id,
                "pool_name": pool_names.get(e.pool_id, str(e.pool_id)),
            }
            for e in entries
        ],
    }


@router.get("/me")
async def my_balances(
    current_user: UserProfile = Depends(require_guild_permission("user")),
) -> dict[str, Any]:
    """The signed-in member's own balances and ranks in every pool."""
    guild_id = ensure_active_guild(current_user)
    user_id = int(current_user.user_id)
    balances = await dkp_service.get_balances(guild_id, user_id)
    items = []
    for pool in await dkp_pools.list_pools(guild_id):
        balance = balances.get(pool.id, 0)
        rank = await dkp_service.get_rank(guild_id, user_id, pool_id=pool.id)
        items.append(
            {
                "pool_id": pool.id,
                "pool_name": pool.name,
                "balance": balance,
                "rank": rank if balance else None,
            }
        )
    return {"success": True, "items": items}


# ---------------------------------------------------------------------------
# Ops
# ---------------------------------------------------------------------------


@router.get("/ops")
async def list_ops(
    status: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    current_user: UserProfile = Depends(require_staff()),
) -> dict[str, Any]:
    guild_id = ensure_active_guild(current_user)
    if status is not None and status not in OP_STATUSES:
        raise HTTPException(status_code=400, detail="Unknown status")
    statuses = (status,) if status else OP_STATUSES
    ops = await ops_service.list_ops(guild_id, statuses, limit)
    pool_names = await dkp_pools.pool_names(guild_id)
    return {"success": True, "items": [_op_payload(op, pool_names) for op in ops]}


@router.get("/ops/{op_id}")
async def op_detail(
    op_id: int,
    current_user: UserProfile = Depends(require_staff()),
    internal_api: InternalAPIClient = Depends(get_internal_api_client),
) -> dict[str, Any]:
    """An op with its attendance report (live ops show minutes so far)."""
    guild_id = ensure_active_guild(current_user)
    op = await _get_op_or_404(guild_id, op_id)
    reports = await ops_service.build_report(op, now=int(time.time()))
    checks = await ops_service.list_checks(op.id)
    check_rows = []
    for check in checks:
        responses = await ops_service.get_responses(check.id)
        check_rows.append(
            {
                "id": check.id,
                "mode": check.mode,
                "amount": check.amount,
                "require_in_game": check.require_in_game,
                "opened_at": check.opened_at,
                "closes_at": check.closes_at,
                "closed": check.closed,
                "expected": len(check.expected),
                "ready": sum(1 for r in responses.values() if r.response == "ready"),
                "not_ready": sum(
                    1 for r in responses.values() if r.response != "ready"
                ),
            }
        )
    squads = await op_squads.list_squads(op.id)
    names = await _names(
        internal_api,
        guild_id,
        [r.user_id for r in reports]
        + [op.leader_id]
        + [u for s in squads for u in s.members],
    )
    pool_names = await dkp_pools.pool_names(guild_id)
    payload = _op_payload(op, pool_names)
    payload["leader_name"] = names[op.leader_id]
    payload["rules"] = _rules_payload(op.rules)
    payload["checks"] = check_rows
    payload["squads"] = _squads_payload(squads, names)
    payload["bench"] = _bench_payload(squads, [r.user_id for r in reports], names)
    payload["report"] = [
        {
            "user_id": str(r.user_id),
            "name": names[r.user_id],
            "minutes": r.minutes,
            "attended": r.attended,
            "ready_count": r.ready_count,
            "trap_presses": r.trap_presses,
            "ignored": r.ignored,
            "in_game": r.in_game,
            "items": [{"label": label, "amount": amount} for label, amount in r.items],
            "total": r.total,
        }
        for r in reports
    ]
    return {"success": True, "op": payload}


def _squads_payload(
    squads: list[op_squads.Squad], names: dict[int, str]
) -> list[dict[str, Any]]:
    return [
        {
            "id": s.id,
            "name": s.name,
            "slots": s.slots,
            "kind": s.kind,
            "ship": s.ship,
            "seats": list(s.roles),
            "channel_id": str(s.channel_id) if s.channel_id else None,
            "members": [
                {"user_id": str(u), "name": names[u], "seat": s.seats.get(u)}
                for u in s.members
            ],
        }
        for s in squads
    ]


def _bench_payload(
    squads: list[op_squads.Squad], attendees: list[int], names: dict[int, str]
) -> list[dict[str, Any]]:
    """Attendees who aren't in any squad yet, for the roster board."""
    placed = {u for s in squads for u in s.members}
    return [
        {"user_id": str(u), "name": names[u]}
        for u in dict.fromkeys(attendees)
        if u not in placed
    ]


class RosterMove(BaseModel):
    """Where to put a member: a squad (and seat on a ship), or the bench."""

    squad_id: int | None = None
    seat: str | None = Field(default=None, max_length=24)


class RosterAutofill(BaseModel):
    """Auto-fill the bench, optionally only into one role."""

    role: str | None = Field(default=None, max_length=24)


@router.post("/ops/{op_id}/roster/autofill")
async def autofill_bench(
    op_id: int,
    body: RosterAutofill,
    current_user: UserProfile = Depends(require_staff()),
    internal_api: InternalAPIClient = Depends(get_internal_api_client),
) -> dict[str, Any]:
    """Put everyone on the bench into the emptiest open squad spots."""
    guild_id = ensure_active_guild(current_user)
    op = await _get_op_or_404(guild_id, op_id)
    if op.status != ops_service.STATUS_LIVE:
        raise HTTPException(
            status_code=400, detail="This op is over; its squads are locked"
        )
    reports = await ops_service.build_report(op, now=int(time.time()))
    attendees = [r.user_id for r in reports]
    plan = await op_squads.autofill(
        op.id, attendees, int(current_user.user_id), role=body.role or None
    )
    if plan:
        try:
            await internal_api.refresh_op_roster(
                guild_id, op.id, [u for u, _s, _r in plan]
            )
        except Exception as exc:  # the dashboard change stands even if Discord lags
            logger.warning("Roster card refresh failed", extra={"error": str(exc)})
    squads = await op_squads.list_squads(op.id)
    names = await _names(
        internal_api, guild_id, attendees + [u for s in squads for u in s.members]
    )
    return {
        "success": True,
        "placed": len(plan),
        "squads": _squads_payload(squads, names),
        "bench": _bench_payload(squads, attendees, names),
    }


@router.put("/ops/{op_id}/roster/{user_id}")
async def move_member(
    op_id: int,
    user_id: int,
    body: RosterMove,
    current_user: UserProfile = Depends(require_staff()),
    internal_api: InternalAPIClient = Depends(get_internal_api_client),
) -> dict[str, Any]:
    """Drag-and-drop target: move one member to a squad, a seat, or the bench.

    Also re-renders the Discord roster card so both stay in sync.
    """
    guild_id = ensure_active_guild(current_user)
    op = await _get_op_or_404(guild_id, op_id)
    if op.status != ops_service.STATUS_LIVE:
        raise HTTPException(
            status_code=400, detail="This op is over; its squads are locked"
        )
    actor = int(current_user.user_id)
    try:
        if body.squad_id is None:
            await op_squads.unassign(op.id, user_id)
        else:
            await op_squads.assign(
                op.id, body.squad_id, [user_id], actor, role=body.seat or None
            )
    except op_squads.SquadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    notify = [user_id] if user_id != actor else []
    try:
        await internal_api.refresh_op_roster(guild_id, op.id, notify)
    except Exception as exc:  # the dashboard change stands even if Discord lags
        logger.warning("Roster card refresh failed", extra={"error": str(exc)})
    squads = await op_squads.list_squads(op.id)
    reports = await ops_service.build_report(op, now=int(time.time()))
    attendees = [r.user_id for r in reports]
    names = await _names(
        internal_api,
        guild_id,
        attendees + [user_id] + [u for s in squads for u in s.members],
    )
    return {
        "success": True,
        "squads": _squads_payload(squads, names),
        "bench": _bench_payload(squads, [*attendees, user_id], names),
    }


@router.get("/ops/{op_id}/export")
async def export_op(
    op_id: int,
    current_user: UserProfile = Depends(require_staff()),
    internal_api: InternalAPIClient = Depends(get_internal_api_client),
) -> Response:
    guild_id = ensure_active_guild(current_user)
    op = await _get_op_or_404(guild_id, op_id)
    reports = await ops_service.build_report(op, now=int(time.time()))
    names = await _names(internal_api, guild_id, [r.user_id for r in reports])
    return _csv_response(ops_service.report_csv(op, reports, names), f"op-{op.id}.csv")


@router.post("/ops/{op_id}/payout")
async def payout(
    op_id: int,
    body: PayoutAction,
    current_user: UserProfile = Depends(require_moderator()),
) -> dict[str, Any]:
    """Confirm (pay) or cancel an ended op."""
    guild_id = ensure_active_guild(current_user)
    await _get_op_or_404(guild_id, op_id)
    actor = int(current_user.user_id)
    try:
        if body.action == "cancel":
            op = await ops_service.cancel_op(op_id, guild_id)
            paid = 0
            entries = 0
        else:
            op, _reports, adjustments = await ops_service.confirm_payout(
                op_id, guild_id, actor
            )
            paid = sum(a.amount for a in adjustments)
            entries = len(adjustments)
    except (OpsError, DkpError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await log_admin_action(
        actor,
        guild_id,
        "OP_PAYOUT" if body.action == "confirm" else "OP_CANCEL",
        details={"op_id": op_id, "entries": entries, "total": paid},
    )
    return {"success": True, "status": op.status, "entries": entries, "total": paid}
