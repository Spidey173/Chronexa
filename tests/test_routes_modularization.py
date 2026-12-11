"""Regression tests for Phase 6: Modularized src/api/routes/ package."""

from fastapi.routing import APIRoute

from src.api.app import app


def _collect_api_routes(routes):
    registered = {}
    for route in routes:
        if isinstance(route, APIRoute):
            registered.setdefault(route.path, set()).update(route.methods or set())
        elif callable(getattr(route, "effective_route_contexts", None)):
            for ctx in route.effective_route_contexts():
                path = getattr(ctx, "path", None)
                methods = getattr(ctx, "methods", None) or set()
                if path:
                    registered.setdefault(path, set()).update(methods)
        elif hasattr(route, "routes"):
            for path, methods in _collect_api_routes(route.routes).items():
                registered.setdefault(path, set()).update(methods)
    return registered


def test_modular_routes_preserve_all_paths_and_methods():
    registered = _collect_api_routes(app.routes)

    expected = {
        "/health": {"GET"},
        "/api/health": {"GET"},
        "/query": {"GET", "POST"},
        "/api/search": {"GET", "POST"},
        "/actions/propose": {"POST"},
        "/api/action": {"POST"},
        "/actions/{proposal_id}/approve": {"POST"},
        "/actions/{proposal_id}/reject": {"POST"},
        "/actions/{proposal_id}": {"GET"},
        "/auth/register": {"POST"},
        "/auth/token": {"POST"},
        "/auth/refresh": {"POST"},
        "/auth/logout": {"POST"},
        "/auth/users/{user_id}/role": {"PATCH"},
        "/auth/me/oauth-tokens": {"PUT", "DELETE"},
    }

    for path, methods in expected.items():
        assert path in registered, f"Missing route path: {path}"
        assert methods.issubset(registered[path]), (
            f"Missing methods for {path}: expected {methods}, got {registered[path]}"
        )


def test_openapi_schema_preserves_route_tags():
    schema = app.openapi()
    paths = schema["paths"]

    assert "System" in paths["/health"]["get"]["tags"]
    assert "Retrieval" in paths["/query"]["post"]["tags"]
    assert "Retrieval" in paths["/query"]["get"]["tags"]
    assert "Actions" in paths["/actions/propose"]["post"]["tags"]
    assert "Actions" in paths["/actions/{proposal_id}/approve"]["post"]["tags"]
    assert "Actions" in paths["/actions/{proposal_id}/reject"]["post"]["tags"]
    assert "Actions" in paths["/actions/{proposal_id}"]["get"]["tags"]
    assert "Auth" in paths["/auth/register"]["post"]["tags"]
    assert "Auth" in paths["/auth/token"]["post"]["tags"]
    assert "Auth" in paths["/auth/refresh"]["post"]["tags"]
    assert "Auth" in paths["/auth/logout"]["post"]["tags"]
    assert "Auth" in paths["/auth/users/{user_id}/role"]["patch"]["tags"]
    assert "Auth" in paths["/auth/me/oauth-tokens"]["put"]["tags"]
    assert "Auth" in paths["/auth/me/oauth-tokens"]["delete"]["tags"]


def test_backward_compatible_imports_from_src_api_routes():
    from src.api.routes import (
        ALLOWED_OAUTH_TOKEN_KEYS,
        LoginRequest,
        LogoutRequest,
        LogoutResponse,
        OAuthTokensStatusResponse,
        OAuthTokensUpdateRequest,
        RefreshTokenRequest,
        RegisterRequest,
        RoleUpdateRequest,
        RoleUpdateResponse,
        TokenResponse,
        _propose_action_impl,
        _require_demo_or_401,
        execute_proposal_background,
        get_demo_user,
        router,
    )

    assert router is not None
    assert callable(execute_proposal_background)
    assert callable(_propose_action_impl)
    assert callable(_require_demo_or_401)
    assert callable(get_demo_user)
    assert "slack_token" in ALLOWED_OAUTH_TOKEN_KEYS
    assert all(
        cls is not None
        for cls in (
            LoginRequest,
            LogoutRequest,
            LogoutResponse,
            OAuthTokensStatusResponse,
            OAuthTokensUpdateRequest,
            RefreshTokenRequest,
            RegisterRequest,
            RoleUpdateRequest,
            RoleUpdateResponse,
            TokenResponse,
        )
    )
