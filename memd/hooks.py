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
    text = pack.build(store, project.id, payload.get("session_id"), budget_tokens, project.name)
    if payload.get("source") == "compact" and payload.get("session_id"):
        text += (f"\n\nThis conversation was just compacted. Its full earlier record is in memory: search with "
                 f"layer 'ledger' and session_id '{payload['session_id']}' for specifics (values, file names, what "
                 f"was tried), or call distill_input with mode 'index' for a list of its prompts.")
    return text


def pre_compact(store: Store, payload: dict, ingest=None) -> str:
    """Index the transcript now and leave a checkpoint in the ledger: the task, branch and files at the moment
    the conversation is summarised, plus the recent prompts. Prints nothing: compaction must not wait on us."""
    session_id = payload.get("session_id")
    if not session_id:
        return ""
    if ingest and payload.get("transcript_path"):
        ingest(payload["transcript_path"])
    conn = store.conn()
    if conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is None:
        return ""  # not a selected project
    b = conn.execute("SELECT * FROM board WHERE session_id = ?", (session_id,)).fetchone()
    prompts = conn.execute(
        """SELECT turn_index, substr(text, 1, 300) AS text FROM chunks WHERE session_id = ? AND role = 'user'
           ORDER BY turn_index DESC LIMIT 8""", (session_id,)).fetchall()
    lines = [f"[checkpoint before compaction ({payload.get('trigger') or 'auto'})]"]
    if b:
        lines.append(f"branch {b['branch'] or '?'} · worktree {b['worktree'] or '-'} · ticket {b['ticket'] or '-'} · PR {b['pr'] or '-'}")
        if b["task"]:
            lines.append(f"task: {b['task']}")
        files = json.loads(b["files"] or "[]")
        if files:
            lines.append("files edited: " + ", ".join(files[-15:]))
    if prompts:
        lines.append("recent prompts, newest first:")
        lines += [f"- turn {p['turn_index']}: {' '.join(p['text'].split())}" for p in prompts]
    with store.write() as w:
        # turn_index -1 keeps checkpoints out of the tail's open-turn rewrites
        w.execute("INSERT INTO chunks(session_id, turn_index, role, ts, text) VALUES (?, -1, 'tool', ?, ?)",
                  (session_id, db.now_iso(), "\n".join(lines)))
    return ""


def prompt(store: Store, payload: dict, selection: projects.Selection | None = None, recall=None) -> str:
    # The daemon may have started after this session did; register it on first sight.
    if not _heartbeat(store, payload):
        _register(store, payload, selection)
    return recall(payload) if recall else ""


def _touched_paths(payload: dict) -> list[str]:
    """Edited file paths from a PostToolUse payload: Claude Code's file_path, or the file headers of a Codex
    apply_patch (relative to the session's cwd)."""
    import os

    from .codex import PATCH_FILE

    inp = payload.get("tool_input") or {}
    if isinstance(inp, dict) and (inp.get("file_path") or inp.get("notebook_path")):
        return [inp.get("file_path") or inp.get("notebook_path")]
    patch = inp if isinstance(inp, str) else next(
        (v for k, v in (inp.items() if isinstance(inp, dict) else []) if k in ("input", "patch", "command")
         and isinstance(v, str)), "")
    cwd = payload.get("cwd") or ""
    return [p if os.path.isabs(p) else os.path.join(cwd, p) for p in (f.strip() for f in PATCH_FILE.findall(patch))]


def file_touched(store: Store, payload: dict, selection: projects.Selection | None = None) -> str:
    session_id = payload.get("session_id")
    paths = _touched_paths(payload)
    if not session_id or not paths:
        return ""
    if not _heartbeat(store, payload):
        _register(store, payload, selection)
    with store.write() as w:
        row = w.execute("SELECT files FROM board WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            return ""
        files = [f for f in json.loads(row["files"] or "[]") if f not in paths] + paths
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
    "pre-compact": pre_compact,
}


def handle(store: Store, event: str, payload: dict, budget_tokens: int = 8000,
           selection: projects.Selection | None = None, recall=None, ingest=None) -> str:
    """`recall` is a callable(payload) -> hook stdout, supplied by the daemon for UserPromptSubmit; `ingest` a
    callable(transcript_path) used before compaction."""
    fn = HANDLERS.get(event)
    if fn is None:
        return ""
    if fn is session_start:
        return fn(store, payload, budget_tokens, selection)
    if fn is prompt:
        return fn(store, payload, selection, recall)
    if fn is file_touched:
        return fn(store, payload, selection)
    if fn is pre_compact:
        return fn(store, payload, ingest)
    return fn(store, payload)
