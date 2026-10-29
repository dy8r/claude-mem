"""memd: one local process on 127.0.0.1:7077 serving /hook/<event> for Claude Code hooks and /mcp for tools.

It is the single writer to mem.db, and it runs the transcript tail in a background thread.
"""

import argparse
import functools
import json
import logging
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

from . import (config, consolidate, db, distill, embed, hooks, ingest, jobs, memory, pack, projects, prs, recall,
               review, search, work)
from .db import Store

log = logging.getLogger("memd")
SLOW_HOOK_MS = 150

INSTRUCTIONS = (
    "Memory of every past Claude Code session on this machine, distilled into notes with sources. "
    "Search before asking the user to re-explain anything; cite results as [mem:<id>]."
)


def _readable_errors(fn):
    """Our own refusals (no source, empty query, unknown id) reach the model as text it can act on;
    anything else stays a crash the SDK reports generically and logs."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (memory.MemError, distill.DistillError, ValueError) as exc:
            raise ToolError(str(exc)) from exc
    return wrapper


class Item(BaseModel):
    title: str
    body: str
    source_turns: list[int]
    entities: list[str] = []


class Gotcha(Item):
    paths: list[str] = []


class Digest(BaseModel):
    title: str
    body: str
    source_turns: list[int]


class DebriefItem(BaseModel):
    title: str
    body: str
    entities: list[str] = []


class DebriefProposal(BaseModel):
    kind: Literal["policy", "project_fact"]
    scope: Literal["global", "project"]
    title: str
    body: str
    problem: str
    cause: str
    fix: str
    where: str


class Proposal(BaseModel):
    kind: Literal["policy", "project_fact"]
    scope: Literal["global", "project"]
    title: str
    body: str
    problem: str
    cause: str
    fix: str
    where: str
    source_turns: list[int]


def build_app(cfg: config.Config, store: Store, live: config.Live | None = None, worker=None, embedder=None):
    live = live or config.Live(cfg)
    embedder = embedder or embed.Embedder(cfg.home / "models")
    mcp = MCPServer("mem", instructions=INSTRUCTIONS)
    _tool = mcp.tool

    def tool(**kw):
        return lambda fn: _tool(**kw)(_readable_errors(fn))

    def _project(project: str | None, session_id: str | None) -> str | None:
        if project:
            return memory.resolve_project_arg(store, project)
        if session_id:
            row = store.conn().execute("SELECT project_id FROM sessions WHERE id = ?", (session_id,)).fetchone()
            return row["project_id"] if row else None
        return None

    @tool(name="context", description=(
        "The memory hot pack (standing preferences, project facts and gotchas, sibling sessions) as text. "
        "Call after compaction, or when a subagent starts cold."))
    def context(project: str | None = None, session_id: str | None = None,
                budget_tokens: Annotated[int, Field(ge=500, le=8000)] = 8000) -> dict:
        pid = _project(project, session_id)
        name = None
        if pid:
            row = store.conn().execute("SELECT name, pack_rev FROM projects WHERE id = ?", (pid,)).fetchone()
            name = row["name"] if row else None
        text = pack.build(store, pid, session_id, budget_tokens, name)
        return {"text": text, "project": name, "summary": f"hot pack, ~{pack.tokens(text)} tokens"}

    @tool(name="search", description=(
        "Search memory. Use when the user asks why, when, or whether something was done or tried, what was "
        "decided, or before re-asking the user. layer='notes' (default) searches distilled notes; layer='ledger' "
        "searches raw past turns of every session and returns excerpts; when no note matches, ledger excerpts "
        "come back instead. Use the user's own words as the query. Open an excerpt in full with get('chunk:<id>'). "
        "session_id limits ledger search to one session (after compaction: your own)."))
    def search_tool(query: str, project: str | None = None, kinds: list[str] | None = None,
                    since: str | None = None, until: str | None = None, entity: str | None = None,
                    layer: Literal["notes", "ledger"] = "notes", include_history: bool = False,
                    limit: int = 8, session_id: str | None = None) -> dict:
        if not query.strip():
            raise ValueError("query must not be empty")
        limit = max(1, min(limit, search.SEARCH_LIMIT_MAX))
        pid = memory.resolve_project_arg(store, project)
        conn = store.conn()
        qvec = embedder.query(query)
        if layer == "notes" and not session_id:
            notes = search.search_notes(conn, query, pid, kinds, since, until, entity, include_history, limit,
                                        qvec=qvec)
            if notes:
                notes, cut = search.cap_tokens(notes)
                return {"notes": notes, "truncated": cut, "summary": search.summary(notes, "notes", "created_at")}
        rows = search.search_ledger(conn, query, pid, since, until, limit, qvec=qvec, session_id=session_id)
        rows, cut = search.cap_tokens(rows)
        out = {"rows": rows, "layer": "ledger", "truncated": cut,
               "summary": search.summary(rows, "transcript excerpts", "ts")}
        if layer == "notes":
            out["summary"] = "0 notes; " + out["summary"]
        return out

    @tool(name="get", description=(
        "Fetch one memory item in full: a note id (with its supersession chain and source transcript turns), "
        "'session:<id>' for a session's summary, or 'chunk:<id>' for the full turn behind a ledger excerpt."))
    def get(id: str, with_source: bool = True) -> dict:
        out = memory.get(store, id, with_source)
        for key in ("notes", "rows"):
            if key in out:
                out[key], out["truncated"] = search.cap_tokens(out[key])
        return out

    @tool(name="remember", description=(
        "Save a note the user confirmed. kind: policy (a standing preference), project_fact, gotcha, decision, "
        "attempt, plan, entity. scope: global, project:<id>, or path:<glob>. Pass this session's id (it is in the "
        "memory block at session start) as the source. policy and project_fact come back as a proposal that waits "
        "for the user's approval in the mem-review skill; say so."))
    def remember(kind: str, title: str, body: str, session_id: str, scope: str = "global",
                 project: str | None = None, tags: list[str] | None = None, entities: list[str] | None = None,
                 confidence: Annotated[float, Field(ge=0, le=1)] | None = None) -> dict:
        pid = _project(project, session_id)
        if scope == "project":
            scope = f"project:{pid}"
        return memory.remember(store, kind, title, body, scope, pid, tags, entities, confidence,
                               source_session_id=session_id)

    @tool(name="board", description=(
        "Live sessions and what they hold right now: worktree, branch, ticket, PR, task, files being edited. "
        "Call before touching files another session may hold, or when asked what else is running."))
    def board(project: str | None = None, session_id: str | None = None) -> dict:
        pid = _project(project, session_id)
        rows = memory.board(store, pid)
        return {"rows": rows, "summary": f"{len(rows)} live sessions"}

    @tool(name="claim", description=(
        "Say what this session is doing so sibling sessions can see it on the board. Call after starting a task "
        "with one line describing it. session_id is in the memory block at session start; a worker with no such "
        "block (a subagent, or a session an orchestrator started) uses the name it was given and passes its "
        "worktree path to register itself."))
    def claim(session_id: str, task: str, worktree: str | None = None, branch: str | None = None,
              ticket: str | None = None, pr: str | None = None, cwd: str | None = None) -> dict:
        return memory.claim(store, session_id, task, worktree, branch, ticket, pr, cwd,
                            projects.Selection.from_config(live.get()))

    @tool(name="supersede", description=(
        "A remembered fact has changed and the user confirmed the old one is wrong: write the new version, linked "
        "to the old. Policy and project facts come back as a proposal for the mem-review skill."))
    def supersede(old_id: str, title: str, body: str, session_id: str) -> dict:
        return memory.supersede(store, old_id, title, body, session_id)

    @tool(name="forget", description=(
        "The user says a note is wrong or should not be surfaced: tombstone it (nothing is deleted). Policy and "
        "project facts come back as a proposal for the mem-review skill."))
    def forget(id: str, reason: str, session_id: str) -> dict:
        return memory.forget(store, id, reason, session_id)

    @tool(name="review", description=(
        "The review queue for durable memory. Use only from the mem-review skill or when the user explicitly asks to "
        "approve or reject a proposal. action='list' returns pending proposals; action='decide' applies the user's "
        "decision (approve, edit with edited_title/edited_body, or reject) to one proposal id."))
    def review_tool(action: Literal["list", "decide"], id: str | None = None,
                    decision: Literal["approve", "edit", "reject"] | None = None,
                    edited_title: str | None = None, edited_body: str | None = None) -> dict:
        if action == "list":
            rows = review.pending(store)
            return {"rows": rows, "summary": f"{len(rows)} proposals waiting"}
        if not id or not decision:
            raise ValueError("decide needs id and decision")
        return review.decide(store, id, decision, edited_title, edited_body)

    @tool(name="debrief_input", description=(
        "Step 1 of debriefing a merged PR (the mem-debrief skill): the rules, the PR's description and review feedback, the "
        "sessions on its branch and the notes they saved, and open plans for its ticket. With no pr, lists merged PRs "
        "still waiting for a debrief. Then call save_debrief."))
    def debrief_input(pr: str | None = None, project: str | None = None) -> dict:
        if not pr:
            rows = prs.pending(store, memory.resolve_project_arg(store, project) if project else None)
            return {"rows": [{k: r[k] for k in ("url", "title", "merged_at")} for r in rows],
                    "summary": f"{len(rows)} merged PR(s) waiting for a debrief"}
        out = prs.debrief_input(store, pr)
        out["instructions"] = (distill.prompt_path().parent / "debrief.md").read_text()
        out["summary"] = "Follow the instructions, then call save_debrief with this pr."
        return out

    @tool(name="save_debrief", description=(
        "Step 2 of debriefing a merged PR: a digest, one decision per settled question, ids of plans the merge "
        "completes, and proposals for review feedback that should change future work (they wait in the mem-review skill)."))
    def save_debrief(pr: str, digest: DebriefItem, decisions: list[DebriefItem] | None = None,
                     proposals: list[DebriefProposal] | None = None, closed_plans: list[str] | None = None) -> dict:
        counts = prs.save_debrief(store, pr, digest.model_dump(), [d.model_dump() for d in decisions or []],
                                  [p.model_dump() for p in proposals or []], closed_plans or [])
        return {**counts, "summary": "debrief saved: " + ", ".join(f"{v} {k}" for k, v in counts.items() if v)}

    @tool(name="tidy", description=(
        "Consolidation (the mem-tidy skill). action='list' returns pairs of notes that may say the same or contradicting "
        "things; action='decide' records your judgement for one pair: 'same' (fold the newer into the older), "
        "'newer' (the newer replaces the older), or 'different' (keep both)."))
    def tidy(action: Literal["list", "decide"], id: int | None = None,
             verdict: Literal["same", "newer", "different"] | None = None) -> dict:
        if action == "list":
            rows = consolidate.pending(store)
            return {"rows": rows, "summary": f"{len(rows)} pair(s) to judge"}
        if id is None or verdict is None:
            raise ValueError("decide needs id and verdict")
        return consolidate.decide(store, id, verdict)

    @tool(name="work", description=(
        "The work items in flight: one per chat or worktree, with title, ticket, PR and its state, whether its agent "
        "is working now, where it stands (its latest recap), the files it holds, and how to reach its chat "
        "(chat.id for SendMessage, chat.link to open it). For the dispatcher's dashboard (the dispatch skill)."))
    def work_tool(project: str | None = None, days: Annotated[int, Field(ge=1, le=30)] = work.DASHBOARD_DAYS) -> dict:
        sel = projects.Selection.from_config(live.get())
        rows = work.items(store, sel, days=days)
        if project:
            pid = memory.resolve_project_arg(store, project)
            rows = [r for r in rows if r["project"] and memory.resolve_project_arg(store, r["project"]) == pid]
        counts = {k: sum(1 for r in rows if r["status"] == k) for k in ("working", "idle", "merged")}
        return {"rows": rows, "summary": f"{counts['working']} working, {counts['idle']} idle, {counts['merged']} merged"}

    @tool(name="route", description=(
        "Where a request belongs (the dispatch skill): ranks open work items by how well the request fits them. "
        "action 'send' = one clear match (send it to that chat), 'ask' = a close call (show the candidates and ask), "
        "'new' = nothing open fits (start a new chat). A ticket key or PR number in the request decides outright."))
    def route_tool(request: str) -> dict:
        return work.route(store, embedder, request, projects.Selection.from_config(live.get()))

    @tool(name="dispatched", description=(
        "Record where the dispatcher sent a request (item_id = the chat it went to, or the new chat's id), so later "
        "follow-ups route to the same place."))
    def dispatched(request: str, item_id: str, action: Literal["sent", "started"], title: str | None = None) -> dict:
        work.log_dispatch(store, request, item_id, action, title)
        return {"ok": True, "summary": f"recorded: {action} to {title or item_id}"}

    @tool(name="sessions", description=(
        "Recent sessions with their titles, branches and PRs. Use when asked what happened lately in a repo. "
        "undistilled=true lists only sessions whose notes have not been written yet (for the mem-distill skill)."))
    def sessions(project: str | None = None, since: str | None = None,
                 limit: Annotated[int, Field(ge=1, le=200)] = 10, undistilled: bool = False) -> dict:
        rows = memory.sessions(store, memory.resolve_project_arg(store, project), since, limit,
                               undistilled_min_prompts=live.get().distill_min_user_turns if undistilled else None)
        return {"rows": rows, "summary": search.summary(rows, "sessions", "started_at")}

    def _fresh(session_id: str) -> None:
        """Index the newest lines of a session's transcript first: it may be the session calling right now."""
        row = store.conn().execute("SELECT transcript_path FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None:
            raise memory.MemError(f"no session {session_id}; check the id in the memory block at session start")
        current = live.get()
        if row["transcript_path"] and Path(row["transcript_path"]).exists():
            ingest.Ingester(store, current.projects_dir, current.ticket_prefixes,
                            projects.Selection.from_config(current)).ingest_file(Path(row["transcript_path"]))

    @tool(name="distill_input", description=(
        "Step 1 of saving a session to memory (the mem-save and mem-distill skills). Returns the rules for what to save and the "
        "session's numbered turns. mode='index' (for the session you are in: you already have the conversation) "
        "returns one line per turn so you can cite turn numbers; mode='full' (for a past session) returns the turns' "
        "text, split into parts for long sessions: read every part (part=1, 2, ...) before saving. Then call "
        "save_digest."))
    def distill_input(session_id: str, mode: Literal["index", "full"] = "full", part: int = 1) -> dict:
        _fresh(session_id)
        sess = memory.get(store, f"session:{session_id}")["rows"][0]
        out = {"instructions": distill.instructions(),
               "session": {k: sess.get(k) for k in ("id", "project", "title", "branch", "pr", "started_at")}}
        done = store.conn().execute("SELECT digested_turn FROM sessions WHERE id = ?", (session_id,)).fetchone()[0]
        out["already_saved_through_turn"] = done
        if mode == "index":
            out["turns"] = distill.session_index(store, session_id)
        else:
            parts, info = distill.session_parts(store, session_id)
            if not 1 <= part <= len(parts):
                raise ValueError(f"part must be between 1 and {len(parts)}")
            out["part"], out["parts"] = part, len(parts)
            out["text"], out["turn_numbers"] = parts[part - 1], info["turns"]
            if part > 1:
                del out["instructions"]  # already sent with part 1
        more = out.get("parts", 1) > part
        out["summary"] = (f"Part {part} of {out['parts']}: call distill_input again with part={part + 1} before saving."
                          if more else "Follow the instructions, then call save_digest with this session_id.")
        return out

    @tool(name="save_digest", description=(
        "Step 2 of saving a session to memory: write what distill_input's rules ask for. Every item cites the turn "
        "numbers it comes from (source_turns); items citing no real turn are dropped. decisions, attempts and gotchas "
        "are saved at once; proposals (policy, project_fact) wait for the user in the mem-review skill. Empty lists are fine."))
    def save_digest(session_id: str, digest: Digest, decisions: list[Item] | None = None,
                    attempts: list[Item] | None = None, gotchas: list[Gotcha] | None = None,
                    proposals: list[Proposal] | None = None) -> dict:
        _fresh(session_id)
        out = {"digest": digest.model_dump(),
               "decisions": [i.model_dump() for i in decisions or []],
               "attempts": [i.model_dump() for i in attempts or []],
               "gotchas": [i.model_dump() for i in gotchas or []],
               "proposals": [i.model_dump() for i in proposals or []]}
        counts = distill.save(store, session_id, out)
        waiting = len(review.pending(store))
        saved = ", ".join(f"{v} {k}" for k, v in counts.items() if v and k != "dropped")
        return {**counts, "summary": f"saved {saved or 'nothing new'}"
                + (f"; {counts['dropped']} dropped (no valid source_turns)" if counts["dropped"] else "")
                + (f"; {waiting} proposal(s) wait in the mem-review skill" if waiting else "")}

    def _local_only(request: Request) -> bool:
        host = (request.headers.get("host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost") and "origin" not in request.headers

    @mcp.custom_route("/hook/{event}", methods=["POST"], include_in_schema=False)
    async def hook(request: Request) -> Response:
        if not _local_only(request):
            return PlainTextResponse("", status_code=403)
        try:
            payload = json.loads(await request.body() or b"{}")
        except json.JSONDecodeError:
            return PlainTextResponse("")
        event = request.path_params["event"]
        started = time.perf_counter()
        timing = {}

        def timed_recall(p):
            t = time.perf_counter()
            try:
                return recall.on_prompt(store, embedder, current, p, selection)
            finally:
                timing["recall_ms"] = round((time.perf_counter() - t) * 1000)

        try:
            current = live.get()
            selection = projects.Selection.from_config(current)
            def ingest_now(path: str) -> None:
                ingest.Ingester(store, current.projects_dir, current.ticket_prefixes, selection).ingest_file(Path(path))

            text = await run_in_threadpool(hooks.handle, store, event, payload, current.pack_budget_tokens,
                                           selection, timed_recall, ingest_now)
            if event == "session-end" and current.background_distill:
                _queue_digest(payload.get("session_id"))
        except Exception:
            log.exception("hook %s failed", event)
            text = ""
        elapsed = round((time.perf_counter() - started) * 1000)
        if elapsed > SLOW_HOOK_MS:
            log.info("slow hook %s: %d ms %s", event, elapsed, timing)
        return PlainTextResponse(text)

    def _queue_digest(session_id: str | None) -> None:
        # Only sessions the selection let in are in the store; the worker does the model call later.
        if session_id and store.conn().execute(
                "SELECT 1 FROM sessions WHERE id = ? AND parent_session_id IS NULL", (session_id,)).fetchone():
            if jobs.enqueue(store, "digest", session_id) and worker is not None:
                worker.wake.set()

    @mcp.custom_route("/health", methods=["GET"], include_in_schema=False)
    async def health(request: Request) -> Response:
        return JSONResponse({"ok": True, "db": str(cfg.db_path)})

    @mcp.custom_route("/work", methods=["GET"], include_in_schema=False)
    async def work_page(request: Request) -> Response:
        if not _local_only(request):
            return PlainTextResponse("", status_code=403)
        days = int(request.query_params.get("days", work.DASHBOARD_DAYS))
        sel = projects.Selection.from_config(live.get())
        rows = await run_in_threadpool(work.items, store, sel, None, None, min(max(days, 1), 30))
        return JSONResponse({"rows": rows, "at": db.now_iso()})

    @mcp.custom_route("/board", methods=["GET"], include_in_schema=False)
    async def board_page(request: Request) -> Response:
        if not _local_only(request):
            return PlainTextResponse("", status_code=403)
        return JSONResponse(memory.board(store))

    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"127.0.0.1:{cfg.port}", f"localhost:{cfg.port}"],
        allowed_origins=[],
    )
    return mcp.streamable_http_app(json_response=True, stateless_http=True, transport_security=security)


def tail_forever(live: config.Live, store: Store, stop: threading.Event) -> None:
    """Poll transcripts every few seconds; offsets make an unchanged file a single stat and one SELECT.
    The project selection is re-read each pass, so `mem index --projects` applies without a restart."""
    embed.background_thread()
    cfg = live.get()
    ing = ingest.Ingester(store, cfg.projects_dir, cfg.ticket_prefixes, projects.Selection.from_config(cfg),
                          cfg.codex_home if cfg.index_codex else None)
    if db.get_meta(store.conn(), "ticket_prefixes") is None:
        ing.learn_ticket_prefixes([p for p in ingest.iter_all(cfg.projects_dir, ing.codex_home) if ing.wanted(p)])
    while not stop.is_set():
        cfg = live.get()
        ing.selection = projects.Selection.from_config(cfg)
        for path in ingest.iter_all(cfg.projects_dir, ing.codex_home):
            if stop.is_set():
                break
            try:
                ing.ingest_file(path)
            except Exception:
                log.exception("ingest failed for %s", path)
        stop.wait(cfg.ingest_interval_s)


def embed_forever(store: Store, embedder, stop: threading.Event, interval: float = 15.0) -> None:
    """Fill in vectors for new notes and chunks, a batch at a time, off every request path."""
    embed.background_thread()
    while not stop.is_set():
        try:
            done = embed.embed_pending(store, embedder)
            if not done.get("available"):
                stop.wait(600)
                continue
            if done["notes"] or done["chunks"]:
                continue  # more to do: keep going
        except Exception:
            log.exception("embedding pass failed")
        stop.wait(interval)


def upkeep_forever(store: Store, live: config.Live, stop: threading.Event) -> None:
    """PR polling every few minutes, consolidation once a night after nightly_hour (local time)."""
    embed.background_thread()
    while not stop.is_set():
        cfg = live.get()
        try:
            res = prs.poll(store)
            if res["newly_merged"]:
                log.info("merged since last check: %s", ", ".join(res["newly_merged"]))
                if cfg.background_distill:
                    for url in res["newly_merged"]:
                        jobs.enqueue(store, "debrief", url)
        except Exception:
            log.exception("PR poll failed")
        try:
            last = db.get_meta(store.conn(), "last_consolidation") or ""
            now = datetime.now()
            if now.hour >= cfg.nightly_hour and last[:10] < now.astimezone(timezone.utc).strftime("%Y-%m-%d"):
                log.info("consolidation: %s", consolidate.nightly(store))
        except Exception:
            log.exception("consolidation failed")
        stop.wait(cfg.pr_poll_interval_s)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="memd", description="memory daemon for Claude Code")
    parser.add_argument("--port", type=int)
    parser.add_argument("--no-tail", action="store_true", help="do not tail transcripts")
    args = parser.parse_args(argv)
    cfg = config.load()
    if args.port:
        cfg.port = args.port
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", stream=sys.stderr)
    store = Store(cfg.db_path)
    live = config.Live(cfg)
    stop = threading.Event()
    if not args.no_tail:
        threading.Thread(target=tail_forever, args=(live, store, stop), name="tail", daemon=True).start()
    worker = jobs.Worker(store, live, stop)
    worker.start()
    embedder = embed.Embedder(cfg.home / "models")
    threading.Thread(target=embedder.warm, name="warm", daemon=True).start()
    threading.Thread(target=embed_forever, args=(store, embedder, stop), name="embed", daemon=True).start()
    threading.Thread(target=upkeep_forever, args=(store, live, stop), name="upkeep", daemon=True).start()
    app = build_app(cfg, store, live, worker, embedder)
    log.info("memd on %s, store %s", cfg.base_url, cfg.db_path)
    try:
        uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="warning")
    finally:
        stop.set()
        time.sleep(0.1)
