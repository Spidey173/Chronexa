"""API tests with FastAPI TestClient covering:
- Auth failures: no token, bad token, wrong role
- Complete workflow: dry-run propose -> operator approve -> background execution
- State machine edge cases: double approval, approval of rejected, execution of rejected
- Assertion on state changes (DB rows in action_proposals, AuditLog entries with user_id)
"""

import uuid
import pytest

from src.db.session import SessionLocal
from src.db.models import User, ActionProposal, AuditLog
from src.core.auth import create_access_token, get_password_hash


@pytest.fixture
def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def users(db_session):
    """Seed test users with viewer, operator, and admin roles."""
    roles = ["viewer", "operator", "admin"]
    user_dict = {}
    for r in roles:
        email = f"{r}_{uuid.uuid4().hex[:6]}@chronexa.test"
        u = User(
            id=str(uuid.uuid4()),
            email=email,
            hashed_password=get_password_hash("password123"),
            role=r,
            oauth_tokens={"slack_token": "xoxb-test-token"},
        )
        db_session.add(u)
        user_dict[r] = u
    db_session.commit()
    for r in roles:
        db_session.refresh(user_dict[r])
    return user_dict


def test_auth_failures_no_token(client):
    # 1. Propose without token -> 401
    res = client.post("/actions/propose", json={"command": "Open Figma"})
    assert res.status_code == 401
    assert "missing" in res.json()["detail"].lower() or "bearer" in res.json()["detail"].lower()

    # 2. Approve without token -> 401
    res = client.post("/actions/any-id/approve")
    assert res.status_code == 401

    # 3. Reject without token -> 401
    res = client.post("/actions/any-id/reject")
    assert res.status_code == 401


def test_auth_failures_bad_token(client):
    bad_headers = {"Authorization": "Bearer not.a.valid.jwt.token"}

    res1 = client.post("/actions/propose", json={"command": "Open Figma"}, headers=bad_headers)
    assert res1.status_code == 401
    assert "invalid" in res1.json()["detail"].lower()

    res2 = client.post("/actions/some-id/approve", headers=bad_headers)
    assert res2.status_code == 401


def test_auth_failures_wrong_role_viewer_cannot_approve(client, users):
    viewer = users["viewer"]
    viewer_token = create_access_token(
        {"sub": viewer.id, "email": viewer.email, "role": viewer.role}
    )
    viewer_headers = {"Authorization": f"Bearer {viewer_token}"}

    # Viewer can propose
    res_prop = client.post(
        "/actions/propose", json={"command": "Open Figma"}, headers=viewer_headers
    )
    assert res_prop.status_code == 200
    prop_id = res_prop.json()["id"]

    # Viewer CANNOT approve -> 403 Forbidden
    res_appr = client.post(f"/actions/{prop_id}/approve", headers=viewer_headers)
    assert res_appr.status_code == 403
    assert "operator" in res_appr.json()["detail"].lower()


def test_full_propose_approve_execute_flow_with_state_assertions(client, users, db_session):
    operator = users["operator"]
    op_token = create_access_token(
        {"sub": operator.id, "email": operator.email, "role": operator.role}
    )
    op_headers = {"Authorization": f"Bearer {op_token}"}

    # 1. Propose Action
    command_text = "Message Sarah on Slack saying the geocoding fix is confirmed"
    res_prop = client.post("/actions/propose", json={"command": command_text}, headers=op_headers)
    assert res_prop.status_code == 200
    prop_data = res_prop.json()
    prop_id = prop_data["id"]
    assert prop_data["status"] == "proposed"
    assert prop_data["user_id"] == operator.id

    # Assert state in DB immediately after propose
    db_prop = db_session.query(ActionProposal).filter(ActionProposal.id == prop_id).first()
    assert db_prop is not None
    assert db_prop.status == "proposed"
    assert db_prop.user_id == operator.id
    assert db_prop.command == command_text

    # Assert propose written to audit log with operator user_id
    audit_propose = (
        db_session.query(AuditLog)
        .filter(AuditLog.resource_id == prop_id, AuditLog.action == "propose")
        .first()
    )
    assert audit_propose is not None
    assert audit_propose.user_id == operator.id

    # 2. Operator Approves Action
    res_appr = client.post(f"/actions/{prop_id}/approve", headers=op_headers)
    assert res_appr.status_code == 200
    assert res_appr.json()["status"] == "approved"

    # Refresh DB session to observe background execution updates
    db_session.expire_all()
    db_prop_after = db_session.query(ActionProposal).filter(ActionProposal.id == prop_id).first()
    assert db_prop_after.status == "executed"
    assert db_prop_after.execution_result is not None
    assert len(db_prop_after.execution_result) > 0

    # Assert approve and execute entries written to audit log
    audit_approve = (
        db_session.query(AuditLog)
        .filter(AuditLog.resource_id == prop_id, AuditLog.action == "approve")
        .first()
    )
    assert audit_approve is not None
    assert audit_approve.user_id == operator.id

    audit_execute = (
        db_session.query(AuditLog)
        .filter(AuditLog.resource_id == prop_id, AuditLog.action == "execute")
        .first()
    )
    assert audit_execute is not None
    assert audit_execute.user_id == operator.id


def test_state_machine_double_approval_rejected(client, users, db_session):
    operator = users["operator"]
    op_token = create_access_token(
        {"sub": operator.id, "email": operator.email, "role": operator.role}
    )
    op_headers = {"Authorization": f"Bearer {op_token}"}

    # Propose
    res_prop = client.post("/actions/propose", json={"command": "Open Figma"}, headers=op_headers)
    prop_id = res_prop.json()["id"]

    # First approval -> 200
    res_appr1 = client.post(f"/actions/{prop_id}/approve", headers=op_headers)
    assert res_appr1.status_code == 200

    # Second approval -> 409 Conflict (Cannot be approved twice)
    res_appr2 = client.post(f"/actions/{prop_id}/approve", headers=op_headers)
    assert res_appr2.status_code == 409
    assert "already" in res_appr2.json()["detail"].lower()


def test_state_machine_rejected_cannot_be_approved_or_executed(client, users, db_session):
    operator = users["operator"]
    op_token = create_access_token(
        {"sub": operator.id, "email": operator.email, "role": operator.role}
    )
    op_headers = {"Authorization": f"Bearer {op_token}"}

    # Propose
    res_prop = client.post(
        "/actions/propose", json={"command": "Open Terminal"}, headers=op_headers
    )
    prop_id = res_prop.json()["id"]

    # Reject -> 200
    res_rej = client.post(f"/actions/{prop_id}/reject", headers=op_headers)
    assert res_rej.status_code == 200
    assert res_rej.json()["status"] == "rejected"

    # Assert DB status is rejected
    db_session.expire_all()
    p = db_session.query(ActionProposal).filter(ActionProposal.id == prop_id).first()
    assert p.status == "rejected"

    # Assert reject logged in audit_log
    audit_rej = (
        db_session.query(AuditLog)
        .filter(AuditLog.resource_id == prop_id, AuditLog.action == "reject")
        .first()
    )
    assert audit_rej is not None
    assert audit_rej.user_id == operator.id

    # Attempting to approve a rejected proposal MUST fail with 400
    res_appr = client.post(f"/actions/{prop_id}/approve", headers=op_headers)
    assert res_appr.status_code == 400
    assert "rejected" in res_appr.json()["detail"].lower()

    # Proposal remains in rejected state, never executed
    db_session.expire_all()
    p_final = db_session.query(ActionProposal).filter(ActionProposal.id == prop_id).first()
    assert p_final.status == "rejected"
    assert p_final.execution_result is None


def test_register_ignores_requested_role_and_assigns_viewer(client, db_session):
    for attempted_role in ("admin", "operator"):
        email = f"reg_{attempted_role}_{uuid.uuid4().hex[:6]}@chronexa.test"
        res = client.post(
            "/auth/register",
            json={"email": email, "password": "password123", "role": attempted_role},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["role"] == "viewer"
        db_user = db_session.query(User).filter(User.id == body["user_id"]).first()
        assert db_user is not None
        assert db_user.role == "viewer"


def test_role_update_requires_admin_and_logs_audit(client, users, db_session):
    viewer = users["viewer"]
    operator = users["operator"]
    admin = users["admin"]

    viewer_token = create_access_token(
        {"sub": viewer.id, "email": viewer.email, "role": viewer.role}
    )
    op_token = create_access_token(
        {"sub": operator.id, "email": operator.email, "role": operator.role}
    )
    admin_token = create_access_token({"sub": admin.id, "email": admin.email, "role": admin.role})

    # Unauthenticated -> 401
    res_unauth = client.patch(f"/auth/users/{viewer.id}/role", json={"role": "operator"})
    assert res_unauth.status_code == 401

    # Viewer cannot change roles -> 403
    res_viewer = client.patch(
        f"/auth/users/{viewer.id}/role",
        json={"role": "admin"},
        headers={"Authorization": f"Bearer {viewer_token}"},
    )
    assert res_viewer.status_code == 403

    # Operator cannot change roles -> 403
    res_op = client.patch(
        f"/auth/users/{viewer.id}/role",
        json={"role": "operator"},
        headers={"Authorization": f"Bearer {op_token}"},
    )
    assert res_op.status_code == 403

    # Admin can change role -> 200 and AuditLog recorded
    res_admin = client.patch(
        f"/auth/users/{viewer.id}/role",
        json={"role": "operator"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert res_admin.status_code == 200
    assert res_admin.json()["role"] == "operator"

    db_session.expire_all()
    updated_viewer = db_session.query(User).filter(User.id == viewer.id).first()
    assert updated_viewer.role == "operator"

    audit = (
        db_session.query(AuditLog)
        .filter(
            AuditLog.resource_id == viewer.id,
            AuditLog.action == "role_change",
        )
        .first()
    )
    assert audit is not None
    assert audit.user_id == admin.id
    assert audit.details["old_role"] == "viewer"
    assert audit.details["new_role"] == "operator"


def test_get_action_proposal_requires_auth_and_ownership_or_role(client, users, db_session):
    viewer = users["viewer"]
    operator = users["operator"]
    admin = users["admin"]

    other_viewer = User(
        id=str(uuid.uuid4()),
        email=f"other_{uuid.uuid4().hex[:6]}@chronexa.test",
        hashed_password=get_password_hash("password123"),
        role="viewer",
    )
    db_session.add(other_viewer)
    db_session.commit()
    db_session.refresh(other_viewer)

    viewer_headers = {
        "Authorization": f"Bearer {create_access_token({'sub': viewer.id, 'email': viewer.email, 'role': viewer.role})}"
    }
    other_headers = {
        "Authorization": f"Bearer {create_access_token({'sub': other_viewer.id, 'email': other_viewer.email, 'role': other_viewer.role})}"
    }
    op_headers = {
        "Authorization": f"Bearer {create_access_token({'sub': operator.id, 'email': operator.email, 'role': operator.role})}"
    }
    admin_headers = {
        "Authorization": f"Bearer {create_access_token({'sub': admin.id, 'email': admin.email, 'role': admin.role})}"
    }

    res_prop = client.post(
        "/actions/propose", json={"command": "Open Figma"}, headers=viewer_headers
    )
    assert res_prop.status_code == 200
    prop_id = res_prop.json()["id"]

    # Unauthenticated -> 401
    assert client.get(f"/actions/{prop_id}").status_code == 401

    # Wrong user (another viewer) -> 403
    assert client.get(f"/actions/{prop_id}", headers=other_headers).status_code == 403

    # Owner, operator, and admin -> 200
    assert client.get(f"/actions/{prop_id}", headers=viewer_headers).status_code == 200
    assert client.get(f"/actions/{prop_id}", headers=op_headers).status_code == 200
    assert client.get(f"/actions/{prop_id}", headers=admin_headers).status_code == 200

    # Nonexistent -> 404
    assert client.get("/actions/nonexistent-id", headers=admin_headers).status_code == 404


def test_reject_action_requires_ownership_or_operator(client, users, db_session):
    viewer = users["viewer"]
    operator = users["operator"]

    other_viewer = User(
        id=str(uuid.uuid4()),
        email=f"other_rej_{uuid.uuid4().hex[:6]}@chronexa.test",
        hashed_password=get_password_hash("password123"),
        role="viewer",
    )
    db_session.add(other_viewer)
    db_session.commit()
    db_session.refresh(other_viewer)

    viewer_headers = {
        "Authorization": f"Bearer {create_access_token({'sub': viewer.id, 'email': viewer.email, 'role': viewer.role})}"
    }
    other_headers = {
        "Authorization": f"Bearer {create_access_token({'sub': other_viewer.id, 'email': other_viewer.email, 'role': other_viewer.role})}"
    }
    op_headers = {
        "Authorization": f"Bearer {create_access_token({'sub': operator.id, 'email': operator.email, 'role': operator.role})}"
    }

    res_prop = client.post(
        "/actions/propose", json={"command": "Open Figma"}, headers=viewer_headers
    )
    prop_id = res_prop.json()["id"]

    # Wrong user (another viewer) cannot reject -> 403
    assert client.post(f"/actions/{prop_id}/reject", headers=other_headers).status_code == 403

    # Owner can reject -> 200
    assert client.post(f"/actions/{prop_id}/reject", headers=viewer_headers).status_code == 200

    # Operator can reject another proposal -> 200
    res_prop2 = client.post(
        "/actions/propose", json={"command": "Open Slack"}, headers=viewer_headers
    )
    prop_id2 = res_prop2.json()["id"]
    assert client.post(f"/actions/{prop_id2}/reject", headers=op_headers).status_code == 200


def test_unauthenticated_query_and_api_action_blocked_unless_demo_mode(client, monkeypatch, caplog):
    from src.core.config import settings

    # Default DEMO_MODE=false -> 401 on /query, /api/search, /api/action
    monkeypatch.setattr(settings, "DEMO_MODE", False)
    assert client.post("/query", json={"query": "launch date"}).status_code == 401
    assert client.get("/query?q=launch+date").status_code == 401
    assert client.post("/api/search", json={"query": "launch date"}).status_code == 401
    assert client.post("/api/action", json={"command": "Open Figma"}).status_code == 401

    # With DEMO_MODE=true -> allowed with warning logged, demo user is viewer (not operator)
    monkeypatch.setattr(settings, "DEMO_MODE", True)
    with caplog.at_level("WARNING"):
        res_act = client.post("/api/action", json={"command": "Open Figma"})
        assert res_act.status_code == 200
        res_q = client.post(
            "/api/search", json={"query": "launch date", "mode": "bm25", "top_k": 2}
        )
        assert res_q.status_code == 200
    assert any("DEMO_MODE=true" in rec.message for rec in caplog.records)


def test_concurrent_approve_executes_exactly_once(client, users, db_session):
    from concurrent.futures import ThreadPoolExecutor
    from src.db.models import ActionExecution

    operator = users["operator"]
    op_headers = {
        "Authorization": f"Bearer {create_access_token({'sub': operator.id, 'email': operator.email, 'role': operator.role})}"
    }

    res_prop = client.post("/actions/propose", json={"command": "Open Figma"}, headers=op_headers)
    assert res_prop.status_code == 200
    prop_id = res_prop.json()["id"]

    def do_approve(_):
        return client.post(f"/actions/{prop_id}/approve", headers=op_headers)

    with ThreadPoolExecutor(max_workers=5) as pool:
        responses = list(pool.map(do_approve, range(5)))

    status_codes = [r.status_code for r in responses]
    assert status_codes.count(200) == 1
    assert status_codes.count(409) == 4

    db_session.expire_all()
    approve_logs = (
        db_session.query(AuditLog)
        .filter(
            AuditLog.resource_id == prop_id,
            AuditLog.action == "approve",
        )
        .all()
    )
    execute_logs = (
        db_session.query(AuditLog)
        .filter(
            AuditLog.resource_id == prop_id,
            AuditLog.action == "execute",
        )
        .all()
    )
    exec_records = (
        db_session.query(ActionExecution).filter(ActionExecution.proposal_id == prop_id).all()
    )

    assert len(approve_logs) == 1
    assert len(execute_logs) == 1
    assert len(exec_records) == 1
    assert exec_records[0].idempotency_key == f"exec:{prop_id}"


def test_execute_proposal_background_idempotent_retry(client, users, db_session):
    from src.api.routes import execute_proposal_background
    from src.db.models import ActionExecution

    operator = users["operator"]
    op_headers = {
        "Authorization": f"Bearer {create_access_token({'sub': operator.id, 'email': operator.email, 'role': operator.role})}"
    }

    res_prop = client.post("/actions/propose", json={"command": "Open Figma"}, headers=op_headers)
    prop_id = res_prop.json()["id"]
    assert client.post(f"/actions/{prop_id}/approve", headers=op_headers).status_code == 200

    # Simulate a retry of the background worker
    execute_proposal_background(prop_id, operator.id)

    db_session.expire_all()
    execute_logs = (
        db_session.query(AuditLog)
        .filter(
            AuditLog.resource_id == prop_id,
            AuditLog.action == "execute",
        )
        .all()
    )
    exec_records = (
        db_session.query(ActionExecution).filter(ActionExecution.proposal_id == prop_id).all()
    )

    assert len(execute_logs) == 1
    assert len(exec_records) == 1
