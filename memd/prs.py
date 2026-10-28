"""PRs as episode boundaries. memd polls `gh` (no webhooks, nothing reachable from the internet) for the PRs
its sessions opened or worked on; a merge marks the PR "debrief pending". The debrief itself is written by an
agent in the chat (/mem-debrief, or the next session in that repo is nudged), from debrief_input: the PR's
description and review comments plus the notes of every session on its branch.
"""

import json
import re
import shutil
import subprocess

from . import db, memory
from .db import Store

PR_URL = re.compile(r"https://github\.com/([^/\s]+/[^/\s]+)/pull/(\d+)")
WATCH_DAYS = 45            # PRs from sessions older than this are not polled
DEBRIEF_WINDOW_DAYS = 14   # a merge older than this is no longer nudged


def parse(url: str) -> tuple[str, int] | None:
    m = PR_URL.search(url or "")
    return (m.group(1), int(m.group(2))) if m else None


def entity(url: str) -> str | None:
    p = parse(url)
    return f"pr:{p[0]}#{p[1]}" if p else None


def gh_json(args: list[str], timeout: int = 20):
    gh = shutil.which("gh")
    if not gh:
        return None
    try:
        out = subprocess.run([gh, *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    try:
        return json.loads(out.stdout)
    except json.JSONDecodeError:
        return None


def gh_view(url: str):
    return gh_json(["pr", "view", url, "--json", "number,state,mergedAt,title,headRefName"])


def refresh_watch_list(store: Store) -> int:
    """Every PR a recent session linked (pr-link records, the board) becomes a row to poll."""
    since = db.ago(days=WATCH_DAYS)
    conn = store.conn()
    urls = {r["pr"] for r in conn.execute(
        "SELECT DISTINCT pr FROM sessions WHERE pr IS NOT NULL AND started_at >= ?", (since,))}
    urls |= {r["pr"] for r in conn.execute("SELECT DISTINCT pr FROM board WHERE pr LIKE 'https://%'")}
    added = 0
    with store.write() as w:
        for url in sorted(u for u in urls if parse(u)):
            repo, number = parse(url)
            added += w.execute(
                "INSERT OR IGNORE INTO prs(url, repo, number, state, first_seen) VALUES (?, ?, ?, 'UNKNOWN', ?)",
                (url, repo, number, db.now_iso()),
            ).rowcount
    return added


def poll(store: Store, view=gh_view, min_age_s: int = 240) -> dict:
    """Check the open PRs. Returns counts, including PRs that merged since the last check."""
    refresh_watch_list(store)
    cutoff = db.ago(seconds=min_age_s)
    rows = store.conn().execute(
        "SELECT * FROM prs WHERE state NOT IN ('MERGED', 'CLOSED') AND (last_checked IS NULL OR last_checked <= ?)",
        (cutoff,),
    ).fetchall()
    counts = {"checked": 0, "merged": 0, "closed": 0, "failed": 0, "newly_merged": []}
    for r in rows:
        info = view(r["url"])
        if not info:
            counts["failed"] += 1
            continue
        counts["checked"] += 1
        with store.write() as w:
            w.execute(
                "UPDATE prs SET state = ?, merged_at = ?, title = ?, head = ?, last_checked = ? WHERE url = ?",
                (info.get("state"), info.get("mergedAt"), info.get("title"), info.get("headRefName"),
                 db.now_iso(), r["url"]),
            )
        if info.get("state") == "MERGED":
            counts["merged"] += 1
            counts["newly_merged"].append(r["url"])
        elif info.get("state") == "CLOSED":
            counts["closed"] += 1
    return counts


def pending(store: Store, project_id: str | None = None) -> list[dict]:
    """Merged PRs without a debrief, newest first; with project_id, only those a session there worked on."""
    since = db.ago(days=DEBRIEF_WINDOW_DAYS)
    sql = """SELECT p.* FROM prs p WHERE p.state = 'MERGED' AND p.debriefed_at IS NULL AND p.merged_at >= ?"""
    args: list = [since]
    if project_id:
        sql += " AND EXISTS (SELECT 1 FROM sessions s WHERE s.pr = p.url AND s.project_id = ?)"
        args.append(project_id)
    return [dict(r) for r in store.conn().execute(sql + " ORDER BY p.merged_at DESC", args)]


def _sessions_for(store: Store, url: str, head: str | None) -> list:
    args = [url]
    sql = "SELECT * FROM sessions WHERE parent_session_id IS NULL AND (pr = ?"
    if head:
        sql += " OR branch = ?"
        args.append(head)
    return store.conn().execute(sql + ") ORDER BY started_at", args).fetchall()


def debrief_input(store: Store, url: str, fetch=None) -> dict:
    """What an agent needs to debrief a merged PR: the PR, its review feedback, and what the sessions on its
    branch already recorded."""
    fetch = fetch or gh_json
    parsed = parse(url)
    if not parsed:
        raise memory.MemError(f"not a GitHub PR URL: {url}")
    repo, number = parsed
    pr = fetch(["pr", "view", url, "--json",
                "number,title,body,state,mergedAt,headRefName,author,reviews,comments,labels"]) or {}
    if not pr:
        raise memory.MemError(f"gh could not read {url}; is gh logged in with access to {repo}?")
    inline = fetch(["api", f"repos/{repo}/pulls/{number}/comments", "--paginate"]) or []
    reviews = [{"author": (r.get("author") or {}).get("login"), "state": r.get("state"), "body": r.get("body")}
               for r in pr.get("reviews") or [] if (r.get("body") or "").strip()]
    comments = [{"author": (c.get("author") or {}).get("login"), "body": c.get("body")}
                for c in pr.get("comments") or [] if (c.get("body") or "").strip()]
    inline_comments = [{"author": (c.get("user") or {}).get("login"), "path": c.get("path"), "body": c.get("body")}
                       for c in inline if (c.get("body") or "").strip()]
    sessions = _sessions_for(store, url, pr.get("headRefName"))
    ids = [s["id"] for s in sessions]
    notes = []
    if ids:
        notes = [dict(id=r["id"], kind=r["kind"], title=r["title"], status=r["status"])
                 for r in store.conn().execute(
                     f"""SELECT id, kind, title, status FROM notes WHERE source_session_id IN ({','.join('?' * len(ids))})
                         AND status IN ('active', 'proposed') ORDER BY created_at""", ids)]
    ticket = re.search(r"([A-Z][A-Z0-9]{1,9}-\d+)", f"{pr.get('headRefName') or ''} {pr.get('title') or ''}")
    plans = []
    if ticket:
        plans = [dict(r) for r in store.conn().execute(
            """SELECT n.id, n.title FROM notes n JOIN note_entities e ON e.note_id = n.id
               WHERE n.kind = 'plan' AND n.status = 'active' AND e.entity_id = ?""", (f"ticket:{ticket.group(1)}",))]
    clip = lambda items, n: [{**i, "body": (i.get("body") or "")[:600]} for i in items[:n]]  # noqa: E731
    return {
        "pr": {"url": url, "repo": repo, "number": number, "title": pr.get("title"), "state": pr.get("state"),
               "merged_at": pr.get("mergedAt"), "branch": pr.get("headRefName"),
               "author": (pr.get("author") or {}).get("login"), "description": (pr.get("body") or "")[:4000],
               "ticket": ticket.group(1) if ticket else None},
        "reviews": clip(reviews, 30), "comments": clip(comments, 30), "inline_comments": clip(inline_comments, 60),
        "sessions": [{"id": s["id"], "title": s["title"], "started_at": (s["started_at"] or "")[:16]} for s in sessions],
        "existing_notes": notes,
        "open_plans": plans,
    }


def save_debrief(store: Store, url: str, digest: dict, decisions: list[dict], proposals: list[dict],
                 closed_plans: list[str]) -> dict:
    """Write a merged PR's debrief. Provenance is the PR itself (entity pr:<repo>#<n>) plus the first session
    on its branch when there is one."""
    row = store.conn().execute("SELECT * FROM prs WHERE url = ?", (url,)).fetchone()
    if row is None:
        raise memory.MemError(f"{url} is not a PR memd has seen; run debrief_input first")
    sessions = _sessions_for(store, url, row["head"])
    source = sessions[0]["id"] if sessions else f"pr:{row['repo']}#{row['number']}"
    project_id = sessions[0]["project_id"] if sessions else None
    scope = f"project:{project_id}" if project_id else "global"
    pr_entity = entity(url)
    counts = {"digest": 0, "decision": 0, "proposal": 0, "restated": 0, "plans_closed": 0}

    def write(kind, item, scope_, retro=None):
        res = memory.remember(store, kind, item["title"].strip()[:160], item["body"].strip()[:1199], scope_,
                              project_id, entities=[pr_entity, *(item.get("entities") or [])], confidence=0.7,
                              source_session_id=source, retro=retro, restate=True)
        key = "restated" if res.get("restated") else "proposal" if res.get("status") == "proposed" else kind
        counts[key] += 1
        return res

    d = write("digest", digest, scope)
    for item in decisions:
        write("decision", item, scope)
    for item in proposals:
        sc = "global" if item.get("scope") == "global" and item.get("kind") == "policy" else scope
        write(item["kind"], item, sc, retro={k: item.get(k) for k in ("problem", "cause", "fix", "where")})
    with store.write() as w:
        for pid in closed_plans:
            counts["plans_closed"] += w.execute(
                "UPDATE notes SET status = 'superseded', superseded_by = ? WHERE id = ? AND kind = 'plan' AND status = 'active'",
                (d.get("id"), pid)).rowcount
        w.execute("UPDATE prs SET debriefed_at = ?, debrief_note_id = ? WHERE url = ?", (db.now_iso(), d.get("id"), url))
    return counts
