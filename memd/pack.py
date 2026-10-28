"""Hot pack assembly: the 3-8K tokens every session gets at start, built in priority order and cut from the bottom."""

import math
import os
from datetime import datetime, timezone
from fnmatch import fnmatch

from . import db, memory
from .db import Store

PROJECT_LAYER_TOKENS = 3000
POLICY_WARN_TOKENS = 3000


def tokens(text: str) -> int:
    return len(text) // 4 + 1


def _note_line(r) -> str:
    body = " ".join(r["body"].split())
    return f"- {r['title']} — {body} [mem:{r['id']}]" if body != r["title"] else f"- {r['title']} [mem:{r['id']}]"


def _touching(files: list[str]) -> str:
    if not files:
        return ""
    dirs = []
    for f in files[-20:]:
        d = os.path.dirname(f).replace(os.path.expanduser("~"), "~")
        if d not in dirs:
            dirs.append(d)
    shown = [f"{d}/*" for d in dirs[-3:]]
    return " · touching " + ", ".join(shown)


def board_line(row: dict) -> str:
    parts = [f"session {row['session_id'][:8]}"]
    if row.get("worktree"):
        parts.append(f"worktree {os.path.basename(row['worktree'])}")
    if row.get("branch"):
        parts.append(f"branch {row['branch']}")
    if row.get("ticket"):
        parts.append(f"ticket {row['ticket']}")
    if row.get("pr"):
        parts.append(f"PR {row['pr']}")
    line = " · ".join(parts)
    if row.get("task"):
        line += f" · {row['task']}"
    return "- " + line + _touching(row.get("files") or [])


def build(store: Store, project_id: str | None, session_id: str | None = None, budget_tokens: int = 8000,
          project_name: str | None = None) -> str:
    return build_with_ids(store, project_id, session_id, budget_tokens, project_name)[0]


def build_with_ids(store: Store, project_id: str | None, session_id: str | None = None, budget_tokens: int = 8000,
                   project_name: str | None = None) -> tuple[str, set[str]]:
    """The pack text and the ids of the notes it carries (proactive recall never repeats those)."""
    conn = store.conn()
    sections: list[str] = []
    section_ids: list[list[str]] = [[]]
    header = (
        "Memory: call mcp__mem__search for past decisions and earlier sessions, mcp__mem__board for sibling "
        "sessions, mcp__mem__remember to save a preference the user confirms. Cite notes as [mem:<id>]."
    )
    if session_id:
        header += f" This session's id: {session_id}."
    sections.append(header)

    waiting = conn.execute("SELECT COUNT(*) FROM review_queue WHERE decided_at IS NULL").fetchone()[0]
    if waiting:
        sections[0] += f" {waiting} memory proposal(s) wait for the user's approval in the mem-review skill."

    # 2. policy: global first, then this project's. Notes mirrored into CLAUDE.md are already in context.
    policy = conn.execute(
        """SELECT * FROM notes WHERE status = 'active' AND kind = 'policy' AND mirrored_to IS NULL
           AND (scope = 'global' OR project_id = ?)
           ORDER BY CASE WHEN scope = 'global' THEN 0 ELSE 1 END, created_at""",
        (project_id,),
    ).fetchall()
    if policy:
        sections.append("## Your standing preferences\n" + "\n".join(_note_line(r) for r in policy))
        section_ids.append([r["id"] for r in policy])

    board_rows = memory.board(store, project_id, exclude_session=session_id) if project_id else []
    mine = [r for r in memory.board(store, project_id) if r["session_id"] == session_id] if project_id else []
    board_files = [f for r in board_rows + mine for f in r["files"]]

    # 3. project pack: facts and gotchas by confidence x recency, path gotchas for files in play first
    if project_id:
        facts = conn.execute(
            """SELECT * FROM notes WHERE status = 'active' AND kind IN ('project_fact', 'gotcha') AND project_id = ?""",
            (project_id,),
        ).fetchall()
        now = datetime.now(timezone.utc)

        def rank(r):
            seen = db.parse_iso(r["last_seen_at"] or r["created_at"]) or now
            recency = math.pow(0.5, max(0.0, (now - seen).days) / 90)
            hot = r["scope"].startswith("path:") and any(fnmatch(f, "*" + r["scope"][5:]) for f in board_files)
            return (0 if hot else 1, -(r["confidence"] * recency))

        lines, ids, used = [], [], 0
        for r in sorted(facts, key=rank):
            line = _note_line(r)
            if used + tokens(line) > PROJECT_LAYER_TOKENS:
                break
            lines.append(line)
            ids.append(r["id"])
            used += tokens(line)
        if lines:
            sections.append(f"## Project: {project_name or project_id}\n" + "\n".join(lines))
            section_ids.append(ids)

    # 4. the board: siblings in this project
    if board_rows:
        sections.append("## Other live sessions in this project\n" + "\n".join(board_line(r) for r in board_rows))
        section_ids.append([])

    # 5. the last digest here, if fresh
    if project_id:
        cutoff = db.ago(hours=24)
        digest = conn.execute(
            """SELECT * FROM notes WHERE status = 'active' AND kind = 'digest' AND project_id = ? AND created_at >= ?
               ORDER BY created_at DESC LIMIT 1""",
            (project_id, cutoff),
        ).fetchone()
        if digest:
            sections.append(f"## Last session here\n{digest['title']} — {digest['body']} [mem:{digest['id']}]")
            section_ids.append([digest["id"]])

    # 6. upkeep nudges, lowest priority: merged PRs to debrief here, notes to tidy
    if project_id:
        from . import prs as _prs

        upkeep = [f"- PR merged: {p['title'] or p['url']} ({p['url']}): the mem-debrief skill would record what it settled"
                  for p in _prs.pending(store, project_id)[:3]]
        pairs = conn.execute(
            """SELECT COUNT(*) FROM consolidation c JOIN notes a ON a.id = c.a_id
               WHERE c.decided_at IS NULL AND a.project_id = ?""", (project_id,)).fetchone()[0]
        if pairs:
            upkeep.append(f"- {pairs} pair(s) of notes may repeat or contradict each other: the mem-tidy skill")
        if upkeep:
            sections.append("## Memory upkeep (mention once if the user has a moment)\n" + "\n".join(upkeep))
            section_ids.append([])

    out, carried, used = [], set(), 0
    for text, ids in zip(sections, section_ids, strict=True):
        t = tokens(text)
        if used + t > budget_tokens:
            remaining = (budget_tokens - used) * 4
            if remaining > 200:
                kept = text[:remaining].rsplit("\n", 1)[0]
                out.append(kept + "\n[memory pack truncated]")
                carried.update(i for i in ids if f"[mem:{i}]" in kept)
            break
        out.append(text)
        carried.update(ids)
        used += t
    return "\n\n".join(out), carried
