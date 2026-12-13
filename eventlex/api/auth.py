"""Identity + RBAC for the eventlex REST API.

``EVENTLEX_AUTH_MODE`` selects one of three modes:

  none    Every request resolves to a synthetic admin, ``local-admin``. Because that grants
          mutation rights to anyone who can reach the socket, :func:`assert_safe_to_start` REFUSES
          TO START this mode unless the API is bound to a loopback address
          (``EVENTLEX_API_BIND``, default ``127.0.0.1``) — a security product must not expose
          admin mutations on ``0.0.0.0`` with no authentication. Intended for local development
          and the single-process demo only.
  apikey  ``Authorization: Bearer <key>``. Keys and their roles come from ``EVENTLEX_API_KEYS``,
          a comma-separated list of ``key:role:email`` triples
          (``key1:admin:alice@example.com,key2:analyst:bob@example.com``). Keys are compared in
          constant time.
  oidc    A generic RS256 JWT verified against ``EVENTLEX_OIDC_ISSUER``'s discovery document (or
          an explicit ``EVENTLEX_OIDC_JWKS_URL``), audience ``EVENTLEX_OIDC_AUDIENCE``. Role comes
          from the claim named by ``EVENTLEX_OIDC_ROLE_CLAIM`` (default ``roles``) — the highest
          of viewer/analyst/admin present, or ``EVENTLEX_OIDC_DEFAULT_ROLE`` (default ``viewer``)
          when none match. Email comes from the ``email`` or ``preferred_username`` claim. JWKS
          clients are cached per JWKS URL.

Every route depends on at least ``require_role("viewer")`` — there is no unauthenticated read in
this API. ``require_role(min_role)`` returns the resolved :class:`CurrentUser` so a route can stamp
who did a mutation.
"""

# ruff: noqa: B008 — Depends()/require_role() in argument defaults is FastAPI's dependency-
# injection idiom, not the mutable-default-argument bug B008 exists to catch.
from __future__ import annotations

import asyncio
import hmac
import os
from dataclasses import dataclass
from functools import lru_cache
from ipaddress import ip_address

import jwt
from fastapi import Depends, HTTPException, Request, status
from jwt import PyJWKClient

from eventlex.logging import get_logger

log = get_logger(__name__)

_ROLE_RANK = {"viewer": 0, "analyst": 1, "admin": 2}
ROLES: tuple[str, ...] = tuple(_ROLE_RANK)


@dataclass(frozen=True)
class CurrentUser:
    email: str
    role: str


_LOCAL_ADMIN = CurrentUser(email="local-admin", role="admin")


def auth_mode() -> str:
    return os.environ.get("EVENTLEX_AUTH_MODE", "none").strip().lower()


def is_loopback_bind(host: str) -> bool:
    """True for 127.0.0.1 / ::1 / 'localhost'; False for everything else, including empty/invalid."""
    host = (host or "").strip()
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def assert_safe_to_start(bind: str | None = None) -> None:
    """Raise when ``EVENTLEX_AUTH_MODE=none`` is about to serve on a non-loopback bind address.

    Called from :func:`eventlex.api.app.create_app` (and :mod:`eventlex.cli`) — before uvicorn
    ever accepts a socket.
    """
    if auth_mode() != "none":
        return
    effective_bind = bind if bind is not None else os.environ.get("EVENTLEX_API_BIND", "127.0.0.1")
    if not is_loopback_bind(effective_bind):
        raise RuntimeError(
            f"EVENTLEX_AUTH_MODE=none refuses to start bound to {effective_bind!r}: with no authentication "
            "every request is an admin. Bind to a loopback address (the default, 127.0.0.1) or "
            "set EVENTLEX_AUTH_MODE=apikey or oidc."
        )
    log.warning(
        "EVENTLEX_AUTH_MODE=none — every request is admin 'local-admin' (loopback bind only)",
        extra={"action": "auth_mode_none"},
    )


def _parse_api_keys() -> dict[str, CurrentUser]:
    raw = os.environ.get("EVENTLEX_API_KEYS", "")
    out: dict[str, CurrentUser] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split(":", 2)
        if len(parts) != 3:
            log.warning("malformed EVENTLEX_API_KEYS entry ignored (expected key:role:email)")
            continue
        key, role, email = (p.strip() for p in parts)
        if role not in _ROLE_RANK or not key or not email:
            log.warning("EVENTLEX_API_KEYS entry has an unknown role or empty field; ignored")
            continue
        out[key] = CurrentUser(email=email, role=role)
    return out


def _bearer_token(request: Request) -> str:
    header = request.headers.get("authorization") or ""
    if not header.lower().startswith("bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token")
    token = header[len("bearer ") :].strip()
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token")
    return token


def _apikey_user(request: Request) -> CurrentUser:
    token = _bearer_token(request)
    for key, user in _parse_api_keys().items():
        if hmac.compare_digest(key.encode(), token.encode()):
            return user
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid api key")


@lru_cache(maxsize=4)
def _jwks_client(jwks_url: str) -> PyJWKClient:
    return PyJWKClient(jwks_url)


@lru_cache(maxsize=4)
def _discover_jwks_url_from_issuer(issuer: str) -> str:
    import httpx

    resp = httpx.get(f"{issuer.rstrip('/')}/.well-known/openid-configuration", timeout=10.0)
    resp.raise_for_status()
    jwks_uri = resp.json().get("jwks_uri")
    if not jwks_uri:
        raise RuntimeError(f"OIDC discovery document at {issuer!r} has no jwks_uri")
    return jwks_uri


def _discover_jwks_url(issuer: str) -> str:
    explicit = os.environ.get("EVENTLEX_OIDC_JWKS_URL")
    if explicit:
        return explicit
    return _discover_jwks_url_from_issuer(issuer)


def _oidc_user(request: Request) -> CurrentUser:
    token = _bearer_token(request)
    issuer = os.environ.get("EVENTLEX_OIDC_ISSUER")
    if not issuer:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "EVENTLEX_OIDC_ISSUER is not set")
    audience = os.environ.get("EVENTLEX_OIDC_AUDIENCE")
    try:
        jwks_url = _discover_jwks_url(issuer)
        signing_key = _jwks_client(jwks_url).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=audience,
            issuer=issuer,
            options={"require": ["exp"]},
        )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — every verification failure is the same 401 to the caller
        log.warning("oidc token rejected", extra={"error": f"{type(e).__name__}: {e}"})
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid token") from e

    role_claim_name = os.environ.get("EVENTLEX_OIDC_ROLE_CLAIM", "roles")
    default_role = os.environ.get("EVENTLEX_OIDC_DEFAULT_ROLE", "viewer").strip().lower()
    if default_role not in _ROLE_RANK:
        default_role = "viewer"
    raw_roles = claims.get(role_claim_name) or []
    if isinstance(raw_roles, str):
        raw_roles = [raw_roles]
    present = {str(r).strip().lower() for r in raw_roles} & set(_ROLE_RANK)
    role = max(present, key=lambda r: _ROLE_RANK[r]) if present else default_role
    email = claims.get("email") or claims.get("preferred_username") or claims.get("sub") or "unknown"
    return CurrentUser(email=str(email), role=role)


async def get_current_user(request: Request) -> CurrentUser:
    mode = auth_mode()
    if mode == "none":
        return _LOCAL_ADMIN
    if mode == "apikey":
        return _apikey_user(request)
    if mode == "oidc":
        return await asyncio.to_thread(_oidc_user, request)
    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, f"unknown EVENTLEX_AUTH_MODE {mode!r}")


def require_role(min_role: str):
    """Route dependency: resolve the caller and enforce a role floor. Returns the CurrentUser so
    handlers can stamp who performed a mutation."""
    if min_role not in _ROLE_RANK:
        raise ValueError(f"unknown role {min_role!r}; expected one of {ROLES}")
    min_rank = _ROLE_RANK[min_role]

    async def _dep(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if _ROLE_RANK.get(user.role, -1) < min_rank:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"requires {min_role} role")
        return user

    return _dep
