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
from typing import Annotated, Literal

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

from . import config, db, hooks, ingest, memory, pack, projects, search
from .db import Store

log = logging.getLogger("memd")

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
        except (memory.MemError, ValueError) as exc:
            raise ToolError(str(exc)) from exc
    return wrapper


def build_app(cfg: config.Config, store: Store, live: config.Live | None = None):
    live = live or config.Live(cfg)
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
        "come back instead. Use the user's own words as the query. Open an excerpt in full with get('chunk:<id>')."))
    def search_tool(query: str, project: str | None = None, kinds: list[str] | None = None,
                    since: str | None = None, until: str | None = None, entity: str | None = None,
                    layer: Literal["notes", "ledger"] = "notes", include_history: bool = False,
                    limit: int = 8) -> dict:
        if not query.strip():
            raise ValueError("query must not be empty")
        limit = max(1, min(limit, search.SEARCH_LIMIT_MAX))
        pid = memory.resolve_project_arg(store, project)
        conn = store.conn()
        if layer == "notes":
            notes = search.search_notes(conn, query, pid, kinds, since, until, entity, include_history, limit)
            if notes:
                notes, cut = search.cap_tokens(notes)
                return {"notes": notes, "truncated": cut, "summary": search.summary(notes, "notes", "created_at")}
        rows = search.search_ledger(conn, query, pid, since, until, limit)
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
        "for the user's approval in /mem-review; say so."))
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
        "with one line describing it. session_id is in the memory block at session start."))
    def claim(session_id: str, task: str, worktree: str | None = None, branch: str | None = None,
              ticket: str | None = None, pr: str | None = None) -> dict:
        return memory.claim(store, session_id, task, worktree, branch, ticket, pr)

    @tool(name="sessions", description="Recent sessions with their titles, branches and PRs. Use when asked what happened lately in a repo.")
    def sessions(project: str | None = None, since: str | None = None,
                 limit: Annotated[int, Field(ge=1, le=50)] = 10) -> dict:
        rows = memory.sessions(store, memory.resolve_project_arg(store, project), since, limit)
        return {"rows": rows, "summary": search.summary(rows, "sessions", "started_at")}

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
        try:
            current = live.get()
            text = hooks.handle(store, event, payload, current.pack_budget_tokens,
                                projects.Selection.from_config(current))
        except Exception:
            log.exception("hook %s failed", event)
            text = ""
        return PlainTextResponse(text)

    @mcp.custom_route("/health", methods=["GET"], include_in_schema=False)
    async def health(request: Request) -> Response:
        return JSONResponse({"ok": True, "db": str(cfg.db_path)})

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
    cfg = live.get()
    ing = ingest.Ingester(store, cfg.projects_dir, cfg.ticket_prefixes, projects.Selection.from_config(cfg))
    if db.get_meta(store.conn(), "ticket_prefixes") is None:
        ing.learn_ticket_prefixes([p for p in ingest.iter_transcripts(cfg.projects_dir) if ing.wanted(p)])
    while not stop.is_set():
        cfg = live.get()
        ing.selection = projects.Selection.from_config(cfg)
        for path in ingest.iter_transcripts(cfg.projects_dir):
            if stop.is_set():
                break
            try:
                ing.ingest_file(path)
            except Exception:
                log.exception("ingest failed for %s", path)
        stop.wait(cfg.ingest_interval_s)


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
    app = build_app(cfg, store, live)
    log.info("memd on %s, store %s", cfg.base_url, cfg.db_path)
    try:
        uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="warning")
    finally:
        stop.set()
        time.sleep(0.1)
