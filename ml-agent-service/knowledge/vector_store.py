"""
Reference-text search for one schedule: Okapi BM25 over text chunks.

BM25 replaced a sentence-transformers + FAISS index. It needs no model,
no torch and almost no memory, and it is a strong baseline for retrieval
(Thakur et al., "BEIR", 2021). The agent's LLM relevance check still
judges meaning on top of it.
"""
import math
import re
from collections import Counter

_WORD = re.compile(r"\w+", re.UNICODE)
_STOP = frozenset("a an and are as at be by can for from i in is it of on or our the this to we what when where which who will with".split())


def _tokens(text):
    words = (w for w in _WORD.findall(text.lower()) if w not in _STOP)
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words]


class KeywordStore:
    def __init__(self, chunks=(), k1=1.5, b=0.75):
        self.k1, self.b = k1, b
        self.chunks = []          # {"text", "source"}
        self._counts = []
        self._df = Counter()
        self._total = 0
        self._seen = set()
        for chunk in chunks:
            self.add(chunk)

    def __len__(self):
        return len(self.chunks)

    def add(self, chunk):
        """False when this exact text is already stored (same file uploaded twice)."""
        text = (chunk.get("text") or "").strip()
        if not text or text in self._seen:
            return False
        counts = Counter(_tokens(text))
        self._seen.add(text)
        self.chunks.append({"text": text, "source": chunk.get("source") or "Unknown"})
        self._counts.append(counts)
        self._df.update(counts.keys())
        self._total += sum(counts.values())
        return True

    def has(self, text):
        return text.strip() in self._seen

    def query(self, query_text, top_k=5):
        n = len(self.chunks)
        if not n:
            return []
        average = (self._total / n) or 1
        terms = set(_tokens(query_text))
        scored = []
        for i, counts in enumerate(self._counts):
            length = sum(counts.values())
            score = 0.0
            for term in terms:
                tf = counts.get(term, 0)
                if tf:
                    idf = math.log(1 + (n - self._df[term] + 0.5) / (self._df[term] + 0.5))
                    score += idf * tf * (self.k1 + 1) / (tf + self.k1 * (1 - self.b + self.b * length / average))
            scored.append((score, i))
        scored.sort(key=lambda item: (-item[0], item[1]))
        # With only a few chunks, or no shared words at all (synonyms), let the
        # relevance check read the top ones rather than returning nothing.
        matched = [item for item in scored if item[0] > 0]
        chosen = scored[:top_k] if n <= top_k or not matched else matched[:top_k]
        return [{"index": i, "score": score, "metadata": self.chunks[i]} for score, i in chosen]
