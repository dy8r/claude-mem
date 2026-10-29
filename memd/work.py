"""Work items: the units a person juggles (a ticket, a PR, a task), each with one home chat.

An item is one chat where the agent's app says which chats exist (Claude's desktop app keeps a record per chat
with the transcript id memd indexes, its worktree and its deep link), else one indexed session with its
worktree. Each carries what a dashboard needs: title, branch, ticket, PR and its state, where it stands (the
chat's latest end-of-turn recap, or its last words), whether its agent is working right now, and the files it
holds on the board.

route() decides where a new request belongs: an exact ticket or PR mention wins; otherwise a cross-encoder
judges the request against each item's text (title, ticket, recap, recent prompts and earlier requests routed
there). It answers send (one clear match), ask (close call) or new.
"""

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from . import db, projects
from .db import Store

ACTIVE_DAYS = 14          # routing looks this far back (an open PR or a working agent always counts)
DASHBOARD_DAYS = 3        # the dashboard shows this much idle history
WORKING_SECONDS = 60      # a transcript written this recently means the agent is mid-turn
TICKET = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d+)\b")          # in titles: real keys are upper case ("ca-west-1" is not one)
TICKET_TYPED = re.compile(r"\b([A-Za-z][A-Za-z0-9]{1,9}-\d+)\b")  # in what a person types: any case
PR_NUMBER = re.compile(r"(?:PR\s*#?|pull/|#)(\d{2,6})\b", re.I)
SEND_AT = 3.0             # cross-encoder score for a confident match ...
MARGIN = 2.0              # ... this far ahead of the runner-up
SEND_SIM = 0.75           # or embedding similarity this high ...
SIM_MARGIN = 0.06         # ... this far ahead of the runner-up
NEW_SIM = 0.62            # below this similarity, with a negative cross-encoder score: new work
ASK_AT = 0.0
TOP_K = 8                 # the cross-encoder reads only the closest few
STATUS_ORDER = {"working": 0, "idle": 1, "merged": 2}


def app_dir() -> Path:
    return Path(os.environ.get("MEM_APP_SESSIONS_DIR",
                               Path.home() / "Library" / "Application Support" / "Claude" / "claude-code-sessions"))


def app_chats() -> dict[str, dict]:
    """Claude desktop's chat records keyed by transcript (cli) session id, archived ones included (flagged).
    Read-only; {} where there are none."""
    out = {}
    for f in app_dir().glob("*/*/local_*.json"):
        try:
            d = json.loads(f.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not d.get("cliSessionId"):
            continue
        out[d["cliSessionId"]] = {
            "archived": bool(d.get("isArchived")),
            "id": d.get("sessionId"), "title": d.get("title"), "cwd": d.get("worktreePath") or d.get("cwd"),
            "branch": d.get("branch"), "last_activity": d.get("lastActivityAt"),
            "link": f"claude://claude.ai/epitaxy/{d.get('sessionId')}", "platform": "claude-desktop",
        }
    return out


def _latest_status(conn, session_id: str) -> str | None:
    """Where a chat stands: its last end-of-turn recap, else the end of the agent's last words."""
    rows = conn.execute(
        "SELECT text FROM chunks WHERE session_id = ? AND role = 'assistant' ORDER BY turn_index DESC, id DESC LIMIT 6",
        (session_id,)).fetchall()
    for r in rows:
        for line in reversed(r["text"].splitlines()):
            if line.startswith("[recap] "):
                return line[8:].strip()
    for r in rows:
        prose = [ln for ln in r["text"].splitlines() if ln.strip() and not ln.startswith("[")]
        if prose:
            return " ".join(prose[-1].split())[:240]
    return None


def _ticket(branch: str | None, title: str | None) -> str | None:
    from .hooks import _ticket as branch_ticket
    from .redact import NOT_TICKETS

    found = branch_ticket(branch)
    if found:
        return found
    m = next((m for m in TICKET.finditer(title or "") if m.group(1).split("-")[0].upper() not in NOT_TICKETS), None)
    return m.group(1).upper() if m else None


def items(store: Store, selection: projects.Selection | None = None, chats: dict | None = None,
          now: float | None = None, days: int = ACTIVE_DAYS) -> list[dict]:
    """Open work items, newest first within status. `days`: how far back an idle item still counts."""
    conn = store.conn()
    chats = app_chats() if chats is None else chats
    now = now or time.time()
    since = db.ago(days=days)
    last_turn = {r["session_id"]: r["ts"] for r in conn.execute(
        "SELECT session_id, MAX(ts) AS ts FROM chunks WHERE turn_index >= 0 GROUP BY session_id")}
    rows = conn.execute(
        """SELECT s.*, p.name AS project_name, p.root_path FROM sessions s LEFT JOIN projects p ON p.id = s.project_id
           WHERE s.parent_session_id IS NULL AND s.id NOT LIKE 'worker-%' ORDER BY s.started_at DESC""").fetchall()
    board = {r["session_id"]: r for r in conn.execute("SELECT * FROM board WHERE released_at IS NULL")}
    prs = {r["url"]: r for r in conn.execute("SELECT * FROM prs")}
    out = []
    for s in rows:
        chat = chats.get(s["id"])
        if chat and chat["archived"]:
            continue
        if chats and chat is None and (s["entrypoint"] or "") == "claude-desktop":
            continue  # a desktop chat that was deleted
        if selection and s["project_name"] and not selection.allows(s["project_name"], s["root_path"] or ""):
            continue
        pr = prs.get(s["pr"]) if s["pr"] else None
        last = last_turn.get(s["id"]) or s["started_at"]  # the last real turn: app metadata writes are noise
        try:
            mtime = os.path.getmtime(s["transcript_path"]) if s["transcript_path"] else 0
        except OSError:
            mtime = 0
        working = bool(mtime) and now - mtime < WORKING_SECONDS
        if working:
            last = max(last, db.iso(datetime.fromtimestamp(mtime, timezone.utc)))
        pr_open = pr is not None and pr["state"] == "OPEN"
        if last < since and not pr_open and not working:
            continue
        b = board.get(s["id"])
        branch = (b["branch"] if b and b["branch"] else None) or s["branch"] or (chat or {}).get("branch")
        ticket = _ticket(branch, (chat or {}).get("title") or s["title"])
        status = "working" if working else ("merged" if pr and pr["state"] == "MERGED" else "idle")
        out.append({
            "id": (chat or {}).get("id") or s["id"],
            "title": (chat or {}).get("title") or s["title"] or "untitled",
            "project": s["project_name"], "project_root": s["root_path"],
            "branch": branch, "ticket": ticket,
            "pr": {"url": s["pr"], "number": pr["number"] if pr else None, "state": pr["state"] if pr else None,
                   "title": pr["title"] if pr else None} if s["pr"] else None,
            "status": status, "last_activity": last,
            "where_it_stands": _latest_status(conn, s["id"]),
            "task": b["task"] if b else None,
            "files": json.loads(b["files"] or "[]")[-8:] if b else [],
            "chat": chat or {"id": s["id"], "platform": (s["entrypoint"] or "agent"), "link": None},
            "session_id": s["id"], "worktree": s["worktree"] or (chat or {}).get("cwd"),
        })
    out.sort(key=lambda i: i["last_activity"], reverse=True)  # newest first, then (stable) by status
    out.sort(key=lambda i: STATUS_ORDER[i["status"]])
    return out


def _item_text(conn, item: dict) -> str:
    """What the item is about, defining facts first: title, ticket, PR, branch, the prompt that started it, where
    it stands, what was routed to it, then the latest prompts. Kept short: a cross-encoder reads a focused
    passage far better than a long one padded with "ok, push it"."""
    first = conn.execute(
        "SELECT substr(text, 1, 300) AS text FROM chunks WHERE session_id = ? AND role = 'user' ORDER BY turn_index LIMIT 1",
        (item["session_id"],)).fetchone()
    latest = [r["text"] for r in conn.execute(
        """SELECT substr(text, 1, 160) AS text FROM chunks WHERE session_id = ? AND role = 'user' AND length(text) > 40
           ORDER BY turn_index DESC LIMIT 2""", (item["session_id"],))]
    routed = [r["request"] for r in conn.execute(
        "SELECT substr(request, 1, 160) AS request FROM dispatches WHERE item_id = ? ORDER BY id DESC LIMIT 3",
        (item["id"],))]
    parts = [item["title"], item.get("ticket") or "", (item.get("pr") or {}).get("title") or "",
             (item.get("branch") or "").split("/")[-1].replace("-", " "),
             first["text"] if first else "", item.get("task") or "", (item.get("where_it_stands") or "")[:240],
             *routed, *latest]
    seen, out = set(), []
    for p in (" ".join(x.split()) for x in parts if x):
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return ". ".join(out)[:900]


_vec_cache: dict[str, bytes] = {}


def _vectors(embedder, texts: list[str]) -> list:
    """Item-text embeddings, cached by content: a dashboard of 40 items is embedded once, not per request."""
    import hashlib

    import numpy as np

    keys = [hashlib.sha1(t.encode()).hexdigest() for t in texts]
    missing = [(k, t) for k, t in zip(keys, texts, strict=True) if k not in _vec_cache]
    if missing:
        for (k, _), v in zip(missing, embedder.passages([t for _, t in missing]), strict=True):
            _vec_cache[k] = v
        if len(_vec_cache) > 2000:
            _vec_cache.clear()
    return [np.frombuffer(_vec_cache[k], dtype="float32") for k in keys]


def route(store: Store, embedder, request: str, selection: projects.Selection | None = None,
          chats: dict | None = None) -> dict:
    """Where a request belongs among the open work items. Ranked by embedding similarity (is it about the same
    work?), then a cross-encoder scores the top few (does this item clearly answer to it?). Measured on real
    requests: similarity put the right item first in 10/10 matching cases; the cross-encoder is the confident
    'send' signal. The caller (the dispatcher agent) settles 'ask' by reading the candidates."""
    import numpy as np

    candidates = items(store, selection, chats)
    text = request.strip()
    if not text:
        raise ValueError("request must not be empty")
    mentioned_tickets = {m.upper() for m in TICKET_TYPED.findall(text)}
    mentioned_prs = set(PR_NUMBER.findall(text))
    exact = [i for i in candidates if (i["ticket"] and i["ticket"] in mentioned_tickets)
             or ((i.get("pr") or {}).get("number") and str(i["pr"]["number"]) in mentioned_prs)]
    if len(exact) == 1:
        return _answer("send", exact, [(1.0, 10.0)], "names this item's ticket or PR")
    names_unknown = bool(mentioned_tickets or mentioned_prs) and not exact
    pool = exact or candidates
    if not pool:
        return _answer("new", [], [], "no open work items")
    qvec = embedder.query(text) if embedder is not None else None
    if qvec is None:
        return _answer("ask", pool[:5], [(None, None)] * min(5, len(pool)), "no relevance model loaded; pick by hand")
    conn = store.conn()
    texts = [_item_text(conn, i) for i in pool]
    q = np.frombuffer(qvec, dtype="float32")
    sims = [float(v @ q) for v in _vectors(embedder, texts)]
    order = sorted(range(len(pool)), key=lambda k: -sims[k])[:TOP_K]
    ce = embedder.rerank(text, [texts[k] for k in order]) or [0.0] * len(order)
    ranked = [(pool[k], sims[k], c) for k, c in zip(order, ce, strict=True)]
    top_item, top_sim, top_ce = ranked[0]
    second_sim = ranked[1][1] if len(ranked) > 1 else 0.0
    best_other_ce = max((c for _, _, c in ranked[1:]), default=-99.0)
    shown = ranked[:5]
    pack = ([i for i, _, _ in shown], [(round(sm, 3), round(c, 2)) for _, sm, c in shown])
    if names_unknown:
        return _answer("new", *pack, "names a ticket or PR no open item has; the closest items are listed in case")
    if (top_ce >= SEND_AT and top_ce - best_other_ce >= MARGIN) or (top_sim >= SEND_SIM and top_sim - second_sim >= SIM_MARGIN):
        return _answer("send", *pack, "one clear match")
    if top_sim < NEW_SIM and top_ce < ASK_AT:
        return _answer("new", *pack, "nothing open is about this")
    return _answer("ask", *pack, "close call: read the candidates; if one is clearly the same work send it there, "
                                  "if none is start new, if two fit ask the user")


def _answer(action: str, ranked: list[dict], scores: list[tuple], why: str) -> dict:
    """The top candidate in full (what delivering needs); the rest in one line each (what judging needs)."""
    out = []
    for k, (i, (sm, c)) in enumerate(zip(ranked, scores, strict=True)):
        row = {"id": i["id"], "title": i["title"], "status": i["status"], "ticket": i.get("ticket"),
               "pr": f"#{i['pr']['number']} {i['pr']['state']}" if (i.get("pr") or {}).get("number") else None,
               "where_it_stands": (i.get("where_it_stands") or "")[:160], "similarity": sm, "relevance": c}
        if k == 0:
            row.update(project=i.get("project"), project_root=i.get("project_root"), branch=i.get("branch"),
                       worktree=i.get("worktree"), chat={"id": (i.get("chat") or {}).get("id"),
                                                         "link": (i.get("chat") or {}).get("link"),
                                                         "platform": (i.get("chat") or {}).get("platform")})
        out.append(row)
    return {"action": action, "why": why, "candidates": out}


def log_dispatch(store: Store, request: str, item_id: str | None, action: str, title: str | None = None) -> None:
    """Remember where a request went, so its follow-ups route to the same chat."""
    with store.write() as w:
        w.execute("INSERT INTO dispatches(ts, request, item_id, action, title) VALUES (?, ?, ?, ?, ?)",
                  (db.now_iso(), request[:2000], item_id, action, title))
