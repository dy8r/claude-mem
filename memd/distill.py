"""The distiller: one headless `claude -p` call turns a finished session into notes.

Input is the session's indexed turns (redacted, tool output already dropped), with user turns that look like
corrections marked for the model. Output is validated against SCHEMA. Episode notes (digest, decisions,
attempts, gotchas) are written active with provenance; policy and project-fact proposals go to the review
queue and change nothing until approved.

The call runs with MEM_DISTILLER=1 (so `mem hook` ignores it), no tools, no MCP servers and no session
persistence, so a distillation never shows up as a session of its own.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from . import db, memory
from .db import Store

CORRECTION = re.compile(
    r"(?i)(^\s*no[,.!]|\bdon'?t\b|\bdo not\b|\bnever\b|\balways\b|\bstop doing\b|\bi told you\b|"
    r"\bnot like that\b|\bfrom now on\b)"
)
MAX_INPUT_CHARS = 120_000
IN_APP_PART_CHARS = 40_000   # one distill_input part: well under Claude Code's MCP result limit (~25K tokens)
IN_APP_BUDGET_CHARS = 300_000  # a whole session read in the app, across parts
MAX_USER_TURN_CHARS = 2_000
MAX_ASSISTANT_TURN_CHARS = 2_500
MAX_TITLE = 160

_ITEM = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "body": {"type": "string"},
        "source_turns": {"type": "array", "items": {"type": "integer"}},
        "entities": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["title", "body", "source_turns"],
}
SCHEMA = {
    "type": "object",
    "properties": {
        "digest": {
            "type": "object",
            "properties": {"title": {"type": "string"}, "body": {"type": "string"},
                           "source_turns": {"type": "array", "items": {"type": "integer"}}},
            "required": ["title", "body", "source_turns"],
        },
        "decisions": {"type": "array", "items": _ITEM},
        "attempts": {"type": "array", "items": _ITEM},
        "gotchas": {"type": "array", "items": {
            **_ITEM, "properties": {**_ITEM["properties"], "paths": {"type": "array", "items": {"type": "string"}}}}},
        "proposals": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["policy", "project_fact"]},
                "scope": {"type": "string", "enum": ["global", "project"]},
                "title": {"type": "string"}, "body": {"type": "string"},
                "problem": {"type": "string"}, "cause": {"type": "string"},
                "fix": {"type": "string"}, "where": {"type": "string"},
                "source_turns": {"type": "array", "items": {"type": "integer"}},
            },
            "required": ["kind", "scope", "title", "body", "problem", "cause", "fix", "where", "source_turns"],
        }},
    },
    "required": ["digest", "decisions", "attempts", "gotchas", "proposals"],
}


class DistillError(RuntimeError):
    pass


def prompt_path() -> Path:
    for cand in (Path(__file__).parent / "assets" / "prompts", Path(__file__).resolve().parent.parent / "prompts"):
        if (cand / "digest.md").exists():
            return cand / "digest.md"
    raise DistillError("prompts/digest.md not found next to the package")


def _cut(text: str, cap: int) -> str:
    """Keep the start (the plan) and the end (the outcome) of an over-long turn."""
    if len(text) <= cap:
        return text
    half = cap // 2
    return text[:half] + "\n[…]\n" + text[-half:]


def session_blocks(store: Store, session_id: str, since_turn: int | None = None,
                   budget: int = MAX_INPUT_CHARS) -> tuple[str, list[str], dict]:
    """(header, one text block per turn, info). Each turn gets an equal share of `budget`, never less than
    MAX_ASSISTANT_TURN_CHARS, so a two-prompt session of hours of work is not squeezed to a few lines."""
    conn = store.conn()
    s = conn.execute(
        "SELECT s.*, p.name AS project_name FROM sessions s LEFT JOIN projects p ON p.id = s.project_id WHERE s.id = ?",
        (session_id,),
    ).fetchone()
    if s is None:
        raise DistillError(f"no session {session_id} in the store")
    rows = conn.execute(
        "SELECT turn_index, role, ts, text FROM chunks WHERE session_id = ? AND turn_index > ? ORDER BY turn_index, id",
        (session_id, -1 if since_turn is None else since_turn),
    ).fetchall()
    turns: dict[int, dict] = {}
    for r in rows:
        t = turns.setdefault(r["turn_index"], {"user": "", "assistant": [], "ts": r["ts"], "role": None})
        if r["role"] in ("user", "tool"):
            t["user"], t["role"] = r["text"][:MAX_USER_TURN_CHARS], r["role"]
        else:
            t["assistant"].append(r["text"])

    header = [f"Project: {s['project_name'] or 'unknown'}", f"Branch: {s['branch'] or 'unknown'}"]
    if s["title"]:
        header.append(f"Session title: {s['title']}")
    if s["pr"]:
        header.append(f"PR: {s['pr']}")
    header.append(f"Started: {(s['started_at'] or '')[:16]}")
    turn_cap = max(MAX_ASSISTANT_TURN_CHARS, int(budget * 0.9) // max(1, len(turns)))
    blocks, corrections = [], 0
    for idx in sorted(turns):
        t = turns[idx]
        label = "user" if t["role"] == "user" else "notification" if t["role"] == "tool" else "continued"
        mark = ""
        if t["role"] == "user" and CORRECTION.search(t["user"]):
            mark, corrections = " [possible correction]", corrections + 1
        block = [f"### Turn {idx} · {label}{mark} · {(t['ts'] or '')[:16]}"]
        if t["user"]:
            block.append(t["user"])
        reply = "\n".join(t["assistant"])
        if reply:
            block.append("Assistant:\n" + _cut(reply, turn_cap))
        blocks.append("\n".join(block))
    info = {
        "turns": sorted(turns),
        "user_turns": sum(1 for t in turns.values() if t["role"] == "user"),
        "corrections": corrections,
        "project_id": s["project_id"],
        "last_turn": max(turns) if turns else None,
    }
    return "\n".join(header), blocks, info


def session_input(store: Store, session_id: str, since_turn: int | None = None,
                  max_chars: int = MAX_INPUT_CHARS) -> tuple[str, dict]:
    """The session as one text for a single model call (the background path), plus facts about it."""
    header, blocks, info = session_blocks(store, session_id, since_turn, max_chars)
    text = "\n\n".join([header, *blocks])
    if len(text) > max_chars:
        keep = max_chars // 2
        text = text[:keep] + "\n\n[… middle of the session omitted …]\n\n" + text[-keep:]
    info["chars"] = len(text)
    return text, info


def session_parts(store: Store, session_id: str, part_chars: int = IN_APP_PART_CHARS,
                  budget: int = IN_APP_BUDGET_CHARS) -> tuple[list[str], dict]:
    """The session split into parts that each fit one MCP tool result, whole turns per part."""
    header, blocks, info = session_blocks(store, session_id, None, budget)
    parts, cur = [], [header]
    size = len(header)
    for block in blocks:
        block = _cut(block, part_chars - len(header) - 200)
        if size + len(block) + 2 > part_chars and len(cur) > 1:
            parts.append("\n\n".join(cur))
            cur, size = [header + " (continued)"], len(header) + 12
        cur.append(block)
        size += len(block) + 2
    parts.append("\n\n".join(cur))
    info["chars"] = sum(len(p) for p in parts)
    return parts, info


def instructions() -> str:
    """The digest rules: the background distiller's system prompt, and what an in-app session follows."""
    return prompt_path().read_text()


def session_index(store: Store, session_id: str) -> list[dict]:
    """One line per turn (number, time, start of the prompt): enough for a session distilling itself to cite
    the turns behind each note without re-reading a conversation it already has in context."""
    rows = store.conn().execute(
        """SELECT turn_index, role, ts, substr(text, 1, 160) AS text FROM chunks
           WHERE session_id = ? AND role IN ('user', 'tool') ORDER BY turn_index""",
        (session_id,),
    ).fetchall()
    return [{"turn": r["turn_index"], "ts": (r["ts"] or "")[:16], "kind": r["role"],
             "prompt": " ".join(r["text"].split())} for r in rows]


def save(store: Store, session_id: str, out: dict) -> dict:
    """Write notes a Claude Code session distilled in the app (from /mem-save or /mem-distill). Same
    validation as the background path: every item needs source turns that exist in that session."""
    _, info = session_input(store, session_id, None)
    if not info["turns"]:
        raise DistillError(f"session {session_id} has no indexed turns yet")
    return apply(store, session_id, info, out)


def run_claude(cfg, system_prompt: str, user_text: str, schema: dict) -> dict:
    """One headless call. Returns {"output": <structured output>, "cost_usd": float}."""
    claude = cfg.claude_bin or shutil.which("claude")
    if not claude:
        raise DistillError("`claude` not found; set claude_bin in ~/.claude-mem/config.toml")
    workdir = cfg.home / "distill"
    workdir.mkdir(parents=True, exist_ok=True)
    cmd = [
        claude, "-p", "--no-session-persistence", "--output-format", "json",
        "--model", cfg.distill_model, "--tools", "", "--strict-mcp-config",
        "--max-budget-usd", str(cfg.distill_budget_usd),
        "--json-schema", json.dumps(schema), "--system-prompt", system_prompt,
    ]
    try:
        proc = subprocess.run(cmd, input=user_text, capture_output=True, text=True, timeout=900, cwd=workdir,
                              env={**os.environ, "MEM_DISTILLER": "1"})
    except subprocess.TimeoutExpired as exc:
        raise DistillError("claude -p timed out after 15 minutes") from exc
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise DistillError(f"claude -p returned no JSON (exit {proc.returncode}): {proc.stderr.strip()[:300]}") from exc
    if result.get("is_error") or not isinstance(result.get("structured_output"), dict):
        raise DistillError(f"claude -p failed: {str(result.get('result') or result.get('subtype'))[:300]}")
    return {"output": result["structured_output"], "cost_usd": result.get("total_cost_usd") or 0.0}


def _chunk_ids(conn, session_id: str, turns: list[int]) -> list[int]:
    if not turns:
        return []
    rows = conn.execute(
        f"SELECT id FROM chunks WHERE session_id = ? AND turn_index IN ({','.join('?' * len(turns))}) ORDER BY id",
        (session_id, *turns),
    ).fetchall()
    return [r["id"] for r in rows]


def _clean_turns(item: dict, valid: set[int]) -> list[int]:
    turns = item.get("source_turns") or []
    return sorted({t for t in turns if isinstance(t, int) and t in valid})


def apply(store: Store, session_id: str, info: dict, out: dict) -> dict:
    """Write the model's output as notes. Items without valid source turns are dropped."""
    conn = store.conn()
    pid = info["project_id"]
    valid = set(info["turns"])
    project_scope = f"project:{pid}" if pid else "global"
    counts = {"digest": 0, "decision": 0, "attempt": 0, "gotcha": 0, "proposal": 0, "restated": 0, "dropped": 0}

    def write(kind, item, scope, retro=None):
        turns = _clean_turns(item, valid)
        title = (item.get("title") or "").strip()[:MAX_TITLE]
        body = (item.get("body") or "").strip()[: memory.MAX_BODY_CHARS - 1]
        if not turns or not title or not body:
            counts["dropped"] += 1
            return None
        res = memory.remember(
            store, kind, title, body, scope, pid, tags=None, entities=item.get("entities"),
            confidence=0.6, source_session_id=session_id, source_chunk_ids=_chunk_ids(conn, session_id, turns),
            retro=retro, restate=True,
        )
        if res.get("restated"):
            counts["restated"] += 1
        elif res.get("status") == "proposed":
            counts["proposal"] += 1
        elif res.get("status") == "active":
            counts[kind] += 1
        return res

    digest = write("digest", out.get("digest") or {}, project_scope)
    for item in out.get("decisions") or []:
        write("decision", item, project_scope)
    for item in out.get("attempts") or []:
        write("attempt", item, project_scope)
    for item in out.get("gotchas") or []:
        paths = [p for p in (item.get("paths") or []) if isinstance(p, str) and p.strip()]
        write("gotcha", item, f"path:{paths[0].strip()}" if paths else project_scope)
    for item in out.get("proposals") or []:
        if item.get("kind") not in ("policy", "project_fact"):
            counts["dropped"] += 1
            continue
        scope = "global" if item.get("scope") == "global" and item["kind"] == "policy" else project_scope
        retro = {k: (item.get(k) or "").strip()[:600] for k in ("problem", "cause", "fix", "where")}
        write(item["kind"], item, scope, retro=retro)

    new_digest = (digest or {}).get("id")
    with store.write() as w:
        # one active digest per session: a newer one (the session saved again, or resumed) replaces the last
        old = w.execute("SELECT digest_note_id FROM sessions WHERE id = ?", (session_id,)).fetchone()[0]
        if new_digest and old and old != new_digest:
            w.execute("UPDATE notes SET status = 'superseded', superseded_by = ? WHERE id = ? AND status = 'active'",
                      (new_digest, old))
            w.execute("UPDATE notes SET supersedes = ? WHERE id = ?", (old, new_digest))
        w.execute(
            "UPDATE sessions SET digest_note_id = COALESCE(?, digest_note_id), digested_turn = ? WHERE id = ?",
            (new_digest, info["last_turn"], session_id),
        )
    return counts


def digest_session(store: Store, cfg, session_id: str, runner=run_claude, force: bool = False,
                   ingester=None) -> dict:
    """Distill the turns of a session not yet digested. Returns a summary dict for the job record."""
    if ingester is not None:
        row = store.conn().execute("SELECT transcript_path FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row and row["transcript_path"] and Path(row["transcript_path"]).exists():
            ingester.ingest_file(Path(row["transcript_path"]))  # pick up the last lines before reading
    row = store.conn().execute("SELECT digested_turn FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        raise DistillError(f"no session {session_id} in the store")
    since = None if force else row["digested_turn"]
    text, info = session_input(store, session_id, since)
    if not info["turns"]:
        return {"skipped": "nothing new since the last digest"}
    if info["user_turns"] < cfg.distill_min_user_turns and not force:
        return {"skipped": f"only {info['user_turns']} prompt(s); minimum is {cfg.distill_min_user_turns}"}
    result = runner(cfg, prompt_path().read_text(), text, SCHEMA)
    counts = apply(store, session_id, info, result["output"])
    return {**counts, "cost_usd": round(result.get("cost_usd") or 0.0, 4), "input_chars": info["chars"],
            "turns": len(info["turns"]), "corrections_marked": info["corrections"], "at": db.now_iso()}
