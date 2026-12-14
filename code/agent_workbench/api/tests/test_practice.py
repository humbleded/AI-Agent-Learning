"""保护自由练习的 HTTP 流程。检索读取临时笔记，仅将模型替换为固定回复。"""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest


pytestmark = pytest.mark.usefixtures("owner_client")


spec = importlib.util.spec_from_file_location("workbench_practice_api", Path(__file__).resolve().parents[1] / "main.py")
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)
client = TestClient(api.app)
QUOTE = "先检索笔记原文，再依据原文回答。"
OPEN = {"source": 1, "line": 2, "prompt": "怎样确认回答有原文依据？", "rubric": "先看检索片段，再核对回答。"}
CHOICE = {
    **OPEN, "kind": "choice", "options": ["查看时间", "核对原文", "统计字数", "检查格式"],
    "correct_index": 1, "option_explanations": ["时间只说明先后。", "可以确认内容是否有依据。", "字数只说明长度。", "格式不能说明内容有依据。"],
}


def reply(data, finish="stop"):
    return SimpleNamespace(content=json.dumps(data, ensure_ascii=False), response_metadata={"finish_reason": finish})


@pytest.fixture
def provider(tmp_path, monkeypatch):
    core = api.knowledge_core()
    monkeypatch.setattr(core, "VAULT_ROOT", tmp_path)
    material = "# 笔记示例\n首先确认你的问题。\n" + QUOTE
    for scope, filename, body in [("02-Concepts", "检索", material), ("08-Memory", "私人偏好", "private-only-topic")]:
        folder = tmp_path / scope
        folder.mkdir()
        (folder / f"{filename}.md").write_text(body, encoding="utf-8")
    model = Mock()
    model.bind.return_value = model
    monkeypatch.setattr(core, "create_model", lambda: model)
    return model


def question(mode, **extra):
    return client.post("/api/practice/questions", json={"topic": "检索", "mode": mode, **extra})


def submit(token, answer):
    return client.post("/api/practice/answers", json={"question_token": token, "answer": answer})


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


@pytest.mark.parametrize(("answer", "verdict"), [("0", "incorrect"), ("1", "correct")])
def test_choice_reveals_all_feedback_only_after_valid_first_submission(provider, answer, verdict):
    provider.invoke.return_value = reply(CHOICE)
    response = question("choice")
    assert response.status_code == 200, response.text
    item = response.json()
    assert set(item) == {"kind", "question_token", "source_title", "topic", "prompt", "options"}
    assert item["topic"] == "检索"
    assert item["options"] == CHOICE["options"] and item["source_title"] == "检索"
    assert QUOTE not in response.text
    token = item["question_token"]
    assert_error(submit(token, "4"), 422, "INVALID_INPUT")
    marked = submit(token, answer)
    assert marked.status_code == 200
    feedback = marked.json()
    assert feedback["verdict"] == verdict and feedback["correct_index"] == 1
    assert feedback["option_explanations"] == CHOICE["option_explanations"]
    assert feedback["feedback"] == CHOICE["rubric"]
    assert feedback["source_quote"] == QUOTE
    assert submit(token, answer).json() == feedback
    assert_error(submit(token, "2"), 409, "PRACTICE_ANSWERED")
    provider.invoke.assert_called_once()


def test_rejects_invalid_requests_and_memory_only_topic_without_model(provider):
    assert_error(question("bad-mode"), 422, "INVALID_INPUT")
    assert_error(question("auto", answer_key="surprise"), 422, "INVALID_INPUT")
    assert_error(submit("x" * 32, "0"), 422, "PRACTICE_EXPIRED")
    assert_error(question("short", topic="private-only-topic"), 422, "PRACTICE_NO_EVIDENCE")
    provider.invoke.assert_not_called()


def test_note_title_retrieves_material_for_practice_instead_of_backlinks(provider):
    folder = api.knowledge_core().VAULT_ROOT / "02-Concepts"
    title = "受控重试与人工接管"
    (folder / f"{title}.md").write_text("---\naliases: [有界重试]\n---\n# 说明\n" + QUOTE, encoding="utf-8")
    for i in range(5):
        (folder / f"案例{i}.md").write_text(f"# 相关链接\n\n- [[{title}|{title}]]", encoding="utf-8")
    provider.invoke.return_value = reply({**OPEN, "kind": "short", "line": 1})
    response = question("short", topic=title)
    assert response.status_code == 200, response.text
    data = json.loads(provider.invoke.call_args.args[0][-1].content)
    assert data["sources"][0] == {"source": 1, "title": title, "lines": {"1": QUOTE}}


@pytest.mark.parametrize("mode", ["auto", "short", "choice", "scenario"])
def test_random_draw_uses_fresh_real_note_and_selected_kind(provider, mode):
    folder = api.knowledge_core().VAULT_ROOT / "02-Concepts"
    (folder / "新材料.md").write_text("# 新材料\n" + QUOTE, encoding="utf8")
    (folder / "仅链接.md").write_text("# 相关\n- [[新材料]]\n---", encoding="utf8")
    kind = "short" if mode == "auto" else mode
    provider.invoke.return_value = reply({**(CHOICE if mode == "choice" else OPEN), "kind": kind, "line": 1})
    body = {"random": True, "mode": mode, "previous_sources": ["检索"], "previous_prompts": ["已有的一道题"]}
    response = client.post("/api/practice/questions", json=body)
    assert response.status_code == 200, response.text
    item = response.json()
    assert item["topic"] == item["source_title"] == "新材料" and item["kind"] == kind
    data = json.loads(provider.invoke.call_args.args[0][-1].content)
    assert data["topic"] == item["topic"] and data["mode"] == mode and data["previous_prompts"] == body["previous_prompts"]
    assert data["sources"] == [{"source": 1, "title": "新材料", "lines": {"1": QUOTE}}]


def test_random_draw_falls_back_only_after_exhausting_fresh_documents(provider):
    folder = api.knowledge_core().VAULT_ROOT / "02-Concepts"
    (folder / "补充.md").write_text(QUOTE, encoding="utf8")
    provider.invoke.return_value = reply({**OPEN, "kind": "short", "line": 1})
    response = question("short", topic="", random=True, previous_sources=["补充", "检索"])
    assert response.status_code == 200, response.text
    data = json.loads(provider.invoke.call_args.args[0][-1].content)
    assert {s["title"] for s in data["sources"]} == {"补充", "检索"}
    assert response.json()["topic"] == data["sources"][0]["title"] == data["topic"]
    assert_error(question("short", random=True, previous_prompts=[OPEN["prompt"]]), 503, "PRACTICE_MODEL_FAILED")
    assert_error(question("scenario", random=True), 503, "PRACTICE_MODEL_FAILED")


def test_random_uses_only_current_tenant_imports_with_body(provider, tmp_path, monkeypatch):
    from rag_v2 import get_store
    monkeypatch.setenv("WORKBENCH_VAULT_TENANT", "vault-team")
    monkeypatch.delenv("WORKBENCH_DATABASE_URL", raising=False)
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path))
    store = get_store(offline_only=True)
    store.put_text("other-team", "shared-id", "另一团队的资料", "另一团队的私有正文")
    store.put_text("demo-team", "empty", "目录", "# 仅标题\n---")
    store.put_text("demo-team", "stale-vault", "已移走的资料库", QUOTE, origin="vault")
    assert_error(question("short", random=True), 422, "PRACTICE_NO_EVIDENCE")
    provider.invoke.assert_not_called()
    store.put_parts("demo-team", "shared-id", "本租户导入记录", "# 标题\n" + QUOTE, ["# 标题", QUOTE])
    provider.invoke.return_value = reply({**OPEN, "kind": "short", "line": 1})
    response = question("short", random=True, topic="忽略手填主题")
    assert response.status_code == 200, response.text
    data = json.loads(provider.invoke.call_args.args[0][-1].content)
    assert data["topic"] == response.json()["topic"] == "本租户导入记录"
    assert data["sources"] == [{"source": 1, "title": data["topic"], "lines": {"1": QUOTE}}]


def test_random_limits_and_guest_permissions(provider):
    for body in ({}, {"topic": " "}, {"random": "true"}, {"random": True, "previous_sources": ["重复"] * 9}):
        assert_error(client.post("/api/practice/questions", json=body), 422, "INVALID_INPUT")
    token = client.post("/api/auth/guest").json()["access_token"]
    headers = {"Authorization": "Bearer " + token}
    for endpoint, body in (("questions", {"random": True}), ("answers", {"question_token": "x" * 32, "answer": "0"})):
        assert_error(client.post("/api/practice/" + endpoint, json=body, headers=headers), 403, "FORBIDDEN")
    provider.invoke.assert_not_called()


def test_practice_answer_cannot_replay_removed_catalog_material(provider, tmp_path, monkeypatch):
    from rag_v2 import get_store
    monkeypatch.setenv("WORKBENCH_VAULT_TENANT", "other-team")
    monkeypatch.delenv("WORKBENCH_DATABASE_URL", raising=False)
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path))
    store = get_store(offline_only=True)
    store.put_text("demo-team", "guide", "导入资料", QUOTE)
    provider.invoke.return_value = reply({**CHOICE, "line": 1})
    token = question("choice", random=True).json()["question_token"]
    assert submit(token, "1").json()["source_quote"] == QUOTE
    store.delete("demo-team", "guide")
    denied = submit(token, "1")
    assert_error(denied, 404, "PRACTICE_NOT_FOUND")
    assert QUOTE not in denied.text


@pytest.mark.parametrize("revocation", ["tenant", "deleted"])
def test_practice_cached_answer_obeys_live_source_access(provider, monkeypatch, revocation):
    provider.invoke.return_value = reply(CHOICE)
    token = question("choice").json()["question_token"]
    assert submit(token, "1").json()["source_quote"] == QUOTE
    if revocation == "tenant":
        monkeypatch.setenv("WORKBENCH_VAULT_TENANT", "new-owner")
    else:
        (api.knowledge_core().VAULT_ROOT / "02-Concepts" / "检索.md").unlink()
    denied = submit(token, "1")
    assert_error(denied, 404, "PRACTICE_NOT_FOUND")
    assert QUOTE not in denied.text
    provider.invoke.assert_called_once()


@pytest.fixture
def live_note(provider, tmp_path, monkeypatch):
    for key in ("WORKBENCH_PRODUCTION", "WORKBENCH_MODEL_PRESET", "WORKBENCH_EMBEDDING_API_KEY",
                "WORKBENCH_RERANK_API_KEY", "DEEPSEEK_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("WORKBENCH_VAULT_TENANT", "demo-team")
    monkeypatch.setenv("WORKBENCH_DATABASE_URL", "sqlite:///" + (tmp_path / "practice.db").as_posix())
    return tmp_path / "02-Concepts" / "检索.md"


def sync_note(path):
    assert client.post("/api/knowledge/sync").status_code == 202
    assert client.get("/api/knowledge/sync").json()["status"] == "complete"
    return client.get("/api/knowledge/source/" + api.knowledge_core().source_id(path))


@pytest.mark.parametrize("replay", [False, True], ids=["first-grade", "cached-answer"])
@pytest.mark.parametrize("change", ["cleared", "replaced"])
def test_practice_revokes_same_path_after_sync(provider, live_note, change, replay):
    assert QUOTE in sync_note(live_note).json()["content"]
    provider.invoke.return_value = reply({**OPEN, "kind": "short"})
    token = question("short").json()["question_token"]
    provider.invoke.return_value = reply({"verdict": "correct", "feedback": "旧资料的反馈"})
    if replay:
        assert submit(token, "核对原文").json()["source_quote"] == QUOTE
    provider.invoke.reset_mock()

    # The file ID never changes. Even the quoted line survives a replacement.
    live_note.write_text(" \n" if change == "cleared" else "已更新的说明。\n" + QUOTE, encoding="utf-8")
    current = sync_note(live_note)
    if change == "cleared":
        assert current.status_code == 404 and live_note.exists()
    else:
        assert current.json()["content"] == "已更新的说明。\n" + QUOTE
    denied = submit(token, "核对原文")
    assert_error(denied, 404, "PRACTICE_NOT_FOUND")
    assert QUOTE not in denied.text and "旧资料的反馈" not in denied.text
    provider.invoke.assert_not_called()


def test_practice_unchanged_note_survives_sync_and_feedback_replay(provider, live_note):
    provider.invoke.side_effect = [reply({**OPEN, "kind": "short"}), reply({"verdict": "correct", "feedback": "已核对"})]
    token = question("short").json()["question_token"]
    assert sync_note(live_note).status_code == 200
    marked = submit(token, "核对原文")
    assert marked.status_code == 200 and marked.json()["source_quote"] == QUOTE
    assert sync_note(live_note).status_code == 200
    assert submit(token, "核对原文").json() == marked.json()
    assert provider.invoke.call_count == 2


def test_practice_changes_between_retrieval_and_authoring_do_not_reach_model(provider, live_note, monkeypatch):
    core = api.knowledge_core()
    lookup = core.search_excerpts

    def change_after_read(*args, **kwargs):
        sources = lookup(*args, **kwargs)
        live_note.write_text("替换旧资料。\n" + QUOTE, encoding="utf-8")
        return sources

    monkeypatch.setattr(core, "search_excerpts", change_after_read)
    provider.invoke.return_value = reply(CHOICE)
    assert_error(question("choice"), 404, "PRACTICE_NOT_FOUND")
    provider.invoke.assert_not_called()


@pytest.mark.parametrize("phase", ["author", "grade"])
def test_practice_discards_output_if_note_changes_during_model_call(provider, live_note, phase):
    if phase == "grade":
        provider.invoke.return_value = reply({**OPEN, "kind": "short"})
        token = question("short").json()["question_token"]
        provider.invoke.reset_mock()

    def change_while_waiting(messages):
        live_note.write_text("替换旧资料。\n" + QUOTE, encoding="utf-8")
        return reply(CHOICE if phase == "author" else {"verdict": "correct", "feedback": "旧资料的反馈"})

    provider.invoke.side_effect = change_while_waiting
    denied = question("choice") if phase == "author" else submit(token, "核对原文")
    assert_error(denied, 404, "PRACTICE_NOT_FOUND")
    assert QUOTE not in denied.text and OPEN["prompt"] not in denied.text and "旧资料的反馈" not in denied.text
    if phase == "grade":
        assert_error(submit(token, "核对原文"), 404, "PRACTICE_NOT_FOUND")
    provider.invoke.assert_called_once()


def test_practice_source_revoked_during_claim_is_not_sent_for_grading(provider, live_note, monkeypatch):
    provider.invoke.return_value = reply({**OPEN, "kind": "short"})
    token = question("short").json()["question_token"]
    claim = api.practice.MemoryBackend.replace_if_current

    def clear_on_claim(storage, key, expected, value):
        won = claim(storage, key, expected, value)
        if won and key.endswith(":" + token) and json.loads(value).get("claim"):
            live_note.write_text("", encoding="utf-8")
        return won

    monkeypatch.setattr(api.practice.MemoryBackend, "replace_if_current", clear_on_claim)
    provider.invoke.reset_mock()
    assert_error(submit(token, "核对原文"), 404, "PRACTICE_NOT_FOUND")
    provider.invoke.assert_not_called()


@pytest.mark.parametrize("phase", ["author", "grade"])
def test_practice_source_cleared_while_binding_model_never_reaches_invoke(provider, live_note, phase):
    if phase == "grade":
        provider.invoke.return_value = reply({**OPEN, "kind": "short"})
        token = question("short").json()["question_token"]
        provider.reset_mock()

    def revoke_while_binding(**kwargs):
        live_note.write_text("", encoding="utf-8")
        return provider

    provider.bind.side_effect = revoke_while_binding
    denied = question("short") if phase == "author" else submit(token, "核对原文")
    assert_error(denied, 404, "PRACTICE_NOT_FOUND")
    provider.bind.assert_called_once()
    provider.invoke.assert_not_called()


@pytest.fixture
def hybrid_store(provider, monkeypatch):
    import rag_providers
    import rag_v2
    monkeypatch.delenv("WORKBENCH_PRODUCTION", raising=False)
    monkeypatch.setenv("WORKBENCH_VAULT_TENANT", "other-team")
    monkeypatch.setenv("WORKBENCH_RERANK_PROTOCOL", "rerank")
    reranker = rag_providers.OnlineRerank("RERANK", "fixture", key="fixture", url="https://example.invalid")

    def ranked(path, payload):
        assert path == "/rerank"
        return {"results": [{"index": i, "relevance_score": 1.0 / (i + 1)}
                            for i in range(len(payload["documents"]))]}

    # Exercise the actual reranker request construction without making network requests.
    monkeypatch.setattr(reranker, "post", Mock(side_effect=ranked))
    engine = rag_v2.create_engine("sqlite://")
    store = rag_v2.RagStore(engine, rag_providers.FeatureHash(), reranker)
    monkeypatch.setattr(rag_v2, "get_store", lambda offline_only=False: store)
    provider.invoke.return_value = reply({**CHOICE, "line": 1})
    try:
        yield store
    finally:
        engine.dispose()


@pytest.mark.parametrize("action", ["delete", "replace"])
def test_hybrid_practice_revoked_during_embedding_never_reaches_reranker(hybrid_store, provider, monkeypatch, action):
    store = hybrid_store
    source = store.put_text("demo-team", "manual", "检索", QUOTE)
    embed = store.embedding.embed
    changes = []

    def change_during_embedding(texts):
        if texts == ["检索"] and not changes:
            changes.append(action)
            if action == "delete":
                assert store.delete("demo-team", "manual")
            else:
                assert store.put_text("demo-team", "manual", "检索", "只能检索更新后的材料。") == source
        return embed(texts)

    monkeypatch.setattr(store.embedding, "embed", change_during_embedding)
    denied = question("choice")
    assert changes == [action]
    store.reranker.post.assert_not_called()
    provider.invoke.assert_not_called()
    assert_error(denied, 422, "PRACTICE_NO_EVIDENCE")
    if action == "replace":
        assert question("choice").status_code == 200
        assert store.reranker.post.call_args.args[1]["documents"] == ["只能检索更新后的材料。"]


def test_hybrid_checks_candidates_beyond_limit_and_keeps_valid_hits(hybrid_store, monkeypatch):
    store = hybrid_store
    texts = {f"文档{i}的检索内容": f"manual{i}" for i in range(5)}
    for text, identifier in texts.items():
        store.put_text("demo-team", identifier, identifier, text)
    first = store.retrieve("demo-team", "检索", limit=1, debug=True)
    pool = store.reranker.post.call_args.args[1]["documents"]
    assert set(pool) == set(texts)
    revoked = pool[-1]
    assert first["sources"][0]["excerpt"] != revoked
    store.reranker.post.reset_mock()
    embed = store.embedding.embed

    def revoke_last_candidate(inputs):
        assert store.delete("demo-team", texts[revoked])
        return embed(inputs)

    monkeypatch.setattr(store.embedding, "embed", revoke_last_candidate)
    result = store.retrieve("demo-team", "检索", limit=1, debug=True)
    store.reranker.post.assert_called_once()
    assert set(store.reranker.post.call_args.args[1]["documents"]) == set(texts) - {revoked}
    assert len(result["sources"]) == 1
    assert revoked not in json.dumps(result, ensure_ascii=False)


@pytest.mark.parametrize("debug", [False, True])
def test_hybrid_revoked_during_rerank_never_returned_or_cached(hybrid_store, monkeypatch, debug):
    import platform_cache
    store = hybrid_store
    store.put_text("demo-team", "manual", "检索", QUOTE)
    cache = platform_cache.backend()
    writes = Mock(wraps=cache.set)
    monkeypatch.setattr(cache, "set", writes)
    ranked = store.reranker.post.side_effect

    def revoke_before_response(path, payload):
        assert payload["documents"] == [QUOTE]
        assert store.delete("demo-team", "manual")
        return ranked(path, payload)

    store.reranker.post.side_effect = revoke_before_response
    result = store.retrieve("demo-team", "检索", debug=debug)
    store.reranker.post.assert_called_once()
    assert result["sources"] == []
    assert QUOTE not in json.dumps(result, ensure_ascii=False)
    if debug:
        for stage in ("keyword", "vector", "fusion", "reranked", "title_leads"):
            assert result[stage] == []
    for call in writes.call_args_list:
        if call.args[0].startswith("wb:v2:retrieval:"):
            assert QUOTE not in call.args[1]


def test_hybrid_practice_valid_then_revoked_during_cache_hit(hybrid_store, monkeypatch):
    import platform_cache
    store = hybrid_store
    store.put_text("demo-team", "manual", "检索", QUOTE)
    response = question("choice")
    assert response.status_code == 200, response.text
    assert submit(response.json()["question_token"], "1").json()["source_quote"] == QUOTE
    assert store.reranker.post.call_args.args[1]["documents"] == [QUOTE]
    cache = platform_cache.backend()
    read = cache.get
    hits = []

    def revoke_after_read(key):
        raw = read(key)
        if key.startswith("wb:v2:retrieval:") and raw is not None:
            assert QUOTE in raw
            hits.append(key)
            assert store.delete("demo-team", "manual")
        return raw

    monkeypatch.setattr(cache, "get", revoke_after_read)
    assert store.search("demo-team", "检索") == []
    assert len(hits) == 1
    store.reranker.post.assert_called_once()


def test_hybrid_vault_path_revoked_during_embedding_without_sql_change(hybrid_store, monkeypatch, tmp_path):
    core = api.knowledge_core()
    store = hybrid_store
    monkeypatch.setenv("WORKBENCH_VAULT_TENANT", "demo-team")
    monkeypatch.setattr(core, "get_store", lambda offline_only=False: store)
    note = tmp_path / "02-Concepts" / "检索.md"
    core.persistent_index("demo-team", "hybrid", {})
    retriever = core.query_index("demo-team", "hybrid", {})
    assert core.source_id(note) in retriever.visible_sources()
    before = store.catalog("demo-team", "vault")
    embed = store.embedding.embed

    def revoke_path(inputs):
        note.unlink()
        return embed(inputs)

    monkeypatch.setattr(store.embedding, "embed", revoke_path)
    result = retriever.retrieve("检索", debug=True)
    assert not note.exists()
    assert store.catalog("demo-team", "vault") == before
    store.reranker.post.assert_not_called()
    assert result["sources"] == []
    assert QUOTE not in json.dumps(result, ensure_ascii=False)


def test_practice_scenario_followup_keeps_initial_source_version(provider, live_note):
    provider.invoke.side_effect = [reply({**OPEN, "kind": "scenario"}), reply({"observation": "第一次检查完成。"})]
    token = question("scenario").json()["question_token"]
    following = submit(token, "查看原文").json()["question_token"]
    live_note.write_text("已改写的说明。\n" + QUOTE, encoding="utf-8")
    assert_error(submit(token, "查看原文"), 404, "PRACTICE_NOT_FOUND")
    assert_error(submit(following, "对比片段"), 404, "PRACTICE_NOT_FOUND")
    assert provider.invoke.call_count == 2


def test_practice_revokes_question_when_only_background_note_changes(provider, live_note):
    other = live_note.with_name("补充.md")
    other.write_text("这是第二份材料。", encoding="utf-8")
    provider.invoke.return_value = reply({**CHOICE, "line": 1})
    item = question("choice", random=True).json()
    sources = json.loads(provider.invoke.call_args.args[0][-1].content)["sources"]
    assert {row["title"] for row in sources} == {"检索", "补充"}
    background = other if item["source_title"] == "检索" else live_note
    background.write_text("", encoding="utf-8")
    assert_error(submit(item["question_token"], "1"), 404, "PRACTICE_NOT_FOUND")
    provider.invoke.assert_called_once()


@pytest.mark.parametrize("random_draw", [False, True])
def test_practice_catalog_replacement_invalidates_feedback_even_if_quote_survives(
        provider, live_note, monkeypatch, random_draw):
    from rag_v2 import get_store
    monkeypatch.setenv("WORKBENCH_VAULT_TENANT", "other-team")
    store = get_store(offline_only=True)
    source = store.put_text("demo-team", "manual", "检索", "先阅读。\n" + QUOTE)
    provider.invoke.return_value = reply(CHOICE)
    token = question("choice", random=random_draw).json()["question_token"]
    assert submit(token, "1").json()["source_quote"] == QUOTE
    assert store.put_text("demo-team", "manual", "检索", "已改写。\n" + QUOTE) == source
    denied = submit(token, "1")
    assert_error(denied, 404, "PRACTICE_NOT_FOUND")
    assert QUOTE not in denied.text
    provider.invoke.assert_called_once()


def test_practice_unversioned_legacy_turn_cannot_replay_cached_quote(provider, live_note):
    store = api.practice.TurnStore()
    owner = ("demo-team", "regression")
    token = "x" * 32
    legacy = {"draft": CHOICE, "source": {"quote": QUOTE, "title": "检索", "excerpt": QUOTE},
              "owner": owner, "vault_source_id": api.knowledge_core().source_id(live_note), "answer": "1",
              "result": {"verdict": "correct", "source_quote": QUOTE}}
    store.storage().set(store.key(token, owner), json.dumps(legacy), store.ttl)
    with pytest.raises(api.practice.PracticeError) as error:
        store.submit(api.knowledge_core(), token, owner, "1")
    assert error.value.status == 404 and error.value.code == "PRACTICE_NOT_FOUND"
    provider.invoke.assert_not_called()


def test_evidence_refusal_requested_mode_and_token_expiry(provider, monkeypatch):
    provider.invoke.side_effect = [reply({"kind": "insufficient"}), reply({**OPEN, "kind": "short"}), reply(CHOICE)]
    assert_error(question("auto"), 422, "PRACTICE_NO_EVIDENCE")
    assert_error(question("choice"), 503, "PRACTICE_MODEL_FAILED")
    token = question("choice").json()["question_token"]
    expired = api.practice.monotonic() + 1801
    monkeypatch.setattr(api.practice, "monotonic", lambda: expired)
    assert_error(submit(token, "1"), 422, "PRACTICE_EXPIRED")


@pytest.mark.parametrize("overrides", [
    {"source": 2}, {"line": 0}, {"line": 3}, {"quote": "自行改写的资料"}, {"correct_index": 4}, {"options": ["甲", "乙", "丙", "丙"]},
    {"option_explanations": ["只解释了一个"]}, {"kind": "short"}, {"prompt": "之前已出"},
])
def test_rejects_broken_drafts_and_exact_repeat(provider, overrides):
    provider.invoke.return_value = reply({**CHOICE, **overrides})
    assert_error(question("choice", previous_prompts=["之前已出"]), 503, "PRACTICE_MODEL_FAILED")


@pytest.mark.parametrize("bad_reply", [
    reply(CHOICE, finish="length"), reply(["invalid-shape"]),
    SimpleNamespace(content="{", response_metadata={"finish_reason": "stop"}),
    RuntimeError("private-provider-config"),
])
def test_incomplete_model_or_unavailable_configuration_returns_safe_error(provider, bad_reply):
    provider.invoke.side_effect = [bad_reply]
    response = question("auto")
    assert_error(response, 503, "PRACTICE_MODEL_FAILED")
    assert "private-provider-config" not in response.text


def test_short_requires_original_answer_and_rejects_a_followup(provider):
    invalid = {"verdict": "continue", "feedback": "继续", "next_prompt": "再想想？"}
    valid = {"verdict": "partial", "feedback": "你已指出要看原文，还可以比对具体片段。", "next_prompt": None}
    provider.invoke.side_effect = [reply({**OPEN, "kind": "short"}), reply(invalid), reply(valid)]
    item = question("auto").json()
    assert item["kind"] == "short" and item["options"] == []
    token = item["question_token"]
    assert_error(submit(token, "  "), 422, "INVALID_INPUT")
    assert_error(submit(token, "查看原文"), 503, "PRACTICE_MODEL_FAILED")
    final = submit(token, "查看原文").json()
    assert final["verdict"] == "partial" and final["feedback"] == valid["feedback"]
    assert final["source_quote"] == QUOTE
    payload = json.loads(provider.invoke.call_args.args[0][-1].content)
    assert payload["answer"] == "查看原文" and payload["source"]["quote"] == QUOTE


def test_scenario_uses_actual_first_answer_and_clue_then_stops(provider):
    observation = {"observation": "返回片段的时间是周一，最新笔记保存于周二。"}
    extra_round = {"verdict": "continue", "feedback": "继续检查。", "next_prompt": "你还要查什么？"}
    final = {"verdict": "correct", "feedback": "能区分检索时读到的版本和作答时使用的版本。", "next_prompt": None}
    provider.invoke.side_effect = [reply({**OPEN, "kind": "scenario"}), reply(final), reply(observation),
                                   reply(extra_round), reply(final)]
    item = question("scenario").json()
    first_token = item["question_token"]
    first_answer = "我先检查检索片段。"
    assert_error(submit(first_token, first_answer), 503, "PRACTICE_MODEL_FAILED")
    first = submit(first_token, first_answer).json()
    following_token = first["question_token"]
    assert following_token != first_token and first["verdict"] == "continue"
    assert first["feedback"] == "模拟观察：" + observation["observation"]
    assert first["next_prompt"]
    assert first["source_quote"] is None
    first_payload = json.loads(provider.invoke.call_args.args[0][-1].content)
    assert first_answer in first_payload.values()
    assert "rubric" not in first_payload and OPEN["rubric"] not in str(first_payload)
    assert submit(first_token, first_answer).json() == first
    assert_error(submit(first_token, "换一个答案"), 409, "PRACTICE_ANSWERED")
    final_answer = "重新核对片段与笔记的版本。"
    assert_error(submit(following_token, final_answer), 503, "PRACTICE_MODEL_FAILED")
    result = submit(following_token, final_answer).json()
    assert result["verdict"] == "correct" and result["question_token"] is None and result["next_prompt"] is None
    assert result["source_quote"] == QUOTE
    payload = json.loads(provider.invoke.call_args.args[0][-1].content)
    assert payload["answer"] == final_answer
    assert payload["previous_turn"] == {"answer": first_answer, "feedback": first["feedback"], "next_prompt": first["next_prompt"]}
