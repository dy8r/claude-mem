"""Operations behind the MCP tools and the CLI. Every function takes a Store and returns plain JSON-able data."""

import json
from datetime import datetime, timedelta, timezone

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


def remember(store: Store, kind: str, title: str, body: str, scope: str = "global", project: str | None = None,
             tags: list[str] | None = None, entities: list[str] | None = None, confidence: float | None = None,
             source_session_id: str | None = None, source_chunk_ids: list[int] | None = None,
             typed_by_user: bool = False) -> dict:
    """Write a note. Policy and project facts from a session become proposals; only the user's own CLI
    seeding (typed_by_user) writes them active. Every other kind needs provenance."""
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
    note_id = db.ulid()
    now = db.now_iso()
    source = "user" if typed_by_user else source_session_id
    with store.write() as w:
        w.execute(
            """INSERT INTO notes(id, kind, scope, project_id, title, body, tags, confidence, status,
                 source_session_id, source_chunk_ids, created_at, valid_from, last_seen_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (note_id, kind, scope, _scope_project(scope, project), title.strip(), body.strip(),
             json.dumps(tags or []), confidence if confidence is not None else (1.0 if typed_by_user else 0.6),
             "proposed" if gated else "active", source, json.dumps(source_chunk_ids or []), now, now, now),
        )
        for ent in entities or []:
            ekind, _, name = ent.partition(":")
            w.execute("INSERT OR IGNORE INTO entities(id, kind, name) VALUES (?, ?, ?)", (ent, ekind, name or ent))
            w.execute("INSERT OR IGNORE INTO note_entities(note_id, entity_id) VALUES (?, ?)", (note_id, ent))
        if gated:
            proposal_id = db.ulid()
            w.execute(
                """INSERT INTO review_queue(id, proposed_note_id, action, problem, fix, where_, created_at)
                   VALUES (?, ?, 'add', ?, ?, ?, ?)""",
                (proposal_id, note_id, f"Remember: {title.strip()}", body.strip(),
                 "~/.claude/CLAUDE.md" if kind == "policy" else scope, now),
            )
            return {"proposal_id": proposal_id, "note_id": note_id, "status": "proposed",
                    "summary": f"Proposed {kind} note; it waits in /mem-review before any session sees it."}
    return {"id": note_id, "cite": f"[mem:{note_id}]", "status": "active", "summary": f"Saved {kind} note {note_id}."}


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


def _session_dict(s) -> dict:
    return {
        "id": s["id"], "project": s["project_name"] if "project_name" in s.keys() else s["project_id"],
        "title": s["title"], "branch": s["branch"], "worktree": s["worktree"], "pr": s["pr"],
        "started_at": s["started_at"], "ended_at": s["ended_at"], "parent_session_id": s["parent_session_id"],
        "transcript_path": s["transcript_path"],
    }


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
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=BOARD_STALE_MINUTES)).isoformat().replace("+00:00", "Z")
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
          ticket: str | None = None, pr: str | None = None) -> dict:
    with store.write() as w:
        cur = w.execute(
            """UPDATE board SET task = ?, worktree = COALESCE(?, worktree), branch = COALESCE(?, branch),
                 ticket = COALESCE(?, ticket), pr = COALESCE(?, pr), heartbeat_at = ?, released_at = NULL
               WHERE session_id = ?""",
            (task, worktree, branch, ticket, pr, db.now_iso(), session_id),
        )
        if cur.rowcount == 0:
            raise MemError(f"session {session_id} is not on the board; it registers at SessionStart")
    return {"ok": True, "summary": f"claimed: {task}"}


def sessions(store: Store, project: str | None = None, since: str | None = None, limit: int = 10) -> list[dict]:
    args: list = []
    sql = """SELECT s.*, p.name AS project_name, n.title AS digest_title FROM sessions s
             LEFT JOIN projects p ON p.id = s.project_id LEFT JOIN notes n ON n.id = s.digest_note_id
             WHERE s.parent_session_id IS NULL"""
    if project:
        sql += " AND s.project_id = ?"
        args.append(project)
    if since:
        sql += " AND s.started_at >= ?"
        args.append(since)
    sql += " ORDER BY s.started_at DESC LIMIT ?"
    args.append(max(1, min(limit, 50)))
    out = []
    for s in store.conn().execute(sql, args).fetchall():
        d = _session_dict(s)
        d["digest_title"] = s["digest_title"]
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
