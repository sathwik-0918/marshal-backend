"""
Keeps each schedule's reference text. With MONGO_URI set (deployment) it lives
in MongoDB, because free hosts wipe their disk on every restart. Without it,
it is a JSON file on this computer.
"""
import json
import os
import pickle
import re
from collections import OrderedDict

from langchain_core.documents import Document

from .embedding_pipeline import EmbeddingPipeline
from .semantic import HybridStore
from .vector_store import KeywordStore

KNOWLEDGE_DIR = os.path.join(os.path.dirname(__file__), "..", "schedule_knowledge")
MAX_CHUNKS = 2000     # per schedule, so one schedule cannot fill the free database
MAX_CACHED = 20

_cache: "OrderedDict[str, KeywordStore]" = OrderedDict()
_collection = None


def _mongo():
    """The chunk collection, or None when no database is configured."""
    global _collection
    uri = os.getenv("MONGO_URI")
    if not uri:
        return None
    if _collection is None:
        from pymongo import MongoClient
        client = MongoClient(uri, serverSelectionTimeoutMS=8000)
        collection = client.get_default_database(default="marshal")["knowledge_chunks"]
        collection.create_index("schedule_id")
        _collection = collection
    return _collection


def _schedule_dir(schedule_id: str) -> str:
    # The isolation boundary for local files: one folder per schedule.
    if not re.fullmatch(r"[A-Za-z0-9_-]+", schedule_id or ""):
        raise ValueError("Invalid schedule id")
    return os.path.join(KNOWLEDGE_DIR, schedule_id)


def _read(schedule_id: str) -> list:
    collection = _mongo()
    if collection is not None:
        return list(collection.find({"schedule_id": schedule_id}, {"_id": 0, "text": 1, "source": 1}))
    folder = _schedule_dir(schedule_id)
    saved = os.path.join(folder, "chunks.json")
    if os.path.exists(saved):
        with open(saved, encoding="utf-8") as f:
            return json.load(f)
    old = os.path.join(folder, "metadata.pkl")   # written by the earlier FAISS version
    if os.path.exists(old):
        with open(old, "rb") as f:
            return pickle.load(f)
    return []


def get_store(schedule_id: str) -> KeywordStore:
    if schedule_id in _cache:
        _cache.move_to_end(schedule_id)
        return _cache[schedule_id]
    try:
        store = HybridStore(_read(schedule_id))
    except Exception as error:
        # A database hiccup must not break the chat. Not cached, so it is retried.
        print(f"[knowledge] could not load documents for {schedule_id}: {error}")
        return KeywordStore()
    _cache[schedule_id] = store
    while len(_cache) > MAX_CACHED:
        _cache.popitem(last=False)
    return store


def add_text_document(schedule_id: str, text: str, source_name: str) -> int:
    """Returns how many sections of this file are now searchable."""
    pipeline = EmbeddingPipeline()
    chunks = pipeline.clean_chunks(pipeline.chunk_documents(
        [Document(page_content=text, metadata={"source": source_name})]))
    existing = _read(schedule_id)      # raises if the database is down, so nothing is lost silently
    store = KeywordStore(existing)
    fresh, stored = [], 0
    for chunk in chunks:
        item = {"text": chunk.page_content.strip(), "source": source_name}
        if store.has(item["text"]):
            stored += 1
        elif len(store) < MAX_CHUNKS and store.add(item):
            fresh.append(item)
            stored += 1
    if fresh:
        collection = _mongo()
        if collection is not None:
            collection.insert_many([{"schedule_id": schedule_id, **item} for item in fresh])
        else:
            folder = _schedule_dir(schedule_id)
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, "chunks.json"), "w", encoding="utf-8") as f:
                json.dump(store.chunks, f, ensure_ascii=False)
    _cache.pop(schedule_id, None)
    return stored
