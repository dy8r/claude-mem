"""Every `mem <verb>` except `hook`. Same operations as the MCP tools, with the same arguments."""

import argparse
import json
import os
import sys
import textwrap
import time
import urllib.request

from memd import config, ingest, memory, pack, projects, search
from memd.db import Store


def _store(cfg: config.Config) -> Store:
    return Store(cfg.db_path)


def _out(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def daemon_up(cfg: config.Config) -> bool:
    try:
        with urllib.request.urlopen(f"{cfg.base_url}/health", timeout=0.5) as r:
            return r.status == 200
    except Exception:
        return False


def _split(value: str | None) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def _indexed_counts(store: Store) -> dict[str, int]:
    rows = store.conn().execute(
        "SELECT project_id, COUNT(*) AS n FROM sessions WHERE parent_session_id IS NULL GROUP BY project_id")
    return {r["project_id"]: r["n"] for r in rows}


def cmd_index(cfg, args) -> int:
    """Index transcripts into the store, optionally choosing which projects. The choice is saved to
    config.toml, so the daemon's live tail follows it too; projects left out are dropped from the store."""
    include = _split(getattr(args, "projects", None))
    exclude = _split(getattr(args, "exclude", None))
    changing = bool(include or exclude or getattr(args, "all", False))
    if getattr(args, "all", False):
        sel = projects.Selection()
    else:
        sel = projects.Selection(
            tuple(include) if include else tuple(cfg.include_projects),
            tuple(exclude) if exclude else tuple(cfg.exclude_projects),
        )

    store = _store(cfg)
    found = ingest.discover(cfg.projects_dir)
    indexed = _indexed_counts(store)
    known = found + [dict(r) for r in store.conn().execute("SELECT id, name, root_path FROM projects")]
    for pattern in sel.include + sel.exclude:
        if not any(projects.matches(pattern, k["name"], k["root_path"]) for k in known):
            print(f"mem index: no project matches {pattern!r}; see `mem index --list`", file=sys.stderr)
            return 2

    if getattr(args, "list", False) or args.dry_run:
        print(f"{'project':<32} {'sessions':>8} {'subagents':>9} {'indexed':>8}  selected  root")
        for p in found:
            chosen = "yes" if sel.allows(p["name"], p["root_path"]) else "no"
            root = p["root_path"].replace(os.path.expanduser("~"), "~")
            print(f"{p['name'][:32]:<32} {p['sessions']:>8} {p['subagents']:>9} {indexed.get(p['id'], 0):>8}  "
                  f"{chosen:<8}  {root}")
        print("selection: " + _describe(sel))
        if getattr(args, "list", False) and not args.dry_run:
            return 0

    if args.dry_run:
        for d in ingest.prune(store, sel, dry_run=True):
            print(f"would remove from the store: {d['name']} ({d['sessions']} sessions, {d['chunks']} chunks)")
        print("dry run: nothing saved, removed or indexed")
        return 0

    if changing:
        config.save(cfg, include_projects=list(sel.include), exclude_projects=list(sel.exclude))
        print(f"saved selection to {cfg.toml_path}: {_describe(sel)}")
    for d in ingest.prune(store, sel):
        print(f"removed from the store: {d['name']} ({d['sessions']} sessions, {d['chunks']} chunks)")
    t0 = time.time()
    ing = ingest.Ingester(store, cfg.projects_dir, cfg.ticket_prefixes, sel)
    stats = ing.run(ingest.parse_since(args.since), progress=lambda m: print(m, file=sys.stderr))
    print(f"indexed: {stats['files']} transcripts, {stats['chunks']} chunks written, "
          f"{stats['skipped']} skipped (not selected), {stats['errors']} errors, {time.time() - t0:.1f}s")
    return 1 if stats["errors"] else 0


def _describe(sel: projects.Selection) -> str:
    if sel.everything:
        return "every project"
    parts = []
    if sel.include:
        parts.append("only " + ", ".join(sel.include))
    if sel.exclude:
        parts.append("never " + ", ".join(sel.exclude))
    return "; ".join(parts)


def cmd_search(cfg, args) -> int:
    store = _store(cfg)
    pid = memory.resolve_project_arg(store, args.project)
    conn = store.conn()
    if args.layer == "ledger":
        rows = search.search_ledger(conn, args.query, pid, args.since, args.until, args.limit,
                                    roles=["user"] if args.prompts_only else None)
        if args.json:
            _out({"rows": rows, "summary": search.summary(rows, "excerpts", "ts")})
            return 0
        for r in rows:
            title = r["session_title"] or ""
            print(f"{r['ts'][:16].replace('T', ' ')}  {r['project'] or '?'}  {r['role']}  {r['id']}  "
                  f"session {r['session_id'][:8]} turn {r['turn']}  {title}")
            if r["pr"]:
                print(f"    PR {r['pr']}")
            print(textwrap.indent(textwrap.fill(" ".join(r["excerpt"].split()), 110), "    "))
        print(search.summary(rows, "excerpts", "ts"))
        return 0
    kinds = args.kinds.split(",") if args.kinds else None
    notes = search.search_notes(conn, args.query, pid, kinds, args.since, args.until, None, args.history, args.limit)
    if args.json:
        _out({"notes": notes, "summary": search.summary(notes, "notes", "created_at")})
        return 0
    for n in notes:
        print(f"{n['created_at'][:10]}  {n['kind']:<12} {n['cite']}  {n['title']}")
        print(textwrap.indent(textwrap.fill(n["body"], 110), "    "))
    print(search.summary(notes, "notes", "created_at"))
    if not notes:
        print("no notes matched; try --layer ledger", file=sys.stderr)
    return 0


def cmd_status(cfg, args) -> int:
    store = _store(cfg)
    conn = store.conn()
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]  # noqa: E731
    on_disk = sorted(p.name for p in cfg.projects_dir.iterdir() if p.is_dir()) if cfg.projects_dir.exists() else []
    print(f"daemon      {'up at ' + cfg.base_url if daemon_up(cfg) else 'down'}")
    size = cfg.db_path.stat().st_size if cfg.db_path.exists() else 0
    print(f"store       {cfg.db_path} ({size / 1e6:.1f} MB)")
    print(f"transcripts {cfg.projects_dir}: {len(on_disk)} project dirs")
    print(f"projects    {q('SELECT COUNT(*) FROM projects')}")
    print(f"sessions    {q('SELECT COUNT(*) FROM sessions WHERE parent_session_id IS NULL')} "
          f"(+{q('SELECT COUNT(*) FROM sessions WHERE parent_session_id IS NOT NULL')} subagents)")
    print(f"chunks      {q('SELECT COUNT(*) FROM chunks')}")
    notes = conn.execute("SELECT status, COUNT(*) AS n FROM notes GROUP BY status").fetchall()
    print("notes       " + (", ".join(f"{r['n']} {r['status']}" for r in notes) or "0"))
    print(f"review      {q('SELECT COUNT(*) FROM review_queue WHERE decided_at IS NULL')} pending")
    print(f"board       {len(memory.board(store))} live sessions")
    rows = conn.execute(
        """SELECT p.name, p.root_path,
                  COUNT(DISTINCT CASE WHEN s.parent_session_id IS NULL THEN s.id END) AS sessions,
                  COUNT(DISTINCT CASE WHEN s.parent_session_id IS NULL THEN s.transcript_path END) AS files,
                  MAX(s.started_at) AS last,
                  (SELECT COUNT(*) FROM chunks c JOIN sessions s2 ON s2.id = c.session_id WHERE s2.project_id = p.id) AS chunks
           FROM projects p LEFT JOIN sessions s ON s.project_id = p.id
           GROUP BY p.id ORDER BY last DESC"""
    ).fetchall()
    dirs_by_project: dict[str, set[str]] = {}
    for r in conn.execute("SELECT project_id, transcript_path FROM sessions WHERE parent_session_id IS NULL"):
        parts = (r["transcript_path"] or "").split("/")
        if len(parts) >= 2:
            dirs_by_project.setdefault(r["project_id"], set()).add(parts[-2])
    pid_by_name = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM projects")}
    print()
    print(f"{'project':<34} {'sessions':>8} {'dirs':>5} {'chunks':>8}  last activity   root")
    for r in rows:
        dirs = len(dirs_by_project.get(pid_by_name.get(r["name"]), ()))
        root = r["root_path"].replace(os.path.expanduser("~"), "~")
        print(f"{r['name'][:34]:<34} {r['sessions']:>8} {dirs:>5} {r['chunks']:>8}  {(r['last'] or '')[:16]:<16} {root}")
    covered = set().union(*dirs_by_project.values()) if dirs_by_project else set()
    missing = [d for d in on_disk if d not in covered]
    if missing:
        sel = projects.Selection.from_config(cfg)
        why = "not selected, empty, or subagents only" if not sel.everything else "empty, or subagents only"
        print(f"\nselection: {_describe(sel)}")
        print(f"{len(missing)} transcript dirs with no top-level session indexed ({why}):")
        for d in missing[:10]:
            print(f"  {d}")
    return 0


def cmd_remember(cfg, args) -> int:
    store = _store(cfg)
    pid = memory.resolve_project_arg(store, args.project)
    scope = args.scope or (f"project:{pid}" if pid else "global")
    tags = args.tags.split(",") if args.tags else None
    res = memory.remember(store, args.kind, args.title, args.body or args.title, scope, pid, tags,
                          typed_by_user=True)
    _out(res)
    return 0


def cmd_get(cfg, args) -> int:
    _out(memory.get(_store(cfg), args.id, with_source=True))
    return 0


def cmd_board(cfg, args) -> int:
    store = _store(cfg)
    rows = memory.board(store, memory.resolve_project_arg(store, args.project))
    if args.json:
        _out(rows)
        return 0
    for r in rows:
        print(pack.board_line(r)[2:] + f"  ({r['age_min']} min ago)")
    print(f"{len(rows)} live sessions")
    return 0


def cmd_sessions(cfg, args) -> int:
    store = _store(cfg)
    rows = memory.sessions(store, memory.resolve_project_arg(store, args.project), args.since, args.limit)
    if args.json:
        _out(rows)
        return 0
    for r in rows:
        print(f"{r['started_at'][:16].replace('T', ' ')}  {r['id'][:8]}  {r['project'] or '?':<24} "
              f"{(r['branch'] or ''):<36} {r['title'] or ''}")
    return 0


def cmd_context(cfg, args) -> int:
    from memd import projects
    store = _store(cfg)
    if args.project:
        pid = memory.resolve_project_arg(store, args.project)
    else:
        pid = projects.resolve(args.cwd or os.getcwd()).id
    row = store.conn().execute("SELECT name FROM projects WHERE id = ?", (pid,)).fetchone()
    print(pack.build(store, pid, None, args.budget, row["name"] if row else None))
    return 0


def cmd_install(cfg, args) -> int:
    from . import install
    return install.run(cfg, dry_run=args.dry_run, only=args.only)


def cmd_uninstall(cfg, args) -> int:
    from . import install
    return install.uninstall(cfg, dry_run=args.dry_run, purge=args.purge, only=args.only)


def cmd_doctor(cfg, args) -> int:
    from . import install
    return install.doctor(cfg)


def run(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="mem", description="Claude Code memory layer")
    sub = p.add_subparsers(dest="cmd", required=True)

    ix = sub.add_parser("index", help="index past transcripts; choose projects with --projects or --exclude")
    ix.add_argument("--projects", help="only these projects, comma separated (repo name, org/repo, glob or path); saved")
    ix.add_argument("--exclude", help="never these projects, comma separated; saved")
    ix.add_argument("--all", action="store_true", help="clear the selection and index every project")
    ix.add_argument("--list", action="store_true", help="show the projects found in your transcripts and exit")
    ix.add_argument("--dry-run", action="store_true", help="show what would be indexed and removed; change nothing")
    ix.add_argument("--since", help="only transcripts modified on or after this date (YYYY-MM-DD)")
    ix.set_defaults(fn=cmd_index)

    b = sub.add_parser("backfill", help="same as `mem index` with the saved selection")
    b.add_argument("--since", help="only transcripts modified on or after this date (YYYY-MM-DD)")
    b.set_defaults(fn=cmd_index, dry_run=False)

    s = sub.add_parser("search", help="search notes, or raw transcripts with --layer ledger")
    s.add_argument("query")
    s.add_argument("--layer", choices=["notes", "ledger"], default="notes")
    s.add_argument("--project")
    s.add_argument("--kinds")
    s.add_argument("--since")
    s.add_argument("--until")
    s.add_argument("--limit", type=int, default=8)
    s.add_argument("--history", action="store_true", help="include superseded notes")
    s.add_argument("--prompts-only", action="store_true", help="ledger: only what you typed")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_search)

    st = sub.add_parser("status", help="what is indexed, per project")
    st.set_defaults(fn=cmd_status)

    r = sub.add_parser("remember", help="seed a note you typed yourself (active immediately)")
    r.add_argument("--kind", required=True, choices=sorted(memory.NOTE_KINDS))
    r.add_argument("--title", required=True)
    r.add_argument("--body")
    r.add_argument("--scope", help="global | project:<id> | path:<glob>; default: project if --project, else global")
    r.add_argument("--project")
    r.add_argument("--tags")
    r.set_defaults(fn=cmd_remember)

    g = sub.add_parser("get", help="a note id, session:<id> or chunk:<id>")
    g.add_argument("id")
    g.set_defaults(fn=cmd_get)

    bo = sub.add_parser("board", help="live sessions")
    bo.add_argument("--project")
    bo.add_argument("--json", action="store_true")
    bo.set_defaults(fn=cmd_board)

    se = sub.add_parser("sessions", help="recent sessions")
    se.add_argument("--project")
    se.add_argument("--since")
    se.add_argument("--limit", type=int, default=15)
    se.add_argument("--json", action="store_true")
    se.set_defaults(fn=cmd_sessions)

    c = sub.add_parser("context", help="print the hot pack a session here would get")
    c.add_argument("--project")
    c.add_argument("--cwd")
    c.add_argument("--budget", type=int, default=8000)
    c.set_defaults(fn=cmd_context)

    i = sub.add_parser("install", help="register the MCP server, hooks, skill, CLAUDE.md section and launchd agent")
    i.add_argument("--dry-run", action="store_true", help="print what would change, write nothing")
    i.add_argument("--only", help="comma list of: mcp,hooks,claude-md,skill,launchd")
    i.set_defaults(fn=cmd_install)

    u = sub.add_parser("uninstall", help="remove everything `mem install` added; keeps the store unless --purge")
    u.add_argument("--dry-run", action="store_true", help="print what would be removed, change nothing")
    u.add_argument("--purge", action="store_true", help="also delete the store (~/.claude-mem); not backed up")
    u.add_argument("--only", help="comma list of: hooks,claude-md,skill,mcp,launchd,data")
    u.set_defaults(fn=cmd_uninstall)

    d = sub.add_parser("doctor", help="check that each installed piece is present and the daemon answers")
    d.set_defaults(fn=cmd_doctor)

    args = p.parse_args(argv)
    cfg = config.load()
    try:
        return args.fn(cfg, args)
    except memory.MemError as exc:
        print(f"mem: {exc}", file=sys.stderr)
        return 2
