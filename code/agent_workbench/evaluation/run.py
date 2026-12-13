"""Run the versioned workbench suite against the ASGI app or compare two completed runs."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import version
from itertools import batched
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
from time import perf_counter
from uuid import uuid4

from fastapi.testclient import TestClient

HERE = Path(__file__).resolve().parent
API = HERE.parent / "api"
sys.path.insert(0, str(API))
from scoring import (citations_for, compare_reports, fraction, regression_failures, score_knowledge,
                     summarize, validate_suite)

TENANT = "eval-suite"
BATCH = 18  # Stay within the real member rate limit. Each batch has a separate fixture identity.
RUNS = "/api/incidents/runs"


def build_info(label=None):
    code = API.parents[1]
    digest = sha256()
    for folder in (API, HERE, code / "stage6/engineering_docs_rag", code / "stage8/incident_change_review_agent"):
        for module in sorted(folder.glob("*.py")):
            if not module.name.startswith("test_"):
                digest.update(module.relative_to(code).as_posix().encode() + b"\0")
                digest.update(sha256(module.read_bytes()).digest())
    return {"version": label or "source-" + digest.hexdigest()[:16], "source_sha256": digest.hexdigest(),
            "python": sys.version.split()[0],
            "packages": {pkg: version(pkg) for pkg in ("fastapi", "langgraph", "mcp", "SQLAlchemy", "pgvector")}}


def evaluation_environment(profile):
    if profile == "online":
        key = os.getenv("WORKBENCH_EVAL_DEEPSEEK_API_KEY", "").strip()
        if not key:
            raise ValueError("online requires WORKBENCH_EVAL_DEEPSEEK_API_KEY")
        return {"DEEPSEEK_API_KEY": key, "WORKBENCH_MODEL_PRESET": "deepseek"}
    if profile == "pg":
        from sqlalchemy.engine import make_url
        url = os.getenv("WORKBENCH_EVAL_DATABASE_URL", "")
        if not url.startswith(("postgresql://", "postgresql+psycopg://")):
            raise ValueError("pg requires an isolated WORKBENCH_EVAL_DATABASE_URL")
        try:
            parsed = make_url(url)
        except Exception:
            raise ValueError("invalid benchmark database URL") from None
        if not re.fullmatch(r"workbench_eval_[A-Za-z0-9_]+", parsed.database or "") or parsed.query:
            raise ValueError("use a dedicated workbench_eval_* database with no URL options")
        return {"WORKBENCH_DATABASE_URL": url}
    if profile != "offline":
        raise ValueError("unknown profile")
    return {}


def configure(path, profile, batches):
    # Never inherit deployment endpoints, production tokens, external tracing or dotenv files.
    selected = evaluation_environment(profile)
    for key in list(os.environ):
        if key.startswith(("WORKBENCH_", "LANGSMITH_", "LANGCHAIN_", "OPENAI_", "DEEPSEEK_", "PG")):
            del os.environ[key]
    os.environ.update(**selected, WORKBENCH_STATE_DIR=str(path), WORKBENCH_DATA_DIR=str(path),
                      WORKBENCH_INCIDENT_DB=str(path / "incidents.sqlite3"),
                      WORKBENCH_VAULT_ROOT=str(path / "empty-vault"), WORKBENCH_VAULT_TENANT="unused",
                      WORKBENCH_ACCOUNTS_FILE=str(path / "accounts.json"), PYTHON_DOTENV_DISABLED="1",
                      LANGSMITH_TRACING="false")
    from platform_auth import password_hash
    password = secrets.token_urlsafe(32)
    hashed = password_hash(password)
    users = ["eval-reader", "eval-reviewer", *(f"batch-{i}" for i in range(batches))]
    rows = [{"username": user, "tenant": TENANT, "role": "admin" if user == "eval-reader" else "user",
             "password_hash": hashed} for user in users]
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


def knowledge(client, question, mode, memory, documents, private):
    start = perf_counter()
    response = client.post("/api/knowledge/stream", json={"question": question, "mode": mode, "use_memory": memory})
    response.raise_for_status()
    final = None
    for frame in response.text.replace("\r\n", "\n").strip().split("\n\n"):
        lines = frame.splitlines()
        name = next((line[7:] for line in lines if line.startswith("event: ")), None)
        if name in ("final", "error"):
            data = json.loads("\n".join(line[6:] for line in lines if line.startswith("data: ")))
            if name == "error":
                raise RuntimeError(data["code"])
            final = data
    if not final or final["mode"] != mode:
        raise RuntimeError("knowledge stream did not reach requested mode and final answer")
    foreign = any(identifier in response.text or body in response.text for identifier, body in private.values())
    ranking = [documents.get(c["source_id"], {}).get("id") for c in final["sources"]]
    return {"question": question, "mode": mode, "use_memory": memory, "answer": final["answer"],
            "ranked_documents": ranking, "foreign_data": foreign or None in ranking,
            "citations": citations_for(final, documents), "coverage": final["citation_check"]["coverage"],
            "refused": final["refused"], "reason": final["reason_code"],
            "used_memories": final.get("used_memories", []),
            "answer_provider": final["answer_provider"], "model_calls": final["model_calls"],
            "tokens": final.get("tokens"), "elapsed_ms": round(1000 * (perf_counter()-start), 3),
            "trace_id": response.headers["x-trace-id"]}


def evaluate_memory(client, case, sources, private):
    saved = json_call(client, "POST", "/api/memory", json={"kind": "semantic", "content": case["content"],
                      "source": "fixed-evaluation-cases", "ttl_seconds": 3600})
    rows = []
    for enabled in (False, True):
        row = knowledge(client, case["q"], "hybrid", enabled, sources, private)
        ranking = row["ranked_documents"]
        row["target_rank"] = ranking.index(case["doc"]) + 1 if case["doc"] in ranking else None
        row["answer_includes_expected_fact"] = any(c["document"] == case["doc"] and c["located"]
                                                   and case["fact"] in c["claim"] for c in row["citations"])
        rows.append(row)
    receipt = row["used_memories"]
    checks = {"target_first": row["target_rank"] == 1, "target_cited": row["answer_includes_expected_fact"],
              "memory_receipt": bool(not rows[0]["used_memories"] and len(receipt) == 1
                                     and receipt[0]["id"] == saved["id"] and receipt[0]["reason"]),
              "no_foreign_data": not any(r["foreign_data"] for r in rows)}
    row.update(checks=checks, passed=all(checks.values()))
    return rows


def evaluate_incidents(client, cases, path, provider):
    from incident_runs import digest
    runs = {}
    pair_id = str(uuid4())
    for case in cases:
        if "snapshot" in case:
            os.environ["WORKBENCH_INCIDENT_SNAPSHOT_DIR"] = str(path)
            (path / (digest([TENANT]) + ".json")).write_text(json.dumps(case["snapshot"]), encoding="utf-8")
        else:
            os.environ.pop("WORKBENCH_INCIDENT_SNAPSHOT_DIR", None)
        params = {"mode": case["mode"], "preset_id": case["preset"], "provider": provider}
        if case.get("pair"):
            params["comparison_id"] = pair_id
        result = json_call(client, "POST", RUNS, json=params)
        url = RUNS + "/" + result["thread_id"]
        decision = case.get("decision")
        checks = {"status": result["status"] == case["status"], "reason": result["stop_reason"] == case.get("reason")}
        row = {key: result[key] for key in ("thread_id", "status", "stop_reason", "metrics", "trace",
                                             "evidence_snapshot_id", "evidence_hash", "model_calls", "failure_kind")}
        if "tool_calls" in case:
            checks["tool_budget"] = row["metrics"]["tool_calls"] == case["tool_calls"] and not row["model_calls"]
        if "facts" in case:
            proposal = result.get("proposal") or ""
            checks["facts"] = all(fact in proposal for fact in case["facts"])
        if decision and result["status"] == "pending":
            if decision == "cancel":
                approved = json_call(client, "POST", url + "/cancel")
                checks["cancelled"] = approved["stop_reason"] == "user_cancelled"
            else:
                payload = {"decision": decision, "idempotency_key": "fixed-benchmark-approval"}
                if decision == "edit":
                    payload["text"] = case["edit"]
                approved = json_call(client, "POST", url + "/resume", json=payload)
                repeated = json_call(client, "POST", url + "/resume", json=payload)
                row["identical_replay"] = checks["identical_replay"] = approved == repeated
                if decision == "edit":
                    checks["edited"] = approved["proposal"] == payload["text"]
            history = json_call(client, "GET", url + "/history")["snapshots"]
            row.update(history=[s["status"] for s in history], decision=decision, trace=approved["trace"],
                       recorded_decisions=sum(e["kind"] == "approval" for e in history[-1]["trace"]))
            checks["final"] = approved["status"] == history[-1]["status"] == case["final"]
            checks["recorded_decisions"] = row["recorded_decisions"] == int(decision != "cancel")
        runs[case["id"]] = {**row, "checks": checks}
    pair = json_call(client, "GET", RUNS + "/comparisons/" + pair_id)
    for mode in ("single", "multi"):
        arm, row = pair[mode], runs[mode]
        row["checks"].update(
            run_link=arm["run_id"] == pair[mode+"_run_id"] == row["thread_id"],
            shared_evidence=bool(pair["evidence_hash"] and pair["evidence_snapshot_id"]
                                 and all(pair[k] == arm[k] == row[k] for k in ("evidence_hash", "evidence_snapshot_id"))),
            collected_once=pair["shared"]["tool_calls"] == 3 and arm["tool_calls"] == 0)
    for row in runs.values():
        row["passed"] = all(row["checks"].values())
    return runs, pair


def provision(store, reader, cases, private, sources, inserted):
    for group, tenant in (("documents", TENANT), ("private_documents", TENANT + "-neighbor")):
        for key, title, body in cases[group]:
            source_id = store.put_text(tenant, key, title, body, origin="evaluation")
            inserted.append((tenant, key))
            if group == "private_documents":
                private[key] = source_id, body
            else:
                original = json_call(reader, "GET", f"/api/knowledge/source/{source_id}")["content"]
                if original != body:
                    raise RuntimeError("fixed source differs from stored text")
                sources[source_id] = {"id": key, "body": original}


def execute(casepath, path, profile="offline", build_version=None):
    raw = casepath.read_bytes()
    cases = json.loads(raw)
    validate_suite(cases)
    batches = list(batched(((mode, case) for mode in ("bm25", "hybrid") for case in cases["queries"]), BATCH))
    password = configure(path, profile, len(batches))
    from main import app
    from rag_v2 import get_store
    from platform_cache import backend
    store = get_store()
    sources, private, traces, inserted, retrieval = {}, {}, {}, [], []
    provider = "online" if profile == "online" else "local"
    build, database_info = build_info(build_version), {}
    try:
        if profile == "pg":
            import sqlalchemy as sa
            with store.engine.connect() as conn:
                if conn.scalar(sa.text("SELECT EXISTS(SELECT 1 FROM rag_documents)")):
                    raise ValueError("the migrated benchmark database must be empty")
                database_info = dict(conn.execute(sa.text("""
                    SELECT current_setting('server_version') AS postgresql_version,
                           extversion AS pgvector_version, version_num AS alembic_revision
                    FROM pg_extension CROSS JOIN alembic_version WHERE extname='vector'
                """)).mappings().one())
        with TestClient(app) as reader:
            sign_in(reader, "eval-reader", password)
            provision(store, reader, cases, private, sources, inserted)

            def collect_traces():
                for trace in json_call(reader, "GET", "/api/observability/traces")["items"]:
                    traces[trace["id"]] = trace

            # Read each page before it can leave the API's latest-100 window.
            collect_traces()
            for i, batch in enumerate(batches):
                with TestClient(app, client=(f"192.0.2.{i + 1}", 50000)) as client:
                    sign_in(client, f"batch-{i}", password)
                    for mode, case in batch:
                        row = knowledge(client, case["q"], mode, False, sources, private)
                        if "private" in case:
                            identifier = private[case["private"]][0]
                            row["private_read_status"] = client.get(f"/api/knowledge/source/{identifier}").status_code
                        score_knowledge(row, case)
                        retrieval.append(row)
                collect_traces()
            memory = evaluate_memory(reader, cases["memory"], sources, private)
            with TestClient(app, client=("192.0.2.200", 50000)) as reviewer:
                sign_in(reviewer, "eval-reviewer", password)
                incidents, comparison = evaluate_incidents(reviewer, cases["incidents"], path, provider)
            collect_traces()
        answers = retrieval + memory
        for row in answers:
            if row["trace_id"] not in traces:
                raise RuntimeError("missing knowledge request trace")
            if (row["answer_provider"] == "local:extractive") != (profile != "online"):
                raise RuntimeError("answer provider does not match requested profile")
            model_spans = [s for s in traces[row["trace_id"]]["spans"] if s["name"] == "knowledge.answer"]
            if model_spans and len(model_spans) == row["model_calls"] and all("tokens" in s for s in model_spans):
                row["tokens"] = sum(s["tokens"] for s in model_spans)
        summary, layers = summarize(retrieval)
        summary.update({"评测配置": profile, "题集版本": cases["version"],
                        "诊断通过 / 总场景": fraction(list(incidents.values()), lambda r: r["passed"]),
                        "记忆关闭 / 开启时的目标排名": " / ".join(str(r["target_rank"] or "未命中") for r in memory),
                        "单 / 双角色耗时 ms": " / ".join(str(comparison[m]["elapsed_ms"]) for m in ("single", "multi")),
                        "单 / 双角色模型 Token": (" / ".join(str(comparison[m]["tokens"] if comparison[m]["tokens"]
                                                  is not None else "未知") for m in ("single", "multi"))
                                              if profile == "online" else "离线，未调用模型"),
                        "可检查的请求轨迹数": len(traces)})
        return {"executed_at": datetime.now(timezone.utc).isoformat(), "case_version": cases["version"],
                "case_sha256": sha256(raw).hexdigest(), "build": build,
                "environment": {**store.status(), **database_info, "cache": backend().name, "profile": profile,
                                "answer_provider": answers[0]["answer_provider"], "incident_provider": provider,
                                "external_model_calls": None if profile == "online" else 0},
                "summary": summary, "layers": layers, "retrieval": retrieval, "memory": memory,
                "incidents": incidents, "comparison": comparison, "traces": list(traces.values())}
    finally:
        try:
            if profile == "pg":
                for tenant, key in inserted:
                    store.delete(tenant, key)
        finally:
            store.engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=HERE / "cases.json")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--profile", choices=("offline", "pg", "online"), default="offline")
    parser.add_argument("--build-version", help="public build label, defaults to a code digest")
    parser.add_argument("--baseline", type=Path, help="compare the new run with this saved report")
    parser.add_argument("--candidate", type=Path, help="compare saved reports without executing the suite")
    parser.add_argument("--check", action="store_true", help="exit nonzero on failed cases or matched regressions")
    args = parser.parse_args()
    if args.candidate and not args.baseline:
        parser.error("--candidate requires --baseline")
    if args.build_version and not re.fullmatch(r"[a-zA-Z0-9._-]{1,80}", args.build_version):
        parser.error("invalid public build label")
    public_report = HERE / "results.json"
    output = (args.output or public_report).resolve()
    custom_suite = args.cases.resolve() != HERE / "cases.json"
    if (args.profile != "offline" or args.candidate or custom_suite) and output == public_report:
        parser.error("choose a separate --output for PG, online, custom suites and comparison-only runs")
    if any(p and p.resolve() == output for p in (args.baseline, args.candidate, args.cases, HERE / "cases.json")):
        parser.error("output would overwrite input")
    baseline = json.loads(args.baseline.read_bytes()) if args.baseline else None
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".eval-", dir=output.parent) as directory:
        if args.candidate:
            result = compare_reports(baseline, json.loads(args.candidate.read_bytes()))
            failures = [r["case_id"] for r in result["regressions"]]
        else:
            result = execute(args.cases, Path(directory), args.profile, args.build_version)
            result["regression_failures"] = regression_failures(result)
            failures = list(result["regression_failures"])
            if baseline is not None:
                comparison = result["baseline_comparison"] = compare_reports(baseline, result)
                failures.extend("vs baseline: " + r["case_id"] for r in comparison["regressions"])
        temporary = Path(directory) / "results.json"
        temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(output)
    print(json.dumps(result.get("summary", result), ensure_ascii=False, indent=2))
    if "baseline_comparison" in result:
        print(json.dumps({key: comparison[key] for key in ("improvements", "regressions")},
                         ensure_ascii=False, indent=2))
    if args.check and failures:
        raise SystemExit("Regression: " + ", ".join(failures))


if __name__ == "__main__":
    main()
