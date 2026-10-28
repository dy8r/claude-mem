"""Local embeddings: BAAI/bge-small-en-v1.5 (384 dimensions) on CPU through fastembed/onnxruntime, stored with
sqlite-vec in the same mem.db. About 3 ms per query and 30 ms per transcript chunk; nothing leaves the machine.

Everything here degrades quietly: without fastembed, sqlite-vec or the model, search is FTS plus recency, as
before Phase 5. Vectors are filled in by a background pass (embed_pending), never on a hook's request path.
"""

import hashlib
import logging
import threading
from pathlib import Path

from . import db
from .db import Store

log = logging.getLogger("memd.embed")

MODEL = "BAAI/bge-small-en-v1.5"
DIM = 384
# A cross-encoder judges "does this note answer this prompt" far better than vector closeness: on a labeled
# set of real prompts it kept 9/10 true matches with 0/22 false fires, where no cosine threshold could.
RERANKER = "Xenova/ms-marco-MiniLM-L-6-v2"
NOTE_CHARS = 2000
CHUNK_CHARS = 1500      # ~400 tokens: the start of a turn carries most of what a search matches
BATCH = 8               # small batches keep memory flat (onnxruntime arenas grow with batch x length)
QUERY_THREADS = 2
BACKGROUND_THREADS = 2


class Embedder:
    """Two model instances: one for queries (search, prompt-time recall), which must answer in milliseconds,
    and one for background passages, capped at BACKGROUND_THREADS so a backfill never starves the laptop or
    makes a query wait behind a batch. Each loads on first use."""

    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self._models: dict[str, object] = {}
        self._locks = {"query": threading.Lock(), "passage": threading.Lock(), "rerank": threading.Lock()}
        self._load_lock = threading.Lock()
        self._failed = False

    def _model(self, role: str):
        if role not in self._models and not self._failed:
            with self._load_lock:
                if role not in self._models and not self._failed:
                    try:
                        self.cache_dir.mkdir(parents=True, exist_ok=True)
                        if role == "rerank":
                            from fastembed.rerank.cross_encoder import TextCrossEncoder

                            self._models[role] = TextCrossEncoder(RERANKER, cache_dir=str(self.cache_dir),
                                                                  threads=QUERY_THREADS)
                        else:
                            from fastembed import TextEmbedding

                            threads = QUERY_THREADS if role == "query" else BACKGROUND_THREADS
                            self._models[role] = TextEmbedding(MODEL, cache_dir=str(self.cache_dir), threads=threads)
                    except Exception as exc:  # no package, no network for the first download, ...
                        log.warning("embeddings unavailable: %s", exc)
                        self._failed = True
        return self._models.get(role)

    @property
    def available(self) -> bool:
        return db.VEC_AVAILABLE and self._model("passage") is not None

    def query(self, text: str) -> bytes | None:
        """A search query, embedded with the retrieval prefix bge expects."""
        model = self._model("query") if db.VEC_AVAILABLE else None
        if model is None or not text.strip():
            return None
        with self._locks["query"]:
            vec = next(iter(model.query_embed([text[:NOTE_CHARS]])))
        return vec.astype("float32").tobytes()

    def rerank(self, query: str, passages: list[str]) -> list[float] | None:
        """Relevance of each passage to the query (cross-encoder logits: above 0 means relevant)."""
        model = self._model("rerank")
        if model is None or not passages:
            return None
        with self._locks["rerank"]:
            return [float(x) for x in model.rerank(query[:NOTE_CHARS], [p[:NOTE_CHARS] for p in passages])]

    def warm(self) -> None:
        """Load the query-time models now, so the first prompt after a restart is not the slow one."""
        if self.query("warm up") is not None:
            self.rerank("warm up", ["warm up"])

    def passages(self, texts: list[str]) -> list[bytes]:
        model = self._model("passage")
        if model is None:
            return []
        with self._locks["passage"]:
            vecs = list(model.embed([t[:CHUNK_CHARS] for t in texts], batch_size=BATCH))
        return [v.astype("float32").tobytes() for v in vecs]


def background_thread() -> None:
    """Mark the calling thread as background work (macOS QoS "utility"): the transcript tail, the embedding
    backfill and the job worker stay off the fast cores that search and prompt-time recall need. Threads the
    model starts from here inherit it. A no-op elsewhere."""
    import ctypes
    import sys

    if sys.platform != "darwin":
        return
    try:
        ctypes.CDLL("/usr/lib/libSystem.B.dylib").pthread_set_qos_class_self_np(0x11, 0)  # QOS_CLASS_UTILITY
    except (OSError, AttributeError):
        pass


def _sha(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()[:16]


def embed_pending(store: Store, embedder: Embedder, chunk_batch: int = 64) -> dict:
    """Embed notes whose text changed since their vector was made, then up to chunk_batch new chunks.
    Returns counts; call repeatedly until both are 0."""
    if not db.VEC_AVAILABLE or not embedder.available:
        return {"notes": 0, "chunks": 0, "available": False}
    conn = store.conn()
    have = {r["rid"]: r["sha"] for r in conn.execute("SELECT rid, sha FROM notes_vec_state")}
    todo = []
    for r in conn.execute("SELECT rowid AS rid, title, body FROM notes"):
        text = f"{r['title']}\n{r['body']}"[:NOTE_CHARS]
        sha = _sha(text)
        if have.get(r["rid"]) != sha:
            todo.append((r["rid"], text, sha))
    note_vecs = embedder.passages([t for _, t, _ in todo]) if todo else []

    chunks = conn.execute(
        """SELECT c.id, c.text FROM chunks c LEFT JOIN chunks_vec_state v ON v.id = c.id
           WHERE v.id IS NULL ORDER BY c.id DESC LIMIT ?""", (chunk_batch,)
    ).fetchall()
    chunk_vecs = embedder.passages([r["text"] for r in chunks]) if chunks else []

    with store.write() as w:
        for (rid, _text, sha), vec in zip(todo, note_vecs, strict=True):
            w.execute("DELETE FROM notes_vec WHERE rowid = ?", (rid,))
            w.execute("INSERT INTO notes_vec(rowid, embedding) VALUES (?, ?)", (rid, vec))
            w.execute("INSERT OR REPLACE INTO notes_vec_state(rid, sha) VALUES (?, ?)", (rid, sha))
        for r, vec in zip(chunks, chunk_vecs, strict=True):
            w.execute("DELETE FROM chunks_vec WHERE rowid = ?", (r["id"],))
            w.execute("INSERT INTO chunks_vec(rowid, embedding) VALUES (?, ?)", (r["id"], vec))
            w.execute("INSERT OR IGNORE INTO chunks_vec_state(id) VALUES (?)", (r["id"],))
        # chunks of a rewritten open turn get new ids; drop the vectors of the ones that are gone
        w.execute("DELETE FROM chunks_vec WHERE rowid IN (SELECT id FROM chunks_vec_state WHERE id NOT IN (SELECT id FROM chunks))")
        w.execute("DELETE FROM chunks_vec_state WHERE id NOT IN (SELECT id FROM chunks)")
        w.execute("DELETE FROM notes_vec WHERE rowid IN (SELECT rid FROM notes_vec_state WHERE rid NOT IN (SELECT rowid FROM notes))")
        w.execute("DELETE FROM notes_vec_state WHERE rid NOT IN (SELECT rowid FROM notes)")
    return {"notes": len(todo), "chunks": len(chunks), "available": True}


def coverage(store: Store) -> dict:
    conn = store.conn()
    if not db.VEC_AVAILABLE:
        return {"available": False}
    return {
        "available": True,
        "notes": conn.execute("SELECT COUNT(*) FROM notes_vec_state").fetchone()[0],
        "notes_total": conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0],
        "chunks": conn.execute("SELECT COUNT(*) FROM chunks_vec_state").fetchone()[0],
        "chunks_total": conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
    }
