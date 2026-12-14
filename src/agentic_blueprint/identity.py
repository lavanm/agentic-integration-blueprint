"""Workload identity: short-lived, audience-bound service tokens.

Every hop (agent to agent over A2A, agent to system over MCP) carries a token whose
``aud`` is the receiving service and whose ``scope`` lists only what that call needs.
The receiving service's guardrail policy checks both.

This development issuer signs with a shared HMAC secret so the blueprint runs anywhere.
In production, replace it with your identity provider's client-credentials flow (for
example Microsoft Entra ID workload identities) and switch the guardrail policies to
``openid_config_url``; see ``docs/security.md``.
"""

from __future__ import annotations

import threading
import time
import uuid

import jwt


class TokenIssuer:
    def __init__(self, secret: str, *, issuer: str, subject: str, ttl_seconds: int = 300) -> None:
        if len(secret) < 32:
            raise ValueError("signing secret must be at least 32 characters")
        self._secret = secret
        self._issuer = issuer
        self.subject = subject
        self._ttl = ttl_seconds
        self._cache: dict[tuple[str, tuple[str, ...]], tuple[str, float]] = {}
        self._lock = threading.Lock()

    def token(self, audience: str, scopes: list[str]) -> str:
        key = (audience, tuple(sorted(scopes)))
        now = time.time()
        with self._lock:
            cached = self._cache.get(key)
            if cached and cached[1] - now > 30:
                return cached[0]
            expires = now + self._ttl
            token = jwt.encode(
                {
                    "iss": self._issuer,
                    "sub": self.subject,
                    "aud": audience,
                    "scope": " ".join(sorted(scopes)),
                    "iat": int(now),
                    "exp": int(expires),
                    "jti": uuid.uuid4().hex,
                },
                self._secret,
                algorithm="HS256",
            )
            self._cache[key] = (token, expires)
            return token

    def headers(self, audience: str, scopes: list[str]) -> dict[str, str]:
        return {"authorization": f"Bearer {self.token(audience, scopes)}"}
