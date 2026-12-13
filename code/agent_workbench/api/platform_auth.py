"""Server-selected roles and tenants, JWT sessions and bounded anonymous access."""
import base64
from dataclasses import asdict, dataclass, field
import getpass
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Literal

import jwt
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from platform_cache import BackendUnavailable, backend, cache_key
import security_state

router = APIRouter(prefix="/api")
_dev_signing_key = secrets.token_bytes(48)
_hash_slots = threading.BoundedSemaphore(2)
_name = re.compile(r"[a-zA-Z0-9_.@-]{1,80}\Z")


@dataclass(frozen=True)
class Principal:
    username: str
    tenant: str
    role: Literal["admin", "user", "guest"]


PUBLIC_GUEST = Principal("interviewer", "interview", "guest")


@dataclass(frozen=True)
class Account:
    user: Principal
    record: bytes = field(repr=False)
    token_version: int = 0


def principal(request: Request) -> Principal:
    return request.state.principal


def _key():
    secret = os.getenv("WORKBENCH_JWT_SECRET", "").encode()
    if len(secret) >= 32:
        return secret
    if secret or os.getenv("WORKBENCH_PRODUCTION") == "1":
        raise BackendUnavailable("JWT signing configuration unavailable")
    return _dev_signing_key


def _derive(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=32768, r=8, p=1, maxmem=64 * 1024**2)


def password_hash(password):
    salt = secrets.token_bytes(16)
    return "scrypt$" + base64.urlsafe_b64encode(salt + _derive(password, salt)).decode()


def _account_rows():
    path = os.getenv("WORKBENCH_ACCOUNTS_FILE")
    if not path:
        return {}
    try:
        rows = {}
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if not isinstance(raw, list):
            raise ValueError("invalid account configuration")
        for row in raw:
            name, tenant, role = row["username"], row["tenant"], row["role"]
            if (not _name.fullmatch(name) or not _name.fullmatch(tenant) or name == PUBLIC_GUEST.username
                    or role not in {"admin", "user"} or name in rows or tenant == PUBLIC_GUEST.tenant):
                raise ValueError("invalid account configuration")
            scheme, encoded = row["password_hash"].split("$", 1)
            record = base64.b64decode(encoded, altchars=b"-_", validate=True)
            if scheme != "scrypt" or len(record) != 80:
                raise ValueError("invalid password record")
            version = row.get("token_version", 0)
            if type(version) is not int or not 0 <= version <= 2**31 - 1:
                raise ValueError("invalid token version")
            rows[name] = Account(Principal(name, tenant, role), record, version)
        return rows
    except (OSError, TypeError, ValueError, KeyError, AttributeError) as exc:
        raise BackendUnavailable("account configuration unavailable") from exc


def _issue(user, *, token_version=0, session_version=None):
    now = int(time.time())
    ttl = 900 if user.role == "guest" else 3600
    payload = {"sub": user.username, "tenant": user.tenant, "role": user.role, "iat": now,
               "exp": now + ttl, "iss": "agent-workbench", "aud": "workbench-api"}
    if user != PUBLIC_GUEST:
        payload.update(token_version=token_version, session_version=session_version)
    return {"access_token": jwt.encode(payload, _key(), algorithm="HS256"), "token_type": "bearer",
            "expires_in": ttl, "user": asdict(user)}


def _session(request):
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if not token or scheme.lower() != "bearer":
        request.state.auth_failure = "missing_token"
        raise HTTPException(401)
    try:
        body = jwt.decode(token, _key(), algorithms=["HS256"], issuer="agent-workbench",
                          audience="workbench-api", options={"require": ["sub", "role", "tenant", "iat", "exp"]})
        user = Principal(body["sub"], body["tenant"], body["role"])
        if not (_name.fullmatch(user.username) and _name.fullmatch(user.tenant)):
            raise ValueError("invalid principal")
    except jwt.ExpiredSignatureError:
        request.state.auth_failure = "expired_token"
        raise HTTPException(401) from None
    except (jwt.InvalidTokenError, TypeError, ValueError):
        request.state.auth_failure = "invalid_token"
        raise HTTPException(401) from None
    if user == PUBLIC_GUEST:
        return user
    request.state.audit_user = user
    accounts, versions = security_state.accounts_with_versions(_account_rows, _key())
    configured = accounts.get(user.username)
    if not configured or configured.user != user:
        request.state.auth_failure = "account_changed"
        raise HTTPException(401)
    if (type(body.get("token_version")) is not int or body["token_version"] != configured.token_version
            or body.get("session_version") != versions[user.username]):
        request.state.auth_failure = "token_revoked"
        raise HTTPException(401)
    return user


def limit(category, identity, maximum, ttl):
    if backend().count(cache_key(category, identity), ttl) > maximum:
        raise HTTPException(429, headers={"Retry-After": str(ttl)})


def _ip(request):
    return request.client.host if request.client else "unknown"


def error(status, headers=None):
    messages = {401: ("AUTH_REQUIRED", "登录信息无效或已过期，请重新登录。"),
                403: ("FORBIDDEN", "当前账号没有执行此操作的权限。"),
                429: ("QUOTA_EXCEEDED", "请求次数已达上限，请稍后再试。"),
                503: ("PLATFORM_UNAVAILABLE", "认证、限流或状态服务暂时不可用。")}
    code, message = messages[status]
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)


def _authorize(request, path):
    user = _session(request)
    request.state.principal = request.state.user = user
    if user.role == "guest":
        reads = {"/api/auth/me", "/api/knowledge/status", "/api/rag/sample",
                 "/api/incidents/presets", "/api/observability/public-summary", "/api/media", "/api/memory"}
        guest_read = request.method == "GET" and (
            path in reads or path.startswith("/api/knowledge/source/")
            or re.fullmatch(r"/api/media/[0-9a-f]{32}/content", path)
        )
        guest_query = request.method == "POST" and path == "/api/knowledge/stream"
        if not (guest_read or guest_query):
            raise HTTPException(403)
        if guest_query:
            # Every new guest token shares one identity and a daily hard ceiling.
            limit("guest-day", PUBLIC_GUEST.tenant, 10, 86400)
    if path.startswith("/api/admin/") and user.role != "admin":
        raise HTTPException(403)
    metered = (path.endswith("/stream") or path in {"/api/knowledge/debug", "/api/knowledge/sync"}
               or path.startswith(("/api/practice/", "/api/incidents/", "/api/media", "/api/imports",
                                   "/api/rag/documents")))
    if request.method == "POST" and metered:
        limit("work-user", [user.tenant, user.username], 20, 60)
        limit("work-ip", _ip(request), 60, 60)


def _client_tag(request):
    try:
        return hmac.digest(_key(), b"audit-client\0" + _ip(request).encode(), "sha256").hex()[:16]
    except BackendUnavailable:
        return None


def _audit(request, path, status):
    user = getattr(request.state, "principal", None) or getattr(request.state, "audit_user", None)
    login = path in {"/api/auth/login", "/api/auth/guest"}
    if login:
        event = "guest_login" if path == "/api/auth/guest" else "login"
    else:
        event = {401: "session_rejected", 403: "permission_denied", 429: "rate_limited",
                 503: "authentication_unavailable"}[status]
    reason = getattr(request.state, "auth_failure", None)
    if status == 403:
        reason = "admin_required" if path.startswith("/api/admin/") else "forbidden_operation"
    if status == 429:
        reason = "quota_exceeded"
    security_state.record(user.tenant if user else None, event, status, reason=reason,
                          actor=user.username if user and not (login and status != 200) else None,
                          target=user.username if login and user else None, client_tag=_client_tag(request))


async def authenticate(request, call_next):
    path = request.url.path.rstrip("/")
    login = path in {"/api/auth/login", "/api/auth/guest"}
    if not path.startswith("/api/") or path in {"/api/health", "/api/health/live", "/api/health/ready"}:
        return await call_next(request)
    try:
        if not login:
            await run_in_threadpool(_authorize, request, path)
        response = await call_next(request)
    except HTTPException as exc:
        if exc.status_code not in {401, 403, 429, 503}:
            raise
        response = error(exc.status_code, exc.headers)
    except BackendUnavailable:
        response = error(503)
    if login or response.status_code in (401, 403, 429) or (
            response.status_code == 503 and not hasattr(request.state, "principal")):
        try:
            await run_in_threadpool(_audit, request, path, response.status_code)
        except BackendUnavailable:
            logging.getLogger("workbench").warning("security audit unavailable")
            if response.status_code == 200:
                return error(503)
    return response


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)


@router.post("/auth/login")
def login(body: Login, request: Request):
    limit("login-ip", _ip(request), 12, 60)
    limit("login-global", "all", 100, 60)
    accounts, versions = security_state.accounts_with_versions(_account_rows, _key())
    row = accounts.get(body.username)
    request.state.audit_user = row.user if row else None
    record = row.record if row else bytes(80)
    if not _hash_slots.acquire(blocking=False):
        return error(429, {"Retry-After": "2"})
    try:
        matched = hmac.compare_digest(record[16:], _derive(body.password, record[:16]))
    finally:
        _hash_slots.release()
    if not row or not matched:
        request.state.auth_failure = "invalid_credentials"
        return error(401)
    return _issue(row.user, token_version=row.token_version, session_version=versions[body.username])


@router.post("/auth/guest")
def guest(request: Request):
    request.state.audit_user = PUBLIC_GUEST
    limit("guest-login", _ip(request), 15, 60)
    return _issue(PUBLIC_GUEST)


@router.get("/auth/me")
def me(request: Request):
    return {"user": asdict(principal(request))}


@router.get("/admin/security/audit")
def audit_events(request: Request, limit: int = Query(50, ge=1, le=100),
                 before: int = Query(2**63 - 1, ge=1, le=2**63 - 1)):
    return {"items": security_state.events(principal(request).tenant, limit, before)}


@router.post("/admin/security/revoke/{username}")
def revoke_sessions(username: str, request: Request):
    if not _name.fullmatch(username) or not security_state.revoke(principal(request), username, _client_tag(request)):
        raise HTTPException(404, "未找到这个账号。")
    return {"revoked": True}


if __name__ == "__main__":
    import sys
    if sys.argv[1:] != ["hash"]:
        raise SystemExit("usage: python platform_auth.py hash")
    password = getpass.getpass("Password: ")
    if len(password) < 12:
        raise SystemExit("Use at least 12 characters.")
    print(password_hash(password))
