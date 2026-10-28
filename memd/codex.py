"""OpenAI Codex CLI sessions: $CODEX_HOME/sessions/YYYY/MM/DD/rollout-<time>-<thread uuid>.jsonl.

Each line is {"timestamp", "type", "payload"}. The durable conversation is in `response_item` records (present in
both the legacy and the paginated history modes): user and assistant `message`s, `reasoning` summaries,
`function_call`s (MCP tools carry a `namespace` such as "mcp__mem") and `custom_tool_call`s such as apply_patch.
`event_msg` duplicates them and is skipped. User-role messages that Codex injects itself (AGENTS.md, environment
context, skills) are not prompts. Shapes follow codex-rs/protocol at v0.165; parsed defensively.

The result is the same Turn/Segment structure as Claude Code transcripts, so storage, search and distillation
treat both alike.
"""

import json
import os
import re
from pathlib import Path

from .ingest import (MAX_PART_CHARS, MAX_THINKING_CHARS, MAX_USER_CHARS, SessionMeta, Turn, _tool_summary)

UUID_TAIL = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")
INJECTED = ("# AGENTS.md instructions", "<environment_context>", "<user_instructions>", "<skill", "<INSTRUCTIONS>",
            "<permissions", "<user_shell_command>", "<turn_aborted>")
PATCH_FILE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", re.M)


def home() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))


def iter_rollouts(codex_home: Path):
    for sub in ("sessions", "archived_sessions"):
        root = codex_home / sub
        if root.exists():
            yield from sorted(root.rglob("rollout-*.jsonl"))


def is_rollout(path: Path) -> bool:
    return path.name.startswith("rollout-") and path.suffix == ".jsonl"


def session_id(path: Path) -> str:
    m = UUID_TAIL.search(path.stem)
    return m.group(1) if m else path.stem


def record_cwd(rec: dict) -> str | None:
    if rec.get("type") in ("session_meta", "turn_context"):
        return (rec.get("payload") or {}).get("cwd")
    return None


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(c.get("text") or "" for c in content or [] if isinstance(c, dict))


def parse(data: bytes, start_byte: int, start_line: int, first_index: int):
    """Same contract as ingest._parse: (meta, turns, consumed_bytes, last_line_number)."""
    meta = SessionMeta(entrypoint="codex")
    turns: list[Turn] = []
    cur: Turn | None = None
    pos, line_no, consumed = 0, start_line, 0
    while pos < len(data):
        nl = data.find(b"\n", pos)
        if nl == -1:
            break
        raw = data[pos:nl]
        line_byte = start_byte + pos
        pos = consumed = nl + 1
        line_no += 1
        try:
            rec = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        rtype, p, ts = rec.get("type"), rec.get("payload") or {}, rec.get("timestamp")
        if ts and not meta.started_at:
            meta.started_at = ts
        if rtype == "session_meta":
            meta.cwd = p.get("cwd") or meta.cwd
            meta.branch = (p.get("git") or {}).get("branch") or meta.branch
            continue
        if rtype == "turn_context":
            meta.cwd = p.get("cwd") or meta.cwd
            continue
        if rtype != "response_item":
            continue
        ptype = p.get("type")
        if ptype == "message" and p.get("role") == "user":
            text = _text(p.get("content")).strip()
            if not text or text.lstrip().startswith(INJECTED):
                continue
            cur = Turn(first_index + len(turns), line_byte, line_no, line_no)
            cur.user_role, cur.user_text, cur.user_ts = "user", text[:MAX_USER_CHARS], ts
            turns.append(cur)
            continue
        if ptype not in ("message", "reasoning", "function_call", "custom_tool_call"):
            continue
        if ptype == "message" and p.get("role") != "assistant":
            continue
        if cur is None:
            cur = Turn(first_index + len(turns), line_byte, line_no, line_no)
            turns.append(cur)
        cur.end_line = line_no
        part, name, files = "", None, []
        if ptype == "message":
            part = _text(p.get("content"))[:MAX_PART_CHARS]
        elif ptype == "reasoning":
            summary = " ".join(s.get("text") or "" for s in p.get("summary") or [] if isinstance(s, dict))
            part = ("[thinking] " + summary[:MAX_THINKING_CHARS]) if summary.strip() else ""
        elif ptype == "function_call":
            name = f"{p['namespace']}__{p.get('name')}" if p.get("namespace") else (p.get("name") or "tool")
            try:
                args = json.loads(p.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            if isinstance(args, dict) and isinstance(args.get("command"), list):
                args = {**args, "command": " ".join(str(a) for a in args["command"])}
            part = _tool_summary(name, args)
        else:  # custom_tool_call, e.g. apply_patch
            name = p.get("name") or "tool"
            files = PATCH_FILE.findall(p.get("input") or "")
            part = f"[{name}] " + (", ".join(files) if files else "")
        if not part.strip() and name is None:
            continue
        seg = cur.segment_for(line_no, ts, len(part))
        if part.strip():
            seg.parts.append(part)
            seg.size += len(part) + 1
        if name:
            if name not in seg.tools:
                seg.tools.append(name)
            for f in files:
                if f not in seg.files:
                    seg.files.append(f.strip())
    return meta, turns, consumed, line_no
