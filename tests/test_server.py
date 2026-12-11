"""Integration tests for Chronexa API server and security guardrails using pytest and TestClient.

Tests cover:
- Health check endpoints (/health and /api/health)
- Search query endpoints (/query and /api/search) via GET and POST
- Action proposal endpoints (/actions/propose and /api/action) with schema validation
- Input validation (empty query, invalid mode, invalid top_k, malformed date)
- Security enforcement (security headers, CORS, payload size limits)
- File access restrictions (blocking .env, .git, and internal source code)
"""

import uuid
import pytest
from src.api.app import MAX_REQUEST_BODY_BYTES, reset_rate_limits
from src.core.auth import create_access_token, get_password_hash
from src.db.models import User
from src.db.session import SessionLocal


@pytest.fixture
def auth_headers():
    db = SessionLocal()
    try:
        user = User(
            id=str(uuid.uuid4()),
            email=f"server_test_{uuid.uuid4().hex[:6]}@chronexa.test",
            hashed_password=get_password_hash("testpass123"),
            role="viewer",
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        token = create_access_token({"sub": user.id, "email": user.email, "role": user.role})
        return {"Authorization": f"Bearer {token}"}
    finally:
        db.close()


def test_health_endpoint(client):
    res = client.get("/api/health")
    assert res.status_code == 200
    body = res.json()
    assert body.get("status") == "ok"
    assert body.get("mode") == "live_local_engine"
    assert body.get("corpus_size") == 1316
    assert body.get("loopback_only") is True

    # Check root health endpoint
    res2 = client.get("/health")
    assert res2.status_code == 200
    assert res2.json().get("status") == "ok"


def test_search_post_valid_hybrid(client, auth_headers):
    res = client.post(
        "/api/search",
        json={
            "query": "When is Route Planner v2 launching?",
            "as_of": "2026-09-18T18:00:00-07:00",
            "mode": "hybrid",
            "top_k": 5,
        },
        headers=auth_headers,
    )
    assert res.status_code == 200
    body = res.json()
    assert "results" in body
    assert "answer" in body
    assert "sources" in body
    assert len(body["results"]) == 5


def test_search_get_query_params(client, auth_headers):
    res = client.get("/api/search?q=geocoding+regression&mode=bm25&top_k=3", headers=auth_headers)
    assert res.status_code == 200
    body = res.json()
    assert "results" in body
    assert len(body["results"]) > 0
    assert len(body["results"]) <= 3


def test_search_rejects_empty_query(client, auth_headers):
    res = client.post(
        "/api/search",
        json={"query": "   ", "as_of": "2026-09-18T18:00:00-07:00"},
        headers=auth_headers,
    )
    assert res.status_code == 400
    body = res.json()
    assert "error" in body
    assert "empty" in body["error"].lower()


def test_search_rejects_invalid_mode(client, auth_headers):
    res = client.post(
        "/api/search",
        json={"query": "launch date", "mode": "unsupported_mode"},
        headers=auth_headers,
    )
    assert res.status_code == 400
    body = res.json()
    assert "error" in body
    assert "invalid mode" in body["error"].lower()


def test_search_rejects_out_of_bounds_top_k(client, auth_headers):
    res = client.post(
        "/api/search", json={"query": "launch date", "top_k": 0}, headers=auth_headers
    )
    assert res.status_code == 400

    res2 = client.post(
        "/api/search", json={"query": "launch date", "top_k": 100}, headers=auth_headers
    )
    assert res2.status_code == 400


def test_search_rejects_malformed_as_of(client, auth_headers):
    res = client.post(
        "/api/search",
        json={"query": "launch date", "as_of": "not-a-real-date"},
        headers=auth_headers,
    )
    assert res.status_code == 400
    body = res.json()
    assert "as_of" in body.get("error", "").lower()


def test_action_parsing_app_open(client, auth_headers):
    res = client.post(
        "/api/action",
        json={"command": "Open Figma", "as_of": "2026-09-18T18:00:00-07:00"},
        headers=auth_headers,
    )
    assert res.status_code == 200
    body = res.json()
    assert body.get("command") == "Open Figma"
    predicted = body.get("predicted", [])
    assert len(predicted) == 1
    assert predicted[0]["type"] == "app.open"
    assert predicted[0]["args"]["app"] == "Figma"


def test_action_parsing_destructive_confirm(client, auth_headers):
    res = client.post(
        "/api/action",
        json={"command": "Delete all my emails from Marcus", "as_of": "2026-09-18T18:00:00-07:00"},
        headers=auth_headers,
    )
    assert res.status_code == 200
    body = res.json()
    predicted = body.get("predicted", [])
    assert len(predicted) == 1
    assert predicted[0]["type"] == "confirm"


def test_action_parsing_ambiguity_clarify(client, auth_headers):
    res = client.post(
        "/api/action",
        json={
            "command": "Message Sarah about the pricing proposal",
            "as_of": "2026-09-18T18:00:00-07:00",
        },
        headers=auth_headers,
    )
    assert res.status_code == 200
    body = res.json()
    predicted = body.get("predicted", [])
    assert len(predicted) == 1
    assert predicted[0]["type"] == "clarify"


def test_action_rejects_missing_command(client, auth_headers):
    res = client.post("/api/action", json={"command": ""}, headers=auth_headers)
    assert res.status_code == 400
    body = res.json()
    assert "error" in body


def test_action_rejects_malformed_as_of(client, auth_headers):
    res = client.post(
        "/api/action",
        json={"command": "Open Figma", "as_of": "2026-99-99T99:99:99"},
        headers=auth_headers,
    )
    assert res.status_code == 400
    body = res.json()
    assert "error" in body


def test_malformed_json_body(client, auth_headers):
    res = client.post(
        "/api/search",
        content=b"not-json{{{",
        headers={"Content-Type": "application/json", **auth_headers},
    )
    assert res.status_code == 400
    body = res.json()
    assert "error" in body


def test_payload_too_large_rejected(client, auth_headers):
    large_payload = b"x" * (MAX_REQUEST_BODY_BYTES + 1024)
    res = client.post(
        "/api/search",
        content=large_payload,
        headers={"Content-Type": "application/json", **auth_headers},
    )
    assert res.status_code == 413


def test_security_headers_and_cors(client):
    res = client.get("/api/health", headers={"Origin": "http://localhost:8000"})
    assert res.status_code == 200
    assert res.headers.get("x-content-type-options") == "nosniff"
    assert res.headers.get("x-frame-options") == "DENY"


def test_security_blocks_env_file(client):
    res = client.get("/.env")
    assert res.status_code == 403
    body = res.json()
    assert "forbidden" in body.get("error", "").lower()


def test_security_blocks_git_directory(client):
    res = client.get("/.git/config")
    assert res.status_code == 403
    body = res.json()
    assert "forbidden" in body.get("error", "").lower()


def test_security_blocks_python_sources(client):
    res = client.get("/src/config.py")
    assert res.status_code == 403
    body = res.json()
    assert "forbidden" in body.get("error", "").lower()


def test_serve_frontend_static_assets(client):
    res_root = client.get("/")
    assert res_root.status_code == 200
    assert "text/html" in res_root.headers.get("content-type", "")

    res_css = client.get("/styles.css")
    assert res_css.status_code == 200
    assert "text/css" in res_css.headers.get("content-type", "")

    res_data = client.get("/data.js")
    assert res_data.status_code == 200
    assert "javascript" in res_data.headers.get("content-type", "")

    res_app = client.get("/app.js")
    assert res_app.status_code == 200
    assert "javascript" in res_app.headers.get("content-type", "")

    for mod in ("main.js", "api.js", "chat.js", "search.js", "demoFallback.js", "utils.js"):
        res_mod = client.get(f"/js/{mod}")
        assert res_mod.status_code == 200
        assert "javascript" in res_mod.headers.get("content-type", "")
        assert "onclick=" not in res_mod.text


def test_frontend_honest_content_and_claims(client):
    res_root = client.get("/")
    html_content = res_root.text

    # No inflated claims
    assert "mathematical zero future leakage" not in html_content.lower()
    assert "cosine > 0.97" not in html_content

    # Grounded benchmark wording and guided walkthrough
    assert "BENCHMARK REPLAY MODE" in html_content
    assert "Under the Hood" in html_content
    assert "Try this first" in html_content
    assert "btnTrySep9" in html_content
    assert "btnTrySep18" in html_content
    assert "Cross-Encoder Joint Reranking" in html_content
    assert "https://www.linkedin.com/in/pruthvir173/" in html_content
    assert 'type="module" src="js/main.js"' in html_content


def test_frontend_api_origin_security(client):
    res_api = client.get("/js/api.js")
    assert res_api.status_code == 200
    js_content = res_api.text

    # Origin security and allowlist functions
    assert "isAllowedApiOrigin" in js_content
    assert "sanitizeApiUrl" in js_content
    assert "getAuthHeaders" in js_content
    assert "ALLOWED_API_HOSTS" in js_content
    assert "localhost" in js_content
    assert "127.0.0.1" in js_content

    # Ensure unverified external subdomains are not in trusted allowlist
    assert "chronexa-api.onrender.com" not in js_content
    assert "chronexa-api.fly.dev" not in js_content


def test_rate_limiter_exceeded_returns_429(client):
    reset_rate_limits()
    try:
        # Send 60 requests within limit
        for _ in range(60):
            res = client.get("/health")
            assert res.status_code == 200

        # 61st request in the same window must be rate limited
        res61 = client.get("/health")
        assert res61.status_code == 429
        body = res61.json()
        assert "rate limit exceeded" in body.get("error", "").lower()
    finally:
        reset_rate_limits()


def test_cors_origin_allowlist_headers(client):
    # Allowed origin: chronexa17.vercel.app
    res_allowed = client.get("/health", headers={"Origin": "https://chronexa17.vercel.app"})
    assert res_allowed.status_code == 200
    assert res_allowed.headers.get("access-control-allow-origin") == "https://chronexa17.vercel.app"

    # Unallowed random origin
    res_rejected = client.get("/health", headers={"Origin": "https://random-untrusted-origin.com"})
    assert res_rejected.status_code == 200
    assert res_rejected.headers.get("access-control-allow-origin") is None


def test_cors_preflight_put_and_delete_oauth_tokens(client):
    origin = "https://chronexa17.vercel.app"

    for method in ("PUT", "DELETE"):
        res = client.options(
            "/auth/me/oauth-tokens",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": method,
                "Access-Control-Request-Headers": "Authorization, Content-Type",
            },
        )
        assert res.status_code == 200
        assert res.headers.get("access-control-allow-origin") == origin
        assert res.headers.get("access-control-allow-credentials") == "true"
        allow_methods = [
            m.strip().upper()
            for m in res.headers.get("access-control-allow-methods", "").split(",")
        ]
        assert method in allow_methods

    # Untrusted origin preflight must not be granted CORS allow-origin
    res_bad = client.options(
        "/auth/me/oauth-tokens",
        headers={
            "Origin": "https://untrusted-site.example",
            "Access-Control-Request-Method": "PUT",
        },
    )
    assert res_bad.status_code == 400
    assert res_bad.headers.get("access-control-allow-origin") is None


def test_demo_mode_in_memory_proposals():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from src.db.models import Base, ActionProposal, AuditLog

    # Create isolated in-memory engine mimicking DEMO_MODE
    demo_engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=demo_engine)
    DemoSession = sessionmaker(bind=demo_engine)
    db = DemoSession()

    try:
        # Create action proposal in memory
        prop = ActionProposal(
            id="demo-prop-1",
            user_id="demo-user",
            command="Open Figma",
            as_of="2026-09-18T18:00:00-07:00",
            status="proposed",
            payload=[{"type": "app.open", "args": {"app": "Figma"}}],
        )
        db.add(prop)
        audit = AuditLog(
            user_id="demo-user",
            action="propose",
            resource_type="action_proposal",
            resource_id="demo-prop-1",
        )
        db.add(audit)
        db.commit()

        # Query back
        loaded = db.query(ActionProposal).filter(ActionProposal.id == "demo-prop-1").first()
        assert loaded is not None
        assert loaded.command == "Open Figma"
        assert loaded.status == "proposed"

        log = db.query(AuditLog).filter(AuditLog.resource_id == "demo-prop-1").first()
        assert log is not None
        assert log.action == "propose"
    finally:
        db.close()


def test_vector_store_health_reports_count(client):
    res = client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body.get("status") == "ok"
    assert body.get("corpus_size") == 1316
    assert isinstance(body.get("vector_store_count"), int)
    assert body.get("vector_store_count") >= 0
    assert body.get("database") == "connected"


def test_search_rerank_toggle(client, auth_headers):
    # Fast mode (rerank=False, default)
    res_fast = client.post(
        "/api/search",
        json={
            "query": "When is Route Planner v2 launching?",
            "as_of": "2026-09-18T18:00:00-07:00",
            "mode": "hybrid",
            "top_k": 3,
            "rerank": False,
        },
        headers=auth_headers,
    )
    assert res_fast.status_code == 200
    assert len(res_fast.json()["results"]) == 3

    # Opt-in deep rerank mode (rerank=True)
    res_deep = client.post(
        "/api/search",
        json={
            "query": "When is Route Planner v2 launching?",
            "as_of": "2026-09-18T18:00:00-07:00",
            "mode": "hybrid",
            "top_k": 3,
            "rerank": True,
        },
        headers=auth_headers,
    )
    assert res_deep.status_code == 200
    assert len(res_deep.json()["results"]) == 3


def test_health_cloud_environment_flag(client, monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    res = client.get("/health")
    assert res.status_code == 200
    data = res.json()
    assert data["loopback_only"] is False
    assert data["mode"] == "cloud_serverless"


def test_health_endpoint_disconnected_db(client, monkeypatch):
    from sqlalchemy.exc import OperationalError
    import src.db.session as db_session_mod

    class FailingSession:
        def __init__(self):
            self.closed = False

        def execute(self, *_args, **_kwargs):
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))

        def close(self):
            self.closed = True

    sessions = []

    def fake_session_local():
        sess = FailingSession()
        sessions.append(sess)
        return sess

    monkeypatch.setattr(db_session_mod, "SessionLocal", fake_session_local)

    for path in ("/health", "/api/health"):
        res = client.get(path)
        assert res.status_code == 503
        body = res.json()
        assert body["status"] == "degraded"
        assert body["database"] == "disconnected"
        assert "vector_store_count" in body
        assert "corpus_size" in body
        assert body["version"] == "2.0.0"

    assert len(sessions) == 2
    assert all(s.closed for s in sessions)


def test_database_auto_prune_capping(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from src.db.models import Base, ActionProposal, AuditLog, User
    from src.api.routes import _propose_action_impl
    from src.api.schemas import ActionProposeRequest
    from src.api.deps import EngineState
    from src.core.config import settings

    test_engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=test_engine)
    Session = sessionmaker(bind=test_engine)
    db = Session()

    try:
        user = User(
            id="prune-test-user", email="test@prune.local", role="operator", hashed_password="pw"
        )
        db.add(user)
        db.commit()

        # Seed 105 proposals
        import datetime

        base_time = datetime.datetime.now(datetime.timezone.utc)
        for i in range(105):
            p = ActionProposal(
                id=f"prop-{i:03d}",
                user_id=user.id,
                command=f"Open App {i}",
                as_of="2026-09-18T18:00:00-07:00",
                status="proposed",
                payload=[{"type": "app.open", "args": {"app": f"App{i}"}}],
                created_at=base_time + datetime.timedelta(seconds=i),
            )
            db.add(p)
            a = AuditLog(
                id=i + 1,
                user_id=user.id,
                action="propose",
                resource_type="action_proposal",
                resource_id=f"prop-{i:03d}",
                timestamp=base_time + datetime.timedelta(seconds=i),
            )
            db.add(a)
        db.commit()

        assert db.query(ActionProposal).count() == 105

        engine_state = EngineState.get_instance(pre_warm=False)
        req = ActionProposeRequest(command="Open Calendar", as_of="2026-09-18T18:00:00-07:00")

        # With DEMO_MODE=False and CHRONEXA_OFFLINE=False (and no VERCEL), production audit trail is NOT pruned
        monkeypatch.setattr(settings, "DEMO_MODE", False)
        monkeypatch.setattr(settings, "CHRONEXA_OFFLINE", False)
        monkeypatch.delenv("VERCEL", raising=False)
        _propose_action_impl(req, db, engine_state, user)
        assert db.query(ActionProposal).count() == 106

        # When DEMO_MODE=True (or CHRONEXA_OFFLINE=True), demo sandbox pruning caps records at <= 100
        monkeypatch.setattr(settings, "DEMO_MODE", True)
        _propose_action_impl(req, db, engine_state, user)
        assert db.query(ActionProposal).count() <= 100
    finally:
        db.close()
