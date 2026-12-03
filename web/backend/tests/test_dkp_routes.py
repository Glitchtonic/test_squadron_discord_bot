"""Tests for the /api/dkp dashboard endpoints (pools, rules, ops, payouts)."""

import pytest

from services import dkp_pools, dkp_service, op_squads, ops_rules, ops_service
from services.ops_rules import OpsRules

pytestmark = pytest.mark.contract

GUILD = 123  # sessions' active guild
ADMIN = 246604397155581954


async def _op(pool_id: int = 0) -> ops_service.Op:
    op = await ops_service.start_op(
        guild_id=GUILD,
        name="Escort",
        channel_ids=[10],
        leader_id=1,
        actor_id=9,
        rules=OpsRules(),
        present=[(1, 10), (2, 10)],
        in_game=[1],
        now=1_000_000,
        pool_id=pool_id,
    )
    return await ops_service.end_op(op.id, GUILD, now=op.started_at + 3600)


@pytest.mark.asyncio
async def test_pools_list_includes_main_with_rule_checklist(client, mock_admin_session):
    response = await client.get(
        "/api/dkp/pools", cookies={"session": mock_admin_session}
    )

    assert response.status_code == 200
    pools = response.json()["items"]
    assert pools[0]["name"] == "Main" and pools[0]["is_main"] is True
    rules = {r["key"]: r for r in pools[0]["rules"]}
    assert rules["attend"]["active"] is True and rules["attend"]["amount"] == 10
    assert rules["decay"]["weekly"] is True and rules["decay"]["maximum"] == 100
    assert pools[0]["jobs"]["decay"] == {
        "enabled": False,
        "last_run": None,
        "next_run": None,
    }


@pytest.mark.asyncio
async def test_unauthorized_user_cannot_read_pools(client, mock_unauthorized_session):
    response = await client.get(
        "/api/dkp/pools", cookies={"session": mock_unauthorized_session}
    )
    # No authorized guild: rejected before any DKP data is read
    assert response.status_code in {400, 403}


@pytest.mark.asyncio
async def test_create_pool_and_change_rule(client, mock_discord_manager_session):
    cookies = {"session": mock_discord_manager_session}
    created = await client.post(
        "/api/dkp/pools",
        json={"name": "Ironclad", "officer_role_id": "555"},
        cookies=cookies,
    )
    assert created.status_code == 200
    pool = created.json()["pool"]
    assert pool["officer_role_id"] == "555"

    duplicate = await client.post(
        "/api/dkp/pools", json={"name": "ironclad"}, cookies=cookies
    )
    assert duplicate.status_code == 400

    changed = await client.put(
        f"/api/dkp/pools/{pool['id']}/rules/decay",
        json={"enabled": True, "amount": 15},
        cookies=cookies,
    )
    assert changed.status_code == 200
    decay = next(r for r in changed.json()["pool"]["rules"] if r["key"] == "decay")
    assert decay["active"] is True and decay["amount"] == 15
    assert (await ops_rules.get_rules(GUILD, pool["id"])).decay_pct == 15
    assert not (await ops_rules.get_rules(GUILD)).decay_on

    bad = await client.put(
        f"/api/dkp/pools/{pool['id']}/rules/decay",
        json={"amount": 150},
        cookies=cookies,
    )
    assert bad.status_code == 400
    unknown = await client.put(
        f"/api/dkp/pools/{pool['id']}/rules/nope",
        json={"enabled": True},
        cookies=cookies,
    )
    assert unknown.status_code == 400


@pytest.mark.asyncio
async def test_moderator_cannot_change_rules(client, mock_moderator_session):
    response = await client.put(
        "/api/dkp/pools/0/rules/decay",
        json={"enabled": True},
        cookies={"session": mock_moderator_session},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_archive_pool(client, mock_discord_manager_session):
    pool = await dkp_pools.create_pool(GUILD, "Ironclad", 1)
    response = await client.patch(
        f"/api/dkp/pools/{pool.id}",
        json={"active": False},
        cookies={"session": mock_discord_manager_session},
    )
    assert response.status_code == 200
    assert response.json()["pool"]["active"] is False
    main = await client.patch(
        "/api/dkp/pools/0",
        json={"name": "X"},
        cookies={"session": mock_discord_manager_session},
    )
    assert main.status_code == 400


@pytest.mark.asyncio
async def test_leaderboard_history_and_export(client, mock_admin_session):
    pool = await dkp_pools.create_pool(GUILD, "Ironclad", 1)
    await dkp_service.adjust_points(GUILD, 7, 40, "fleet op", 1, pool_id=pool.id)
    await dkp_service.adjust_points(GUILD, 8, 60, "fleet op", 1, pool_id=pool.id)
    await dkp_service.adjust_points(GUILD, 7, 5, "main op", 1)
    cookies = {"session": mock_admin_session}

    board = await client.get(f"/api/dkp/pools/{pool.id}/leaderboard", cookies=cookies)
    assert board.status_code == 200
    items = board.json()["items"]
    assert [(i["user_id"], i["balance"]) for i in items] == [("8", 60), ("7", 40)]
    assert all(i["name"] for i in items)

    history = await client.get("/api/dkp/members/7/history", cookies=cookies)
    data = history.json()
    assert data["balances"] == {"0": 5, str(pool.id): 40}
    assert {i["pool_name"] for i in data["items"]} == {"Main", "Ironclad"}

    export = await client.get(f"/api/dkp/pools/{pool.id}/export", cookies=cookies)
    assert export.status_code == 200
    assert export.headers["content-type"].startswith("text/csv")
    lines = export.text.strip().splitlines()
    assert lines[0] == "user_id,name,balance"
    assert lines[1].startswith("8,") and lines[1].endswith(",60")

    missing = await client.get("/api/dkp/pools/999/leaderboard", cookies=cookies)
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_me_shows_own_balances(client, mock_admin_session):
    await dkp_service.adjust_points(GUILD, ADMIN, 12, "x", 1)
    response = await client.get("/api/dkp/me", cookies={"session": mock_admin_session})
    assert response.status_code == 200
    main = response.json()["items"][0]
    assert main == {"pool_id": 0, "pool_name": "Main", "balance": 12, "rank": 1}


@pytest.mark.asyncio
async def test_ops_list_detail_and_export(client, mock_admin_session):
    op = await _op()
    cookies = {"session": mock_admin_session}

    listing = await client.get("/api/dkp/ops", cookies=cookies)
    assert [o["id"] for o in listing.json()["items"]] == [op.id]
    assert listing.json()["items"][0]["status"] == "ended"
    filtered = await client.get("/api/dkp/ops?status=paid", cookies=cookies)
    assert filtered.json()["items"] == []
    bad = await client.get("/api/dkp/ops?status=nope", cookies=cookies)
    assert bad.status_code == 400

    detail = await client.get(f"/api/dkp/ops/{op.id}", cookies=cookies)
    body = detail.json()["op"]
    assert body["pool_name"] == "Main"
    report = {r["user_id"]: r for r in body["report"]}
    assert report["1"]["minutes"] == 60 and report["1"]["in_game"] is True
    assert report["1"]["total"] > report["2"]["total"] > 0

    export = await client.get(f"/api/dkp/ops/{op.id}/export", cookies=cookies)
    assert export.status_code == 200
    assert "text/csv" in export.headers["content-type"]


@pytest.mark.asyncio
async def test_payout_from_dashboard(
    client, mock_moderator_session, mock_admin_session
):
    pool = await dkp_pools.create_pool(GUILD, "Ironclad", 1)
    op = await _op(pool.id)

    paid = await client.post(
        f"/api/dkp/ops/{op.id}/payout",
        json={"action": "confirm"},
        cookies={"session": mock_moderator_session},
    )
    assert paid.status_code == 200
    assert paid.json()["status"] == "paid" and paid.json()["entries"] == 2
    assert await dkp_service.get_balance(GUILD, 1, pool_id=pool.id) > 0

    again = await client.post(
        f"/api/dkp/ops/{op.id}/payout",
        json={"action": "confirm"},
        cookies={"session": mock_admin_session},
    )
    assert again.status_code == 400

    bad = await client.post(
        f"/api/dkp/ops/{op.id}/payout",
        json={"action": "steal"},
        cookies={"session": mock_admin_session},
    )
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_op_detail_includes_squads(client, mock_admin_session):
    op = await _op()
    alpha, bravo = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Alpha:2, Bravo [Pilot, Gunner x2]")
    )
    await op_squads.assign(op.id, alpha.id, [1], 9)
    await op_squads.assign(op.id, bravo.id, [2], 9, role="Gunner")

    detail = await client.get(
        f"/api/dkp/ops/{op.id}", cookies={"session": mock_admin_session}
    )

    squads = detail.json()["op"]["squads"]
    assert [(s["name"], s["slots"]) for s in squads] == [("Alpha", 2), ("Bravo", 3)]
    assert [m["user_id"] for m in squads[0]["members"]] == ["1"]
    assert squads[0]["kind"] == "squad" and squads[0]["members"][0]["seat"] is None
    assert squads[1]["kind"] == "squad"  # roles without a ship
    assert squads[1]["seats"] == ["Pilot", "Gunner", "Gunner"]
    assert squads[1]["members"][0]["seat"] == "Gunner"


@pytest.mark.asyncio
async def test_roster_board_moves_members(
    client, mock_admin_session, fake_internal_api
):
    op = await ops_service.start_op(
        guild_id=GUILD,
        name="Escort",
        channel_ids=[10],
        leader_id=1,
        actor_id=9,
        rules=OpsRules(),
        present=[(1, 10), (2, 10)],
        in_game=[1],
    )
    alpha, polaris = await op_squads.set_squads(
        op.id, op_squads.parse_spec("Alpha:1, Bravo on Polaris [Pilot, Gunner]")
    )
    cookies = {"session": mock_admin_session}

    detail = await client.get(f"/api/dkp/ops/{op.id}", cookies=cookies)
    body = detail.json()["op"]
    assert {b["user_id"] for b in body["bench"]} == {"1", "2"}
    assert body["squads"][1]["ship"] == "Polaris"

    moved = await client.put(
        f"/api/dkp/ops/{op.id}/roster/2",
        json={"squad_id": polaris.id, "seat": "Gunner"},
        cookies=cookies,
    )
    assert moved.status_code == 200
    data = moved.json()
    assert data["squads"][1]["members"] == [
        {
            "user_id": "2",
            "name": data["squads"][1]["members"][0]["name"],
            "seat": "Gunner",
        }
    ]
    assert [b["user_id"] for b in data["bench"]] == ["1"]
    assert fake_internal_api.roster_refreshes == [(GUILD, op.id)]
    assert fake_internal_api.roster_dms == [2]  # told where they were put

    await client.put(
        f"/api/dkp/ops/{op.id}/roster/1",
        json={"squad_id": alpha.id},
        cookies=cookies,
    )
    full = await client.put(
        f"/api/dkp/ops/{op.id}/roster/2",
        json={"squad_id": alpha.id},
        cookies=cookies,
    )
    assert full.status_code == 400

    benched = await client.put(
        f"/api/dkp/ops/{op.id}/roster/2", json={"squad_id": None}, cookies=cookies
    )
    assert "2" in {b["user_id"] for b in benched.json()["bench"]}

    await ops_service.end_op(op.id, GUILD)
    locked = await client.put(
        f"/api/dkp/ops/{op.id}/roster/2",
        json={"squad_id": alpha.id},
        cookies=cookies,
    )
    assert locked.status_code == 400


@pytest.mark.asyncio
async def test_staff_only_roster_board(client, mock_unauthorized_session):
    response = await client.put(
        "/api/dkp/ops/1/roster/2",
        json={"squad_id": None},
        cookies={"session": mock_unauthorized_session},
    )
    assert response.status_code in {400, 403}


@pytest.mark.asyncio
async def test_roster_board_autofill(client, mock_admin_session, fake_internal_api):
    op = await ops_service.start_op(
        guild_id=GUILD,
        name="Escort",
        channel_ids=[10],
        leader_id=1,
        actor_id=9,
        rules=OpsRules(),
        present=[(1, 10), (2, 10), (3, 10)],
        in_game=[],
    )
    await op_squads.set_squads(op.id, op_squads.parse_spec("Alpha [Medic, Rifle]"))

    response = await client.post(
        f"/api/dkp/ops/{op.id}/roster/autofill",
        json={},
        cookies={"session": mock_admin_session},
    )

    data = response.json()
    assert response.status_code == 200 and data["placed"] == 2
    assert [m["seat"] for m in data["squads"][0]["members"]] == ["Medic", "Rifle"]
    assert len(data["bench"]) == 1
    assert fake_internal_api.roster_refreshes == [(GUILD, op.id)]
    assert len(fake_internal_api.roster_dms) == 2
