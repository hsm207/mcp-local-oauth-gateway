"""Framework-independent domain policies for the Local-to-Remote MCP OAuth Gateway.

Clean Architecture dependency rule: this module imports only the Python standard
library. Framework adapters (FastMCP, Starlette, cryptography, Pillow) live at
the edges and delegate authorization and DCR decisions here.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

IDENTITY_CLAIM_KEYS = ("login", "sub", "email", "preferred_username", "username")


@dataclass(frozen=True, slots=True)
class OwnerPolicy:
    """Single-owner authorization policy (ADR-02, spec Section 4).

    Denies by default when no owners are configured (fail-closed).
    """

    allowed_owners: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        normalized = tuple(dict.fromkeys(o.strip().lower() for o in self.allowed_owners if o and o.strip()))
        object.__setattr__(self, "allowed_owners", normalized)

    @classmethod
    def from_iterable(cls, owners: Iterable[str]) -> OwnerPolicy:
        return cls(allowed_owners=tuple(owners))

    def extract_candidates(self, claims: Mapping[str, Any]) -> set[str]:
        return {
            str(claims[key]).strip().lower()
            for key in IDENTITY_CLAIM_KEYS
            if key in claims and claims[key] is not None and str(claims[key]).strip()
        }

    def is_allowed(self, claims: Mapping[str, Any]) -> bool:
        """Return True iff the identity claims match one of the configured owners."""
        if not self.allowed_owners:
            return False
        return bool(self.extract_candidates(claims) & set(self.allowed_owners))


@dataclass(frozen=True, slots=True)
class RedirectUriRule:
    """Exact scheme/host redirect URI rule with optional explicit port range."""

    scheme: str
    host: str
    min_port: int | None = None
    max_port: int | None = None

    def __post_init__(self) -> None:
        scheme = self.scheme.strip().lower()
        host = self.host.strip().lower()
        if not scheme or not host:
            raise ValueError("RedirectUriRule requires non-empty scheme and host.")
        if (self.min_port is None) != (self.max_port is None):
            raise ValueError("min_port and max_port must either both be set or both be None.")
        if self.min_port is not None and self.max_port is not None:
            if self.min_port < 1 or self.max_port > 65535 or self.min_port > self.max_port:
                raise ValueError(f"Invalid port range: {self.min_port}-{self.max_port}.")
        object.__setattr__(self, "scheme", scheme)
        object.__setattr__(self, "host", host)

    def matches(self, uri: str) -> bool:
        """Return True iff uri strictly matches scheme, host, and port constraints."""
        candidate = uri.strip()
        if not candidate:
            return False
        try:
            parsed = urlsplit(candidate)
            port = parsed.port
        except ValueError:
            return False

        # Reject userinfo tricks (e.g. http://localhost:8080@evil.com/callback).
        if parsed.username is not None or parsed.password is not None:
            return False
        if parsed.scheme.lower() != self.scheme:
            return False
        hostname = (parsed.hostname or "").lower()
        if hostname != self.host:
            return False

        if self.min_port is not None and self.max_port is not None:
            return port is not None and self.min_port <= port <= self.max_port
        return port is None


@dataclass(frozen=True, slots=True)
class DcrPolicy:
    """Dynamic Client Registration allowlist and LRU eviction policy (ADR-03)."""

    allowed_rules: tuple[RedirectUriRule, ...]
    max_clients: int = 20

    def is_redirect_uri_allowed(self, uri: str) -> bool:
        """Return True iff uri strictly matches at least one configured rule."""
        return any(rule.matches(uri) for rule in self.allowed_rules)

    def record_client(self, current_order: Sequence[str], client_id: str) -> tuple[list[str], list[str]]:
        """Insert or promote client_id and return (new_order, evicted_ids)."""
        order = [cid for cid in current_order if cid != client_id]
        order.append(client_id)
        evicted: list[str] = []
        while len(order) > self.max_clients:
            evicted.append(order.pop(0))
        return order, evicted

    def touch_client(self, current_order: Sequence[str], client_id: str) -> list[str]:
        """Move an existing client_id to the most-recently-used position."""
        if client_id not in current_order:
            return list(current_order)
        return [cid for cid in current_order if cid != client_id] + [client_id]


@dataclass(frozen=True, slots=True)
class RateLimitPolicy:
    """Sliding-window per-IP rate limit with exponential backoff (spec Section 7)."""

    max_requests: int = 10
    window_seconds: float = 60.0
    base_backoff_seconds: float = 1.0
    max_backoff_seconds: float = 60.0


class RateLimiter:
    """Pure in-memory per-IP rate limiter enforcing RateLimitPolicy."""

    def __init__(
        self,
        policy: RateLimitPolicy | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.policy = policy if policy is not None else RateLimitPolicy()
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._violations: dict[str, int] = {}

    def check(self, client_ip: str) -> float | None:
        """Record an attempt for client_ip; return Retry-After seconds when blocked."""
        now = self._clock()
        cutoff = now - self.policy.window_seconds
        window = self._hits.setdefault(client_ip, deque())
        while window and window[0] <= cutoff:
            window.popleft()

        if len(window) >= self.policy.max_requests:
            violations = self._violations.get(client_ip, 0) + 1
            self._violations[client_ip] = violations
            delay = self.policy.base_backoff_seconds * (2 ** (violations - 1))
            return min(delay, self.policy.max_backoff_seconds)

        window.append(now)
        self._violations.pop(client_ip, None)
        return None
