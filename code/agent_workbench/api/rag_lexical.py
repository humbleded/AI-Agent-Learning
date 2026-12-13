"""Bounded BM25 postings shared by the SQLite and PostgreSQL retrieval paths."""
from collections import Counter, OrderedDict, defaultdict
import math
from threading import RLock

from rag_providers import terms


# Keep at most two small, immutable corpora per API worker. For larger corpora
# collect only postings for this query to avoid caching millions of Python objects.
MAX_CACHED_CHARS = 200_000
_indexes = OrderedDict()
_lock = RLock()


class KeywordIndex:
    def __init__(self, docs, *, only=None):
        self.docs = docs
        self.postings = defaultdict(list)
        lengths = {}
        for key, doc in docs.items():
            counts = Counter(terms(doc["excerpt"]))
            lengths[key] = sum(counts.values())
            for term, count in counts.items():
                if only is None or term in only:
                    self.postings[term].append((key, count))
        average = sum(lengths.values()) / max(1, len(lengths)) or 1
        self.norms = {key: 1.2 * (.25 + .75 * length / average) for key, length in lengths.items()}

    def search(self, query_terms):
        scores = defaultdict(float)
        for term in query_terms:
            hits = self.postings.get(term, ())
            if hits:
                weight = math.log1p((len(self.docs) - len(hits) + .5) / (len(hits) + .5))
                for key, count in hits:
                    scores[key] += weight * count * 2.2 / (count + self.norms[key])
        return sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))


def keyword_index(snapshot, query_terms, load):
    with _lock:
        if snapshot in _indexes:
            _indexes.move_to_end(snapshot)
            return _indexes[snapshot]
    docs, unchanged = load()
    # A writer may have committed between reading the catalog and the chunks.
    size = sum(len(doc["excerpt"]) + len(doc["title"]) + len(doc["relative_path"]) for doc in docs.values())
    if not unchanged or size > MAX_CACHED_CHARS:
        return KeywordIndex(docs, only=query_terms)
    index = KeywordIndex(docs)
    with _lock:
        _indexes[snapshot] = index
        if len(_indexes) > 2:
            _indexes.popitem(last=False)
    return index
