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


COS_FLOOR = 0.5  # bge-small puts unrelated text around 0.4-0.55; rescale so only real similarity counts
KNN = 100


def _cos(raw: float) -> float:
    return max(0.0, (raw - COS_FLOOR) / (1.0 - COS_FLOOR))


def _vec_similarity(conn, table: str, qvec: bytes | None, also: list[int]) -> dict[int, float]:
    """Cosine similarity to the query for the nearest KNN rows plus the given rowids. {} without vectors."""
    if qvec is None or not db.VEC_AVAILABLE:
        return {}
    sims = {r[0]: 1.0 - r[1] for r in conn.execute(
        f"SELECT rowid, distance FROM {table} WHERE embedding MATCH ? AND k = ?", (qvec, KNN))}
    missing = [r for r in also if r not in sims]
    for i in range(0, len(missing), 500):
        part = missing[i:i + 500]
        sims.update({r[0]: 1.0 - r[1] for r in conn.execute(
            f"SELECT rowid, vec_distance_cosine(embedding, ?) FROM {table} WHERE rowid IN ({','.join('?' * len(part))})",
            (qvec, *part))})
    return sims


def _note_filters(project, kinds, entity, since, until, include_history) -> tuple[str, list]:
    args: list = []
    sql = " AND n.status = 'active'" if not include_history else " AND n.status IN ('active', 'superseded')"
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
    return sql, args


def search_notes(conn, query: str, project: str | None = None, kinds: list[str] | None = None,
                 since: str | None = None, until: str | None = None, entity: str | None = None,
                 include_history: bool = False, limit: int = 8, files: list[str] | None = None,
                 qvec: bytes | None = None, min_cos: float = 0.0) -> list[dict]:
    """score = (0.45 bm25_norm + 0.45 cosine + 0.10 path_overlap) x recency_decay(kind) x confidence.
    Candidates come from keywords (FTS) and, when a query vector is given, from nearest neighbours."""
    where, fargs = _note_filters(project, kinds, entity, since, until, include_history)
    rows: dict[int, dict] = {}
    q = fts_query(query)
    if q:
        for r in conn.execute(
            f"""SELECT n.rowid AS rid, n.*, bm25(notes_fts, 3.0, 1.0, 1.0) AS bm FROM notes_fts
                JOIN notes n ON n.rowid = notes_fts.rowid WHERE notes_fts MATCH ?{where} ORDER BY bm LIMIT 200""",
            [q, *fargs],
        ):
            rows[r["rid"]] = dict(r)
    sims = _vec_similarity(conn, "notes_vec", qvec, list(rows))
    extra = [rid for rid in sims if rid not in rows]
    for i in range(0, len(extra), 500):
        part = extra[i:i + 500]
        for r in conn.execute(
            f"SELECT n.rowid AS rid, n.*, NULL AS bm FROM notes n WHERE n.rowid IN ({','.join('?' * len(part))}){where}",
            [*part, *fargs],
        ):
            rows[r["rid"]] = dict(r)
    if not rows:
        return []
    bms = [r["bm"] for r in rows.values() if r["bm"] is not None]
    best = min(bms) if bms else -1.0
    now = datetime.now(timezone.utc)
    scored = []
    for rid, r in rows.items():
        raw_cos = sims.get(rid)
        if qvec is not None and min_cos and (raw_cos is None or raw_cos < min_cos):
            continue
        bm25_norm = (r["bm"] / best) if (r["bm"] is not None and best) else 0.0
        s = 0.45 * bm25_norm + 0.45 * _cos(raw_cos or 0.0) + 0.10 * _path_overlap(r["scope"], files or [])
        s *= _decay(_age_days(r["created_at"], now), DECAY_HALF_LIFE_DAYS.get(r["kind"]))
        s *= r["confidence"]
        scored.append((s, raw_cos, r))
    scored.sort(key=lambda x: -x[0])
    out = []
    for s, raw_cos, r in scored[: max(1, min(limit, SEARCH_LIMIT_MAX))]:
        d = note_dict(r, score=s)
        if raw_cos is not None:
            d["similarity"] = round(raw_cos, 3)
        out.append(d)
    return out


def search_ledger(conn, query: str, project: str | None = None, since: str | None = None,
                  until: str | None = None, limit: int = 8, roles: list[str] | None = None,
                  qvec: bytes | None = None, session_id: str | None = None) -> list[dict]:
    """Raw past turns: (0.6 bm25_norm + 0.4 cosine) x (0.5 + 0.5 recency), as ~400-char excerpts."""
    where, fargs = "", []
    if session_id:
        where += " AND c.session_id = ?"
        fargs.append(session_id)
    if project:
        where += " AND s.project_id = ?"
        fargs.append(project)
    if roles:
        where += f" AND c.role IN ({','.join('?' * len(roles))})"
        fargs.extend(roles)
    where += _since_clause("c.ts", since, until, fargs)
    cols = """c.id, c.session_id, c.turn_index, c.role, c.ts, c.line_start, c.line_end, c.files_touched,
              s.project_id, s.title, s.branch, s.pr, s.transcript_path, s.parent_session_id, p.name AS project_name"""
    rows: dict[int, dict] = {}
    q = fts_query(query)
    if q:
        for r in conn.execute(
            f"""SELECT {cols}, bm25(chunks_fts) AS bm, snippet(chunks_fts, 0, '«', '»', '…', 48) AS excerpt
                FROM chunks_fts JOIN chunks c ON c.id = chunks_fts.rowid JOIN sessions s ON s.id = c.session_id
                LEFT JOIN projects p ON p.id = s.project_id WHERE chunks_fts MATCH ?{where} ORDER BY bm LIMIT 300""",
            [q, *fargs],
        ):
            rows[r["id"]] = dict(r)
    sims = _vec_similarity(conn, "chunks_vec", qvec, list(rows))
    extra = [cid for cid in sims if cid not in rows]
    for i in range(0, len(extra), 500):
        part = extra[i:i + 500]
        for r in conn.execute(
            f"""SELECT {cols}, NULL AS bm, substr(c.text, 1, 400) AS excerpt FROM chunks c
                JOIN sessions s ON s.id = c.session_id LEFT JOIN projects p ON p.id = s.project_id
                WHERE c.id IN ({','.join('?' * len(part))}){where}""",
            [*part, *fargs],
        ):
            rows[r["id"]] = dict(r)
    if not rows:
        return []
    bms = [r["bm"] for r in rows.values() if r["bm"] is not None]
    best = min(bms) if bms else -1.0
    now = datetime.now(timezone.utc)
    scored = []
    for cid, r in rows.items():
        bm25_norm = (r["bm"] / best) if (r["bm"] is not None and best) else 0.0
        rel = 0.6 * bm25_norm + 0.4 * _cos(sims.get(cid, 0.0)) if sims else bm25_norm
        recency = _decay(_age_days(r["ts"], now), LEDGER_HALF_LIFE_DAYS)
        scored.append((rel * (0.5 + 0.5 * recency), r))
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
            "excerpt": " ".join((r["excerpt"] or "").split())[:400],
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
