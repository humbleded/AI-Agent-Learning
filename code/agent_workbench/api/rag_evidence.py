"""Conservative, explainable checks. Lexical overlap does not prove entailment."""
import re
from unicodedata import normalize

from rag_providers import terms
from telemetry import span


CITATION_GROUP = re.compile(r"(?<![\[【［])\[(K[1-9][0-9]*(?:[ \t]*[,，、][ \t]*K[1-9][0-9]*)*)\](?![\]】］])")
_BOUNDARY = re.compile(r"[。！？!?；;]|\.(?=\s|$|\[)")
_INLINE_CODE = re.compile(r"(\x60+)([^\x60\n]*?)\1")
_NUMBERS = re.compile(r"[-+]?\d+(?:\.\d+)*%?")
_SECTION_NUMBER = re.compile(r"^(#{1,6}\s+|\*\*)\d+(?:\.(?!\d)|[、)])\s*")
_OPTION = re.compile(r"(?<![A-Za-z0-9_-])--?[A-Za-z][A-Za-z0-9_-]*")
_REPAIR_MIN_OVERLAP = .4
_ISSUES = {
    "missing": "缺少引用",
    "location": "引用片段无法定位到当前原文",
    "number": "引用片段未包含该数值",
    "overlap": "引用与陈述的关键词重合较少",
}


def _sentence_parts(line):
    # Mask only for boundary detection. Keep command text and numbers for verification.
    masked = _INLINE_CODE.sub(lambda m: "x" * len(m[0]), line)
    start = 0
    for boundary in _BOUNDARY.finditer(masked):
        yield line[start:boundary.start()]
        start = boundary.end()
    yield line[start:]


def _statements(answer):
    # Move trailing markers onto the previous sentence before splitting, e.g. "端口 80。[K1][K2]".
    prose = re.sub(r"(?ms)^ {0,3}(\x60{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}\1[ \t]*(?=\n|$)|\Z)", "", answer)
    prose = _INLINE_CODE.sub(lambda m: CITATION_GROUP.sub("", m[0]), prose)
    for line in prose.splitlines():
        line = re.sub(r"^\s*(?:[-*+]\s+|\d+(?:\.(?!\d)|[)、])\s*)", "", line.strip())
        # A section ordinal in "### 1. 查看容器" is not a numeric claim.
        line = _SECTION_NUMBER.sub(r"\1", line)
        if not line:
            continue
        if not CITATION_GROUP.search(line) and not _NUMBERS.search(line):
            if line.startswith("#") or re.fullmatch(r"\*\*[^*]+\*\*", line) or re.search(r"(如下[。:：]?|[:：])$", line):
                continue
        line = re.sub(r"([。！？!?；;.])((?:[ \t]*\[K[\dK,，、 \t]+\])+)", r"\2\1", line)
        for part in _sentence_parts(line):
            text = _INLINE_CODE.sub(r"\2", CITATION_GROUP.sub("", part)).strip()
            if re.search(r"\w", text):
                yield text, {key for group in CITATION_GROUP.findall(part) for key in re.findall(r"K\d+", group)}


def _check(text, ids, sources, offsets, extractive, *, min_overlap=.15):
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
    if not keywords or len(keywords.intersection(terms(evidence))) / len(keywords) < min_overlap:
        return "overlap"
    return None


def _inserted_markers(answer, candidate):
    """Count additions only. Preserve every original byte including markers in examples."""
    cursor = start = added = 0
    for marker in CITATION_GROUP.finditer(candidate):
        literal = candidate[start:marker.start()]
        if not answer.startswith(literal, cursor):
            return 0
        cursor += len(literal)
        start = marker.end()
        if answer.startswith(marker[0], cursor):
            cursor += len(marker[0])
        elif cursor == len(answer) or answer[cursor] in "。！？!?；;.\r\n":
            added += 1
        else:
            return 0
    return added if answer[cursor:] == candidate[start:] else 0


def complete_citations(answer, sources, offsets, propose):
    """Accept only new, supported labels on previously uncited statements."""
    excerpts = {card["citation_id"]: card["excerpt"] for card in sources}
    original = list(_statements(answer))
    if excerpts.keys() != offsets.keys() or all(ids for _, ids in original):
        return answer
    # Only ask about statements with plausible evidence. Matching words alone never adds a label.
    options = {key: set(_OPTION.findall(body)) for key, body in excerpts.items()}
    eligible = {}
    for number, (text, ids) in enumerate(original, 1):
        if ids:
            if _check(text, ids, excerpts, offsets, False) in {"number", "location"}:
                return answer
            continue
        # Tokenization loses the dashes. A passage about "docker ps" need not cover "-a".
        required = set(_OPTION.findall(text))
        matches = {key for key in excerpts if required <= options[key]
                   and not _check(text, {key}, excerpts, offsets, False, min_overlap=_REPAIR_MIN_OVERLAP)}
        if matches:
            eligible[number] = matches
    if not eligible:
        return answer
    candidate = propose({n: original[n - 1][0] for n in eligible})
    inserted = _inserted_markers(answer, candidate) if candidate else 0
    if not inserted:
        return answer
    updated = list(_statements(candidate))
    if len(updated) != len(original):
        return answer
    added = 0
    for number, ((text, ids), (new_text, new_ids)) in enumerate(zip(original, updated), 1):
        if text != new_text or (ids and ids != new_ids):
            return answer
        if not ids and new_ids:
            if not new_ids.issubset(eligible.get(number, set())):
                return answer
            added += 1
    # A marker hidden in code or detached from a statement must not count as a repair.
    return candidate if added == inserted else answer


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
                preview = text.replace("**", "").strip()
                warnings.append((f"第 {count} 条陈述{_ISSUES[issue]}。", preview))
    # Rejected candidates must never leak back through the warning list.
    warnings = [label if invalid else label + "「" + text[:80] + ("…" if len(text) > 80 else "") + "」"
                for label, text in warnings]
    coverage = round((count - unsupported) / count, 4) if count else None
    with span("validation", "knowledge.citations") as trace:
        trace.update(claim_count=count, unsupported_count=unsupported, citation_coverage=coverage)
        if unsupported:
            trace["code"] = "CITATION_UNSUPPORTED"
    return {"claim_count": count, "unsupported_count": unsupported, "coverage": coverage,
            "warnings": warnings, "offsets": offsets}, invalid
