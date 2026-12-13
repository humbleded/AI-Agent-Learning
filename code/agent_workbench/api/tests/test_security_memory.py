"""Exercise real signed sessions, shared security state and account-local post-retrieval weighting."""
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
from unittest.mock import Mock

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
import jwt
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
import platform_auth as auth
import platform_cache
import platform_storage as storage
import rag_providers
import rag_v2
import security_state


AUDIT = "/api/admin/security/audit"
REVOKE = "/api/admin/security/revoke/"
ME = "/api/auth/me"
MEMORY = "/api/memory"


@pytest.fixture
def setup(tmp_path, monkeypatch, regression_account):
    for name in ("WORKBENCH_REDIS_URL", "WORKBENCH_PRODUCTION", "WORKBENCH_MODEL_PRESET",
                 "WORKBENCH_EMBEDDING_API_KEY", "WORKBENCH_RERANK_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WORKBENCH_DATABASE_URL", "sqlite:///" + (tmp_path / "search.db").as_posix())
    monkeypatch.setenv("WORKBENCH_VAULT_TENANT", "isolated")
    monkeypatch.setenv("WORKBENCH_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("WORKBENCH_JWT_SECRET", secrets.token_hex(32))
    password, account = regression_account
    config = tmp_path / "account-fixtures.json"
    config.write_text(json.dumps([{**account, "tenant": tenant, "username": name, "role": role}
                                  for tenant, name, role in (("red", "ops", "admin"), ("red", "ana", "user"),
                                                             ("blue", "other", "admin"))]))
    monkeypatch.setenv("WORKBENCH_ACCOUNTS_FILE", str(config))
    platform_cache._backend.cache_clear()
    client = TestClient(main.app)

    def login(name):
        result = client.post("/api/auth/login", json={"username": name, "password": password})
        result.raise_for_status()
        return {"Authorization": "Bearer " + result.json()["access_token"]}

    return client, login, config


def test_tenant_admin_revocation_is_durable_and_logged_atomically(setup):
    client, login, _ = setup
    admin, ana, other = login("ops"), login("ana"), login("other")
    guest = {"Authorization": "Bearer " + client.post("/api/auth/guest").json()["access_token"]}
    for headers in (ana, guest):
        assert client.get(AUDIT, headers=headers).status_code == 403
        assert client.post(REVOKE + "ana", headers=headers).status_code == 403
    foreign = client.post(REVOKE + "other", headers=admin)
    missing = client.post(REVOKE + "missing", headers=admin)
    assert foreign.status_code == missing.status_code == 404 and foreign.json() == missing.json()
    assert client.get(ME, headers=other).status_code == 200
    assert client.post(REVOKE + "ana", headers=admin).json() == {"revoked": True}
    assert TestClient(main.app).get(ME, headers=ana).status_code == 401
    assert client.get(ME, headers=login("ana")).status_code == 200
    first = client.get(AUDIT + "?limit=1", headers=admin).json()["items"]
    assert len(first) == 1
    page = client.get(AUDIT, params={"before": first[0]["id"]}, headers=admin).json()["items"]
    assert all(event["id"] < first[0]["id"] for event in page)
    assert any(e["event"] == "sessions_revoked" and e["actor"] == "ops" and e["target"] == "ana" for e in page)
    assert any(e["event"] == "permission_denied" and e["actor"] == "ana" for e in page)
    assert any(e["reason"] == "token_revoked" and e["status"] == 401 for e in page)
    assert "other" not in str(page) and "ana" not in client.get(AUDIT, headers=other).text


def test_config_rollback_and_recreated_accounts_never_reactivate_observed_old_tokens(setup):
    client, login, config = setup
    admin = login("ops")
    initial = json.loads(config.read_text())
    for changes in ({"token_version": 2}, {"role": "admin"},
                    {"password_hash": auth.password_hash(secrets.token_hex(24))}, None):
        token = login("ana")
        changed = [initial[0], initial[2]]
        if changes:
            changed.append({**initial[1], **changes})
        config.write_text(json.dumps(changed))
        assert client.get(ME, headers=token).status_code == 401
        config.write_text(json.dumps(initial))
        assert client.get(ME, headers=token).status_code == 401
    events = {e["event"] for e in client.get(AUDIT, headers=admin).json()["items"]}
    assert {"token_version_changed", "role_changed", "credential_changed", "account_removed", "account_added"} <= events
    assert client.get(ME, headers=login("ana")).status_code == 200


def test_audit_never_retains_raw_input_or_trusts_invalid_token_tenant(setup, regression_account):
    client, login, _ = setup
    admin = login("ops")
    password, row = regression_account
    bad = secrets.token_hex(25)
    for username in ("ana", bad):
        assert client.post("/api/auth/login", json={"username": username, "password": bad}).status_code == 401
    assert client.get(ME, headers={"Authorization": "Bearer " + bad}).status_code == 401
    token = login("ana")["Authorization"].split()[1]
    body = jwt.decode(token, auth._key(), algorithms=["HS256"], audience="workbench-api")
    assert body["token_version"] == 0
    del body["token_version"]
    legacy = jwt.encode(body, auth._key(), algorithm="HS256")
    assert client.get(ME, headers={"Authorization": "Bearer " + legacy}).status_code == 401
    with storage.database() as conn:
        events = [dict(row) for row in conn.execute("SELECT * FROM security_audit")]
    assert any(e["tenant"] is None and e["reason"] == "invalid_token" for e in events)
    assert any(e["target"] == "ana" and e["reason"] == "invalid_credentials" for e in events)
    assert "invalid_token" not in client.get(AUDIT, headers=admin).text
    for secret in (bad, password, row["password_hash"], token, legacy, os.environ["WORKBENCH_JWT_SECRET"], "testclient"):
        assert secret not in str(events)


def test_security_state_and_malformed_version_fail_closed(setup, monkeypatch):
    client, login, config = setup
    ana = login("ana")
    with monkeypatch.context() as fault:
        fault.setattr(storage, "database", Mock(side_effect=sqlite3.OperationalError("private-path")))
        failure = client.get(ME, headers=ana)
        assert failure.status_code == 503 and "private-path" not in failure.text
    rows = json.loads(config.read_text())
    rows[1]["token_version"] = False
    config.write_text(json.dumps(rows))
    assert client.get(ME, headers=ana).status_code == 503


def test_failed_revoke_audit_cannot_silently_change_session(setup, monkeypatch):
    client, login, _ = setup
    admin, ana = login("ops"), login("ana")
    with monkeypatch.context() as fault:
        fault.setattr(security_state, "_append", Mock(side_effect=sqlite3.OperationalError("private-path")))
        assert client.post(REVOKE + "ana", headers=admin).status_code == 503
    assert client.get(ME, headers=ana).status_code == 200


def add(client, headers, content):
    response = client.post(MEMORY, headers=headers, json={"kind": "semantic", "source": "测试记录", "content": content})
    response.raise_for_status()
    return response.json()["id"]


def test_memory_threshold_live_permissions_and_warm_cache(setup):
    client, login, _ = setup
    ana, ops, other = login("ana"), login("ops"), login("other")
    owner = auth.Principal("ana", "red", "user")
    add(client, ops, "工单 SharedTenant")
    add(client, other, "工单 OtherTenant")
    add(client, ana, "设置默认时区")
    add(client, ana, "使用 Python")
    assert storage.memory_terms(owner, "如何使用 Docker") == []
    assert storage.memory_terms(owner, "工单") == []
    assert storage.memory_terms(owner, "") == []
    memory = add(client, ana, "工单 Nimbus")
    assert storage.memory_terms(owner, "工单 alpha beta gamma delta") == []
    assert "Nimbus" in storage.memory_terms(owner, "工单")
    store = rag_v2.get_store()
    store.put_text("red", "d", "手册", "工单 Nimbus 端口")
    query = {"question": "工单", "use_memory": True}

    def used():
        response = client.post("/api/knowledge/stream", headers=ana, json=query)
        return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")][-1]["used_memories"]

    result = used()
    assert [item["id"] for item in result] == [memory]
    assert "本地加权" in result[0]["reason"]
    with storage.database() as conn:
        conn.execute("UPDATE memory SET expires_at=1 WHERE id=?", (memory,))
    assert used() == []
    item = add(client, ana, "工单 Nimbus")
    assert used()[0]["id"] == item
    assert client.delete(MEMORY + "/" + item, headers=ana).status_code == 204
    assert used() == []
    assert storage.memory_terms(owner, "工单") == []


def test_memory_stays_local_for_embedding_reranking_generation_debug_and_history(setup, monkeypatch):
    client, login, _ = setup
    ana = login("ana")
    marker = "PrivateLocalMarker"
    item = add(client, ana, f"工单 Nimbus {marker}")
    store = rag_v2.get_store()
    store.put_text("red", "generic", "一般问题", "工单 Helix 端口")
    store.put_text("red", "specific", "特定问题", "工单 Nimbus 端口")
    embed = Mock(wraps=store.embedding.embed)
    rank = Mock(side_effect=lambda q, docs: sorted(range(len(docs)), key=lambda i: "Nimbus" in docs[i]))
    monkeypatch.setattr(rag_providers.FeatureHash, "embed", embed)
    monkeypatch.setattr(rag_providers.LocalRerank, "rank", rank)
    core = main.knowledge_core()
    model = Mock(model_name="test-adapter")
    model.bind_tools.return_value.invoke.side_effect = [
        AIMessage(content="", tool_calls=[{"id": "q1", "name": "search_knowledge", "args": {"query": "工单"}}]),
        AIMessage(content="工单 Nimbus 端口。[K1]"),
    ]
    monkeypatch.setattr(core, "create_model", lambda: model)
    monkeypatch.setattr(core, "answer_provider", lambda _: model.model_name)
    options = {"question": "工单", "use_memory": True}
    path = "/api/knowledge/debug"
    debug = client.post(path, headers=ana, json=options).json()
    assert "Nimbus" in debug["sources"][0]["excerpt"] and debug["used_memories"][0]["id"] == item
    plain = client.post(path, headers=ana, json={"question": "工单"}).json()
    assert "Helix" in plain["sources"][0]["excerpt"] and "used_memories" not in plain
    response = client.post("/api/knowledge/stream", headers=ana, json=options)
    result = [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")][-1]
    assert result["used_memories"] == debug["used_memories"]
    assert result["model_calls"] == 2
    assert embed.called and all(c.args[0] == ["工单"] for c in embed.call_args_list)
    assert rank.called and all(c.args[0] == "工单" for c in rank.call_args_list)
    outbound = str([embed.call_args_list, rank.call_args_list, model.bind_tools.return_value.invoke.call_args_list])
    assert marker not in outbound and item not in outbound
    assert marker not in str(debug) and marker not in response.text
    snapshot = client.post("/api/studio/tasks", headers=ana,
                           json={"title": "验证", "question": "工单", "status": "completed", "result": result})
    assert snapshot.status_code == 201 and snapshot.json()["result"]["used_memories"] == result["used_memories"]
    assert marker not in snapshot.text


def test_each_tool_call_rechecks_memory_and_honours_rerank_fallback(setup):
    client, login, _ = setup
    headers = login("ana")
    owner = auth.Principal("ana", "red", "user")
    memory = add(client, headers, "工单 Nimbus")
    context = storage.MemoryContext(owner, "工单")
    generic = {"title": "一", "excerpt": "工单 Helix"}
    specific = {"title": "二", "excerpt": "工单 Nimbus"}
    cached = {"sources": [generic, specific], "rerank_degraded": False}
    fallback = {**cached, "rerank_degraded": True}
    assert context.weight("red", fallback) == fallback and not context.used
    assert context.weight("blue", cached) == cached and not context.used
    assert context.weight("red", cached)["sources"] == [specific, generic]
    assert cached["sources"] == [generic, specific]
    assert client.delete(MEMORY + "/" + memory, headers=headers).status_code == 204
    assert context.weight("red", cached) == cached
