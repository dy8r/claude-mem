"""Consolidation: where staleness and duplication are handled. The deterministic part runs nightly in memd;
the judgement part ("same fact, newer fact, or different?") is done by an agent in the chat (/mem-tidy).

Nightly, without a model:
- release board rows with no heartbeat for a day;
- fold duplicate proposals (same kind and place, same title or similarity >= 0.90) into the oldest, which
  gains confidence: the same rule proposed three times is one row in /mem-review, not three;
- merge near-identical active notes (similarity >= 0.95) of episode kinds: the older keeps its id and gains
  the newer's sources; policy and project facts are never changed here;
- queue pairs that may say the same or contradicting things (0.82-0.95, or near-identical gated notes).

The pack is ranked live from confidence x recency, so it "regenerates" from these note changes; nothing ever
rewrites note text here.
"""

import json

from . import db, memory
from .db import Store

MERGE_AT = 0.95
CANDIDATE_AT = 0.82
DUPLICATE_PROPOSAL_AT = 0.88   # bge-small puts near-copies at ~0.9; paraphrases at 0.7-0.85 need a reviewer
EPISODE_KINDS = ("decision", "attempt", "gotcha", "plan")
REVIEW_KINDS = ("decision", "attempt", "gotcha", "plan", "project_fact", "policy")
STALE_BOARD_HOURS = 24


def _vec_available(conn) -> bool:
    return db.VEC_AVAILABLE and conn.execute("SELECT COUNT(*) FROM notes_vec_state").fetchone()[0] > 0


def similarity(conn, a_rowid: int, b_rowid: int) -> float | None:
    row = conn.execute(
        """SELECT vec_distance_cosine(a.embedding, b.embedding) FROM notes_vec a, notes_vec b
           WHERE a.rowid = ? AND b.rowid = ?""", (a_rowid, b_rowid)).fetchone()
    return None if row is None or row[0] is None else 1.0 - row[0]


def neighbours(conn, rowid: int, k: int = 8) -> list[tuple[int, float]]:
    rows = conn.execute(
        """SELECT rowid, distance FROM notes_vec
           WHERE embedding MATCH (SELECT embedding FROM notes_vec WHERE rowid = ?) AND k = ?""", (rowid, k + 1))
    return [(r[0], 1.0 - r[1]) for r in rows if r[0] != rowid]


def release_stale_board(store: Store, hours: int = STALE_BOARD_HOURS) -> int:
    cutoff = db.ago(hours=hours)
    with store.write() as w:
        return w.execute("UPDATE board SET released_at = ? WHERE released_at IS NULL AND heartbeat_at < ?",
                         (db.now_iso(), cutoff)).rowcount


def _absorb(w, keep, drop, status: str) -> None:
    """`keep` takes `drop`'s sources and gains confidence; `drop` points at `keep`."""
    sources = sorted(set(json.loads(keep["source_chunk_ids"] or "[]")) | set(json.loads(drop["source_chunk_ids"] or "[]")))
    w.execute("UPDATE notes SET confidence = MIN(0.95, confidence + 0.1), source_chunk_ids = ?, last_seen_at = ? WHERE id = ?",
              (json.dumps(sources), db.now_iso(), keep["id"]))
    w.execute("UPDATE notes SET status = ?, superseded_by = ? WHERE id = ?", (status, keep["id"], drop["id"]))
    w.execute("INSERT OR IGNORE INTO note_entities(note_id, entity_id) SELECT ?, entity_id FROM note_entities WHERE note_id = ?",
              (keep["id"], drop["id"]))


def fold_duplicate_proposals(store: Store) -> int:
    conn = store.conn()
    rows = conn.execute(
        """SELECT q.id AS qid, n.* , n.rowid AS rid FROM review_queue q JOIN notes n ON n.id = q.proposed_note_id
           WHERE q.decided_at IS NULL AND q.action = 'add' ORDER BY n.created_at""").fetchall()
    use_vec = _vec_available(conn)
    folded, gone = 0, set()
    for i, a in enumerate(rows):
        if a["id"] in gone:
            continue
        for b in rows[i + 1:]:
            if b["id"] in gone or (a["kind"], a["scope"], a["project_id"]) != (b["kind"], b["scope"], b["project_id"]):
                continue
            same = memory.normalise_title(a["title"]) == memory.normalise_title(b["title"])
            if not same and use_vec:
                sim = similarity(conn, a["rid"], b["rid"])
                same = sim is not None and sim >= DUPLICATE_PROPOSAL_AT
            if same:
                with store.write() as w:
                    _absorb(w, a, b, "tombstone")
                    w.execute("UPDATE review_queue SET decided_at = ?, decision = 'duplicate' WHERE id = ?",
                              (db.now_iso(), b["qid"]))
                gone.add(b["id"])
                folded += 1
    return folded


def _order(note) -> tuple:
    """Creation order: time, then insertion order for notes written in the same millisecond."""
    return (note["created_at"], note["rid"])


def _active(conn, kinds) -> list:
    return conn.execute(
        f"""SELECT rowid AS rid, * FROM notes WHERE status = 'active' AND kind IN ({','.join('?' * len(kinds))})""",
        kinds).fetchall()


def merge_near_duplicates(store: Store) -> int:
    conn = store.conn()
    if not _vec_available(conn):
        return 0
    notes = {r["rid"]: r for r in _active(conn, EPISODE_KINDS)}
    merged, gone = 0, set()
    for rid, a in sorted(notes.items(), key=lambda kv: _order(kv[1])):
        if rid in gone:
            continue
        for nrid, sim in neighbours(conn, rid):
            b = notes.get(nrid)
            if b is None or nrid in gone or sim < MERGE_AT or (a["kind"], a["project_id"]) != (b["kind"], b["project_id"]):
                continue
            keep, drop = (a, b) if _order(a) <= _order(b) else (b, a)
            with store.write() as w:
                _absorb(w, keep, drop, "superseded")
            gone.add(drop["rid"])
            merged += 1
            if drop is a:
                break
    return merged


def queue_candidates(store: Store) -> int:
    conn = store.conn()
    if not _vec_available(conn):
        return 0
    notes = {r["rid"]: r for r in _active(conn, REVIEW_KINDS)}
    queued = 0
    with store.write() as w:
        for rid, a in notes.items():
            for nrid, sim in neighbours(conn, rid):
                b = notes.get(nrid)
                if b is None or sim < CANDIDATE_AT or (a["kind"], a["project_id"]) != (b["kind"], b["project_id"]):
                    continue
                if sim >= MERGE_AT and a["kind"] in EPISODE_KINDS:
                    continue  # merged automatically
                older, newer = (a, b) if _order(a) <= _order(b) else (b, a)
                queued += w.execute(
                    "INSERT OR IGNORE INTO consolidation(a_id, b_id, similarity, created_at) VALUES (?, ?, ?, ?)",
                    (older["id"], newer["id"], round(sim, 3), db.now_iso())).rowcount
    return queued


def nightly(store: Store) -> dict:
    result = {
        "board_released": release_stale_board(store),
        "proposals_folded": fold_duplicate_proposals(store),
        "notes_merged": merge_near_duplicates(store),
        "pairs_queued": queue_candidates(store),
    }
    with store.write() as w:
        db.set_meta(w, "last_consolidation", db.now_iso())
    return result


def pending(store: Store, limit: int = 20) -> list[dict]:
    rows = store.conn().execute(
        """SELECT c.id, c.similarity, a.id AS a_id, a.kind, a.title AS a_title, a.body AS a_body, a.created_at AS a_at,
                  b.id AS b_id, b.title AS b_title, b.body AS b_body, b.created_at AS b_at
           FROM consolidation c JOIN notes a ON a.id = c.a_id JOIN notes b ON b.id = c.b_id
           WHERE c.decided_at IS NULL AND a.status = 'active' AND b.status = 'active'
           ORDER BY c.similarity DESC LIMIT ?""", (limit,)).fetchall()
    return [{"id": r["id"], "kind": r["kind"], "similarity": r["similarity"],
             "older": {"id": r["a_id"], "title": r["a_title"], "body": r["a_body"], "created_at": r["a_at"][:10]},
             "newer": {"id": r["b_id"], "title": r["b_title"], "body": r["b_body"], "created_at": r["b_at"][:10]}}
            for r in rows]


VERDICTS = ("same", "newer", "different")


def decide(store: Store, pair_id: int, verdict: str) -> dict:
    """same: fold the newer into the older. newer: the newer replaces the older (proposed, for policy and
    project facts). different: leave both, and never ask about this pair again."""
    if verdict not in VERDICTS:
        raise memory.MemError(f"verdict must be one of {VERDICTS}")
    conn = store.conn()
    pair = conn.execute("SELECT * FROM consolidation WHERE id = ?", (pair_id,)).fetchone()
    if pair is None or pair["decided_at"]:
        raise memory.MemError(f"no open pair {pair_id}")
    a = conn.execute("SELECT * FROM notes WHERE id = ?", (pair["a_id"],)).fetchone()
    b = conn.execute("SELECT * FROM notes WHERE id = ?", (pair["b_id"],)).fetchone()
    summary = "kept both"
    with store.write() as w:
        if verdict == "same":
            _absorb(w, a, b, "superseded")
            summary = f"folded {b['id']} into {a['id']}"
        elif verdict == "newer":
            if a["kind"] in memory.GATED_KINDS:
                memory._queue(w, a["id"], "retire", f"Replaced by a newer note: {b['title']}",
                              f"newer note {b['id']} contradicts it", None, a["scope"])
                summary = f"proposed retiring {a['id']} in the mem-review skill"
            else:
                w.execute("UPDATE notes SET status = 'superseded', superseded_by = ? WHERE id = ?", (b["id"], a["id"]))
                w.execute("UPDATE notes SET supersedes = COALESCE(supersedes, ?) WHERE id = ?", (a["id"], b["id"]))
                summary = f"{b['id']} supersedes {a['id']}"
        w.execute("UPDATE consolidation SET decided_at = ?, verdict = ? WHERE id = ?", (db.now_iso(), verdict, pair_id))
    return {"ok": True, "verdict": verdict, "summary": summary}
