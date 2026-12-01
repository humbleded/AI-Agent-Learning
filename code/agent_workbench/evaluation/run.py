"""Run the fixed offline benchmark against the production ASGI app in an isolated temporary store."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
from time import perf_counter

from fastapi.testclient import TestClient


HERE = Path(__file__).resolve().parent
API = HERE.parent / "api"
sys.path.insert(0, str(API))
TENANT = "eval-suite"
MARKER = re.compile(r"\[(K\d+)\]")


def configure(path):
    # This executable is deliberately offline even on a machine configured for deployment.
    for key in list(os.environ):
        if key.startswith(("WORKBENCH_", "LANGSMITH_", "LANGCHAIN_")) or key in {"DEEPSEEK_API_KEY", "OPENAI_API_KEY"}:
            del os.environ[key]
    os.environ.update(WORKBENCH_STATE_DIR=str(path), WORKBENCH_DATA_DIR=str(path),
                      WORKBENCH_INCIDENT_DB=str(path / "incidents.sqlite3"),
                      WORKBENCH_VAULT_ROOT=str(path / "empty-vault"), WORKBENCH_VAULT_TENANT="unused",
                      WORKBENCH_ACCOUNTS_FILE=str(path / "accounts.json"), PYTHON_DOTENV_DISABLED="1",
                      LANGSMITH_TRACING="false")
    from platform_auth import password_hash
    password = secrets.token_urlsafe(32)
    hashed = password_hash(password)
    rows = [{"username": user, "tenant": TENANT, "role": role, "password_hash": hashed}
            for user, role in (("eval-reader", "admin"), ("eval-reviewer", "user"))]
    (path / "accounts.json").write_text(json.dumps(rows), encoding="utf-8")
    return password


def sign_in(client, name, password):
    reply = client.post("/api/auth/login", json={"username": name, "password": password})
    reply.raise_for_status()
    client.headers["Authorization"] = "Bearer " + reply.json()["access_token"]


def json_call(client, method, url, **kwargs):
    response = client.request(method, url, **kwargs)
    response.raise_for_status()
    return response.json()


def knowledge(client, question, mode, memory, documents):
    start = perf_counter()
    response = client.post("/api/knowledge/stream", json={"question": question, "mode": mode, "use_memory": memory})
    response.raise_for_status()
    events = []
    for frame in response.text.replace("\r\n", "\n").strip().split("\n\n"):
        name = next(line[7:] for line in frame.splitlines() if line.startswith("event: "))
        data = json.loads("\n".join(line[6:] for line in frame.splitlines() if line.startswith("data: ")))
        if name == "error":
            raise RuntimeError(data["code"])
        events.append((name, data))
    if not events or events[-1][0] != "final" or events[-1][1].get("answer_provider") != "local:extractive":
        raise RuntimeError("offline knowledge stream did not reach an extractive final answer")
    final = events[-1][1]
    cards = {c["citation_id"]: c for c in final["sources"]}
    citations = []
    for line in final["answer"].splitlines():
        claim = MARKER.sub("", line).removeprefix("原文摘录：").strip()
        for marker in MARKER.findall(line):
            source = documents.get(cards.get(marker, {}).get("source_id"), {})
            citations.append({"marker": marker, "document": source.get("id"), "claim": claim,
                              "supported_by_original": bool(claim) and claim in source.get("body", "")})
    return {"question": question, "mode": mode, "use_memory": memory, "answer": final["answer"],
            "ranked_documents": [documents[c["source_id"]]["id"] for c in final["sources"]],
            "citations": citations, "refused": final["refused"], "reason": final["reason_code"],
            "tokens": final["tokens"], "elapsed_ms": round(1000 * (perf_counter()-start), 3),
            "trace_id": response.headers["x-trace-id"]}


def evaluate_retrieval(client, cases, sources):
    details, summary = [], {}
    for mode in ("bm25", "hybrid"):
        rows = []
        for case in cases:
            row = knowledge(client, case["q"], mode, False, sources)
            gold = case["doc"]
            row.update(expected=gold, fact=case.get("fact"))
            ranking = row["ranked_documents"]
            row["gold_rank"] = ranking.index(gold) + 1 if gold in ranking else None
            for cite in row["citations"]:
                cite["supports_gold_fact"] = bool(gold and cite["document"] == gold and
                    cite["supported_by_original"] and case["fact"] in cite["claim"])
            row["correct_refusal"] = (row["refused"] and row["reason"] == "INSUFFICIENT_EVIDENCE" and
                                      not ranking and not row["citations"]) if gold is None else None
            rows.append(row)
        positive = [r for r in rows if r["expected"] is not None]
        missing = [r for r in rows if r["expected"] is None]
        citations = [c for r in rows for c in r["citations"]]
        summary[mode + " 首位命中 / 有答案题"] = f"{sum(r['gold_rank'] == 1 for r in positive)}/{len(positive)}"
        summary[mode + " 原文支持的引用 / 发出引用"] = f"{sum(c['supported_by_original'] for c in citations)}/{len(citations)}"
        summary[mode + " 金标事实相关引用 / 发出引用"] = f"{sum(c['supports_gold_fact'] for c in citations)}/{len(citations)}"
        summary[mode + " 正确拒答 / 无答案题"] = f"{sum(r['correct_refusal'] for r in missing)}/{len(missing)}"
        details.extend(rows)
    return details, summary


def evaluate_memory(client, case, sources):
    json_call(client, "POST", "/api/memory", json={"kind": "semantic", "content": case["content"],
              "source": "fixed-evaluation-cases", "ttl_seconds": 3600})
    rows = []
    for enabled in (False, True):
        row = knowledge(client, case["q"], "hybrid", enabled, sources)
        ranking = row["ranked_documents"]
        row["target_rank"] = ranking.index(case["doc"]) + 1 if case["doc"] in ranking else None
        row["answer_includes_expected_fact"] = any(c["document"] == case["doc"] and c["supported_by_original"]
                                                   and case["fact"] in c["claim"] for c in row["citations"])
        rows.append(row)
    return rows


def evaluate_incidents(client):
    runs = {}
    for mode, decision in (("single", "approve"), ("multi", "edit")):
        result = json_call(client, "POST", "/api/incidents/runs", json={"mode": mode})
        if result["status"] != "pending":
            raise RuntimeError(f"incident did not pause: {result['stop_reason']}")
        url = "/api/incidents/runs/" + result["thread_id"]
        payload = {"decision": decision, "idempotency_key": "fixed-benchmark-approval"}
        if decision == "edit":
            payload["text"] = "先核对连接池等待时间，再评审超时配置。"
        approved = json_call(client, "POST", url + "/resume", json=payload)
        repeated = json_call(client, "POST", url + "/resume", json=payload)
        history = json_call(client, "GET", url + "/history")["snapshots"]
        runs[mode] = {"metrics": result["metrics"], "trace": approved["trace"],
                      "history": [s["status"] for s in history], "decision": decision,
                      "identical_replay": approved == repeated,
                      "recorded_decisions": sum(e["kind"] == "approval" for e in history[-1]["trace"])}
    for preset in ("no_signals", "step_limit"):
        result = json_call(client, "POST", "/api/incidents/runs", json={"preset_id": preset})
        runs[preset] = {key: result[key] for key in ("status", "stop_reason", "metrics")}
    return runs


def execute(casepath, path):
    password = configure(path)
    from main import app
    from rag_v2 import get_store
    from platform_cache import backend
    raw = casepath.read_bytes()
    cases = json.loads(raw)
    store = get_store()
    sources = {}
    try:
        with TestClient(app) as client:
            sign_in(client, "eval-reader", password)
            for key, title, body in cases["documents"]:
                source_id = store.put_text(TENANT, key, title, body, origin="evaluation")
                original = json_call(client, "GET", f"/api/knowledge/source/{source_id}")["content"]
                if original != body:
                    raise RuntimeError("fixed source differs from stored text")
                sources[source_id] = {"id": key, "body": original}
            retrieval, summary = evaluate_retrieval(client, cases["queries"], sources)
            memory = evaluate_memory(client, cases["memory"], sources)
            sign_in(client, "eval-reviewer", password)
            incidents = evaluate_incidents(client)
            sign_in(client, "eval-reader", password)
            traces = json_call(client, "GET", "/api/observability/traces")["items"]
        traced = {t["id"] for t in traces}
        if not all(r["trace_id"] in traced for r in retrieval + memory):
            raise RuntimeError("missing knowledge request trace")
        summary.update({"记忆关闭 / 开启时的目标排名": " / ".join(str(r["target_rank"] or "未命中") for r in memory),
                        "单 / 双角色耗时 ms": " / ".join(str(incidents[m]["metrics"]["elapsed_ms"]) for m in ("single","multi")),
                        "单 / 双角色模型 Token": " / ".join(str(incidents[m]["metrics"]["tokens"]) for m in ("single","multi")),
                        "可检查的请求轨迹数": len(traces)})
        return {"executed_at": datetime.now(timezone.utc).isoformat(), "case_version": cases["version"],
                "case_sha256": sha256(raw).hexdigest(), "environment": {**store.status(), "cache": backend().name,
                "answer_provider": "local:extractive", "incident_provider": "local", "external_model_calls": 0},
                "summary": summary, "retrieval": retrieval, "memory": memory, "incidents": incidents, "traces": traces}
    finally:
        store.engine.dispose()


def regression_failures(report):
    failures = []
    for row in report["retrieval"]:
        if row["expected"] is None:
            passed = row["correct_refusal"]
        else:
            passed = (row["gold_rank"] == 1 and not row["refused"]
                      and any(c["supports_gold_fact"] for c in row["citations"])
                      and all(c["supported_by_original"] for c in row["citations"]))
        if not passed:
            failures.append(row["mode"] + ": " + row["question"])
    routes = report["incidents"]
    for mode in ("single", "multi"):
        if not (routes[mode]["identical_replay"] and routes[mode]["recorded_decisions"] == 1):
            failures.append(mode + ": approval replay")
    for preset, reason in (("no_signals", "evidence_insufficient"), ("step_limit", "max_steps_reached")):
        if routes[preset]["stop_reason"] != reason or routes[preset]["metrics"]["tool_calls"] != 0:
            failures.append(preset + ": stop")
    if report["memory"][1]["target_rank"] != 1:
        failures.append("memory: target did not rank first")
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=HERE/"cases.json")
    parser.add_argument("--output", type=Path, default=HERE/"results.json")
    parser.add_argument("--check", action="store_true", help="exit nonzero on fixed-case regressions")
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".eval-", dir=args.output.parent) as directory:
        result = execute(args.cases, Path(directory))
        result["regression_failures"] = regression_failures(result)
        temporary = Path(directory) / "results.json"
        temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(args.output)
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    if args.check and result["regression_failures"]:
        raise SystemExit("Regression: " + ", ".join(result["regression_failures"]))


if __name__ == "__main__":
    main()
