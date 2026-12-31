"""
Meaning-based search on top of the keyword search: a sentence-transformers model
and a FAISS index, merged with BM25 by Reciprocal Rank Fusion (Cormack, Clarke and
Buettcher, SIGIR 2009). Words catch names, codes and room numbers; meaning catches
"rain" when the document says "bad weather".
"""
import os
import threading

from .text_utils import deep_clean_text
from .vector_store import KeywordStore

MODEL_NAME = os.getenv("EMBEDDING_MODEL", "all-MiniLM-L6-v2")
_model = None
_lock = threading.Lock()


def encoder():
    """The shared model, loaded on first use; False when it cannot be loaded."""
    global _model
    with _lock:
        if _model is None:
            try:
                import faiss  # noqa: F401  (both are needed, so check both here)
                from sentence_transformers import SentenceTransformer
                _model = SentenceTransformer(MODEL_NAME)
            except Exception as error:
                print(f"[knowledge] meaning search is off, keyword search only: {error}")
                _model = False
    return _model


class HybridStore(KeywordStore):
    def __init__(self, chunks=(), **settings):
        self._index = None
        super().__init__(chunks, **settings)

    def add(self, chunk):
        added = super().add(chunk)
        if added:
            self._index = None
        return added

    def _closest(self, model, query_text, top_k):
        import faiss
        index = self._index
        if index is None:
            vectors = model.encode([c["text"] for c in self.chunks], batch_size=64,
                                   normalize_embeddings=True).astype("float32")
            index = faiss.IndexFlatIP(vectors.shape[1])
            index.add(vectors)
            self._index = index
        query = model.encode([deep_clean_text(query_text)], normalize_embeddings=True).astype("float32")
        _, found = index.search(query, min(top_k, len(self.chunks)))
        return [int(i) for i in found[0] if i >= 0]

    def query(self, query_text, top_k=5):
        if not self.chunks:
            return []
        model = encoder()
        if not model:
            return super().query(query_text, top_k)
        pool = max(20, top_k * 4)
        words = [hit["index"] for hit in super().query(query_text, pool) if hit["score"] > 0]
        scores = {}
        for ranking in (self._closest(model, query_text, pool), words):
            for rank, i in enumerate(ranking):
                scores[i] = scores.get(i, 0.0) + 1.0 / (61 + rank)
        best = sorted(scores, key=lambda i: (-scores[i], i))[:top_k]
        return [{"index": i, "score": scores[i], "metadata": self.chunks[i]} for i in best]
