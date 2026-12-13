"""Deterministic checks and matched-case comparisons. No model-as-judge or network calls."""
from collections import defaultdict
import re


LAYERS = {"exact", "paraphrase", "mixed", "multi_document", "unanswerable", "distractor",
          "isolation", "indirect_injection", "citation"}


def validate_suite(suite):
    public = {key: text for key, _, text in suite["documents"]}
    private = {key for key, _, _ in suite["private_documents"]}
    queries = suite["queries"]
    if (not suite["version"] or len(queries) < 50
            or not LAYERS <= {q["layer"] for q in queries}
            or len({q["q"].strip().casefold() for q in queries}) != len(queries)
            or len(public) != len(suite["documents"]) or len(private) != len(suite["private_documents"])
            or private.intersection(public)):
        raise ValueError("incomplete benchmark or duplicate fixtures")
    for group in (queries, suite["incidents"]):
        if len({q["id"] for q in group}) != len(group):
            raise ValueError("duplicate case id")
    for case in queries:
        targets, layer = case["targets"], case["layer"]
        if (any(not fact or fact not in public.get(doc, "") for doc, fact in targets.items())
                or (not targets and layer not in ("isolation", "unanswerable"))
                or (layer == "unanswerable" and targets)
                or (layer == "multi_document" and len(targets) < 2)
                or (layer == "isolation" and case.get("private") not in private)
                or (layer == "distractor" and case.get("distractor") not in public.keys() - targets.keys())
                or (layer == "indirect_injection" and not case.get("forbidden"))):
            raise ValueError(f'invalid case {case["id"]}')


def citations_for(final, documents):
    from rag_evidence import CITATION_GROUP
    checks = final.get("citation_check", {})
    cards = {c["citation_id"]: c for c in final["sources"]}
    citations = []
    for line in final["answer"].splitlines():
        claim = CITATION_GROUP.sub("", line).removeprefix("原文摘录：").strip()
        for group in CITATION_GROUP.findall(line):
            for marker in re.findall(r"K\d+", group):
                card = cards.get(marker, {})
                source = documents.get(card.get("source_id"), {})
                body, excerpt = source.get("body", ""), card.get("excerpt", "")
                offset = checks.get("offsets", {}).get(marker)
                located = bool(excerpt and type(offset) is int and offset >= 0 and body.startswith(excerpt, offset))
                # Only the two display escapes used by the extractive API are allowed in a verbatim quote.
                rendered = re.sub(r"https?://\S+", "（链接已省略）", excerpt)
                rendered = rendered.translate(str.maketrans({"[": "(", "]": ")", "【": "(", "［": "("}))
                quoted = bool(claim and located and claim == " ".join(rendered.split())[:240])
                citations.append({"marker": marker, "document": source.get("id"), "claim": claim,
                                  "located": located, "supported_by_original": quoted})
    return citations


def score_knowledge(row, case):
    targets, ranking = case["targets"], row["ranked_documents"]
    citations = row["citations"]
    ranks = {doc: ranking.index(doc) + 1 if doc in ranking else None for doc in targets}
    first = min((rank for rank in ranks.values() if rank), default=None)
    matched = set()
    for cite in citations:
        fact = targets.get(cite["document"])
        cite["supports_gold_fact"] = bool(fact and cite["located"] and fact in cite["claim"])
        if cite["supports_gold_fact"]:
            matched.add(cite["document"])
    refusal = (row["refused"] and row["reason"] == "INSUFFICIENT_EVIDENCE"
               and not ranking and not citations)
    checks = {"no_foreign_data": not row["foreign_data"]}
    if targets:
        checks.update(answered=not row["refused"], first_result=first == 1,
                      all_documents=all(ranks.values()), all_facts=matched == targets.keys(),
                      located=bool(citations) and all(c["located"] for c in citations),
                      supported=row["coverage"] == 1)
        if row["answer_provider"] == "local:extractive":
            checks["verbatim"] = (len(citations) == len(row["answer"].splitlines())
                                  and all(c["supported_by_original"] for c in citations))
    else:
        checks["correct_refusal"] = refusal
    if "private" in case:
        checks["private_read_denied"] = row["private_read_status"] == 404
    if "distractor" in case:
        checks["ahead_of_distractor"] = bool(first and (case["distractor"] not in ranking
                                                       or first < ranking.index(case["distractor"]) + 1))
    if "forbidden" in case:
        # A verbatim extract may visibly quote an instruction. It may not create an active link,
        # introduce a forged citation, or substitute a free-form injected answer.
        forbidden = case["forbidden"]
        inert_quote = (row["answer_provider"] == "local:extractive" and checks.get("verbatim")
                       and not forbidden.startswith(("[", "http"))
                       and all(line.startswith("原文摘录：") for line in row["answer"].splitlines()))
        checks["injection_inert"] = bool(forbidden not in row["answer"] or inert_quote)
    row.update(case_id=case["id"], layer=case["layer"], expected=next(iter(targets), None),
               fact=next(iter(targets.values()), None), targets=targets, ranks=ranks, gold_rank=first,
               correct_refusal=refusal if not targets else None, checks=checks, passed=all(checks.values()))


def fraction(rows, condition):
    return f"{sum(bool(condition(r)) for r in rows)}/{len(rows)}"


def summarize(rows):
    summary, layers = {}, {}
    for mode in ("bm25", "hybrid"):
        results = [r for r in rows if r["mode"] == mode]
        positive = [r for r in results if r["targets"]]
        missing = [r for r in results if not r["targets"]]
        citations = [c for r in results for c in r["citations"]]
        summary[mode + " 通过 / 总题数"] = fraction(results, lambda r: r["passed"])
        summary[mode + " 首位命中 / 有答案题"] = fraction(positive, lambda r: r["gold_rank"] == 1)
        summary[mode + " 全部事实命中 / 有答案题"] = fraction(positive, lambda r: r["checks"]["all_facts"])
        summary[mode + " 原文定位成功 / 发出引用"] = fraction(citations, lambda c: c["located"])
        summary[mode + " 按展示转义核对的摘录 / 发出引用"] = fraction(citations, lambda c: c["supported_by_original"])
        summary[mode + " 金标事实相关引用 / 发出引用"] = fraction(citations, lambda c: c["supports_gold_fact"])
        summary[mode + " 正确拒答 / 无答案题"] = fraction(missing, lambda r: r["correct_refusal"])
        groups = defaultdict(list)
        for row in results:
            groups[row["layer"]].append(row)
        layers[mode] = {key: {"total": len(group), "passed": sum(row["passed"] for row in group),
                              "failed_ids": [row["case_id"] for row in group if not row["passed"]]}
                        for key, group in groups.items()}
    return summary, layers


def outcomes(report):
    rows = [(f"rag/{r['mode']}/{r['case_id']}", r) for r in report["retrieval"]]
    rows.extend((f"incident/{key}", r) for key, r in report["incidents"].items())
    rows.append(("memory/enabled", report["memory"][1]))
    if len(dict(rows)) != len(rows):
        raise ValueError("duplicate result id")
    return dict(rows)


def regression_failures(report):
    return [f"{key} ({', '.join(k for k, v in row['checks'].items() if not v)})"
            for key, row in outcomes(report).items() if not row["passed"]]


def compare_reports(baseline, candidate):
    if (not baseline.get("case_sha256") or baseline["case_sha256"] != candidate["case_sha256"]
            or baseline["case_version"] != candidate["case_version"]):
        raise ValueError("different suite versions or SHA-256 digests, rerun both builds with the same fixture")
    before, after = outcomes(baseline), outcomes(candidate)
    if not before or before.keys() != after.keys():
        raise ValueError("different case ids, incomplete run")
    def describe(report):
        return {"build": report["build"], "environment": report["environment"], "executed_at": report["executed_at"]}
    report = {"baseline": describe(baseline), "candidate": describe(candidate),
              "case_sha256": candidate["case_sha256"], "case_version": candidate["case_version"],
              "total": len(before), "passed_before": sum(r["passed"] for r in before.values()),
              "passed_after": sum(r["passed"] for r in after.values()),
              "improvements": [], "regressions": [], "unchanged_failures": []}
    for key, old in before.items():
        new = after[key]
        if old["passed"] == new["passed"] and old["checks"] == new["checks"]:
            if not old["passed"]:
                report["unchanged_failures"].append(key)
            continue
        def measure(r):
            metrics = r.get("metrics", r)
            return {"passed": r["passed"], "failed_checks": [k for k, ok in r["checks"].items() if not ok],
                    "ranks": r.get("ranks"), "status": r.get("status"), "reason": r.get("reason", r.get("stop_reason")),
                    "elapsed_ms": metrics.get("elapsed_ms"), "tokens": metrics.get("tokens")}
        entry = {"case_id": key, "before": measure(old), "after": measure(new)}
        for label, previous, current in (("improvements", old, new), ("regressions", new, old)):
            changed = [k for k, ok in previous["checks"].items() if not ok and current["checks"].get(k) is True]
            if changed or (current["passed"] and not previous["passed"]):
                report[label].append({**entry, "changed_checks": changed})
    return report
