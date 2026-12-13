"""Cross-worker session revocation and append-only security events on the shared state volume."""
from contextlib import contextmanager
import hmac
import secrets
import sqlite3
import time

from platform_cache import BackendUnavailable


@contextmanager
def _state():
    from platform_storage import database
    try:
        with database() as conn:
            yield conn
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        raise BackendUnavailable("security state unavailable") from exc


def _append(conn, tenant, event, status, *, actor=None, target=None, reason=None, client_tag=None):
    # Fixed event names, validated account names and server-generated reasons only.
    cursor = conn.execute(
        "INSERT INTO security_audit(created_at_ms,tenant,actor,event,status,target,reason,client_tag) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (int(time.time() * 1000), tenant, actor, event, status, target, reason, client_tag))
    if cursor.lastrowid % 128 == 0:
        # Keep untrusted traffic from displacing the authenticated audit trail.
        for condition in ("tenant IS NULL", "tenant IS NOT NULL"):
            conn.execute(f"DELETE FROM security_audit WHERE {condition} AND id <= "
                         f"(SELECT id FROM security_audit WHERE {condition} ORDER BY id DESC LIMIT 1 OFFSET 20000)")


def record(tenant, event, status, **details):
    with _state() as conn:
        _append(conn, tenant, event, status, **details)


def events(tenant, limit, before):
    with _state() as conn:
        rows = conn.execute("SELECT id,created_at_ms,actor,event,status,target,reason,client_tag "
                            "FROM security_audit WHERE tenant=? AND id<? ORDER BY id DESC LIMIT ?",
                            (tenant, before, limit))
        return [dict(row) for row in rows]


def _snapshot(accounts, key):
    return {name: (account.user.tenant, account.user.role,
                   hmac.digest(key, b"credential-tag\0" + account.record, "sha256").hex(),
                   account.token_version)
            for name, account in accounts.items()}


def _persisted(conn):
    rows = conn.execute("SELECT username,tenant,role,credential_tag,token_version,session_version "
                        "FROM security_accounts")
    return {row[0]: row[1:] for row in rows}


def accounts_with_versions(load, key):
    """Observe file changes on authenticated access. Rotating a nonce prevents token revival on rollback."""
    accounts = load()
    with _state() as conn:
        saved = _persisted(conn)
        if _snapshot(accounts, key) == {name: row[:4] for name, row in saved.items()}:
            return accounts, {name: row[4] for name, row in saved.items()}

        # Re-read both sources after acquiring the lock. A second worker may have applied the update.
        conn.execute("BEGIN IMMEDIATE")
        accounts = load()
        desired = _snapshot(accounts, key)
        saved = _persisted(conn)
        for name, previous in saved.items():
            if name not in desired or previous[0] != desired[name][0]:
                conn.execute("DELETE FROM security_accounts WHERE username=?", (name,))
                _append(conn, previous[0], "account_removed", 200, target=name, reason="account_file")
        for name, current in desired.items():
            previous = saved.get(name)
            tenant, role, tag, version = current
            if previous and previous[:4] == current:
                continue
            if not previous or previous[0] != tenant:
                _append(conn, tenant, "account_added", 200, target=name, reason=role)
            else:
                if previous[1] != role:
                    _append(conn, tenant, "role_changed", 200, target=name, reason=f"{previous[1]}_to_{role}")
                if previous[2] != tag:
                    _append(conn, tenant, "credential_changed", 200, target=name)
                if previous[3] != version:
                    _append(conn, tenant, "token_version_changed", 200, target=name,
                            reason=f"{previous[3]}_to_{version}")
            conn.execute("INSERT OR REPLACE INTO security_accounts "
                         "(username,tenant,role,credential_tag,token_version,session_version) VALUES (?,?,?,?,?,?)",
                         (name, *current, secrets.token_hex(16)))
        return accounts, {name: row[4] for name, row in _persisted(conn).items()}


def revoke(admin, target, client_tag):
    with _state() as conn:
        changed = conn.execute("UPDATE security_accounts SET session_version=? WHERE tenant=? AND username=?",
                               (secrets.token_hex(16), admin.tenant, target)).rowcount
        _append(conn, admin.tenant, "sessions_revoked" if changed else "revocation_denied",
                200 if changed else 404, actor=admin.username, target=target if changed else None,
                client_tag=client_tag)
        return bool(changed)
