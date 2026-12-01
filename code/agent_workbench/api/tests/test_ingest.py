"""保护真实 Docling 导入、Hybrid 切分与图输出；不把助手测试算作用户 PASS。

后续修改导入核心或升级依赖时复跑，保护来源、PDF 页位置、代码、token 预算及片段/目录卡保存读回：
    .venv/Scripts/python.exe -m pytest code/agent_workbench/api/tests/test_ingest.py -q
真实三格式比较原顺序与反序导入；边界资料使用 tmp_path，来源故障使用内存注入，无模型调用。
"""

from collections import defaultdict
from copy import deepcopy
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import socket
import sys
from unittest.mock import Mock

from langchain_core.documents import Document
import pytest
import tiktoken


@pytest.fixture(scope="session")
def tokenizer_cache(tmp_path_factory):
    # Upstream verifies the BPE table's SHA-256 before parsing. Use its URL-based cache key.
    table = gzip.decompress((Path(__file__).parent / "fixtures/cl100k_base.tiktoken.gz").read_bytes())
    url = "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
    directory = tmp_path_factory.mktemp("offline-tokenizer")
    (directory / hashlib.sha1(url.encode()).hexdigest()).write_bytes(table)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TIKTOKEN_CACHE_DIR", str(directory))
        tiktoken.get_encoding("cl100k_base")
        yield


@pytest.fixture(autouse=True)
def no_network(monkeypatch, tokenizer_cache):
    forbidden = Mock(side_effect=AssertionError("ingest tests must not access the network"))
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    yield
    forbidden.assert_not_called()


@pytest.fixture
def core(no_network, tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[3] / "stage6/engineering_docs_rag/ingest.py"
    name = "workbench_ingest_tests"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    # 当前及后续保存节点只写 pytest 临时目录，避免测试污染实际导入记录。
    monkeypatch.setattr(module, "STORE_DIR", tmp_path / "ingest_store" / "chunks")
    yield module
    sys.modules.pop(name, None)


def assert_documents_fit_budget(core, documents):
    tokenizer = core.create_chunker().tokenizer
    assert tokenizer.get_tokenizer().name == core.TOKENIZER_ENCODING
    assert tokenizer.get_max_tokens() == core.CHUNK_MAX_TOKENS
    assert documents
    for document in documents:
        assert isinstance(document, Document)
        assert document.page_content.strip()
        # 包括 contextualize 添加的标题；不是只计算 chunk.text 或 Python 字符数。
        assert tokenizer.count_tokens(document.page_content) <= core.CHUNK_MAX_TOKENS
        assert document.metadata["dl_meta"]["doc_items"]
        assert "start_index" not in document.metadata
        json.dumps(document.metadata, ensure_ascii=False)


def expected_import_fingerprint(core, source):
    path = Path(source)
    info = core.DOCUMENT_CATALOG[str(source)]
    return {
        "source": str(source),
        "content_hash": hashlib.sha256(path.read_bytes()).hexdigest(),
        "title": info["title"],
        "version": info["version"],
        "processing_version": core.PROCESSING_VERSION,
        "tokenizer": core.TOKENIZER_ENCODING,
        "max_tokens": core.CHUNK_MAX_TOKENS,
    }


def load_temporary_markdown(core, tmp_path, monkeypatch, text):
    path = tmp_path / "boundary.md"
    path.write_text(text, encoding="utf-8")
    source = str(path)
    monkeypatch.setitem(core.DOCUMENT_CATALOG, source, {
        "title": "测试资料", "version": "test",
        "document_id": "test-team:boundary", "tenant": "test-team",
    })
    documents = core.build_ingest_graph().invoke({"file_path": [source], "documents": []})["documents"]
    assert_documents_fit_budget(core, documents)
    assert all(document.metadata["source"] == source for document in documents)
    return documents


def test_real_three_format_graph_preserves_content_versions_and_pdf_provenance(core, monkeypatch):
    converted = {}
    real_convert = core.DOCUMENT_CONVERTER.convert

    def capture_conversion(*args, **kwargs):
        result = real_convert(*args, **kwargs)
        converted[str(kwargs.get("source", args[0] if args else ""))] = result.document
        return result

    monkeypatch.setattr(core.DOCUMENT_CONVERTER, "convert", capture_conversion)
    state = deepcopy(core.INITIAL_STATE)
    original_state = deepcopy(state)
    updates = list(core.build_ingest_graph().stream(state, stream_mode="updates"))
    assert [next(iter(update)) for update in updates] == [
        "load_and_chunk_documents", "enrich_documents", "prepare_document_records", "store_documents",
        "finalize_document_records",
    ]
    parsed = updates[0]["load_and_chunk_documents"]["documents"]
    enriched_documents = updates[1]["enrich_documents"]["documents"]
    prepared = updates[2]["prepare_document_records"]
    documents = updates[3]["store_documents"]["documents"]
    assert len(parsed) == len(enriched_documents) == len(documents)
    for raw, enriched, restored in zip(parsed, enriched_documents, documents):
        assert raw is not enriched
        assert raw.metadata is not enriched.metadata
        assert not {"title", "version", "document_id", "tenant", "content_hash"} & raw.metadata.keys()
        assert raw.page_content == enriched.page_content
        assert raw.metadata["dl_meta"] == enriched.metadata["dl_meta"]
        assert restored is not enriched
        assert restored.model_dump() == enriched.model_dump()
    assert state == original_state
    assert_documents_fit_budget(core, documents)

    by_source = defaultdict(list)
    for document in documents:
        source = document.metadata["source"]
        info = core.DOCUMENT_CATALOG[source]
        assert isinstance(document.id, str) and re.fullmatch(r"[0-9a-f]{64}", document.id)
        assert document.metadata["chunk_id"] == document.id
        assert {key: document.metadata[key] for key in ("title", "version", "document_id", "tenant")} == {
            key: info[key] for key in ("title", "version", "document_id", "tenant")
        }
        by_source[source].append(document)
    assert set(by_source) == set(core.DOCUMENT_CATALOG) == set(converted)
    expected_cards = {}
    for source, parts in by_source.items():
        info = core.DOCUMENT_CATALOG[source]
        key = core.compute_document_key(info["tenant"], info["document_id"])
        expected_cards[key] = {
            "tenant": info["tenant"], "document_id": info["document_id"],
            "chunk_ids": [part.id for part in parts],
            "import_fingerprint": expected_import_fingerprint(core, source),
        }
    assert prepared["document_records"] == expected_cards
    assert prepared["previous_document_records"] == dict.fromkeys(expected_cards)
    final_cards = {key: {**card, "pending_delete_ids": []} for key, card in expected_cards.items()}
    chunk_ids = [doc.id for doc in documents]

    def assert_persisted_import():
        records = core.LocalFileStore(core.STORE_DIR.parent / "records")
        assert set(records.yield_keys()) == set(final_cards)
        for card in final_cards.values():
            assert core.read_document_record(card["tenant"], card["document_id"]) == card
        chunks = core.create_kv_docstore(core.LocalFileStore(core.STORE_DIR))
        assert set(chunks.yield_keys()) == set(chunk_ids)
        assert chunks.mget(chunk_ids) == documents

    assert_persisted_import()
    assert len({document.id for document in documents}) == len(documents)
    for source, parts in by_source.items():
        expected_hash = hashlib.sha256(Path(source).read_bytes()).hexdigest()
        assert {part.metadata["content_hash"] for part in parts} == {expected_hash}
        assert [part.metadata["chunk_index"] for part in parts] == list(range(len(parts)))

    reordered_state = {"file_path": list(reversed(state["file_path"])), "documents": []}
    repeated_import = core.build_ingest_graph().invoke(reordered_state)
    assert repeated_import["previous_document_records"] == final_cards
    assert_persisted_import()
    reordered = repeated_import["documents"]
    expected_chunks = {
        (doc.metadata["document_id"], doc.metadata["chunk_index"]): doc.model_dump()
        for doc in documents
    }
    assert len(expected_chunks) == len(documents) == len(reordered)
    assert {
        (doc.metadata["document_id"], doc.metadata["chunk_index"]): doc.model_dump()
        for doc in reordered
    } == expected_chunks

    expected = {
        "quickstart.md": ("TICKET_ENV=local", "TICKET_PORT=8000", "CONFIG_MISSING"),
        "config.txt": ("TICKET_ENV=local", "TICKET_PORT=8000", "CONFIG_MISSING"),
        "handover.pdf": ("TICKET_PORT=8100", "HANDOVER_READY", "回退到 1.0", "8000"),
    }
    for source, parts in by_source.items():
        # Markdown 导出可转义下划线；配置的实际字符和值必须仍完整。
        content = "\n".join(part.page_content for part in parts).replace("\\_", "_")
        assert all(value in content for value in expected[Path(source).name])

    pdf_source = next(source for source in by_source if source.endswith(".pdf"))
    real_items = {item.self_ref: item for item, _ in converted[pdf_source].iterate_items()}
    seen_pages = set()
    for part in by_source[pdf_source]:
        for item in part.metadata["dl_meta"]["doc_items"]:
            real_item = real_items[item["self_ref"]]
            expected_prov = [prov.model_dump(mode="json", by_alias=True, exclude_none=True) for prov in real_item.prov]
            assert item["prov"] == expected_prov
            assert item["prov"]
            seen_pages.update(prov["page_no"] for prov in item["prov"])
            if "HANDOVER_READY" in getattr(real_item, "text", ""):
                assert {prov["page_no"] for prov in item["prov"]} == {2}
            if "TICKET_PORT=8100" in getattr(real_item, "text", ""):
                assert {prov["page_no"] for prov in item["prov"]} == {1}
    assert seen_pages == {1, 2}
    for marker, page_no in (("HANDOVER_READY", 2), ("TICKET_PORT=8100", 1)):
        marked_parts = [part for part in by_source[pdf_source] if marker in part.page_content]
        assert marked_parts
        for part in marked_parts:
            supporting_items = [real_items[item["self_ref"]] for item in part.metadata["dl_meta"]["doc_items"]]
            assert any(marker in getattr(item, "text", "") and any(prov.page_no == page_no for prov in item.prov) for item in supporting_items)


def test_failed_replacements_preserve_previous_cards_and_chunks(core, monkeypatch, tmp_path):
    paths = [tmp_path / name for name in ("empty.md", "broken.pdf", "good.txt")]
    paths[0].write_text("Keep empty document history.", encoding="utf-8")
    paths[1].write_bytes(core.SAMPLE_PATH.with_name("handover.pdf").read_bytes())
    paths[2].write_text("First version.", encoding="utf-8")
    for path in paths:
        monkeypatch.setitem(core.DOCUMENT_CATALOG, str(path),
                            {"tenant": "isolated", "document_id": path.stem, "title": path.stem, "version": "1"})
    graph = core.build_ingest_graph()
    state = {"file_path": list(map(str, paths)), "documents": []}
    graph.invoke(state)
    previous = [core.read_document_record("isolated", path.stem) for path in paths]
    paths[0].write_text(" \n ", encoding="utf-8")
    paths[1].write_bytes(b"%PDF-1.7 broken file")
    paths[2].write_text("Healthy replacement.", encoding="utf-8")
    result = graph.invoke(state)
    assert [(err["file_name"], err["code"]) for err in result["file_errors"]] == [
        ("empty.md", "EMPTY_CONTENT"), ("broken.pdf", "PARSE_FAILED")]
    assert all(err["tenant"] == "isolated" for err in result["file_errors"])
    for path, card in zip(paths[:2], previous[:2]):
        assert core.read_document_record("isolated", path.stem) == card
        assert all(core.create_kv_docstore(core.LocalFileStore(core.STORE_DIR)).mget(card["chunk_ids"]))
    assert "Healthy replacement." in result["documents"][0].page_content
    assert core.read_document_record("isolated", "good") != previous[2]


def test_interrupted_replacement_resumes_pending_deletions(core, monkeypatch, tmp_path):
    path = tmp_path / "revision.md"
    path.write_text("Original configuration", encoding="utf-8")
    monkeypatch.setitem(core.DOCUMENT_CATALOG, str(path), {"tenant": "r", "document_id": "doc",
                                                          "title": "revision", "version": "1"})
    graph = core.build_ingest_graph()
    state = {"file_path": [str(path)], "documents": []}
    graph.invoke(state)
    old_ids = core.read_document_record("r", "doc")["chunk_ids"]
    path.write_text("Replacement configuration", encoding="utf-8")
    with monkeypatch.context() as scoped:
        scoped.setattr(core.LocalFileStore, "mdelete", Mock(side_effect=OSError("interrupted cleanup")))
        with pytest.raises(OSError, match="interrupted cleanup"):
            graph.invoke(state)
    assert core.read_document_record("r", "doc")["pending_delete_ids"] == old_ids
    graph.invoke(state)
    assert core.read_document_record("r", "doc")["pending_delete_ids"] == []
    assert core.create_kv_docstore(core.LocalFileStore(core.STORE_DIR)).mget(old_ids) == [None] * len(old_ids)


def test_store_returns_actual_reads_and_persists_without_duplicate_keys(core, monkeypatch):
    documents = [
        Document(
            id=marker * 64,
            page_content=f'# 中文资料 {marker}\n\ndef ready():\n    return "你好"\n',
            metadata={
                "chunk_id": marker * 64, "document_id": "demo-team:stored",
                "tenant": "demo-team", "source": "fixture.md", "version": "1.0",
                "dl_meta": {"doc_items": [{"self_ref": "#/texts/1", "prov": [{"page_no": 1}, {"page_no": 2}]}]},
            },
        )
        for marker in ("b", "a")
    ]
    original = deepcopy(documents)
    real_factory = core.create_kv_docstore
    read_batches = []

    def observe_store(byte_store):
        store = real_factory(byte_store)
        real_mget = store.mget

        def observe_read(keys):
            restored = real_mget(keys)
            read_batches.append(restored)
            return restored

        monkeypatch.setattr(store, "mget", observe_read)
        return store

    monkeypatch.setattr(core, "create_kv_docstore", observe_store)
    for batch in (documents, list(reversed(documents))):
        restored = core.store_documents({"file_path": [], "documents": batch})["documents"]
        assert len(restored) == len(batch) == len(read_batches[-1])
        assert all(actual is read for actual, read in zip(restored, read_batches[-1]))
        assert [doc.model_dump() for doc in restored] == [doc.model_dump() for doc in batch]
    assert documents == original

    # 重新创建真实存储对象，必须仍能从给定目录取回完整资料；不能依赖原对象内存。
    reopened = real_factory(core.LocalFileStore(core.STORE_DIR))
    ids = [doc.id for doc in documents]
    assert set(reopened.yield_keys()) == set(ids)
    assert list(core.STORE_DIR.iterdir())
    assert [doc.model_dump() for doc in reopened.mget(ids)] == [doc.model_dump() for doc in original]
    assert reopened.mget(["0" * 64]) == [None]


def test_store_rejects_a_missing_read_instead_of_returning_partial_success(core, monkeypatch):
    real_factory = core.create_kv_docstore
    reads = []

    def inject_missing_read(byte_store):
        store = real_factory(byte_store)
        real_mget = store.mget

        def missing_read(keys):
            restored = real_mget(keys)
            reads.append(list(keys))
            restored[-1] = None  # 离线故障注入：模拟本次应有的某片读回缺失。
            return restored

        monkeypatch.setattr(store, "mget", missing_read)
        return store

    monkeypatch.setattr(core, "create_kv_docstore", inject_missing_read)
    documents = [Document(id=marker * 64, page_content=marker) for marker in ("a", "b")]
    with pytest.raises(ValueError):
        core.store_documents({"file_path": [], "documents": documents})
    assert reads == [[doc.id for doc in documents]]


def test_document_records_preserve_identity_and_persist_complete_values(core):
    record = {
        "tenant": "demo-team",
        "document_id": "demo-team:quickstart",
        "chunk_ids": ["a" * 64, "b" * 64],
        "title": "配置说明\n版本一",
    }
    original = deepcopy(record)
    key = core.compute_document_key(record["tenant"], record["document_id"])
    assert re.fullmatch(r"[0-9a-f]{64}", key)
    assert core.compute_document_key(record["tenant"], record["document_id"]) == key
    assert core.compute_document_key("demo-team", "another-document") != key
    # 两个字段的边界必须保留，不能直接拼接后导致不同身份共用一条记录。
    assert core.compute_document_key("ab", "c") != core.compute_document_key("a", "bc")

    for candidate in (record, dict(reversed(list(record.items())))):
        restored = core.write_document_record(candidate)
        assert restored == original
        assert restored is not candidate
        assert restored["chunk_ids"] is not candidate["chunk_ids"]
    assert record == original

    changed = {**record, "chunk_ids": ["c" * 64], "title": "配置说明\n版本二"}
    assert core.write_document_record(changed) == changed
    reopened = core.LocalFileStore(core.STORE_DIR.parent / "records")
    assert set(reopened.yield_keys()) == {key}
    assert json.loads(reopened.mget([key])[0].decode("utf-8")) == changed

    another_team = {**record, "tenant": "other-team"}
    another_key = core.compute_document_key(another_team["tenant"], another_team["document_id"])
    assert another_key != key
    assert core.write_document_record(another_team) == another_team
    assert set(reopened.yield_keys()) == {key, another_key}
    assert [
        json.loads(value.decode("utf-8"))
        for value in reopened.mget([key, another_key])
    ] == [changed, another_team]
    assert not core.STORE_DIR.exists()  # 写目录卡不会顺带写入或删除正文片段。
    assert record == original


def test_read_reusable_chunks_returns_card_order_or_none_if_incomplete(core):
    source = str(core.SAMPLE_PATH)
    info = core.DOCUMENT_CATALOG[source]
    fingerprint = core.build_import_fingerprint(source)
    first = Document(id="first", page_content="first body", metadata={"source": source})
    middle = Document(id="middle", page_content="middle body", metadata={"source": source})
    last = Document(id="last", page_content="last body", metadata={"source": source})
    store = core.create_kv_docstore(core.LocalFileStore(core.STORE_DIR))
    store.mset([(doc.id, doc) for doc in (first, middle, last)])
    core.write_document_record({
        "tenant": info["tenant"], "document_id": info["document_id"],
        "chunk_ids": [last.id, middle.id, first.id], "import_fingerprint": fingerprint,
    })

    args = (info["tenant"], info["document_id"], fingerprint)
    assert core.read_reusable_chunks(*args) == [last, middle, first]
    store.mdelete([middle.id])
    assert core.read_reusable_chunks(*args) is None


@pytest.mark.parametrize("hit_positions", [(0, 2), (0, 1, 2), ()], ids=["mixed", "all-hit", "all-miss"])
def test_plan_import_files_partitions_paths_and_keeps_all_fingerprints(core, hit_positions):
    paths = list(reversed(core.DOCUMENT_CATALOG))
    original_paths = paths.copy()
    fingerprints = {}
    cached = {}
    store = core.create_kv_docstore(core.LocalFileStore(core.STORE_DIR))
    for position, source in enumerate(paths):
        info = core.DOCUMENT_CATALOG[source]
        identity = {"tenant": info["tenant"], "document_id": info["document_id"]}
        fingerprint = core.build_import_fingerprint(source)
        fingerprints[core.compute_document_key(**identity)] = fingerprint
        if position in hit_positions:
            doc = Document(id=f"chunk-{position}", page_content=info["title"], metadata={"source": source})
            store.mset([(doc.id, doc)])
            core.write_document_record({**identity, "chunk_ids": [doc.id], "import_fingerprint": fingerprint})
            cached[source] = [doc]

    assert core.plan_import_files(paths) == {
        "paths_to_parse": [path for path in original_paths if path not in cached],
        "reused_chunks_by_path": cached,
        "import_fingerprints": fingerprints,
    }
    assert paths == original_paths


@pytest.mark.parametrize("missing", [False, True])
def test_document_record_uses_the_actual_read_and_rejects_missing(core, monkeypatch, missing):
    record = {
        "tenant": "demo-team", "document_id": "demo-team:quickstart",
        "chunk_ids": ["a" * 64],
    }
    original = deepcopy(record)
    real_store = core.LocalFileStore
    requested = []
    observed = []

    def inject_read_result(root_path):
        store = real_store(root_path)
        real_mget = store.mget

        def altered_read(keys):
            values = real_mget(keys)
            requested.append(list(keys))
            # 真实落盘后仅替换读回值：离线验证使用返回内容及缺失分支。
            value = json.loads(values[0].decode("utf-8"))
            observed.append(value)
            return [None] if missing else [
                json.dumps({**value, "read_marker": "来自读回"}).encode("utf-8")
            ]

        monkeypatch.setattr(store, "mget", altered_read)
        return store

    monkeypatch.setattr(core, "LocalFileStore", inject_read_result)
    if missing:
        with pytest.raises(ValueError):
            core.write_document_record(record)
    else:
        assert core.write_document_record(record) == {**record, "read_marker": "来自读回"}
    key = core.compute_document_key(record["tenant"], record["document_id"])
    assert requested == [[key]]
    assert observed == [original]
    assert record == original


@pytest.mark.parametrize("second_owner", [("red", "config"), ("blue", "quickstart")])
def test_prepare_document_records_interleaved(core, monkeypatch, second_owner):
    first_owner = ("red", "quickstart")
    first_key = core.compute_document_key(*first_owner)
    second_key = core.compute_document_key(*second_owner)
    old = {"tenant": "red", "document_id": "quickstart", "chunk_ids": ["A0"]}
    core.write_document_record(old)
    records = core.STORE_DIR.parent / "records"
    old_file = records / first_key
    original_bytes, original_mtime = old_file.read_bytes(), old_file.stat().st_mtime_ns
    documents = [
        Document(id=part, page_content=part, metadata={"tenant": tenant, "document_id": doc_id})
        for part, (tenant, doc_id) in [("A1", first_owner), ("B1", second_owner), ("A2", first_owner)]
    ]
    state = {**deepcopy(core.INITIAL_STATE), "documents": documents}
    original_state = deepcopy(state)
    read = Mock(wraps=core.read_document_record)
    monkeypatch.setattr(core, "read_document_record", read)

    result = core.prepare_document_records(state)
    assert sorted(call.args for call in read.call_args_list) == sorted([first_owner, second_owner])
    assert state == original_state
    assert list(records.iterdir()) == [old_file]
    assert (old_file.read_bytes(), old_file.stat().st_mtime_ns) == (original_bytes, original_mtime)
    assert not core.STORE_DIR.exists()
    assert set(result) == {"document_records", "previous_document_records"}
    previous = result["previous_document_records"]
    current = result["document_records"]
    assert previous == {first_key: old, second_key: None}
    assert set(current) == {first_key, second_key}
    assert current[first_key]["chunk_ids"] == ["A1", "A2"]
    assert current[second_key]["chunk_ids"] == ["B1"]
    assert current[first_key]["chunk_ids"] is not previous[first_key]["chunk_ids"]
    assert (current[first_key]["tenant"], current[first_key]["document_id"]) == first_owner
    assert (current[second_key]["tenant"], current[second_key]["document_id"]) == second_owner


def test_prepare_document_records_empty_preserves_existing_card(core, monkeypatch):
    old = {"tenant": "red", "document_id": "quickstart", "chunk_ids": ["A0"]}
    core.write_document_record(old)
    old_file = core.STORE_DIR.parent / "records" / core.compute_document_key("red", "quickstart")
    snapshot = old_file.read_bytes(), old_file.stat().st_mtime_ns
    read = Mock(wraps=core.read_document_record)
    monkeypatch.setattr(core, "read_document_record", read)
    state = deepcopy(core.INITIAL_STATE)
    state["file_path"] = []
    before = deepcopy(state)
    assert core.prepare_document_records(state) == {"document_records": {}, "previous_document_records": {}}
    read.assert_not_called()
    assert state == before
    assert list(old_file.parent.iterdir()) == [old_file]
    assert (old_file.read_bytes(), old_file.stat().st_mtime_ns) == snapshot
    assert not core.STORE_DIR.exists()


def test_prepare_document_records_propagates_corrupt_old_card(core):
    store = core.LocalFileStore(core.STORE_DIR.parent / "records")
    key = core.compute_document_key("red", "quickstart")
    store.mset([(key, b"{")])
    doc = Document(id="A1", page_content="A1", metadata={"tenant": "red", "document_id": "quickstart"})
    state = {**deepcopy(core.INITIAL_STATE), "documents": [doc]}
    before = deepcopy(state)
    with pytest.raises(json.JSONDecodeError):
        core.prepare_document_records(state)
    assert state == before
    assert store.mget([key]) == [b"{"]


def test_graph_reimport_preserves_chunk_ids_for_same_document_id_across_tenants(core, tmp_path, monkeypatch):
    paths = []
    for tenant in ("red", "blue"):
        path = tmp_path / tenant / "guide.md"
        path.parent.mkdir()
        path.write_text(f"# Guide\n\nInstructions for {tenant}.\n", encoding="utf-8")
        monkeypatch.setitem(core.DOCUMENT_CATALOG, str(path), {
            "title": "Guide", "version": "1", "tenant": tenant, "document_id": "guide",
        })
        paths.append(str(path))

    graph = core.build_ingest_graph()

    def import_and_read(source_paths):
        documents = graph.invoke({"file_path": source_paths, "documents": []})["documents"]
        assert len(documents) == 2
        chunks = {}
        for doc in documents:
            tenant = doc.metadata["tenant"]
            assert core.read_document_record(tenant, "guide") == {
                "tenant": tenant, "document_id": "guide", "chunk_ids": [doc.id], "pending_delete_ids": [],
                "import_fingerprint": expected_import_fingerprint(core, tmp_path / tenant / "guide.md"),
            }
            chunks[tenant] = (doc.metadata["chunk_index"], doc.id)
        assert set(chunks) == {"red", "blue"}
        return chunks

    first = import_and_read(paths)
    repeated = import_and_read(list(reversed(paths)))
    assert repeated == first
    assert all(index == 0 for index, _ in first.values())


def test_chunk_indexes_follow_each_document_and_reset_per_call(core):
    first_source, second_source = list(core.DOCUMENT_CATALOG)[:2]
    raw = [
        Document(page_content="相同正文", metadata={"source": source})
        for source in (first_source, second_source, first_source, second_source)
    ]
    original = deepcopy(raw)
    state = {"file_path": [first_source, second_source], "documents": raw}
    previous_ids = None
    for _ in range(2):
        result = core.enrich_documents(state)["documents"]
        assert [doc.metadata["chunk_index"] for doc in result] == [0, 0, 1, 1]
        assert [doc.metadata["document_id"] for doc in result] == [
            core.DOCUMENT_CATALOG[doc.metadata["source"]]["document_id"] for doc in raw
        ]
        assert raw == original
        assert all(before is not after for before, after in zip(raw, result))
        ids = [doc.id for doc in result]
        assert len(set(ids)) == len(result)
        assert all(doc.id == doc.metadata["chunk_id"] for doc in result)
        if previous_ids is not None:
            assert ids == previous_ids
        previous_ids = ids


def test_graph_updates_changed_source_and_preserves_other_document(core, tmp_path, monkeypatch):
    runbook = tmp_path / "runbook.md"
    notes = tmp_path / "notes.md"
    runbook.write_text("# Old install\n\nInstall build 1.\n\n# Old deploy\n\nDeploy build 1.\n", encoding="utf-8")
    notes.write_text("# Notes\n\nKeep this procedure.\n", encoding="utf-8")
    for path in (runbook, notes):
        monkeypatch.setitem(core.DOCUMENT_CATALOG, str(path), {
            "title": path.stem, "tenant": "ops", "document_id": path.stem, "version": "test",
        })
    graph = core.build_ingest_graph()
    initial = graph.invoke({"file_path": [str(runbook), str(notes)], "documents": []})["documents"]
    old_chunks = [doc for doc in initial if doc.metadata["source"] == str(runbook)]
    other_chunks = [doc for doc in initial if doc.metadata["source"] == str(notes)]
    old_ids = [doc.id for doc in old_chunks]
    other_ids = [doc.id for doc in other_chunks]
    assert len(old_ids) >= 2 and other_ids
    store = core.create_kv_docstore(core.LocalFileStore(core.STORE_DIR))
    assert store.mget(old_ids) == old_chunks
    other_card = core.read_document_record("ops", "notes")
    assert other_card == {
        "tenant": "ops", "document_id": "notes", "chunk_ids": other_ids, "pending_delete_ids": [],
        "import_fingerprint": expected_import_fingerprint(core, notes),
    }

    runbook.write_text("# Current deploy\n\nDeploy build 2.\n", encoding="utf-8")
    updated = graph.invoke({"file_path": [str(runbook)], "documents": []})["documents"]
    current_ids = [doc.id for doc in updated]
    assert any("Deploy build 2" in doc.page_content for doc in updated)
    assert set(old_ids).isdisjoint(current_ids)
    assert core.read_document_record("ops", "runbook") == {
        "tenant": "ops", "document_id": "runbook", "chunk_ids": current_ids, "pending_delete_ids": [],
        "import_fingerprint": expected_import_fingerprint(core, runbook),
    }
    assert store.mget(current_ids) == updated
    assert store.mget(old_ids) == [None] * len(old_ids)
    assert core.read_document_record("ops", "notes") == other_card
    assert store.mget(other_ids) == other_chunks


def test_chunk_ids_change_with_source_and_processing_configuration(core, tmp_path, monkeypatch):
    baseline_text = "# 编号验证\n\nTICKET_PORT=8000\n"
    baseline = load_temporary_markdown(core, tmp_path, monkeypatch, baseline_text)
    assert len(baseline) == 1
    initial = baseline[0]
    assert initial.id == initial.metadata["chunk_id"]

    changed_text = load_temporary_markdown(core, tmp_path, monkeypatch, baseline_text.replace("8000", "8100"))[0]
    assert changed_text.metadata["document_id"] == initial.metadata["document_id"]
    assert changed_text.metadata["content_hash"] != initial.metadata["content_hash"]
    assert changed_text.id == changed_text.metadata["chunk_id"]
    assert changed_text.id != initial.id

    for field, value in (("CHUNK_MAX_TOKENS", 128), ("PROCESSING_VERSION", "docling-hybrid-v2")):
        with monkeypatch.context() as configuration:
            configuration.setattr(core, field, value)
            changed = load_temporary_markdown(core, tmp_path, monkeypatch, baseline_text)[0]
            assert changed.metadata["content_hash"] == initial.metadata["content_hash"]
            assert changed.metadata["document_id"] == initial.metadata["document_id"]
            assert changed.id == changed.metadata["chunk_id"]
            assert changed.id != initial.id


def test_short_python_keeps_nested_indentation(core, tmp_path, monkeypatch):
    code = 'def ready():\n    if True:\n        return "HANDOVER_READY"'
    documents = load_temporary_markdown(core, tmp_path, monkeypatch, f"# 启动检查\n\n```python\n{code}\n```\n")
    assert any(code in document.page_content for document in documents)
    assert any("启动检查" in document.metadata["dl_meta"].get("headings", []) for document in documents)


def test_repeated_text_keeps_distinct_section_references(core, tmp_path, monkeypatch):
    repeated = "运行 deploy 命令。"
    documents = load_temporary_markdown(
        core, tmp_path, monkeypatch,
        f"# 操作条件\n\n## 生产环境需审批\n\n{repeated}\n\n## 演练环境免审批\n\n{repeated}\n",
    )
    references = {}
    for heading in ("生产环境需审批", "演练环境免审批"):
        parts = [doc for doc in documents if heading in doc.metadata["dl_meta"].get("headings", [])]
        assert parts and any(repeated in part.page_content for part in parts)
        references[heading] = {item["self_ref"] for part in parts for item in part.metadata["dl_meta"]["doc_items"]}
    assert references["生产环境需审批"].isdisjoint(references["演练环境免审批"])


def test_long_python_keeps_all_lines_and_shared_original_item(core, tmp_path, monkeypatch):
    lines = [f"    value_{index} = {index}" for index in range(50)]
    source_code = "def values():\n" + "\n".join(lines)
    documents = load_temporary_markdown(core, tmp_path, monkeypatch, f"# 长代码\n\n```python\n{source_code}\n```\n")
    assert len(documents) > 1
    output_lines = [line for doc in documents for line in doc.page_content.splitlines()]
    assert [line for line in output_lines if line.startswith("    value_")] == lines
    item_refs = {item["self_ref"] for doc in documents for item in doc.metadata["dl_meta"]["doc_items"]}
    assert len(item_refs) == 1
    # item 引用描述原代码块，不是每片精确字符范围；不承诺每个切片的围栏单独闭合。


@pytest.mark.parametrize("metadata", [{}, {"source": "unregistered.md"}], ids=["missing-source", "unregistered-source"])
def test_missing_or_unregistered_source_is_rejected(core, monkeypatch, metadata):
    injected_loader = Mock()
    parsed = [
        Document(page_content="registered fixture", metadata={"source": str(core.SAMPLE_PATH)}),
        Document(page_content="injected fixture", metadata=metadata),
    ]
    original = deepcopy(parsed)
    injected_loader.load.return_value = parsed
    monkeypatch.setattr(core, "DoclingLoader", Mock(return_value=injected_loader))
    with pytest.raises(ValueError):
        core.build_ingest_graph().invoke(deepcopy(core.INITIAL_STATE))
    assert parsed == original  # 后一片无效时，也不能把前一阶段的一部分数据改掉。


@pytest.mark.parametrize("operation", ["mset", "mget"])
def test_graph_keeps_old_card_and_chunks_on_store_failure(core, tmp_path, monkeypatch, operation):
    old_docs = load_temporary_markdown(core, tmp_path, monkeypatch, "# Settings\n\nPort 8000.\n")
    source = old_docs[0].metadata["source"]
    info = core.DOCUMENT_CATALOG[source]
    old_ids = [doc.id for doc in old_docs]
    old_card = core.read_document_record(info["tenant"], info["document_id"])
    assert old_card["chunk_ids"] == old_ids
    Path(source).write_text("# Settings\n\nPort 9000.\n", encoding="utf-8")
    chunk_store = core.create_kv_docstore(core.LocalFileStore(core.STORE_DIR))

    def unexpected_finalize(state):
        pytest.fail("finalize_document_records ran after a chunk storage failure")

    with monkeypatch.context() as fault:
        fault.setattr(core, "finalize_document_records", unexpected_finalize)
        fault.setattr(core, "create_kv_docstore", lambda store: chunk_store)
        if operation == "mset":
            error, message = OSError, "injected chunk write failure"
            injected = Mock(side_effect=OSError(message))
        else:
            error, message = ValueError, "Some documents are missing"
            injected = Mock(side_effect=lambda keys: [None] * len(keys))
        fault.setattr(chunk_store, operation, injected)
        with pytest.raises(error, match=message):
            core.build_ingest_graph().invoke({"file_path": [source], "documents": []})
        injected.assert_called_once()

    assert core.read_document_record(info["tenant"], info["document_id"]) == old_card
    assert chunk_store.mget(old_ids) == old_docs


def file_contents(directory):
    return {path: path.read_bytes() for path in directory.rglob("*") if path.is_file()}


@pytest.fixture
def deletion_files(core, tmp_path, monkeypatch):
    chunks = core.create_kv_docstore(core.LocalFileStore(core.STORE_DIR))
    for tenant, document_id, current, pending in [
        ("red", "guide", ["R2", "R3"], ["R1", "R2"]),
        ("red", "notes", ["N1"], []),
        ("blue", "guide", ["B1"], []),
    ]:
        source = tmp_path / tenant / f"{document_id}.md"
        source.parent.mkdir(exist_ok=True)
        source.write_text(f"# {tenant} {document_id}\n", encoding="utf-8")
        info = {"tenant": tenant, "document_id": document_id, "title": document_id, "version": "1"}
        monkeypatch.setitem(core.DOCUMENT_CATALOG, str(source), info)
        for key in set(current + pending):
            doc = Document(id=key, page_content=key, metadata={**info, "source": str(source)})
            chunks.mset([(key, doc)])
        core.write_document_record({
            "tenant": tenant, "document_id": document_id, "chunk_ids": current, "pending_delete_ids": pending,
        })
    return file_contents(tmp_path)


@pytest.mark.parametrize("failure", [None, "second-chunk", "record"], ids=["normal", "partial-chunks", "record"])
def test_delete_document_preserves_neighbors_and_allows_retry(core, tmp_path, monkeypatch, deletion_files, failure):
    target_ids = ["R1", "R2", "R3"]
    chunks = core.create_kv_docstore(core.LocalFileStore(core.STORE_DIR))
    record_path = core.STORE_DIR.parent / "records" / core.compute_document_key("red", "guide")
    chunk_paths = {core.STORE_DIR / key for key in target_ids}
    assert chunk_paths | {record_path} <= deletion_files.keys()
    assert core.delete_document("red", "absent") is None
    assert file_contents(tmp_path) == deletion_files

    if failure is not None:
        real_unlink = Path.unlink
        removed_chunks = []

        def interrupt_unlink(path, *args, **kwargs):
            if failure == "second-chunk" and path in chunk_paths and removed_chunks:
                raise OSError("interrupted chunk removal")
            if failure == "record" and path == record_path:
                raise OSError("interrupted record removal")
            real_unlink(path, *args, **kwargs)
            if path in chunk_paths:
                removed_chunks.append(path)

        with monkeypatch.context() as fault:
            fault.setattr(Path, "unlink", interrupt_unlink)
            with pytest.raises(OSError, match="interrupted"):
                core.delete_document("red", "guide")

        expected_count = 1 if failure == "second-chunk" else len(target_ids)
        assert len(removed_chunks) == expected_count
        # 中断时，目录卡和余下的文件仍与删除前逐字节相同。
        assert file_contents(tmp_path) == {
            path: data for path, data in deletion_files.items() if path not in removed_chunks
        }

    assert core.delete_document("red", "guide") is None
    assert core.read_document_record("red", "guide") is None
    assert chunks.mget(target_ids) == [None] * len(target_ids)
    expected_files = {
        path: data for path, data in deletion_files.items() if path != record_path and path not in chunk_paths
    }
    assert file_contents(tmp_path) == expected_files
    assert core.delete_document("red", "guide") is None
    assert file_contents(tmp_path) == expected_files


@pytest.mark.parametrize("pending_field", [{}, {"pending_delete_ids": []}], ids=["legacy-card", "empty-pending"])
def test_delete_document_removes_empty_card(core, pending_field):
    core.write_document_record({"tenant": "red", "document_id": "empty", "chunk_ids": [], **pending_field})
    assert core.delete_document("red", "empty") is None
    assert core.read_document_record("red", "empty") is None


def test_delete_document_propagates_corrupt_card(core, tmp_path, deletion_files):
    records = core.LocalFileStore(core.STORE_DIR.parent / "records")
    records.mset([(core.compute_document_key("red", "guide"), b"{")])
    before = file_contents(tmp_path)
    with pytest.raises(json.JSONDecodeError):
        core.delete_document("red", "guide")
    assert file_contents(tmp_path) == before


def seed_previous_import(core, source, chunks):
    """直接用真实 Docling 和磁盘准备上次导入，复导场景可独立于待验整图运行。"""
    raw_parts = core.DoclingLoader(
        file_path=source, export_type=core.ExportType.DOC_CHUNKS,
        converter=core.DOCUMENT_CONVERTER, chunker=core.create_chunker(),
    ).load()
    info = core.DOCUMENT_CATALOG[source]
    fingerprint = core.build_import_fingerprint(source)
    parts = []
    for index, raw in enumerate(raw_parts):
        metadata = {**raw.metadata, **info, "content_hash": fingerprint["content_hash"], "chunk_index": index}
        chunk_id = core.compute_chunk_id(metadata)
        parts.append(raw.model_copy(update={"id": chunk_id, "metadata": {**metadata, "chunk_id": chunk_id}}))
    assert len(parts) >= 2
    chunks.mset([(doc.id, doc) for doc in parts])
    return core.write_document_record({
        "tenant": info["tenant"], "document_id": info["document_id"],
        "chunk_ids": [doc.id for doc in parts], "pending_delete_ids": [], "import_fingerprint": fingerprint,
    })


@pytest.mark.parametrize("scenario", ["first-import", "only-b-changed", "all-reused"])
def test_incremental_graph_returns_whole_batch_and_only_processes_changes(core, tmp_path, monkeypatch, scenario):
    from unittest.mock import patch

    # B 夹在两个可复用文件中间；倒序输入可同时识别按文件名排序、把命中项放到末尾等错误。
    sources = [str(tmp_path / f"{name}.md") for name in ("c", "b", "a")]
    changed = sources[1]
    previous = {}
    keys = {}
    chunks = core.create_kv_docstore(core.LocalFileStore(core.STORE_DIR))
    for source in sources:
        name = Path(source).stem
        Path(source).write_text(f"# Install {name}\n\nInstall build 1.\n\n# Run {name}\n\nRun build 1.\n", encoding="utf-8")
        monkeypatch.setitem(core.DOCUMENT_CATALOG, source, {
            "tenant": "ops", "document_id": name, "title": name, "version": "1",
        })
        key = keys[source] = core.compute_document_key("ops", name)
        previous[key] = None if scenario == "first-import" else seed_previous_import(core, source, chunks)
    if scenario == "only-b-changed":
        Path(changed).write_text("# Updated B\n\nDeploy build 2.\n", encoding="utf-8")
    to_parse = {"first-import": sources, "only-b-changed": [changed], "all-reused": []}[scenario]

    store_type = core.LocalFileStore
    with (
        patch.object(core, "DoclingLoader", wraps=core.DoclingLoader) as loader,
        patch.object(core.DOCUMENT_CONVERTER, "convert", wraps=core.DOCUMENT_CONVERTER.convert) as convert,
        patch.object(store_type, "mset", autospec=True, side_effect=store_type.mset) as writes,
        patch.object(store_type, "mdelete", autospec=True, side_effect=store_type.mdelete) as deletes,
    ):
        result = core.build_ingest_graph().invoke({"file_path": sources, "documents": []})

    assert [str(call.kwargs["source"]) for call in convert.call_args_list] == to_parse
    if not to_parse:
        loader.assert_not_called()
        writes.assert_not_called()
        deletes.assert_not_called()
    expected_parts = []
    new_ids = set()
    for source in sources:
        key = keys[source]
        card = core.read_document_record("ops", Path(source).stem)
        assert card["pending_delete_ids"] == []
        assert card["import_fingerprint"] == core.build_import_fingerprint(source)
        parts = chunks.mget(card["chunk_ids"])
        assert parts and all(part is not None for part in parts)
        assert [part.metadata["source"] for part in parts] == [source] * len(parts)
        assert [part.metadata["chunk_index"] for part in parts] == list(range(len(parts)))
        marker = "build 2" if scenario == "only-b-changed" and source == changed else "build 1"
        assert marker in " ".join(part.page_content for part in parts)
        if source in to_parse:
            new_ids.update(card["chunk_ids"])
        else:
            assert card == previous[key]
        expected_parts.extend(parts)
    assert result["documents"] == expected_parts
    assert result["previous_document_records"] == previous

    # 记录每次磁盘调用，包括空批次；分别检查片段键、目录卡键和真正删除的旧 B 片段。
    written = defaultdict(set)
    for call in writes.call_args_list:
        store, pairs = call.args
        assert pairs
        written[store.root_path].update(key for key, _ in pairs)
    expected_writes = {
        core.STORE_DIR: new_ids,
        core.STORE_DIR.parent / "records": {keys[source] for source in to_parse},
    } if to_parse else {}
    assert written == expected_writes
    old_b = previous[keys[changed]]["chunk_ids"] if scenario == "only-b-changed" else []
    deleted = []
    for call in deletes.call_args_list:
        store, deleted_keys = call.args
        assert store.root_path == core.STORE_DIR and deleted_keys
        deleted.extend(deleted_keys)
    assert sorted(deleted) == sorted(old_b)
    assert chunks.mget(old_b) == [None] * len(old_b)
