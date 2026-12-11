"""Thread-safe, bounded sliding-window rate limiter and trusted reverse-proxy IP extraction.

Design notes:
- Tier 1: Bounded, thread-safe in-memory sliding window (OrderedDict + deque) with LRU/expired-key
  eviction so memory usage remains O(max_tracked_ips) even under IP-spoofing floods.
- Tier 2 (optional): PostgreSQL persistent rate-limit check offloaded via `anyio.to_thread.run_sync`
  so synchronous SQLAlchemy/psycopg2 work never blocks the ASGI event loop. Fails open to Tier 1
  if the database is unreachable, and throttles old-row pruning to once per prune interval instead
  of issuing DELETE queries probabilistically on every request.
- Reverse-proxy IP handling: Never trusts client-supplied `X-Forwarded-For` unless the immediate
  TCP peer (`request.client.host`) belongs to `TRUSTED_PROXIES`. When trusted, walks the forwarded
  chain right-to-left and returns the first untrusted IP.
"""

from collections import OrderedDict, deque
import ipaddress
import logging
import threading
import time
from typing import Deque, Optional, Sequence, Tuple, Union

import anyio
from fastapi import Request
from sqlalchemy import text

from src.core.config import settings

logger = logging.getLogger(__name__)

IPNetwork = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]
IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]


def parse_trusted_proxies(raw: Optional[str]) -> Tuple[IPNetwork, ...]:
    """Parse comma-separated IP addresses or CIDRs into strict network objects."""
    if not raw or not raw.strip():
        return ()
    networks = []
    for entry in raw.split(","):
        token = entry.strip()
        if not token:
            continue
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid TRUSTED_PROXIES entry: %r", token)
    return tuple(networks)


def _parse_ip(value: str) -> Optional[IPAddress]:
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _is_trusted_ip(ip_obj: IPAddress, trusted_networks: Sequence[IPNetwork]) -> bool:
    return any(ip_obj in net for net in trusted_networks)


def extract_client_ip(
    request: Request,
    trusted_proxies: Optional[Sequence[IPNetwork]] = None,
) -> str:
    """Resolve the true client IP address safely behind optional trusted reverse proxies.

    - If `trusted_proxies` is empty or the direct peer is not trusted, `X-Forwarded-For`
      is ignored completely (preventing header spoofing).
    - If the direct peer IS trusted, parses `X-Forwarded-For` right-to-left and returns
      the first IP not in `trusted_proxies`.
    """
    peer_host = request.client.host if request.client and request.client.host else "127.0.0.1"
    networks = (
        trusted_proxies
        if trusted_proxies is not None
        else parse_trusted_proxies(settings.TRUSTED_PROXIES)
    )
    if not networks:
        return peer_host

    peer_ip = _parse_ip(peer_host)
    if peer_ip is None or not _is_trusted_ip(peer_ip, networks):
        return peer_host

    xff = request.headers.get("x-forwarded-for")
    if not xff:
        return peer_host

    # Walk X-Forwarded-For right-to-left (closest trusted proxy first)
    raw_hops = [h.strip() for h in xff.split(",") if h.strip()]
    if not raw_hops:
        return peer_host

    parsed_hops: list[IPAddress] = []
    for hop in raw_hops:
        ip_obj = _parse_ip(hop)
        if ip_obj is None:
            # Malformed chain: fail safe to direct peer
            return peer_host
        parsed_hops.append(ip_obj)

    for ip_obj in reversed(parsed_hops):
        if not _is_trusted_ip(ip_obj, networks):
            return str(ip_obj)

    # All hops in X-Forwarded-For were themselves trusted proxies; use leftmost hop
    return str(parsed_hops[0])


class SlidingWindowRateLimiter:
    """Thread-safe bounded in-memory sliding-window rate limiter with optional offloaded DB tier."""

    def __init__(
        self,
        max_requests: Optional[int] = None,
        window_sec: float = 60.0,
        max_tracked_ips: Optional[int] = None,
        prune_interval_sec: Optional[float] = None,
    ):
        self.max_requests = (
            max_requests
            if max_requests is not None
            else getattr(settings, "RATE_LIMIT_PER_MINUTE", 60)
        )
        self.window_sec = window_sec
        self.max_tracked_ips = (
            max_tracked_ips
            if max_tracked_ips is not None
            else getattr(settings, "RATE_LIMIT_MAX_TRACKED_IPS", 10000)
        )
        self.prune_interval_sec = (
            prune_interval_sec
            if prune_interval_sec is not None
            else getattr(settings, "RATE_LIMIT_PRUNE_INTERVAL_SEC", 60.0)
        )
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, Deque[float]] = OrderedDict()
        self._last_db_prune_monotonic: float = 0.0
        self._db_prune_lock = threading.Lock()

    def _evict_expired_and_enforce_cap_locked(self, cutoff: float) -> None:
        """Evict expired IP buckets and enforce max_tracked_ips cap (caller holds self._lock)."""
        if len(self._buckets) < self.max_tracked_ips:
            return
        # First pass: drop buckets whose newest timestamp has expired
        expired_keys = [ip for ip, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
        for key in expired_keys:
            self._buckets.pop(key, None)
        # Second pass: evict least-recently-used keys if still at/over capacity
        while len(self._buckets) >= self.max_tracked_ips:
            self._buckets.popitem(last=False)

    def check_memory(self, client_ip: str, now: Optional[float] = None) -> bool:
        """Check and record a request in the bounded in-memory sliding window.

        Returns True if the request is rate-limited (rejected), False if allowed.
        """
        ts = now if now is not None else time.time()
        cutoff = ts - self.window_sec

        with self._lock:
            dq = self._buckets.get(client_ip)
            if dq is not None:
                while dq and dq[0] <= cutoff:
                    dq.popleft()
                if len(dq) >= self.max_requests:
                    self._buckets.move_to_end(client_ip)
                    return True
                dq.append(ts)
                self._buckets.move_to_end(client_ip)
                return False

            self._evict_expired_and_enforce_cap_locked(cutoff)
            self._buckets[client_ip] = deque([ts])
            return False

    def _should_use_db_tier(self, check_db: bool) -> bool:
        return bool(
            check_db
            and getattr(settings, "DATABASE_URL", None)
            and "postgresql" in settings.DATABASE_URL
            and not getattr(settings, "DEMO_MODE", False)
        )

    def _check_db_sync(self, client_ip: str, now: float) -> Optional[bool]:
        """Synchronous PostgreSQL sliding-window check meant to run in a worker thread.

        Returns True if rate-limited, False if allowed, or None if DB check failed (fail-open).
        """
        cutoff = now - self.window_sec
        try:
            from src.db.models import RateLimitRecord
            from src.db.session import SessionLocal

            db = SessionLocal()
            try:
                # Serialize per-IP COUNT+INSERT across PostgreSQL workers to prevent TOCTOU races
                if db.bind is not None and db.bind.dialect.name == "postgresql":
                    db.execute(
                        text("SELECT pg_advisory_xact_lock(hashtext(:client_ip))"),
                        {"client_ip": client_ip},
                    )

                db_count = (
                    db.query(RateLimitRecord)
                    .filter(
                        RateLimitRecord.client_ip == client_ip,
                        RateLimitRecord.timestamp > cutoff,
                    )
                    .count()
                )
                if db_count >= self.max_requests:
                    return True

                db.add(RateLimitRecord(client_ip=client_ip, timestamp=now))

                # Throttled pruning: at most once per prune_interval_sec per process
                mono_now = time.monotonic()
                should_prune = False
                with self._db_prune_lock:
                    if mono_now - self._last_db_prune_monotonic >= self.prune_interval_sec:
                        self._last_db_prune_monotonic = mono_now
                        should_prune = True
                if should_prune:
                    db.query(RateLimitRecord).filter(
                        RateLimitRecord.timestamp < cutoff - self.window_sec
                    ).delete(synchronize_session=False)

                db.commit()
                return False
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()
        except Exception:
            logger.warning(
                "Persistent rate-limit DB check failed for client %s; failing open to in-memory limiter.",
                client_ip,
                exc_info=True,
            )
            return None

    async def is_rate_limited_async(self, client_ip: str, check_db: bool = True) -> bool:
        """Async-safe rate-limit check that never blocks the ASGI event loop."""
        now = time.time()
        # Tier 1: Fast O(1) in-memory check
        if self.check_memory(client_ip, now=now):
            return True

        # Tier 2: Optional PostgreSQL persistent check offloaded to worker threadpool
        if self._should_use_db_tier(check_db):
            db_limited = await anyio.to_thread.run_sync(self._check_db_sync, client_ip, now)
            if db_limited is True:
                return True

        return False

    def tracked_ip_count(self) -> int:
        with self._lock:
            return len(self._buckets)

    def reset(self) -> None:
        """Reset both in-memory and (when configured) persistent PostgreSQL rate-limit state."""
        with self._lock:
            self._buckets.clear()
        with self._db_prune_lock:
            self._last_db_prune_monotonic = 0.0

        if self._should_use_db_tier(check_db=True):
            try:
                from src.db.models import RateLimitRecord
                from src.db.session import SessionLocal

                db = SessionLocal()
                try:
                    db.query(RateLimitRecord).delete()
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
                finally:
                    db.close()
            except Exception:
                logger.warning(
                    "Failed to reset persistent rate-limit records in database.",
                    exc_info=True,
                )
