"""Hybrid search. Until embeddings land (Phase 5) the cosine term is zero, so:

  notes:  score = (0.45 * bm25_norm + 0.10 * path_overlap) * recency_decay(kind) * confidence
  ledger: score = bm25_norm * (0.5 + 0.5 * recency), returned as ~400-char excerpts
"""

import json
import math
import re
from datetime import datetime, timezone
from fnmatch import fnmatch

from . import db

STOPWORDS = set(
    """a an and are as at be but by can could did do does doing for from had has have how i if in into is it
    its me my no not of on or our so than that the their them then there these they this to too us was we
    were what when where which who why will with would you your about did again all any just should""".split()
)
DECAY_HALF_LIFE_DAYS = {"decision": 30, "attempt": 30, "digest": 30}
LEDGER_HALF_LIFE_DAYS = 90
SEARCH_LIMIT_MAX = 20
RESULT_TOKEN_CAP = 6000


def fts_query(text: str) -> str | None:
    """Natural language -> FTS5 OR-query of quoted terms. BM25 already favours rows matching more terms."""
    terms = []
    for tok in re.findall(r"[\w][\w./#\-]*", text.lower()):
        tok = tok.strip(".-/")
        if not tok or tok in STOPWORDS or len(tok) < 2 and not tok.isdigit():
            continue
        if tok not in terms:
            terms.append(tok)
    if not terms:
        return None
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in terms[:24])


def _age_days(ts: str | None, now: datetime) -> float:
    dt = db.parse_iso(ts)
    return max(0.0, (now - dt).total_seconds() / 86400) if dt else 365.0


def _decay(age_days: float, half_life: float | None) -> float:
    return 1.0 if not half_life else math.pow(0.5, age_days / half_life)


def _path_overlap(scope: str, files: list[str]) -> float:
    if not files or not scope.startswith("path:"):
        return 0.0
    glob = scope[5:]
    return 1.0 if any(fnmatch(f, glob) or fnmatch(f, "*/" + glob) for f in files) else 0.0


def _since_clause(col: str, since: str | None, until: str | None, args: list) -> str:
    sql = ""
    if since:
        sql += f" AND {col} >= ?"
        args.append(since)
    if until:
        sql += f" AND {col} < ?"
        args.append(until)
    return sql


def search_notes(conn, query: str, project: str | None = None, kinds: list[str] | None = None,
                 since: str | None = None, until: str | None = None, entity: str | None = None,
                 include_history: bool = False, limit: int = 8, files: list[str] | None = None) -> list[dict]:
    q = fts_query(query)
    if not q:
        return []
    args: list = [q]
    sql = """SELECT n.*, bm25(notes_fts, 3.0, 1.0, 1.0) AS bm FROM notes_fts
             JOIN notes n ON n.rowid = notes_fts.rowid WHERE notes_fts MATCH ?"""
    if not include_history:
        sql += " AND n.status = 'active'"
    else:
        sql += " AND n.status IN ('active', 'superseded')"
    if project:
        sql += " AND (n.project_id = ? OR n.scope = 'global')"
        args.append(project)
    if kinds:
        sql += f" AND n.kind IN ({','.join('?' * len(kinds))})"
        args.extend(kinds)
    if entity:
        sql += " AND n.id IN (SELECT note_id FROM note_entities WHERE entity_id = ?)"
        args.append(entity)
    sql += _since_clause("n.created_at", since, until, args)
    sql += " ORDER BY bm LIMIT 200"
    rows = conn.execute(sql, args).fetchall()
    if not rows:
        return []
    best = min(r["bm"] for r in rows) or -1.0
    now = datetime.now(timezone.utc)
    scored = []
    for r in rows:
        bm25_norm = r["bm"] / best if best else 0.0
        s = 0.45 * bm25_norm + 0.10 * _path_overlap(r["scope"], files or [])
        s *= _decay(_age_days(r["created_at"], now), DECAY_HALF_LIFE_DAYS.get(r["kind"]))
        s *= r["confidence"]
        scored.append((s, r))
    scored.sort(key=lambda x: -x[0])
    return [note_dict(r, score=s) for s, r in scored[: max(1, min(limit, SEARCH_LIMIT_MAX))]]


def search_ledger(conn, query: str, project: str | None = None, since: str | None = None,
                  until: str | None = None, limit: int = 8, roles: list[str] | None = None) -> list[dict]:
    q = fts_query(query)
    if not q:
        return []
    args: list = [q]
    sql = """SELECT c.id, c.session_id, c.turn_index, c.role, c.ts, c.line_start, c.line_end, c.files_touched,
                    s.project_id, s.title, s.branch, s.pr, s.transcript_path, s.parent_session_id, p.name AS project_name,
                    bm25(chunks_fts) AS bm,
                    snippet(chunks_fts, 0, '«', '»', '…', 48) AS excerpt
             FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid
             JOIN sessions s ON s.id = c.session_id
             LEFT JOIN projects p ON p.id = s.project_id
             WHERE chunks_fts MATCH ?"""
    if project:
        sql += " AND s.project_id = ?"
        args.append(project)
    if roles:
        sql += f" AND c.role IN ({','.join('?' * len(roles))})"
        args.extend(roles)
    sql += _since_clause("c.ts", since, until, args)
    sql += " ORDER BY bm LIMIT 300"
    rows = conn.execute(sql, args).fetchall()
    if not rows:
        return []
    best = min(r["bm"] for r in rows) or -1.0
    now = datetime.now(timezone.utc)
    scored = []
    for r in rows:
        recency = _decay(_age_days(r["ts"], now), LEDGER_HALF_LIFE_DAYS)
        scored.append(((r["bm"] / best) * (0.5 + 0.5 * recency), r))
    scored.sort(key=lambda x: -x[0])
    out = []
    for s, r in scored[: max(1, min(limit, SEARCH_LIMIT_MAX))]:
        out.append({
            "id": f"chunk:{r['id']}",
            "cite": f"[mem:chunk:{r['id']}]",
            "session_id": r["session_id"],
            "parent_session_id": r["parent_session_id"],
            "turn": r["turn_index"],
            "role": r["role"],
            "ts": r["ts"],
            "project": r["project_name"],
            "session_title": r["title"],
            "branch": r["branch"],
            "pr": r["pr"],
            "lines": [r["line_start"], r["line_end"]],
            "excerpt": r["excerpt"][:400],
            "score": round(s, 4),
        })
    return out


def note_dict(r, score: float | None = None, full: bool = False) -> dict:
    body = r["body"]
    d = {
        "id": r["id"],
        "cite": f"[mem:{r['id']}]",
        "kind": r["kind"],
        "scope": r["scope"],
        "title": r["title"],
        "body": body,
        "created_at": r["created_at"],
        "confidence": r["confidence"],
        "status": r["status"],
        "source_session_id": r["source_session_id"],
    }
    if r["superseded_by"]:
        d["superseded_by"] = r["superseded_by"]
    if full:
        d["supersedes"] = r["supersedes"]
        d["tags"] = json.loads(r["tags"]) if r["tags"] else []
        d["source_chunk_ids"] = json.loads(r["source_chunk_ids"]) if r["source_chunk_ids"] else []
        d["mirrored_to"] = r["mirrored_to"]
    if score is not None:
        d["score"] = round(score, 4)
    return d


def summary(items: list[dict], noun: str, date_key: str) -> str:
    if not items:
        return f"0 {noun}"
    dates = sorted(i[date_key][:10] for i in items if i.get(date_key))
    return f"{len(items)} {noun}, newest {dates[-1]}, oldest {dates[0]}" if dates else f"{len(items)} {noun}"


def cap_tokens(items: list[dict], cap: int = RESULT_TOKEN_CAP) -> tuple[list[dict], bool]:
    """Results are capped at ~6K tokens; over that, bodies shrink to their first 300 chars."""
    if len(json.dumps(items)) // 4 <= cap:
        return items, False
    for i in items:
        for key in ("body", "text", "source_text"):
            if isinstance(i.get(key), str) and len(i[key]) > 300:
                i[key] = i[key][:300] + "…"
    return items, True
