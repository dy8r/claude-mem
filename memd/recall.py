"""Proactive recall on UserPromptSubmit: the prompt is the query, notes are the only source (never raw
transcripts), and silence is the usual answer. Two gates, set from a labeled set of real prompts:

1. vector similarity >= recall_min_similarity (0.60) picks at most 3 candidates; conversational prompts
   ("ok cool, push it") rarely get past it, so most prompts stop here in a few milliseconds;
2. a cross-encoder must judge the note relevant: score >= recall_min_relevance (0.0).

A note already in the session's hot pack, or offered earlier in the session, is never offered. At most 3 notes,
about 1K tokens.

recall_mode: "off", "log" (decide and record, inject nothing: the doc's first two weeks) or "inject".
Every decision lands in recall_log, so the threshold is set from measurements, not guessed.
"""

import json

from . import db, pack, projects, search
from .db import Store

RECALL_KINDS = ["decision", "attempt", "gotcha", "plan", "digest"]
MAX_NOTES = 3
MAX_CHARS = 4000
MIN_PROMPT_CHARS = 12


def candidates(store: Store, embedder, prompt: str, project_id: str | None, session_id: str | None,
               min_similarity: float, min_relevance: float = 0.0) -> list[dict]:
    qvec = embedder.query(prompt) if embedder is not None else None
    if qvec is None:
        return []
    notes = search.search_notes(store.conn(), prompt, project_id, RECALL_KINDS, limit=8, qvec=qvec,
                                min_cos=min_similarity)
    if not notes:
        return []
    _, in_pack = pack.build_with_ids(store, project_id, session_id)
    offered = set()
    if session_id:
        for r in store.conn().execute("SELECT note_ids FROM recall_log WHERE session_id = ? AND injected = 1",
                                      (session_id,)):
            offered.update(json.loads(r["note_ids"]))
    notes = [n for n in notes if n["id"] not in in_pack and n["id"] not in offered][:MAX_NOTES]
    scores = embedder.rerank(prompt, [f"{n['title']}. {n['body']}" for n in notes]) if notes else None
    if scores is None:
        return []
    for n, sc in zip(notes, scores, strict=True):
        n["relevance"] = round(sc, 2)
    return sorted((n for n in notes if n["relevance"] >= min_relevance), key=lambda n: -n["relevance"])


def render(notes: list[dict]) -> str:
    lines = ["Notes from earlier sessions that may bear on this prompt (cite as [mem:<id>] if used):"]
    for n in notes:
        body = " ".join(n["body"].split())
        lines.append(f"- {n['title']} — {body[:400]} ({n['kind']}, {n['created_at'][:10]}) {n['cite']}")
    return "\n".join(lines)[:MAX_CHARS]


def on_prompt(store: Store, embedder, cfg, payload: dict, selection: projects.Selection | None = None) -> str:
    """The hook's stdout: a UserPromptSubmit additionalContext object, or "" (the common case)."""
    mode = cfg.recall_mode
    prompt = (payload.get("prompt") or "").strip()
    if mode == "off" or len(prompt) < MIN_PROMPT_CHARS:
        return ""
    cwd = payload.get("_project_dir") or payload.get("cwd")
    if not cwd:
        return ""
    project = projects.resolve(cwd)
    if selection and not selection.allows_project(project):
        return ""
    session_id = payload.get("session_id")
    notes = candidates(store, embedder, prompt, project.id, session_id, cfg.recall_min_similarity,
                       cfg.recall_min_relevance)
    inject = mode == "inject" and bool(notes)
    with store.write() as w:
        w.execute(
            """INSERT INTO recall_log(ts, session_id, project_id, prompt, note_ids, similarities, mode, injected)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (db.now_iso(), session_id, project.id, prompt[:500], json.dumps([n["id"] for n in notes]),
             json.dumps([[n.get("similarity"), n.get("relevance")] for n in notes]), mode, int(inject)),
        )
    if not inject:
        return ""
    return json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": render(notes)}})
