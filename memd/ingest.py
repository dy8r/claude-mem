"""Transcript ingestion: Claude Code's .jsonl ledger -> sessions + chunks (+ FTS via triggers).

One turn = one human prompt and everything the assistant did until the next prompt. Each turn becomes up
to two chunks: role=user (the prompt) and role=assistant (text, thinking, and a one-line summary per tool
call, with tools_used and files_touched). Notifications that start a turn (task results, CI events) are
role=tool. Tool results and isMeta lines are not indexed.

Ingest is incremental and idempotent. A session's last turn may still be open, so last_offset points at
the start of that turn and the next pass re-parses it, replacing its chunks.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import db, projects
from .redact import Redactor, branch_ticket_prefix

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
NOTIFICATION_PREFIXES = ("<task-notification>", "<ci-monitor-event>", "<side-sessions-event>")
SYSTEM_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
SKIP_TYPES = {"api-request-blob", "api-request", "api-request-shape", "file-history-snapshot", "file-history-delta"}
MAX_USER_CHARS = 8000
MAX_PART_CHARS = 8000
MAX_THINKING_CHARS = 2000
SEGMENT_CHARS = 3000  # one long agentic turn becomes several assistant chunks, so ranking stays sharp


@dataclass
class Segment:
    start_line: int
    end_line: int
    ts: str | None
    parts: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    size: int = 0


@dataclass
class Turn:
    index: int
    start_byte: int
    start_line: int
    end_line: int
    user_role: str | None = None
    user_text: str = ""
    user_ts: str | None = None
    segments: list[Segment] = field(default_factory=list)

    def segment_for(self, line_no: int, ts: str | None, incoming: int) -> Segment:
        seg = self.segments[-1] if self.segments else None
        if seg is None or (seg.size and seg.size + incoming > SEGMENT_CHARS):
            seg = Segment(line_no, line_no, ts)
            self.segments.append(seg)
        seg.end_line = line_no
        return seg


@dataclass
class SessionMeta:
    cwd: str | None = None
    branch: str | None = None
    entrypoint: str | None = None
    started_at: str | None = None
    title: str | None = None
    custom_title: bool = False
    pr: str | None = None
    worktree: str | None = None


def _tool_summary(name: str, inp: dict) -> str:
    if not isinstance(inp, dict):
        return f"[{name}]"
    if isinstance(inp.get("recap"), str):
        return f"[recap] {inp['recap'][:400]}"
    items = inp.get("items")
    if isinstance(items, list) and items and all(isinstance(i, dict) and "content" in i for i in items):
        return "[plan] " + "; ".join(str(i["content"]) for i in items)[:400]
    if name.endswith("update_plan"):
        return ""
    for key in ("description", "file_path", "notebook_path", "command", "pattern", "url", "query", "prompt", "skill"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return f"[{name}] {val.strip().splitlines()[0][:200]}"
    return f"[{name}] {json.dumps(inp, ensure_ascii=False)[:160]}"


def _prompt_text(content) -> str:
    if isinstance(content, str):
        return content
    out = []
    for block in content or []:
        if block.get("type") == "text":
            out.append(block.get("text") or "")
        elif block.get("type") == "image":
            out.append("[image]")
    return "\n".join(out)


def _is_tool_result(content) -> bool:
    return isinstance(content, list) and any(b.get("type") == "tool_result" for b in content)


def _prompt_role(rec: dict, text: str) -> str:
    origin = rec.get("origin") or {}
    if origin.get("kind") not in (None, "human"):
        return "tool"
    if text.lstrip().startswith(NOTIFICATION_PREFIXES):
        return "tool"
    return "user"


def session_identity(path: Path, projects_dir: Path) -> tuple[str, str | None]:
    """(session_id, parent_session_id). Subagent files live under <parent>/subagents/**/agent-<id>.jsonl;
    Codex rollouts carry their thread id at the end of the file name."""
    from . import codex

    if codex.is_rollout(path):
        return codex.session_id(path), None
    rel = path.relative_to(projects_dir).parts
    if "subagents" in rel:
        parent = rel[rel.index("subagents") - 1]
        return path.stem, parent
    return path.stem, None


def iter_all(projects_dir: Path, codex_home: Path | None = None, since: datetime | None = None):
    """Every transcript memd knows how to read: Claude Code's, then Codex's."""
    from . import codex

    yield from iter_transcripts(projects_dir, since)
    if codex_home is not None:
        since_ts = since.timestamp() if since else None
        for path in codex.iter_rollouts(codex_home):
            if since_ts is None or path.stat().st_mtime >= since_ts:
                yield path


def iter_transcripts(projects_dir: Path, since: datetime | None = None):
    """Every transcript once. A session that moved between worktrees leaves a copy of its transcript in each
    project dir (same id, shared prefix); the largest copy is the superset, so only that one is yielded."""
    if not projects_dir.exists():
        return
    since_ts = since.timestamp() if since else None
    main: dict[str, tuple[int, Path]] = {}
    subagents: list[Path] = []
    for proj in sorted(projects_dir.iterdir()):
        if not proj.is_dir():
            continue
        for path in proj.glob("*.jsonl"):
            try:
                st = path.stat()
            except OSError:
                continue
            if since_ts is not None and st.st_mtime < since_ts:
                continue
            if path.stem not in main or st.st_size > main[path.stem][0]:
                main[path.stem] = (st.st_size, path)
        for path in proj.glob("*/subagents/**/agent-*.jsonl"):
            if since_ts is None or path.stat().st_mtime >= since_ts:
                subagents.append(path)
    yield from sorted(p for _, p in main.values())
    yield from sorted(subagents)


def _parse(data: bytes, start_byte: int, start_line: int, first_index: int, is_subagent: bool):
    meta = SessionMeta()
    turns: list[Turn] = []
    cur: Turn | None = None
    pos = 0
    line_no = start_line
    consumed = 0
    while pos < len(data):
        nl = data.find(b"\n", pos)
        if nl == -1:
            break  # partial line; leave it for the next pass
        raw = data[pos:nl]
        line_byte = start_byte + pos
        pos = nl + 1
        consumed = pos
        line_no += 1
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            continue
        rtype = rec.get("type")
        if rtype in SKIP_TYPES:
            continue
        if rtype == "custom-title" and rec.get("customTitle"):
            meta.title, meta.custom_title = rec["customTitle"], True
            continue
        if rtype == "ai-title" and rec.get("aiTitle") and not meta.custom_title:
            meta.title = rec["aiTitle"]
            continue
        if rtype == "pr-link" and rec.get("prUrl"):
            meta.pr = rec["prUrl"]
            continue
        if rtype == "worktree-state":
            ws = rec.get("worktreeSession") or {}
            meta.worktree = ws.get("worktreePath") or meta.worktree
            meta.branch = ws.get("worktreeBranch") or meta.branch
            if ws.get("worktreePath"):
                meta.cwd = ws["worktreePath"]
            continue
        if rtype == "relocated" and rec.get("relocatedCwd"):
            meta.cwd = rec["relocatedCwd"]
            continue
        if rtype not in ("user", "assistant"):
            continue

        if rec.get("cwd"):
            meta.cwd = rec["cwd"]
        if rec.get("gitBranch") and rec["gitBranch"] != "HEAD":
            meta.branch = rec["gitBranch"]
        meta.entrypoint = rec.get("entrypoint") or meta.entrypoint
        ts = rec.get("timestamp")
        if ts and not meta.started_at:
            meta.started_at = ts
        if rec.get("isMeta") or (rec.get("isSidechain") and not is_subagent):
            continue
        msg = rec.get("message") or {}
        content = msg.get("content")

        if rtype == "user":
            if _is_tool_result(content):
                if cur:
                    cur.end_line = line_no
                continue
            text = SYSTEM_REMINDER.sub("", _prompt_text(content)).strip()
            if not text:
                continue
            cur = Turn(first_index + len(turns), line_byte, line_no, line_no)
            cur.user_role = _prompt_role(rec, text)
            cur.user_text = text[:MAX_USER_CHARS]
            cur.user_ts = ts
            turns.append(cur)
            continue

        # assistant
        if cur is None:
            cur = Turn(first_index + len(turns), line_byte, line_no, line_no)
            turns.append(cur)
        cur.end_line = line_no
        for block in content if isinstance(content, list) else []:
            btype = block.get("type")
            part, name, inp = "", None, None
            if btype == "text" and block.get("text"):
                part = block["text"][:MAX_PART_CHARS]
            elif btype == "thinking" and (block.get("thinking") or "").strip():
                part = "[thinking] " + block["thinking"][:MAX_THINKING_CHARS]
            elif btype == "tool_use":
                name = block.get("name") or "tool"
                inp = block.get("input") or {}
                part = _tool_summary(name, inp)
            if not part and name is None:
                continue
            seg = cur.segment_for(line_no, ts, len(part))
            if part:
                seg.parts.append(part)
                seg.size += len(part) + 1
            if name:
                if name not in seg.tools:
                    seg.tools.append(name)
                fp = isinstance(inp, dict) and (inp.get("file_path") or inp.get("notebook_path"))
                if name in EDIT_TOOLS and fp and fp not in seg.files:
                    seg.files.append(fp)
    return meta, turns, consumed, line_no


def _record_cwd(rec: dict) -> str | None:
    if rec.get("type") in ("session_meta", "turn_context"):  # Codex
        return (rec.get("payload") or {}).get("cwd")
    if rec.get("type") == "worktree-state":
        return (rec.get("worktreeSession") or {}).get("worktreePath")
    if rec.get("type") == "relocated":
        return rec.get("relocatedCwd")
    return rec.get("cwd") if rec.get("type") in ("user", "assistant") else None


def latest_cwd(path: Path) -> str | None:
    """The working directory a transcript was last recorded in: the same cwd ingest stores the session
    under, so selection and storage agree for sessions that moved between projects. Reads from the end."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            window = 256 * 1024
            while True:
                start = max(0, size - window)
                fh.seek(start)
                lines = fh.read(size - start).split(b"\n")
                if start > 0:
                    lines = lines[1:]  # first line is cut mid-way
                for raw in reversed(lines):
                    if b"cwd" not in raw.lower() and b"worktreePath" not in raw:
                        continue
                    try:
                        cwd = _record_cwd(json.loads(raw))
                    except json.JSONDecodeError:
                        continue
                    if cwd:
                        return cwd
                if start == 0:
                    return None
                window *= 8
    except OSError:
        return None


def project_of(path: Path) -> projects.Project | None:
    cwd = latest_cwd(path)
    return projects.resolve(cwd) if cwd else None


def discover(projects_dir: Path, codex_home: Path | None = None) -> list[dict]:
    """Projects found in the transcripts on disk, with session counts, whether indexed or not."""
    found: dict[str, dict] = {}
    for path in iter_all(projects_dir, codex_home):
        proj = project_of(path)
        if proj is None:
            continue
        entry = found.setdefault(proj.id, {"id": proj.id, "name": proj.name, "root_path": proj.root_path,
                                           "sessions": 0, "subagents": 0})
        entry["subagents" if "subagents" in path.parts else "sessions"] += 1
    return sorted(found.values(), key=lambda e: -e["sessions"])


def prune(store: db.Store, selection: projects.Selection, dry_run: bool = False) -> list[dict]:
    """Drop indexed transcripts (sessions, chunks, board rows) of projects the selection leaves out.
    Notes are kept: unlike the ledger, they cannot be rebuilt from transcripts."""
    conn = store.conn()
    rows = conn.execute(
        """SELECT p.id, p.name, p.root_path, COUNT(s.id) AS sessions,
                  (SELECT COUNT(*) FROM chunks c JOIN sessions s2 ON s2.id = c.session_id WHERE s2.project_id = p.id) AS chunks
           FROM projects p LEFT JOIN sessions s ON s.project_id = p.id GROUP BY p.id"""
    ).fetchall()
    dropped = [dict(r) for r in rows if r["sessions"] and not selection.allows(r["name"], r["root_path"])]
    if dry_run or not dropped:
        return dropped
    with store.write() as w:
        for d in dropped:
            ids = "SELECT id FROM sessions WHERE project_id = ?"
            w.execute(f"DELETE FROM chunks WHERE session_id IN ({ids})", (d["id"],))
            w.execute(f"DELETE FROM board WHERE session_id IN ({ids})", (d["id"],))
            w.execute("DELETE FROM sessions WHERE project_id = ?", (d["id"],))
            if not w.execute("SELECT 1 FROM notes WHERE project_id = ? LIMIT 1", (d["id"],)).fetchone():
                w.execute("DELETE FROM projects WHERE id = ?", (d["id"],))
    return dropped


class Ingester:
    def __init__(self, store: db.Store, projects_dir: Path, ticket_prefixes: list[str] | None = None,
                 selection: projects.Selection | None = None, codex_home: Path | None = None):
        self.store = store
        self.projects_dir = projects_dir
        self.codex_home = codex_home
        self.config_prefixes = {p.upper() for p in (ticket_prefixes or [])}
        self.selection = selection or projects.Selection()

    def wanted(self, path: Path, cwd: str | None = None) -> bool:
        if self.selection.everything:
            return True
        cwd = cwd or latest_cwd(path)
        return bool(cwd) and self.selection.allows_project(projects.resolve(cwd))

    def _redactor(self, conn) -> Redactor:
        learned = set(filter(None, (db.get_meta(conn, "ticket_prefixes") or "").split(",")))
        return Redactor(self.config_prefixes | learned)

    def learn_ticket_prefixes(self, paths) -> set[str]:
        """Pre-scan branch names so the project's own tracker keys survive redaction from the first pass."""
        pat = re.compile(rb'"(?:gitBranch|worktreeBranch)":"([^"]+)"')
        found = set()
        for path in paths:
            try:
                data = path.read_bytes()
            except OSError:
                continue
            for branch in set(pat.findall(data)):
                prefix = branch_ticket_prefix(branch.decode(errors="ignore"))
                if prefix:
                    found.add(prefix)
        self._remember_prefixes(found)
        return found

    def _remember_prefixes(self, prefixes: set[str]) -> None:
        with self.store.write() as conn:
            known = set(filter(None, (db.get_meta(conn, "ticket_prefixes") or "").split(",")))
            if not prefixes - known:
                return
            db.set_meta(conn, "ticket_prefixes", ",".join(sorted(known | prefixes)))

    def ingest_file(self, path: Path) -> int:
        """Ingest new lines of one transcript. Returns the number of chunks written."""
        session_id, parent = session_identity(path, self.projects_dir)
        try:
            size = path.stat().st_size
        except OSError:
            return 0
        conn = self.store.conn()
        row = conn.execute(
            "SELECT transcript_path, last_offset, last_line, file_size, cwd FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        offset, line, reset = 0, 0, False
        if row:
            if row["transcript_path"] != str(path) and row["file_size"]:
                reset = True  # the session moved; its new transcript is a superset of the old one
            elif row["file_size"] == size:
                return 0
            elif size < row["file_size"]:
                reset = True
            else:
                offset, line = row["last_offset"], row["last_line"]
        if not self.wanted(path, row["cwd"] if row else None):
            return 0
        base = conn.execute(
            "SELECT MAX(turn_index) AS m FROM chunks WHERE session_id = ?", (session_id,)
        ).fetchone()["m"]
        first_index = 0 if reset or base is None else base

        with open(path, "rb") as fh:
            fh.seek(offset)
            data = fh.read(size - offset)
        from . import codex

        if codex.is_rollout(path):
            meta, turns, consumed, end_line = codex.parse(data, offset, line, first_index)
        else:
            meta, turns, consumed, end_line = _parse(data, offset, line, first_index, parent is not None)

        prefix = branch_ticket_prefix(meta.branch)
        if prefix:
            self._remember_prefixes({prefix})
        redact = self._redactor(conn)

        cwd = meta.cwd or (row["cwd"] if row else None)
        project = projects.resolve(cwd) if cwd else None
        now = db.now_iso()
        if turns:
            new_offset, new_line = turns[-1].start_byte, turns[-1].start_line - 1
        else:
            new_offset, new_line = offset + consumed, end_line

        written = 0
        with self.store.write() as w:
            if project:
                projects.upsert(w, project, now)
            w.execute(
                """INSERT INTO sessions(id, project_id, transcript_path, parent_session_id, entrypoint, cwd,
                     worktree, branch, title, pr, started_at, last_offset, last_line, file_size)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     project_id = COALESCE(excluded.project_id, sessions.project_id),
                     transcript_path = excluded.transcript_path,
                     entrypoint = COALESCE(excluded.entrypoint, sessions.entrypoint),
                     cwd = COALESCE(excluded.cwd, sessions.cwd),
                     worktree = COALESCE(excluded.worktree, sessions.worktree),
                     branch = COALESCE(excluded.branch, sessions.branch),
                     title = COALESCE(excluded.title, sessions.title),
                     pr = COALESCE(excluded.pr, sessions.pr),
                     last_offset = excluded.last_offset, last_line = excluded.last_line,
                     file_size = excluded.file_size""",
                (
                    session_id, project.id if project else None, str(path), parent, meta.entrypoint,
                    redact(cwd) if cwd else None,
                    redact(meta.worktree or (project.worktree if project else None) or "") or None,
                    meta.branch, meta.title, meta.pr,
                    meta.started_at or now, new_offset, new_line, size,
                ),
            )
            if reset:
                w.execute("DELETE FROM chunks WHERE session_id = ?", (session_id,))
            elif turns:
                w.execute(
                    "DELETE FROM chunks WHERE session_id = ? AND turn_index >= ?", (session_id, turns[0].index)
                )
            for t in turns:
                if t.user_role and t.user_text:
                    w.execute(
                        """INSERT INTO chunks(session_id, turn_index, role, ts, line_start, line_end, text)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (session_id, t.index, t.user_role, t.user_ts or now, t.start_line, t.start_line,
                         redact(t.user_text)),
                    )
                    written += 1
                for seg in t.segments:
                    if not seg.parts:
                        continue
                    w.execute(
                        """INSERT INTO chunks(session_id, turn_index, role, ts, line_start, line_end, text,
                             tools_used, files_touched) VALUES (?, ?, 'assistant', ?, ?, ?, ?, ?, ?)""",
                        (session_id, t.index, seg.ts or t.user_ts or now, seg.start_line, seg.end_line,
                         redact("\n".join(seg.parts)), json.dumps(seg.tools),
                         json.dumps([redact(f) for f in seg.files])),
                    )
                    written += 1
        return written

    def run(self, since: datetime | None = None, progress=None) -> dict:
        found = list(iter_all(self.projects_dir, self.codex_home, since))
        paths = [p for p in found if self.wanted(p)]
        self.learn_ticket_prefixes(paths)
        stats = {"files": len(paths), "skipped": len(found) - len(paths), "chunks": 0, "errors": 0}
        for i, path in enumerate(paths):
            try:
                stats["chunks"] += self.ingest_file(path)
            except Exception as exc:  # one bad file must not stop a backfill
                stats["errors"] += 1
                if progress:
                    progress(f"error {path}: {exc!r}")
            if progress and (i + 1) % 25 == 0:
                progress(f"{i + 1}/{len(paths)} files, {stats['chunks']} chunks")
        return stats


def parse_since(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value).replace(tzinfo=timezone.utc) if "T" not in value else db.parse_iso(value)
