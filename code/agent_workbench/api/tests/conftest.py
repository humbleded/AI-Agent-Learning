import json
import secrets

import pytest


@pytest.fixture(scope="session")
def regression_account():
    from platform_auth import password_hash
    secret = secrets.token_urlsafe(20)
    return secret, {"username":"regression", "tenant":"demo-team", "role":"admin","password_hash":password_hash(secret)}


@pytest.fixture
def owner_client(request, monkeypatch, tmp_path, regression_account):
    from platform_cache import _backend
    password, account = regression_account
    config = tmp_path / "accounts.json"
    config.write_text(json.dumps([account]), encoding="utf8")
    monkeypatch.setenv("WORKBENCH_ACCOUNTS_FILE", str(config))
    monkeypatch.setenv("WORKBENCH_JWT_SECRET", secrets.token_hex(32))
    monkeypatch.setenv("WORKBENCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("WORKBENCH_REDIS_URL", raising=False)
    _backend.cache_clear()
    client = request.module.client
    response = client.post("/api/auth/login", json={"username":account["username"],"password":password})
    response.raise_for_status()
    monkeypatch.setitem(client.headers, "Authorization", "Bearer " + response.json()["access_token"])
