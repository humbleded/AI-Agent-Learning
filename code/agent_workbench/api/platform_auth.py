"""Server-selected roles and tenants, JWT sessions and bounded anonymous access."""
import base64
from dataclasses import asdict, dataclass
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Literal

import jwt
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from platform_cache import BackendUnavailable, backend, cache_key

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
        for row in json.loads(Path(path).read_text(encoding="utf-8-sig")):
            name, tenant, role = row["username"], row["tenant"], row["role"]
            if (not _name.fullmatch(name) or not _name.fullmatch(tenant) or name == PUBLIC_GUEST.username
                    or role not in {"admin", "user"} or name in rows or tenant == PUBLIC_GUEST.tenant):
                raise ValueError("invalid account configuration")
            scheme, encoded = row["password_hash"].split("$", 1)
            record = base64.b64decode(encoded, altchars=b"-_", validate=True)
            if scheme != "scrypt" or len(record) != 80:
                raise ValueError("invalid password record")
            rows[name] = (Principal(name, tenant, role), record)
        return rows
    except (OSError, TypeError, ValueError, KeyError) as exc:
        raise BackendUnavailable("account configuration unavailable") from exc


def _issue(user):
    now = int(time.time())
    ttl = 900 if user.role == "guest" else 3600
    payload = {"sub": user.username, "tenant": user.tenant, "role": user.role, "iat": now,
               "exp": now + ttl, "iss": "agent-workbench", "aud": "workbench-api"}
    return {"access_token": jwt.encode(payload, _key(), algorithm="HS256"), "token_type": "bearer",
            "expires_in": ttl, "user": asdict(user)}


def _session(request):
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if not token or scheme.lower() != "bearer":
        raise HTTPException(401)
    try:
        body = jwt.decode(token, _key(), algorithms=["HS256"], issuer="agent-workbench",
                          audience="workbench-api", options={"require": ["sub", "role", "tenant", "iat", "exp"]})
        user = Principal(body["sub"], body["tenant"], body["role"])
    except (jwt.InvalidTokenError, TypeError, ValueError):
        raise HTTPException(401) from None
    if user == PUBLIC_GUEST:
        return user
    configured = _account_rows().get(user.username)
    if not configured or configured[0] != user:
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
    metered = path.endswith("/stream") or path.startswith(("/api/practice/", "/api/incidents/", "/api/media", "/api/imports"))
    if request.method == "POST" and metered:
        limit("work-user", [user.tenant, user.username], 20, 60)
        limit("work-ip", _ip(request), 60, 60)


async def authenticate(request, call_next):
    path = request.url.path.rstrip("/")
    public = {"/api/health", "/api/auth/login", "/api/auth/guest"}
    if not path.startswith("/api/") or path in public:
        return await call_next(request)
    try:
        await run_in_threadpool(_authorize, request, path)
        return await call_next(request)
    except HTTPException as exc:
        if exc.status_code not in {401, 403, 429, 503}:
            raise
        return error(exc.status_code, exc.headers)
    except BackendUnavailable:
        return error(503)


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)


@router.post("/auth/login")
def login(body: Login, request: Request):
    limit("login-ip", _ip(request), 12, 60)
    limit("login-global", "all", 100, 60)
    row = _account_rows().get(body.username)
    record = row[1] if row else bytes(80)
    if not _hash_slots.acquire(blocking=False):
        return error(429, {"Retry-After": "2"})
    try:
        matched = hmac.compare_digest(record[16:], _derive(body.password, record[:16]))
    finally:
        _hash_slots.release()
    if not row or not matched:
        return error(401)
    return _issue(row[0])


@router.post("/auth/guest")
def guest(request: Request):
    limit("guest-login", _ip(request), 15, 60)
    return _issue(PUBLIC_GUEST)


@router.get("/auth/me")
def me(request: Request):
    return {"user": asdict(principal(request))}


if __name__ == "__main__":
    import sys
    if sys.argv[1:] != ["hash"]:
        raise SystemExit("usage: python platform_auth.py hash")
    password = getpass.getpass("Password: ")
    if len(password) < 12:
        raise SystemExit("Use at least 12 characters.")
    print(password_hash(password))
