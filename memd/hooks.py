"""Hook handlers. No LLM work and no transcript parsing here: each must answer within its budget
(SessionStart 500 ms, UserPromptSubmit 300 ms). Returns the text the `mem hook` CLI prints to stdout."""

import json
import re

from . import db, pack, projects
from .db import Store
from .redact import NOT_TICKETS

# A ticket starts a branch segment (HC-2142/x, hc-2727-fix); 'feature-238e31' worktree suffixes are not tickets.
TICKET_IN_BRANCH = re.compile(r"(?:^|/)([A-Za-z][A-Za-z0-9]{1,9})-(\d+)(?![A-Za-z0-9])")
MAX_BOARD_FILES = 50


def _ticket(branch: str | None) -> str | None:
    m = TICKET_IN_BRANCH.search(branch or "")
    if not m or m.group(1).upper() in NOT_TICKETS:
        return None
    return f"{m.group(1).upper()}-{m.group(2)}"


def _register(store: Store, payload: dict, selection: projects.Selection | None = None) -> projects.Project | None:
    """Upsert the session and its board row. Identity comes from the project dir; the board from cwd.
    A project the selection leaves out is resolved (its session still gets global policy) but not written."""
    session_id = payload.get("session_id")
    cwd = payload.get("cwd") or payload.get("_project_dir")
    if not session_id or not cwd:
        return None
    project = projects.resolve(payload.get("_project_dir") or cwd)
    if selection and not selection.allows_project(project):
        return project
    here = projects.resolve(cwd)
    branch = projects.current_branch(cwd)
    worktree = here.worktree
    now = db.now_iso()
    with store.write() as w:
        projects.upsert(w, project, now)
        w.execute(
            """INSERT INTO sessions(id, project_id, transcript_path, cwd, worktree, branch, started_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET project_id = excluded.project_id, cwd = excluded.cwd,
                 worktree = COALESCE(excluded.worktree, sessions.worktree),
                 branch = COALESCE(excluded.branch, sessions.branch), ended_at = NULL""",
            (session_id, project.id, payload.get("transcript_path") or "", cwd, worktree, branch, now),
        )
        pr = w.execute("SELECT pr FROM sessions WHERE id = ?", (session_id,)).fetchone()["pr"]
        w.execute(
            """INSERT INTO board(session_id, project_id, worktree, branch, ticket, pr, files, heartbeat_at)
               VALUES (?, ?, ?, ?, ?, ?, '[]', ?)
               ON CONFLICT(session_id) DO UPDATE SET project_id = excluded.project_id,
                 worktree = excluded.worktree, branch = excluded.branch,
                 ticket = COALESCE(excluded.ticket, board.ticket), pr = COALESCE(excluded.pr, board.pr),
                 heartbeat_at = excluded.heartbeat_at, released_at = NULL""",
            (session_id, project.id, worktree, branch, _ticket(branch), pr, now),
        )
    return project


def _heartbeat(store: Store, payload: dict) -> bool:
    session_id = payload.get("session_id")
    if not session_id:
        return False
    with store.write() as w:
        cur = w.execute(
            "UPDATE board SET heartbeat_at = ?, released_at = NULL WHERE session_id = ?", (db.now_iso(), session_id)
        )
        return cur.rowcount > 0


def session_start(store: Store, payload: dict, budget_tokens: int = 8000,
                  selection: projects.Selection | None = None) -> str:
    project = _register(store, payload, selection)
    if project is None:
        return ""
    return pack.build(store, project.id, payload.get("session_id"), budget_tokens, project.name)


def prompt(store: Store, payload: dict, selection: projects.Selection | None = None, recall=None) -> str:
    # The daemon may have started after this session did; register it on first sight.
    if not _heartbeat(store, payload):
        _register(store, payload, selection)
    return recall(payload) if recall else ""


def file_touched(store: Store, payload: dict, selection: projects.Selection | None = None) -> str:
    session_id = payload.get("session_id")
    inp = payload.get("tool_input") or {}
    path = inp.get("file_path") or inp.get("notebook_path")
    if not session_id or not path:
        return ""
    if not _heartbeat(store, payload):
        _register(store, payload, selection)
    with store.write() as w:
        row = w.execute("SELECT files FROM board WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            return ""
        files = [f for f in json.loads(row["files"] or "[]") if f != path] + [path]
        w.execute("UPDATE board SET files = ? WHERE session_id = ?", (json.dumps(files[-MAX_BOARD_FILES:]), session_id))
    return ""


def session_end(store: Store, payload: dict) -> str:
    session_id = payload.get("session_id")
    if not session_id:
        return ""
    now = db.now_iso()
    with store.write() as w:
        w.execute("UPDATE board SET released_at = ? WHERE session_id = ?", (now, session_id))
        w.execute("UPDATE sessions SET ended_at = ? WHERE id = ?", (now, session_id))
    return ""


def other(store: Store, payload: dict) -> str:
    _heartbeat(store, payload)
    return ""


HANDLERS = {
    "session-start": session_start,
    "prompt": prompt,
    "file-touched": file_touched,
    "session-end": session_end,
    "stop": other,
    "subagent-stop": other,
    "pre-compact": other,
}


def handle(store: Store, event: str, payload: dict, budget_tokens: int = 8000,
           selection: projects.Selection | None = None, recall=None) -> str:
    """`recall` is a callable(payload) -> hook stdout, supplied by the daemon for UserPromptSubmit."""
    fn = HANDLERS.get(event)
    if fn is None:
        return ""
    if fn is session_start:
        return fn(store, payload, budget_tokens, selection)
    if fn is prompt:
        return fn(store, payload, selection, recall)
    if fn is file_touched:
        return fn(store, payload, selection)
    return fn(store, payload)
