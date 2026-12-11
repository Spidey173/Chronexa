"""Tests for Phase 3: DB transaction hygiene, async-safe rate limiter, and trusted-proxy IP handling."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest
from starlette.requests import Request

from src.api.rate_limit import (
    SlidingWindowRateLimiter,
    extract_client_ip,
    parse_trusted_proxies,
)
from src.db.session import get_db


def _make_request(peer_host: str, xff: str | None = None) -> Request:
    headers = []
    if xff is not None:
        headers.append((b"x-forwarded-for", xff.encode("latin-1")))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/health",
        "headers": headers,
        "client": (peer_host, 54321),
    }
    return Request(scope)


# ---------------------------------------------------------------------------
# Database Session & Transaction Cleanup Tests
# ---------------------------------------------------------------------------


def test_get_db_rolls_back_and_closes_on_exception():
    mock_session = MagicMock()
    with patch("src.db.session.SessionLocal", return_value=mock_session):
        gen = get_db()
        db = next(gen)
        assert db is mock_session
        with pytest.raises(RuntimeError, match="boom"):
            gen.throw(RuntimeError("boom"))

    mock_session.rollback.assert_called_once()
    mock_session.close.assert_called_once()


def test_get_db_closes_without_rollback_on_normal_exit():
    mock_session = MagicMock()
    with patch("src.db.session.SessionLocal", return_value=mock_session):
        gen = get_db()
        db = next(gen)
        assert db is mock_session
        with pytest.raises(StopIteration):
            next(gen)

    mock_session.rollback.assert_not_called()
    mock_session.close.assert_called_once()


# ---------------------------------------------------------------------------
# Sliding Window Rate Limiter Tests (Concurrency, Expiration, Bounded Memory)
# ---------------------------------------------------------------------------


def test_rate_limiter_sliding_window_expiration():
    limiter = SlidingWindowRateLimiter(max_requests=3, window_sec=10.0, max_tracked_ips=100)
    assert limiter.check_memory("198.51.100.1", now=100.0) is False
    assert limiter.check_memory("198.51.100.1", now=101.0) is False
    assert limiter.check_memory("198.51.100.1", now=102.0) is False
    # 4th request within window is rejected
    assert limiter.check_memory("198.51.100.1", now=103.0) is True
    # Once t=100.0 expires (> 110.0), a new request is allowed
    assert limiter.check_memory("198.51.100.1", now=110.1) is False


def test_rate_limiter_bounded_ip_tracking_prevents_memory_exhaustion():
    limiter = SlidingWindowRateLimiter(max_requests=5, window_sec=60.0, max_tracked_ips=50)
    for i in range(250):
        limiter.check_memory(f"203.0.113.{i % 256}", now=1000.0 + i * 0.01)
    assert limiter.tracked_ip_count() <= 50


def test_rate_limiter_thread_safe_under_concurrent_requests():
    limiter = SlidingWindowRateLimiter(max_requests=10, window_sec=60.0, max_tracked_ips=100)

    def _hit(_):
        return limiter.check_memory("198.51.100.42", now=500.0)

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(_hit, range(40)))

    allowed = results.count(False)
    blocked = results.count(True)
    assert allowed == 10
    assert blocked == 30


def test_rate_limiter_async_concurrent_and_offloads_db_check():
    limiter = SlidingWindowRateLimiter(max_requests=5, window_sec=60.0, max_tracked_ips=100)
    main_thread_id = threading.get_ident()
    db_thread_ids: list[int] = []

    def fake_db_sync(client_ip: str, now: float):
        db_thread_ids.append(threading.get_ident())
        return False

    async def _run():
        with (
            patch.object(limiter, "_should_use_db_tier", return_value=True),
            patch.object(limiter, "_check_db_sync", side_effect=fake_db_sync),
        ):
            results = await asyncio.gather(
                *[limiter.is_rate_limited_async("198.51.100.99", check_db=True) for _ in range(10)]
            )
            return results

    results = asyncio.run(_run())
    assert results.count(False) == 5
    assert results.count(True) == 5
    # DB checks must run in worker threads, never on the ASGI event-loop thread
    assert len(db_thread_ids) == 5
    assert all(tid != main_thread_id for tid in db_thread_ids)


def test_rate_limiter_db_failure_fails_open_to_tier1():
    limiter = SlidingWindowRateLimiter(max_requests=2, window_sec=60.0, max_tracked_ips=100)

    async def _run():
        with (
            patch.object(limiter, "_should_use_db_tier", return_value=True),
            patch("src.db.session.SessionLocal", side_effect=RuntimeError("DB down")),
        ):
            r1 = await limiter.is_rate_limited_async("198.51.100.77", check_db=True)
            r2 = await limiter.is_rate_limited_async("198.51.100.77", check_db=True)
            r3 = await limiter.is_rate_limited_async("198.51.100.77", check_db=True)
            return r1, r2, r3

    r1, r2, r3 = asyncio.run(_run())
    assert (r1, r2, r3) == (False, False, True)


# ---------------------------------------------------------------------------
# Trusted Reverse-Proxy IP Extraction Tests
# ---------------------------------------------------------------------------


def test_extract_client_ip_direct_request_ignores_spoofed_xff():
    # No trusted proxies configured -> X-Forwarded-For must NEVER be trusted
    req = _make_request(peer_host="203.0.113.5", xff="198.51.100.1")
    assert extract_client_ip(req, trusted_proxies=()) == "203.0.113.5"


def test_extract_client_ip_untrusted_peer_ignores_spoofed_xff():
    trusted = parse_trusted_proxies("10.0.0.0/8,127.0.0.1")
    req = _make_request(peer_host="203.0.113.5", xff="198.51.100.1")
    assert extract_client_ip(req, trusted_proxies=trusted) == "203.0.113.5"


def test_extract_client_ip_single_trusted_proxy():
    trusted = parse_trusted_proxies("10.0.0.0/8,127.0.0.1")
    req = _make_request(peer_host="10.0.0.12", xff="198.51.100.25")
    assert extract_client_ip(req, trusted_proxies=trusted) == "198.51.100.25"


def test_extract_client_ip_multi_hop_trusted_proxies():
    trusted = parse_trusted_proxies("10.0.0.0/8,172.16.0.0/12")
    # Client -> 10.1.2.3 (edge proxy) -> 172.16.0.5 (internal LB) -> app
    req = _make_request(peer_host="172.16.0.5", xff="198.51.100.25, 10.1.2.3")
    assert extract_client_ip(req, trusted_proxies=trusted) == "198.51.100.25"


def test_extract_client_ip_spoofed_left_hop_behind_trusted_proxy():
    trusted = parse_trusted_proxies("10.0.0.0/8")
    # Attacker sends X-Forwarded-For: 1.2.3.4; trusted proxy appends real IP 198.51.100.90
    req = _make_request(peer_host="10.0.0.1", xff="1.2.3.4, 198.51.100.90")
    assert extract_client_ip(req, trusted_proxies=trusted) == "198.51.100.90"


def test_extract_client_ip_malformed_xff_falls_back_to_peer():
    trusted = parse_trusted_proxies("10.0.0.0/8")
    req = _make_request(peer_host="10.0.0.1", xff="not-an-ip, 198.51.100.90")
    assert extract_client_ip(req, trusted_proxies=trusted) == "10.0.0.1"


def test_distinct_clients_behind_trusted_proxy_have_isolated_rate_limits(monkeypatch):
    import httpx
    from src.api.app import app, rate_limiter, reset_rate_limits

    reset_rate_limits()
    monkeypatch.setattr("src.api.rate_limit.settings.TRUSTED_PROXIES", "10.0.0.0/8")

    async def _run():
        transport = httpx.ASGITransport(app=app, client=("10.0.0.5", 54321))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            with patch.object(rate_limiter, "max_requests", 2):
                r1 = await ac.get("/health", headers={"X-Forwarded-For": "198.51.100.1"})
                r2 = await ac.get("/health", headers={"X-Forwarded-For": "198.51.100.1"})
                r3 = await ac.get("/health", headers={"X-Forwarded-For": "198.51.100.1"})
                r_b = await ac.get("/health", headers={"X-Forwarded-For": "198.51.100.2"})
                return r1.status_code, r2.status_code, r3.status_code, r_b.status_code

    s1, s2, s3, s_b = asyncio.run(_run())
    assert (s1, s2, s3, s_b) == (200, 200, 429, 200)
    reset_rate_limits()


def test_postgresql_rate_limiter_advisory_lock_concurrent_enforcement():
    import os
    import time
    import uuid

    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url.startswith("postgresql"):
        pytest.skip("Requires live PostgreSQL DATABASE_URL")

    limiter = SlidingWindowRateLimiter(max_requests=5, window_sec=60.0)
    unique_ip = f"198.51.100.{int(uuid.uuid4().hex[:2], 16) % 250 + 1}"
    now = time.time()

    def _hit(_idx: int):
        return limiter._check_db_sync(unique_ip, now)

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(_hit, range(12)))

    assert results.count(False) == 5
    assert results.count(True) == 7
