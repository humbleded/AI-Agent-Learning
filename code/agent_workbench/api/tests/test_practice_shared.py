"""Exercise the same state transitions locally and against an optional dedicated Redis."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
from threading import Event

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import platform_cache
import practice


@pytest.fixture
def stores(monkeypatch):
    url = os.environ.get("WORKBENCH_TEST_REDIS_URL")
    if url:
        monkeypatch.setenv("WORKBENCH_REDIS_URL", url)
    else:
        monkeypatch.delenv("WORKBENCH_REDIS_URL", raising=False)
        monkeypatch.delenv("WORKBENCH_PRODUCTION", raising=False)
    first, second = practice.TurnStore(), practice.TurnStore()
    if not url:
        second.local = first.local
    return first, second


OWNER = ("practice-test", "learner")


def question():
    draft = practice.Draft(kind="short", source=1, line=1, prompt="问题", rubric="要点")
    return practice.Turn(draft=draft, source={"quote": "原文"}, owner=OWNER)


def test_claim_idempotency_owner_scope_and_expiration(stores, monkeypatch):
    first, second = stores
    token = first.put(question())
    key = f"practice:{OWNER[0]}:{OWNER[1]}:{token}"
    storage = first.storage()
    initial = storage.get(key)
    assert practice.Turn.model_validate_json(initial).draft.prompt == "问题"
    if storage.name == "redis":
        ttl = storage.client.pttl(key)
        assert 0 < ttl <= 1_800_000
    for other in [(OWNER[0], "different"), ("different", OWNER[1])]:
        with pytest.raises(practice.PracticeError) as error:
            second.submit(None, token, other, "a")
        assert error.value.status == 404
    entered, release = Event(), Event()
    calls = []

    def grade(*args):
        calls.append(args[-1])
        entered.set()
        assert release.wait(4)
        return {"verdict": "correct"}

    monkeypatch.setattr(practice, "grade", grade)
    with ThreadPoolExecutor(max_workers=3) as pool:
        original = pool.submit(first.submit, None, token, OWNER, "a")
        assert entered.wait(3)
        duplicate = pool.submit(second.submit, None, token, OWNER, "a")
        with pytest.raises(practice.PracticeError) as conflict:
            second.submit(None, token, OWNER, "b")
        assert conflict.value.status == 409
        release.set()
        assert original.result() == duplicate.result() == {"verdict": "correct", "source_quote": "原文"}
    assert calls == ["a"]
    assert not storage.replace_if_current(key, initial, "stale")
    if storage.name == "redis":
        assert 0 < storage.client.pttl(key) <= ttl
        # A fresh interpreter has no references to the two original Python stores.
        script = """
import practice,sys
result = practice.TurnStore().submit(None, sys.argv[1], ('practice-test','learner'), 'a')
assert result['verdict'] == 'correct'
"""
        subprocess.run([sys.executable, "-c", script, token], cwd=Path(practice.__file__).parent,
                       timeout=60, check=True)
        for item in (key, platform_cache.cache_key("practice-issued", token)):
            storage.client.pexpire(item, 0)
    else:
        storage.clock = lambda: float("inf")
    with pytest.raises(practice.PracticeError) as expired:
        second.submit(None, token, OWNER, "a")
    assert expired.value.code == "PRACTICE_EXPIRED"
    assert not storage.replace_if_current(key, initial, "resurrected")


def test_interrupted_grading_recovery_and_write_fencing(stores, monkeypatch):
    first, second = stores
    turn = question()
    turn.answer, turn.claim, turn.claim_until = "a", "abandoned", 1
    token = first.put(turn)
    key = first.key(token, OWNER)
    abandoned = first.storage().get(key)
    monkeypatch.setattr(practice, "grade", lambda *_: {"verdict": "partial"})
    with pytest.raises(practice.PracticeError) as conflict:
        second.submit(None, token, OWNER, "b")
    assert conflict.value.status == 409
    assert second.submit(None, token, OWNER, "a")["verdict"] == "partial"
    assert not first.storage().replace_if_current(key, abandoned, "outdated")


def test_production_never_downgrades_to_local_state(monkeypatch):
    monkeypatch.setenv("WORKBENCH_PRODUCTION", "1")
    monkeypatch.delenv("WORKBENCH_REDIS_URL", raising=False)
    with pytest.raises(platform_cache.BackendUnavailable):
        practice.TurnStore().put(question())
