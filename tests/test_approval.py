"""
审批流测试（离线）：批准生效一次与幂等、拒绝不改业务表、过期、数据变更复验、排班版本乐观锁、非 admin 拒绝、审批 API 与角色隔离、approval_required 事件与 trace 映射。
"""

from __future__ import annotations

import json
from contextlib import closing

from app.agents.data_ops.agent import run_data_ops_agent
from app.agents.supervisor.graph import run_supervisor
from app.db import get_connection
from app.deps import CallerContext
from app.llm.base import LLMTurn, ToolCall
from app.llm.fake import FakeLLM
from app.services.approval import (
    approve_action,
    get_action,
    list_action_audits,
    reject_action,
)
from app.services.tracing import _event_to_trace
from app.tools.ops_tools import propose_action

INV = "INV00001"


def _admin_caller(request_id: str = "req_approval") -> CallerContext:
    with closing(get_connection()) as conn:
        row = conn.execute(
            "SELECT user_id, display_name FROM users "
            "WHERE role = 'admin' AND is_active = 1 ORDER BY user_id LIMIT 1"
        ).fetchone()
    return CallerContext(
        user_id=row["user_id"],
        role="admin",
        customer_id=None,
        display_name=row["display_name"],
        request_id=request_id,
        is_internal=True,
    )


def _create_action(action_type: str, params: dict, reason: str = "测试原因") -> str:
    result = propose_action(action_type, params, reason, _admin_caller())
    assert result["ok"] is True, result
    return str(result["action_id"])


def _cleanup_actions(*action_ids: str) -> None:
    with closing(get_connection()) as conn:
        for aid in action_ids:
            conn.execute("DELETE FROM pending_actions WHERE action_id = ? ", (aid,))
            conn.execute(
                "DELETE FROM audit_logs WHERE target_type = 'pending_action' AND target_id = ? ",
                (aid,),
            )
        conn.commit()


def _read_quantity() -> int:
    with closing(get_connection(readonly=True)) as conn:
        return int(
            conn.execute(
                "SELECT quantity FROM inventory WHERE inventory_id = ? ", (INV,)
            ).fetchone()["quantity"]
        )


def _restore_quantity(quantity: int) -> None:
    with closing(get_connection()) as conn:
        conn.execute(
            "UPDATE inventory SET quantity = ? WHERE inventory_id = ? ",
            (quantity, INV),
        )
        conn.commit()


def _login(client, username: str) -> None:
    resp = client.post(
        "/api/auth/login", json={"username": username, "password": "Demo@123456"}
    )
    assert resp.status_code == 200


def test_approve_inventory_applies_once_and_is_idempotent(test_settings):
    caller = _admin_caller()
    orig = _read_quantity()
    aid = _create_action(
        "inventory_adjust", {"inventory_id": INV, "delta": 10}, "库存偏低补货"
    )
    try:
        first = approve_action(aid, caller)
        assert first["ok"] is True
        assert first["already_decided"] is False
        assert first["status"] == "applied"
        assert _read_quantity() == orig + 10
        row = get_action(aid)
        assert row["status"] == "applied"
        assert row["decided_by"] == caller.user_id
        assert row["applied_at"]

        # 重复批准：返回已有结果，不重复写库
        second = approve_action(aid, caller)
        assert second["ok"] is True
        assert second["already_decided"] is True
        assert second["result"]["after"]["quantity"] == orig + 10
        assert _read_quantity() == orig + 10

        audits = list_action_audits(aid)
        assert [a["action"] for a in audits] == ["action_approved"]
        assert audits[0]["actor_user_id"] == caller.user_id
        assert audits[0]["detail"]["after"]["quantity"] == orig + 10
    finally:
        _restore_quantity(orig)
        _cleanup_actions(aid)


def test_reject_does_not_change_business(test_settings):
    caller = _admin_caller()
    orig = _read_quantity()
    aid = _create_action(
        "inventory_adjust", {"inventory_id": INV, "delta": -1}, "测试拒绝"
    )
    try:
        res = reject_action(aid, caller, "不需要调整")
        assert res["ok"] is True
        assert res["status"] == "rejected"
        assert res["already_decided"] is False
        assert _read_quantity() == orig
        row = get_action(aid)
        assert row["status"] == "rejected"
        assert row["result"]["reject_reason"] == "不需要调整"
        assert [a["action"] for a in list_action_audits(aid)] == ["action_rejected"]

        again = reject_action(aid, caller)
        assert again["ok"] is True and again["already_decided"] is True

        approve_after = approve_action(aid, caller)
        assert approve_after["ok"] is False
        assert approve_after["code"] == "rejected"
        assert _read_quantity() == orig
    finally:
        _cleanup_actions(aid)


def test_expired_proposal_rejected_and_business_unchanged(test_settings):
    caller = _admin_caller()
    orig = _read_quantity()
    aid = _create_action("inventory_adjust", {"inventory_id": INV, "delta": 5})
    try:
        with closing(get_connection()) as conn:
            conn.execute(
                "UPDATE pending_actions SET expires_at = '2000-01-01T00:00:00' "
                "WHERE action_id = ? ",
                (aid,),
            )
            conn.commit()
        res = approve_action(aid, caller)
        assert res["ok"] is False and res["code"] == "expired"
        assert _read_quantity() == orig
        row = get_action(aid)
        assert row["status"] == "expired"
        assert [a["action"] for a in list_action_audits(aid)] == ["action_expired"]

        res2 = reject_action(aid, caller)
        assert res2["ok"] is False and res2["code"] == "expired"
    finally:
        _cleanup_actions(aid)


def test_data_changed_invalidates_inventory_proposal(test_settings):
    caller = _admin_caller()
    orig = _read_quantity()
    aid = _create_action("inventory_adjust", {"inventory_id": INV, "delta": 10})
    try:
        # 提案生成后业务数据被别人改了
        _restore_quantity(orig + 3)
        res = approve_action(aid, caller)
        assert res["ok"] is False
        assert res["code"] == "data_changed"
        assert _read_quantity() == orig + 3
        row = get_action(aid)
        assert row["status"] == "failed"
        assert [a["action"] for a in list_action_audits(aid)] == ["action_failed"]

        again = approve_action(aid, caller)
        assert again["ok"] is False and again["code"] == "failed"
    finally:
        _restore_quantity(orig)
        _cleanup_actions(aid)


def test_shift_assign_applies_with_version_and_stale_version_fails(test_settings):
    caller = _admin_caller()
    with closing(get_connection()) as conn:
        shift = conn.execute(
            "SELECT * FROM shifts ORDER BY shift_id LIMIT 1"
        ).fetchone()
        emp = conn.execute(
            "SELECT employee_id, name FROM employees "
            "WHERE store_id = ? AND status = 'active' AND employee_id != ? "
            "ORDER BY employee_id LIMIT 1",
            (shift["store_id"], shift["employee_id"]),
        ).fetchone()
        assert emp is not None
    sid = shift["shift_id"]
    orig_emp = shift["employee_id"]
    orig_version = int(shift["version"])
    aid1 = ""
    aid2 = ""
    try:
        aid1 = _create_action(
            "shift_assign", {"shift_id": sid, "employee_id": emp["employee_id"]}
        )
        res = approve_action(aid1, caller)
        assert res["ok"] is True and res["status"] == "applied"
        with closing(get_connection(readonly=True)) as conn:
            after = conn.execute(
                "SELECT employee_id, version FROM shifts WHERE shift_id = ? ", (sid,)
            ).fetchone()
        assert after["employee_id"] == emp["employee_id"]
        assert int(after["version"]) == orig_version + 1

        # 再建一张换回原员工的提案，然后模拟他人又改了这条排班 → 版本不一致被拒
        aid2 = _create_action(
            "shift_assign", {"shift_id": sid, "employee_id": orig_emp}
        )
        with closing(get_connection()) as conn:
            conn.execute(
                "UPDATE shifts SET version = version + 1 WHERE shift_id = ? ", (sid,)
            )
            conn.commit()
        stale = approve_action(aid2, caller)
        assert stale["ok"] is False and stale["code"] == "data_changed"
        assert get_action(aid2)["status"] == "failed"
    finally:
        with closing(get_connection()) as conn:
            conn.execute(
                "UPDATE shifts SET employee_id = ?, version = ? WHERE shift_id = ? ",
                (orig_emp, orig_version, sid),
            )
            conn.commit()
        _cleanup_actions(aid1, aid2)


def test_non_admin_cannot_approve_or_reject(test_settings):
    orig = _read_quantity()
    aid = _create_action("inventory_adjust", {"inventory_id": INV, "delta": 2})
    customer = CallerContext("U003", "customer", "C00001", "客户", "req_x")
    try:
        assert approve_action(aid, customer)["code"] == "forbidden"
        assert reject_action(aid, customer)["code"] == "forbidden"
        assert get_action(aid)["status"] == "pending"
        assert _read_quantity() == orig
    finally:
        _cleanup_actions(aid)


def test_approval_api_flow_and_isolation(client, test_settings):
    orig = _read_quantity()
    aid_approve = _create_action(
        "inventory_adjust", {"inventory_id": INV, "delta": 1}, "API批准"
    )
    aid_reject = _create_action(
        "inventory_adjust", {"inventory_id": INV, "delta": 1}, "API拒绝"
    )
    try:
        assert (
            client.post(f"/api/admin/actions/{aid_approve}/approve").status_code == 401
        )
        _login(client, "user001")
        assert (
            client.post(f"/api/admin/actions/{aid_approve}/approve").status_code == 403
        )
        assert client.get("/api/admin/actions").status_code == 403
        client.cookies.clear()

        _login(client, "admin01")
        resp = client.post(f"/api/admin/actions/{aid_approve}/approve")
        assert resp.status_code == 200
        assert resp.json()["status"] == "applied"
        again = client.post(f"/api/admin/actions/{aid_approve}/approve")
        assert again.status_code == 200
        assert again.json()["already_decided"] is True

        rej = client.post(
            f"/api/admin/actions/{aid_reject}/reject", json={"reason": "暂不处理"}
        )
        assert rej.status_code == 200
        assert rej.json()["status"] == "rejected"
        conflict = client.post(f"/api/admin/actions/{aid_reject}/approve")
        assert conflict.status_code == 409
        missing = client.post("/api/admin/actions/ACT-NOTEXIST/approve")
        assert missing.status_code == 404

        listed = client.get(
            "/api/admin/actions", params={"status": "applied", "limit": 100}
        ).json()
        assert any(x["action_id"] == aid_approve for x in listed["items"])
        assert all(x["status"] == "applied" for x in listed["items"])

        detail = client.get(f"/api/admin/actions/{aid_approve}").json()
        assert detail["action"]["status"] == "applied"
        assert [a["action"] for a in detail["audits"]] == ["action_approved"]
        assert client.get("/api/admin/actions/ACT-NOTEXIST").status_code == 404
        assert (
            client.get("/api/admin/actions", params={"status": "bogus"}).status_code == 400
        )
    finally:
        _restore_quantity(orig)
        _cleanup_actions(aid_approve, aid_reject)


def test_data_ops_agent_emits_approval_required_event(test_settings):
    caller = _admin_caller()
    orig = _read_quantity()
    args = json.dumps(
        {
            "action_type": "inventory_adjust",
            "params": {"inventory_id": INV, "delta": 10},
            "reason": "库存偏低补货",
        },
        ensure_ascii=False,
    )
    llm = FakeLLM(
        [
            LLMTurn(tool_calls=[ToolCall("c1", "propose_action", args)]),
            LLMTurn(content="已提交补货提案，需管理员审批通过后生效。"),
        ]
    )
    events = list(
        run_data_ops_agent(
            caller, "TEST-SESSION", "给 INV00001 库存加 10", llm=llm, persist=False
        )
    )
    approvals = [e for e in events if e["type"] == "approval_required"]
    assert len(approvals) == 1
    ev = approvals[0]
    aid = ev["action_id"]
    try:
        assert aid.startswith("ACT-")
        assert ev["action_type"] == "inventory_adjust"
        assert ev["summary"] and ev["expires_at"]
        assert ev["before"]["quantity"] == orig
        assert ev["after"]["quantity"] == orig + 10
        # 提案阶段业务表未变
        assert _read_quantity() == orig
        assert get_action(aid)["status"] == "pending"
        mapped = _event_to_trace(ev, "supervisor")
        assert mapped is not None and mapped[0] == "approval"
    finally:
        _cleanup_actions(aid)


def test_supervisor_forwards_approval_required_event(test_settings):
    caller = _admin_caller()
    orig = _read_quantity()
    args = json.dumps(
        {
            "action_type": "inventory_adjust",
            "params": {"inventory_id": INV, "delta": 10},
            "reason": "补货",
        },
        ensure_ascii=False,
    )

    def router_turn(action: str, subtasks: list[dict] | None = None) -> LLMTurn:
        payload = {
            "action": action,
            "reason": "测试",
            "answer": "",
            "subtasks": subtasks or [],
        }
        return LLMTurn(content=json.dumps(payload, ensure_ascii=False))

    sup = FakeLLM(
        [
            router_turn(
                "delegate",
                [
                    {
                        "agent": "data_ops",
                        "instruction": "给 INV00001 提交库存 +10 的补货提案",
                        "context_ref": "",
                    }
                ],
            ),
            router_turn("synthesize"),
            LLMTurn(content="已提交补货提案，需审批通过后生效。"),
        ]
    )

    def child_factory(agent: str) -> FakeLLM:
        return FakeLLM(
            [
                LLMTurn(tool_calls=[ToolCall("c1", "propose_action", args)]),
                LLMTurn(content="已提交补货提案，需审批通过后生效。"),
            ]
        )

    events = list(
        run_supervisor(
            caller,
            "TEST-SESSION",
            "给 INV00001 库存加 10",
            llm=sup,
            persist=False,
            child_llm_factory=child_factory,
        )
    )
    approvals = [e for e in events if e["type"] == "approval_required"]
    assert len(approvals) == 1
    aid = approvals[0]["action_id"]
    try:
        assert approvals[0]["action_type"] == "inventory_adjust"
        assert approvals[0]["before"]["quantity"] == orig
        assert _read_quantity() == orig
        assert get_action(aid)["status"] == "pending"
    finally:
        _cleanup_actions(aid)
