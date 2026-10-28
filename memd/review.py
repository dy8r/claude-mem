"""The gate for durable changes. Proposals sit in review_queue until you approve, edit or reject them.

Approving an `add` makes the note active; a `supersede` swaps the old note for the new one; a `retire`
tombstones the note. Rejecting tombstones the proposed note, so the distiller never raises it again.
Whenever an active global policy note changes, the managed part of ~/.claude/CLAUDE.md is rewritten from
the store (with a backup), so your rules hold even when memd is down.
"""

from . import claude_md, db
from .db import Store
from .memory import MAX_BODY_CHARS, MemError

DECISIONS = ("approve", "edit", "reject")


def pending(store: Store) -> list[dict]:
    rows = store.conn().execute(
        """SELECT q.*, n.rowid AS rid, n.kind, n.scope, n.title, n.body, n.status AS note_status, n.supersedes,
                  n.source_session_id, n.created_at AS note_created_at, s.title AS session_title,
                  old.title AS old_title, old.body AS old_body
           FROM review_queue q JOIN notes n ON n.id = q.proposed_note_id
           LEFT JOIN sessions s ON s.id = n.source_session_id
           LEFT JOIN notes old ON old.id = n.supersedes
           WHERE q.decided_at IS NULL ORDER BY q.created_at"""
    ).fetchall()
    out = []
    for r in rows:
        item = {
            "id": r["id"], "action": r["action"], "kind": r["kind"], "scope": r["scope"],
            "title": r["title"], "body": r["body"],
            "problem": r["problem"], "cause": r["cause"], "fix": r["fix"], "where": r["where_"],
            "note_id": r["proposed_note_id"], "source_session_id": r["source_session_id"],
            "source_session_title": r["session_title"], "created_at": r["created_at"],
        }
        if r["action"] == "supersede":
            item["replaces"] = {"id": r["supersedes"], "title": r["old_title"], "body": r["old_body"]}
        out.append(item)
    _mark_similar(store, rows, out)
    return out


SIMILAR_AT = 0.72


def _mark_similar(store: Store, rows, items: list[dict]) -> None:
    """Point each proposal at waiting proposals that probably say the same thing, so a reviewer sees them
    together: the same rule raised by three sessions in three wordings."""
    from . import consolidate

    conn = store.conn()
    if not consolidate._vec_available(conn):
        return
    for i, a in enumerate(rows):
        for j, b in enumerate(rows):
            if i == j or (a["kind"], a["scope"]) != (b["kind"], b["scope"]) or "add" not in (a["action"], b["action"]):
                continue
            sim = consolidate.similarity(conn, a["rid"], b["rid"])
            if sim is not None and sim >= SIMILAR_AT:
                items[i].setdefault("similar_to", []).append(items[j]["id"])


def decide(store: Store, review_id: str, decision: str, edited_title: str | None = None,
           edited_body: str | None = None, backup_dir=None) -> dict:
    if decision not in DECISIONS:
        raise MemError(f"decision must be one of {DECISIONS}")
    conn = store.conn()
    q = conn.execute("SELECT * FROM review_queue WHERE id = ?", (review_id,)).fetchone()
    if q is None:
        raise MemError(f"no proposal {review_id}")
    if q["decided_at"]:
        raise MemError(f"proposal {review_id} was already {q['decision']}")
    note = conn.execute("SELECT * FROM notes WHERE id = ?", (q["proposed_note_id"],)).fetchone()
    if note is None:
        raise MemError(f"the note behind proposal {review_id} is gone")
    if edited_body is not None and len(edited_body) > MAX_BODY_CHARS:
        raise MemError(f"body must be under {MAX_BODY_CHARS} chars")
    if decision == "edit" and not (edited_title or edited_body):
        raise MemError("an edit needs edited_title or edited_body")

    now = db.now_iso()
    recorded = {"approve": "approved", "edit": "edited", "reject": "rejected"}[decision]
    with store.write() as w:
        if decision == "reject":
            if q["action"] in ("add", "supersede"):
                w.execute("UPDATE notes SET status = 'tombstone' WHERE id = ?", (note["id"],))
            summary = f"rejected: {note['title']}"
        elif q["action"] == "retire":
            w.execute("UPDATE notes SET status = 'tombstone', last_seen_at = ? WHERE id = ?", (now, note["id"]))
            summary = f"retired: {note['title']}"
        else:
            title = (edited_title or note["title"]).strip()
            body = (edited_body or note["body"]).strip()
            w.execute(
                "UPDATE notes SET status = 'active', title = ?, body = ?, confidence = MAX(confidence, 0.9), "
                "valid_from = ?, last_seen_at = ? WHERE id = ?",
                (title, body, now, now, note["id"]),
            )
            if q["action"] == "supersede" and note["supersedes"]:
                w.execute("UPDATE notes SET status = 'superseded', superseded_by = ? WHERE id = ?",
                          (note["id"], note["supersedes"]))
            summary = f"{recorded}: {title}"
        w.execute("UPDATE review_queue SET decided_at = ?, decision = ? WHERE id = ?", (now, recorded, review_id))

    result = {"ok": True, "decision": recorded, "note_id": note["id"], "summary": summary}
    if note["kind"] == "policy" and note["scope"] == "global":
        mirrored = mirror_policies(store, backup_dir)
        if mirrored:
            result["mirrored_to"] = str(mirrored)
    return result


def mirror_policies(store: Store, backup_dir=None) -> str | None:
    """Rewrite the managed block of CLAUDE.md from every active global policy note. Returns the path when
    the file changed. Notes record mirrored_to only while the mem section exists to hold them."""
    from . import config

    rows = store.conn().execute(
        "SELECT id, title, body FROM notes WHERE kind = 'policy' AND scope = 'global' AND status = 'active' ORDER BY created_at"
    ).fetchall()
    lines = []
    for r in rows:
        body = " ".join(r["body"].split())
        lines.append(f"- {r['title']}" + ("" if body == r["title"] else f": {body}") + f" [mem:{r['id']}]")
    holders = [t for t in claude_md.targets() if claude_md.render_managed(t.read_text(), lines) is not None]
    backups = backup_dir or (config.load().home / "backups")
    changed = [c for t in holders if (c := claude_md.write_managed(lines, backups, t))]
    with store.write() as w:
        w.execute("UPDATE notes SET mirrored_to = NULL WHERE kind = 'policy'")
        if holders:
            for r in rows:
                w.execute("UPDATE notes SET mirrored_to = ? WHERE id = ?", (", ".join(map(str, holders)), r["id"]))
    return ", ".join(map(str, changed)) if changed else None


def as_table(items: list[dict]) -> str:
    """Plain-text rendering for the CLI."""
    out = []
    for i, it in enumerate(items, 1):
        out.append(f"[{i}] {it['action']} {it['kind']} ({it['scope']})  id {it['id']}")
        out.append(f"    {it['title']}")
        if it.get("replaces"):
            out.append(f"    replaces: {it['replaces']['title']}")
        for key in ("problem", "cause", "fix", "where"):
            if it.get(key):
                out.append(f"    {key + ':':<8} {it[key]}")
        src = it.get("source_session_title") or it.get("source_session_id") or ""
        out.append(f"    source:  {src} · {it['created_at'][:10]}")
        if it.get("similar_to"):
            nums = [str(k) for k, other in enumerate(items, 1) if other["id"] in it["similar_to"]]
            out.append(f"    similar: probably the same as [{', '.join(nums)}]")
    return "\n".join(out)
