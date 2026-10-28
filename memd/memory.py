"""Operations behind the MCP tools and the CLI. Every function takes a Store and returns plain JSON-able data."""

import json
import re
from datetime import datetime, timezone

from . import db, search
from .db import Store

NOTE_KINDS = {"policy", "project_fact", "gotcha", "decision", "attempt", "plan", "digest", "entity"}
GATED_KINDS = {"policy", "project_fact"}
BOARD_STALE_MINUTES = 30
MAX_BODY_CHARS = 1200


class MemError(ValueError):
    pass


def _scope_project(scope: str, project: str | None) -> str | None:
    if scope.startswith("project:"):
        return scope.split(":", 1)[1]
    return project


def normalise_title(title: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", title.lower()).split())


def _same_note(conn, kind: str, project_id: str | None, scope: str, title: str):
    """An earlier note stating the same thing: same kind, same place, same title once normalised."""
    key = normalise_title(title)
    rows = conn.execute(
        """SELECT * FROM notes WHERE kind = ? AND scope = ? AND COALESCE(project_id, '') = COALESCE(?, '')
           AND status IN ('active', 'proposed', 'tombstone') ORDER BY created_at DESC""",
        (kind, scope, project_id),
    ).fetchall()
    return next((r for r in rows if normalise_title(r["title"]) == key), None)


def remember(store: Store, kind: str, title: str, body: str, scope: str = "global", project: str | None = None,
             tags: list[str] | None = None, entities: list[str] | None = None, confidence: float | None = None,
             source_session_id: str | None = None, source_chunk_ids: list[int] | None = None,
             typed_by_user: bool = False, retro: dict | None = None, restate: bool = False) -> dict:
    """Write a note. Policy and project facts from a session become proposals; only the user's own CLI
    seeding (typed_by_user) writes them active. Every other kind needs provenance.

    With restate=True (the distiller), a note that repeats an earlier one is not written again: an active
    note gains confidence (+0.1, up to 0.95) and the new sources; a proposal already waiting, or one the user
    rejected (tombstone), is left alone so it is never raised twice."""
    if kind not in NOTE_KINDS:
        raise MemError(f"kind must be one of {sorted(NOTE_KINDS)}")
    if not title.strip() or not body.strip():
        raise MemError("title and body are required")
    if not (scope == "global" or scope.startswith(("project:", "path:"))):
        raise MemError("scope must be global, project:<id> or path:<glob>")
    if len(body) > MAX_BODY_CHARS:
        raise MemError(f"body must be under {MAX_BODY_CHARS} chars")
    if not typed_by_user and not source_session_id:
        raise MemError("a note needs a source: pass the session it came from")

    gated = kind in GATED_KINDS and not typed_by_user
    project_id = _scope_project(scope, project)
    now = db.now_iso()
    if restate and kind != "digest":
        same = _same_note(store.conn(), kind, project_id, scope, title)
        if same is not None:
            if same["status"] != "active":
                return {"id": same["id"], "status": same["status"], "restated": True,
                        "summary": f"already {same['status']}; not raised again"}
            sources = sorted(set(json.loads(same["source_chunk_ids"] or "[]")) | set(source_chunk_ids or []))
            with store.write() as w:
                w.execute(
                    "UPDATE notes SET confidence = MIN(0.95, confidence + 0.1), last_seen_at = ?, source_chunk_ids = ? WHERE id = ?",
                    (now, json.dumps(sources), same["id"]),
                )
            return {"id": same["id"], "status": "active", "restated": True, "summary": "restated; confidence raised"}

    note_id = db.ulid()
    source = "user" if typed_by_user else source_session_id
    with store.write() as w:
        w.execute(
            """INSERT INTO notes(id, kind, scope, project_id, title, body, tags, confidence, status,
                 source_session_id, source_chunk_ids, created_at, valid_from, last_seen_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (note_id, kind, scope, project_id, title.strip(), body.strip(),
             json.dumps(tags or []), confidence if confidence is not None else (1.0 if typed_by_user else 0.6),
             "proposed" if gated else "active", source, json.dumps(source_chunk_ids or []), now, now, now),
        )
        _link_entities(w, note_id, entities)
        if gated:
            retro = retro or {}
            proposal_id = _queue(w, note_id, "add", retro.get("problem") or f"Remember: {title.strip()}",
                                 retro.get("cause"), retro.get("fix") or body.strip(),
                                 retro.get("where") or ("~/.claude/CLAUDE.md" if kind == "policy" else scope))
            return {"proposal_id": proposal_id, "note_id": note_id, "status": "proposed",
                    "summary": f"Proposed {kind} note; it waits in the mem-review skill before any session sees it."}
    return {"id": note_id, "cite": f"[mem:{note_id}]", "status": "active", "summary": f"Saved {kind} note {note_id}."}


def _link_entities(w, note_id: str, entities: list[str] | None) -> None:
    for ent in entities or []:
        if not isinstance(ent, str) or not ent.strip():
            continue
        ekind, _, name = ent.partition(":")
        w.execute("INSERT OR IGNORE INTO entities(id, kind, name) VALUES (?, ?, ?)", (ent, ekind, name or ent))
        w.execute("INSERT OR IGNORE INTO note_entities(note_id, entity_id) VALUES (?, ?)", (note_id, ent))


def _queue(w, note_id: str, action: str, problem, cause, fix, where, decided: str | None = None) -> str:
    rid = db.ulid()
    now = db.now_iso()
    w.execute(
        """INSERT INTO review_queue(id, proposed_note_id, action, problem, cause, fix, where_, created_at,
             decided_at, decision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (rid, note_id, action, problem, cause, fix, where, now, now if decided else None, decided),
    )
    return rid


def _note(conn, note_id: str):
    row = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
    if row is None:
        raise MemError(f"no note {note_id}")
    return row


def supersede(store: Store, old_id: str, title: str, body: str, session_id: str | None = None,
              typed_by_user: bool = False) -> dict:
    """A fact changed: write the new note and link it to the old one. Policy and project facts are only
    proposed; the swap happens when the user approves it in the mem-review skill."""
    old = _note(store.conn(), old_id)
    if old["status"] != "active":
        raise MemError(f"note {old_id} is {old['status']}, not active")
    if len(body) > MAX_BODY_CHARS:
        raise MemError(f"body must be under {MAX_BODY_CHARS} chars")
    if not typed_by_user and not session_id:
        raise MemError("pass the session this change comes from")
    gated = old["kind"] in GATED_KINDS and not typed_by_user
    new_id, now = db.ulid(), db.now_iso()
    with store.write() as w:
        w.execute(
            """INSERT INTO notes(id, kind, scope, project_id, title, body, tags, confidence, status, supersedes,
                 source_session_id, source_chunk_ids, created_at, valid_from, last_seen_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?)""",
            (new_id, old["kind"], old["scope"], old["project_id"], title.strip(), body.strip(), old["tags"],
             1.0 if typed_by_user else 0.6, "proposed" if gated else "active", old_id,
             "user" if typed_by_user else session_id, now, now, now),
        )
        if gated:
            rid = _queue(w, new_id, "supersede", f"Replace: {old['title']}", None, body.strip(),
                         "~/.claude/CLAUDE.md" if old["kind"] == "policy" else old["scope"])
            return {"proposal_id": rid, "note_id": new_id, "status": "proposed",
                    "summary": "Proposed the replacement; it waits in the mem-review skill."}
        w.execute("UPDATE notes SET status = 'superseded', superseded_by = ? WHERE id = ?", (new_id, old_id))
    return {"id": new_id, "cite": f"[mem:{new_id}]", "status": "active", "supersedes": old_id,
            "summary": f"{old_id} superseded by {new_id}"}


def forget(store: Store, note_id: str, reason: str, session_id: str | None = None,
           typed_by_user: bool = False) -> dict:
    """Tombstone a note so it is never surfaced again; nothing is deleted and the ledger keeps its source.
    Policy and project facts are only proposed for retirement."""
    note = _note(store.conn(), note_id)
    if note["status"] in ("tombstone", "superseded"):
        return {"ok": True, "summary": f"{note_id} is already {note['status']}"}
    gated = note["kind"] in GATED_KINDS and note["status"] == "active" and not typed_by_user
    with store.write() as w:
        if gated:
            rid = _queue(w, note_id, "retire", f"Forget: {note['title']}", reason, None,
                         "~/.claude/CLAUDE.md" if note["kind"] == "policy" else note["scope"])
            return {"proposal_id": rid, "status": "proposed", "summary": "Retirement proposed; it waits in the mem-review skill."}
        w.execute("UPDATE notes SET status = 'tombstone', last_seen_at = ? WHERE id = ?", (db.now_iso(), note_id))
        _queue(w, note_id, "retire", f"Forget: {note['title']}", reason, None, note["scope"],
               decided="approved")
    return {"ok": True, "summary": f"{note_id} will not be surfaced again"}


def get(store: Store, id: str, with_source: bool = True) -> dict:
    conn = store.conn()
    if id.startswith("session:"):
        return _get_session(conn, id.split(":", 1)[1])
    if id.startswith("chunk:"):
        return _get_chunk(conn, int(id.split(":", 1)[1]))
    row = conn.execute("SELECT * FROM notes WHERE id = ?", (id,)).fetchone()
    if not row:
        raise MemError(f"no note {id}")
    note = search.note_dict(row, full=True)
    chain = []
    cur = row
    while cur and cur["supersedes"]:
        cur = conn.execute("SELECT * FROM notes WHERE id = ?", (cur["supersedes"],)).fetchone()
        if cur:
            chain.append(search.note_dict(cur))
    note["supersession_chain"] = chain
    if with_source and note.get("source_chunk_ids"):
        ids = note["source_chunk_ids"]
        rows = conn.execute(
            f"SELECT id, session_id, turn_index, role, ts, text FROM chunks WHERE id IN ({','.join('?' * len(ids))})",
            ids,
        ).fetchall()
        note["source"] = [dict(r) for r in rows]
    return {"notes": [note], "summary": f"{note['kind']} note from {note['created_at'][:10]}"}


def _get_chunk(conn, chunk_id: int) -> dict:
    row = conn.execute("SELECT * FROM chunks WHERE id = ?", (chunk_id,)).fetchone()
    if not row:
        raise MemError(f"no chunk {chunk_id}")
    turn = conn.execute(
        "SELECT id, role, ts, text, tools_used, files_touched FROM chunks WHERE session_id = ? AND turn_index = ? ORDER BY id",
        (row["session_id"], row["turn_index"]),
    ).fetchall()
    sess = conn.execute(
        "SELECT s.*, p.name AS project_name FROM sessions s LEFT JOIN projects p ON p.id = s.project_id WHERE s.id = ?",
        (row["session_id"],),
    ).fetchone()
    return {
        "rows": [dict(r) for r in turn],
        "session": _session_dict(sess) if sess else None,
        "lines": [row["line_start"], row["line_end"]],
        "summary": f"turn {row['turn_index']} of session {row['session_id']} ({row['ts'][:10]})",
    }


def _session_dict(s, full: bool = True) -> dict:
    d = {
        "id": s["id"], "project": s["project_name"] if "project_name" in s.keys() else s["project_id"],
        "title": s["title"], "branch": s["branch"], "worktree": s["worktree"], "pr": s["pr"],
        "started_at": s["started_at"], "ended_at": s["ended_at"], "parent_session_id": s["parent_session_id"],
        "transcript_path": s["transcript_path"],
    }
    if not full:  # list views: what a model needs to pick a session, nothing more
        d = {k: v for k, v in d.items() if v is not None and k not in ("transcript_path", "worktree", "parent_session_id")}
        if d.get("started_at"):
            d["started_at"] = d["started_at"][:16]
    return d


def _get_session(conn, session_id: str) -> dict:
    s = conn.execute(
        "SELECT s.*, p.name AS project_name FROM sessions s LEFT JOIN projects p ON p.id = s.project_id WHERE s.id = ?",
        (session_id,),
    ).fetchone()
    if not s:
        raise MemError(f"no session {session_id}")
    out = _session_dict(s)
    prompts = conn.execute(
        "SELECT turn_index, ts, substr(text, 1, 300) AS text FROM chunks WHERE session_id = ? AND role = 'user' ORDER BY turn_index LIMIT 10",
        (session_id,),
    ).fetchall()
    out["prompts"] = [dict(p) for p in prompts]
    if s["digest_note_id"]:
        d = conn.execute("SELECT * FROM notes WHERE id = ?", (s["digest_note_id"],)).fetchone()
        out["digest"] = search.note_dict(d) if d else None
    return {"rows": [out], "summary": f"session {session_id}: {s['title'] or 'untitled'}"}


def board(store: Store, project: str | None = None, exclude_session: str | None = None) -> list[dict]:
    cutoff = db.ago(minutes=BOARD_STALE_MINUTES)
    args: list = [cutoff]
    sql = """SELECT b.*, s.title FROM board b LEFT JOIN sessions s ON s.id = b.session_id
             WHERE b.released_at IS NULL AND b.heartbeat_at >= ?"""
    if project:
        sql += " AND b.project_id = ?"
        args.append(project)
    if exclude_session:
        sql += " AND b.session_id != ?"
        args.append(exclude_session)
    sql += " ORDER BY b.heartbeat_at DESC"
    now = datetime.now(timezone.utc)
    rows = []
    for r in store.conn().execute(sql, args).fetchall():
        hb = db.parse_iso(r["heartbeat_at"])
        rows.append({
            "session_id": r["session_id"], "worktree": r["worktree"], "branch": r["branch"], "ticket": r["ticket"],
            "pr": r["pr"], "task": r["task"] or r["title"], "files": json.loads(r["files"] or "[]"),
            "age_min": round((now - hb).total_seconds() / 60, 1) if hb else None,
        })
    return rows


def claim(store: Store, session_id: str, task: str, worktree: str | None = None, branch: str | None = None,
          ticket: str | None = None, pr: str | None = None, cwd: str | None = None, selection=None) -> dict:
    """Put what this session is doing on the board. A session that never ran a SessionStart hook (a subagent,
    a worker an orchestrator started, an agent without hooks) registers itself here by passing its worktree
    or cwd."""
    with store.write() as w:
        cur = w.execute(
            """UPDATE board SET task = ?, worktree = COALESCE(?, worktree), branch = COALESCE(?, branch),
                 ticket = COALESCE(?, ticket), pr = COALESCE(?, pr), heartbeat_at = ?, released_at = NULL
               WHERE session_id = ?""",
            (task, worktree, branch, ticket, pr, db.now_iso(), session_id),
        )
        if cur.rowcount:
            return {"ok": True, "summary": f"claimed: {task}"}
    where = worktree or cwd
    if not where:
        raise MemError(f"session {session_id} is not on the board; pass worktree (or cwd) to register it")
    from . import projects

    project = projects.resolve(where)
    if selection is not None and not selection.allows_project(project):
        raise MemError(f"{project.name} is not a project memd tracks (see `mem index --list`)")
    now = db.now_iso()
    with store.write() as w:
        projects.upsert(w, project, now)
        w.execute(
            """INSERT INTO sessions(id, project_id, transcript_path, cwd, worktree, branch, started_at)
               VALUES (?, ?, '', ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING""",
            (session_id, project.id, where, worktree or project.worktree, branch, now),
        )
        w.execute(
            """INSERT INTO board(session_id, project_id, worktree, branch, ticket, pr, task, files, heartbeat_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, '[]', ?)""",
            (session_id, project.id, worktree or project.worktree, branch, ticket, pr, task, now),
        )
    return {"ok": True, "summary": f"registered on the board and claimed: {task}"}


def sessions(store: Store, project: str | None = None, since: str | None = None, limit: int = 10,
             undistilled_min_prompts: int | None = None) -> list[dict]:
    """Recent top-level sessions. With undistilled_min_prompts, only those with at least that many prompts
    and turns not yet saved to memory."""
    args: list = []
    sql = """SELECT s.*, p.name AS project_name, n.title AS digest_title,
                    (SELECT COUNT(*) FROM chunks c WHERE c.session_id = s.id AND c.role = 'user') AS prompts
             FROM sessions s
             LEFT JOIN projects p ON p.id = s.project_id LEFT JOIN notes n ON n.id = s.digest_note_id
             WHERE s.parent_session_id IS NULL"""
    if undistilled_min_prompts is not None:
        sql += """ AND (s.digested_turn IS NULL OR s.digested_turn < (SELECT MAX(turn_index) FROM chunks c WHERE c.session_id = s.id))
                   AND (SELECT COUNT(*) FROM chunks c WHERE c.session_id = s.id AND c.role = 'user') >= ?"""
        args.append(undistilled_min_prompts)
    if project:
        sql += " AND s.project_id = ?"
        args.append(project)
    if since:
        sql += " AND s.started_at >= ?"
        args.append(since)
    sql += " ORDER BY s.started_at DESC LIMIT ?"
    args.append(max(1, min(limit, 200)))
    out = []
    for s in store.conn().execute(sql, args).fetchall():
        d = _session_dict(s, full=False)
        if s["digest_title"]:
            d["digest_title"] = s["digest_title"]
        d["prompts"] = s["prompts"]
        out.append(d)
    return out


def resolve_project_arg(store: Store, project: str | None) -> str | None:
    """Accept a project id, a name ('org/repo' or 'repo'), or a path."""
    if not project:
        return None
    conn = store.conn()
    row = conn.execute(
        "SELECT id FROM projects WHERE id = ? OR name = ? OR name LIKE ? OR root_path = ? ORDER BY updated_at DESC",
        (project, project, f"%/{project}", project),
    ).fetchone()
    if row:
        return row["id"]
    from . import projects as proj
    return proj.resolve(project).id
