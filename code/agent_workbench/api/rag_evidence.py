"""Conservative, explainable checks. Lexical overlap does not prove entailment."""
import re
from unicodedata import normalize

from rag_providers import terms
from telemetry import span


CITATION_GROUP = re.compile(r"(?<![\[【［])\[(K[1-9][0-9]*(?:[ \t]*[,，、][ \t]*K[1-9][0-9]*)*)\](?![\]】］])")
_BOUNDARY = re.compile(r"([。！？!?；;]|\.(?=\s|$|\[))")
_NUMBERS = re.compile(r"[-+]?\d+(?:\.\d+)*%?")
_ISSUES = {
    "missing": "缺少引用",
    "location": "引用片段无法定位到当前原文",
    "number": "引用片段未包含该数值",
    "overlap": "引用与陈述的关键词重合较少",
}


def _statements(answer):
    # Move trailing markers onto the previous sentence before splitting, e.g. "端口 80。[K1][K2]".
    prose = re.sub(r"(?ms)^ {0,3}(\x60{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}\1[ \t]*(?=\n|$)|\Z)", "", answer)
    prose = re.sub(r"(\x60+)([^\x60\n]*?)\1", lambda m: CITATION_GROUP.sub("", m[2]), prose)
    for line in prose.splitlines():
        line = re.sub(r"^\s*(?:[-*+]\s+|\d+(?:\.(?!\d)|[)、])\s*)", "", line.strip())
        if not line:
            continue
        if not CITATION_GROUP.search(line) and not _NUMBERS.search(line):
            if line.startswith("#") or re.fullmatch(r"\*\*[^*]+\*\*", line) or re.search(r"(如下[。:：]?|[:：])$", line):
                continue
        line = re.sub(r"([。！？!?；;.])((?:[ \t]*\[K[\dK,，、 \t]+\])+)", r"\2\1", line)
        for part in _BOUNDARY.split(line):
            text = CITATION_GROUP.sub("", part).strip()
            if re.search(r"\w", text):
                yield text, {key for group in CITATION_GROUP.findall(part) for key in re.findall(r"K\d+", group)}


def _check(text, ids, sources, offsets, extractive):
    if not ids:
        return "missing"
    if not ids.issubset(offsets):
        return "location"
    if extractive:
        # The caller built each line directly from one located excerpt.
        return None
    evidence = "\n".join(sources[key] for key in ids)
    if set(_NUMBERS.findall(normalize("NFKC", text))) - set(_NUMBERS.findall(normalize("NFKC", evidence))):
        return "number"
    keywords = set(terms(text))
    if not keywords or len(keywords.intersection(terms(evidence))) / len(keywords) < .15:
        return "overlap"
    return None


def evidence_report(answer, sources, offsets, *, extractive=False):
    """Represent offsets as zero-based Unicode code points into the stored original."""
    excerpts = {source["citation_id"]: source["excerpt"] for source in sources}
    warnings, count, unsupported = [], 0, 0
    invalid = False
    if extractive:
        statements = ((line, set(CITATION_GROUP.findall(line))) for line in answer.splitlines())
    else:
        statements = _statements(answer)
    for count, (text, ids) in enumerate(statements, 1):
        issue = _check(text, ids, excerpts, offsets, extractive)
        if issue:
            invalid |= issue in {"number", "location"}
            unsupported += 1
            if len(warnings) < 8:
                warnings.append(f"第 {count} 条陈述{_ISSUES[issue]}。")
    coverage = round((count - unsupported) / count, 4) if count else None
    with span("validation", "knowledge.citations") as trace:
        trace.update(claim_count=count, unsupported_count=unsupported, citation_coverage=coverage)
        if unsupported:
            trace["code"] = "CITATION_UNSUPPORTED"
    return {"claim_count": count, "unsupported_count": unsupported, "coverage": coverage,
            "warnings": warnings, "offsets": offsets}, invalid
