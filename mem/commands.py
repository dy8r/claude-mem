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
    found = ingest.discover(cfg.projects_dir, cfg.codex_home if cfg.index_codex else None)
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
    ing = ingest.Ingester(store, cfg.projects_dir, cfg.ticket_prefixes, sel,
                          cfg.codex_home if cfg.index_codex else None)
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


def _embedder(cfg):
    from memd import embed
    return embed.Embedder(cfg.home / "models")


def cmd_search(cfg, args) -> int:
    store = _store(cfg)
    pid = memory.resolve_project_arg(store, args.project)
    conn = store.conn()
    qvec = None if args.keywords_only else _embedder(cfg).query(args.query)
    if args.layer == "ledger":
        rows = search.search_ledger(conn, args.query, pid, args.since, args.until, args.limit,
                                    roles=["user"] if args.prompts_only else None, qvec=qvec)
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
    notes = search.search_notes(conn, args.query, pid, kinds, args.since, args.until, None, args.history, args.limit,
                                qvec=qvec)
    if args.json:
        _out({"notes": notes, "summary": search.summary(notes, "notes", "created_at")})
        return 0
    for n in notes:
        sim = f"  sim {n['similarity']:.2f}" if n.get("similarity") is not None else ""
        print(f"{n['created_at'][:10]}  {n['kind']:<12} {n['cite']}  {n['title']}{sim}")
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
    jobs = conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
    print("jobs        " + (", ".join(f"{r['n']} {r['status']}" for r in jobs) or "none yet")
          + " · distill: in-app (/mem-save, /mem-distill)"
          + (f" + background claude -p ({cfg.distill_model})" if cfg.background_distill else ""))
    print(f"board       {len(memory.board(store))} live sessions")
    from memd import embed
    cov = embed.coverage(store)
    if cov.get("available"):
        print(f"vectors     {cov['notes']}/{cov['notes_total']} notes, {cov['chunks']}/{cov['chunks_total']} chunks "
              f"· recall: {cfg.recall_mode} (similarity >= {cfg.recall_min_similarity}, "
              f"relevance >= {cfg.recall_min_relevance})")
    else:
        print("vectors     unavailable (sqlite-vec did not load); search is keywords + recency")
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
    if args.kind == "policy" and scope == "global":
        from memd import review
        mirrored = review.mirror_policies(store)
        if mirrored:
            res["mirrored_to"] = mirrored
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


def _session_id(store: Store, prefix: str) -> str:
    rows = store.conn().execute("SELECT id FROM sessions WHERE id LIKE ? LIMIT 2", (prefix + "%",)).fetchall()
    if len(rows) != 1:
        raise memory.MemError(f"{'no' if not rows else 'more than one'} session matches {prefix!r}")
    return rows[0]["id"]


def cmd_distill(cfg, args) -> int:
    """Distill sessions now, in this process (memd does the same in the background at SessionEnd)."""
    from memd import distill

    store = _store(cfg)
    if args.session:
        targets = [_session_id(store, args.session)]
    else:
        sql = """SELECT s.id FROM sessions s WHERE s.parent_session_id IS NULL AND s.started_at >= ?
                 AND (s.digested_turn IS NULL OR s.digested_turn < (SELECT MAX(turn_index) FROM chunks c WHERE c.session_id = s.id))"""
        params: list = [args.since or "0000"]
        if args.project:
            sql += " AND s.project_id = ?"
            params.append(memory.resolve_project_arg(store, args.project))
        sql += " ORDER BY s.started_at"
        targets = [r["id"] for r in store.conn().execute(sql, params)]
        if args.limit:
            targets = targets[-args.limit:]
    plan = []
    for sid in targets:
        since = None if args.force else store.conn().execute(
            "SELECT digested_turn FROM sessions WHERE id = ?", (sid,)).fetchone()["digested_turn"]
        _, info = distill.session_input(store, sid, since)
        eligible = info["turns"] and (args.force or info["user_turns"] >= cfg.distill_min_user_turns)
        plan.append((sid, info, eligible))
    worth = [p for p in plan if p[2]]
    tokens = sum(p[1]["chars"] for p in worth) // 4
    print(f"{len(worth)} session(s) to distill with {cfg.distill_model}, about {tokens:,} input tokens "
          f"({len(plan) - len(worth)} too short or already done)")
    if args.dry_run:
        for sid, info, ok in plan:
            title = store.conn().execute("SELECT title FROM sessions WHERE id = ?", (sid,)).fetchone()["title"]
            print(f"  {'run ' if ok else 'skip'} {sid[:8]}  {info['user_turns']:>3} prompts  "
                  f"{info['chars'] // 4:>7,} tokens  {title or ''}")
        return 0
    total, failures = 0.0, 0
    for sid, _info, _ok in worth:
        try:
            res = distill.digest_session(store, cfg, sid, force=args.force)
        except distill.DistillError as exc:
            failures += 1
            print(f"  {sid[:8]} failed: {exc}", file=sys.stderr)
            if "authenticate" in str(exc).lower():
                print("  the claude CLI is not logged in: run `claude` and /login, then retry", file=sys.stderr)
                return 1
            continue
        total += res.get("cost_usd") or 0.0
        print(f"  {sid[:8]}  " + ", ".join(f"{k} {v}" for k, v in res.items()
                                             if k in ("digest", "decision", "attempt", "gotcha", "proposal", "restated", "dropped", "skipped") and v))
    print(f"done: {len(worth) - failures} distilled, {failures} failed, ${total:.2f}")
    from memd import review
    waiting = len(review.pending(store))
    if waiting:
        print(f"{waiting} proposal(s) wait for you: mem review")
    return 1 if failures else 0


def cmd_review(cfg, args) -> int:
    from memd import review

    store = _store(cfg)
    if args.id:
        res = review.decide(store, args.id, args.decision or "approve", args.title, args.body)
        _out(res)
        return 0
    items = review.pending(store)
    if args.json:
        _out(items)
        return 0
    if not items:
        print("No memory proposals waiting.")
        return 0
    print(review.as_table(items))
    if args.list or not sys.stdin.isatty():
        return 0
    print()
    for i, it in enumerate(items, 1):
        while True:
            ans = input(f"[{i}] {it['title']}\n    (a)pprove, (e)dit, (r)eject, (s)kip, (q)uit? ").strip().lower()
            if ans in ("a", "approve"):
                print("    " + review.decide(store, it["id"], "approve")["summary"])
            elif ans in ("e", "edit"):
                title = input(f"    title [{it['title']}]: ").strip() or None
                body = input("    body (enter keeps it): ").strip() or None
                print("    " + review.decide(store, it["id"], "edit", title, body)["summary"])
            elif ans in ("r", "reject"):
                print("    " + review.decide(store, it["id"], "reject")["summary"])
            elif ans in ("q", "quit"):
                return 0
            elif ans not in ("s", "skip", ""):
                continue
            break
    return 0


def cmd_jobs(cfg, args) -> int:
    from memd import jobs

    rows = jobs.recent(_store(cfg), args.limit)
    if args.json:
        _out(rows)
        return 0
    for r in rows:
        detail = r["error"] or ""
        if r["result"]:
            res = json.loads(r["result"])
            detail = res.get("skipped") or ", ".join(
                f"{k} {v}" for k, v in res.items() if k in ("digest", "decision", "attempt", "gotcha", "proposal", "cost_usd") and v)
        print(f"{(r['created_at'] or '')[:16].replace('T', ' ')}  {r['kind']:<7} {r['status']:<8} "
              f"{(r['target'] or '')[:8]}  {(r['session_title'] or '')[:40]:<40}  {detail[:90]}")
    return 0


def cmd_forget(cfg, args) -> int:
    _out(memory.forget(_store(cfg), args.id, args.reason, typed_by_user=True))
    return 0


def cmd_embed(cfg, args) -> int:
    """Fill in vectors now (memd does this in the background, a batch at a time)."""
    from memd import embed
    store, emb = _store(cfg), _embedder(cfg)
    t0, total = time.time(), {"notes": 0, "chunks": 0}
    while True:
        done = embed.embed_pending(store, emb, chunk_batch=256)
        if not done.get("available"):
            print("embeddings unavailable: sqlite-vec or the model did not load", file=sys.stderr)
            return 1
        total["notes"] += done["notes"]
        total["chunks"] += done["chunks"]
        if not done["notes"] and not done["chunks"]:
            break
        cov = embed.coverage(store)
        print(f"  {cov['chunks']}/{cov['chunks_total']} chunks, {cov['notes']}/{cov['notes_total']} notes", file=sys.stderr)
    print(f"embedded {total['notes']} notes and {total['chunks']} chunks in {time.time() - t0:.1f}s")
    return 0


def cmd_recall(cfg, args) -> int:
    """What proactive recall would add for a prompt, or the log of what it decided."""
    from memd import projects, recall
    store = _store(cfg)
    if args.log:
        rows = store.conn().execute(
            "SELECT ts, mode, injected, prompt, note_ids, similarities FROM recall_log ORDER BY id DESC LIMIT ?",
            (args.limit,)).fetchall()
        for r in rows:
            sims = ", ".join(f"{x[0]:.2f}/{x[1]:+.1f}" if isinstance(x, list) else f"{x:.2f}"
                             for x in json.loads(r["similarities"]) if x is not None)
            print(f"{r['ts'][:16].replace('T', ' ')}  {r['mode']:<6} {'injected' if r['injected'] else 'silent  '}  "
                  f"[{sims}]  {' '.join(r['prompt'].split())[:80]}")
        return 0
    if not args.prompt:
        print("mem recall: give a prompt, or --log", file=sys.stderr)
        return 2
    pid = memory.resolve_project_arg(store, args.project) if args.project else projects.resolve(os.getcwd()).id
    threshold = args.min_similarity if args.min_similarity is not None else cfg.recall_min_similarity
    notes = recall.candidates(store, _embedder(cfg), args.prompt, pid, None, threshold, cfg.recall_min_relevance)
    if not notes:
        print("(silent: nothing similar and relevant enough)")
        return 0
    print(recall.render(notes))
    for n in notes:
        print(f"  {n['cite']} similarity {n.get('similarity')}, relevance {n.get('relevance')}")
    return 0


def cmd_config(cfg, args) -> int:
    """Show settings, or set one in ~/.claude-mem/config.toml (memd picks changes up without a restart)."""
    import dataclasses
    fields = {f.name: f for f in dataclasses.fields(cfg) if f.name in config.KEYS}
    if not args.key:
        for name in config.KEYS:
            print(f"{name} = {getattr(cfg, name)!r}")
        return 0
    if args.key not in fields:
        print(f"mem config: unknown key {args.key!r}; one of {', '.join(config.KEYS)}", file=sys.stderr)
        return 2
    if args.value is None:
        print(repr(getattr(cfg, args.key)))
        return 0
    current = getattr(cfg, args.key)
    raw = args.value
    if isinstance(current, bool):
        value = raw.lower() in ("1", "true", "yes", "on")
    elif isinstance(current, int):
        value = int(raw)
    elif isinstance(current, float):
        value = float(raw)
    elif isinstance(current, list):
        value = [v.strip() for v in raw.split(",") if v.strip()]
    else:
        value = raw
    if args.key == "recall_mode" and value not in ("off", "log", "inject"):
        print("mem config: recall_mode is off, log or inject", file=sys.stderr)
        return 2
    config.save(cfg, **{args.key: value})
    print(f"{args.key} = {value!r}")
    return 0


def cmd_prs(cfg, args) -> int:
    """PRs memd watches for merges, and which merged ones still want a debrief."""
    from memd import prs
    store = _store(cfg)
    if args.poll:
        res = prs.poll(store, min_age_s=0)
        print(f"checked {res['checked']}, {res['merged']} merged, {res['closed']} closed, {res['failed']} unreadable")
    rows = store.conn().execute("SELECT * FROM prs ORDER BY COALESCE(merged_at, first_seen) DESC LIMIT ?",
                                (args.limit,)).fetchall()
    for r in rows:
        debrief = "debriefed" if r["debriefed_at"] else ("debrief pending" if r["state"] == "MERGED" else "")
        print(f"{r['state'] or '?':<8} {(r['merged_at'] or '')[:10]:<10} {r['repo']}#{r['number']:<6} "
              f"{(r['title'] or '')[:60]:<60} {debrief}")
    return 0


def cmd_consolidate(cfg, args) -> int:
    """Run the nightly consolidation now."""
    from memd import consolidate
    store = _store(cfg)
    res = consolidate.nightly(store)
    print(", ".join(f"{k.replace('_', ' ')} {v}" for k, v in res.items()))
    left = consolidate.pending(store)
    if left:
        print(f"{len(left)} pair(s) wait for a judgement: /mem-tidy in a session")
    return 0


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
    s.add_argument("--keywords-only", action="store_true", help="skip semantic (vector) matching")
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

    di = sub.add_parser("distill", help="turn sessions into notes now (memd does this at SessionEnd)")
    di.add_argument("session", nargs="?", help="a session id or its first characters")
    di.add_argument("--since", help="every undistilled session started on or after this date (YYYY-MM-DD)")
    di.add_argument("--project")
    di.add_argument("--limit", type=int, help="at most this many, newest first")
    di.add_argument("--force", action="store_true", help="redo the whole session, even if short or done")
    di.add_argument("--dry-run", action="store_true", help="list what would run and its size; no model calls")
    di.set_defaults(fn=cmd_distill)

    rv = sub.add_parser("review", help="approve, edit or reject proposed memory (interactive)")
    rv.add_argument("id", nargs="?", help="decide one proposal non-interactively")
    rv.add_argument("decision", nargs="?", choices=["approve", "edit", "reject"])
    rv.add_argument("--title")
    rv.add_argument("--body")
    rv.add_argument("--list", action="store_true")
    rv.add_argument("--json", action="store_true")
    rv.set_defaults(fn=cmd_review)

    jb = sub.add_parser("jobs", help="recent background jobs (digests)")
    jb.add_argument("--limit", type=int, default=20)
    jb.add_argument("--json", action="store_true")
    jb.set_defaults(fn=cmd_jobs)

    fg = sub.add_parser("forget", help="tombstone a note so it is never surfaced again")
    fg.add_argument("id")
    fg.add_argument("--reason", required=True)
    fg.set_defaults(fn=cmd_forget)

    cf = sub.add_parser("config", help="show settings, or set one: mem config recall_mode inject")
    cf.add_argument("key", nargs="?")
    cf.add_argument("value", nargs="?")
    cf.set_defaults(fn=cmd_config)

    pr = sub.add_parser("prs", help="PRs watched for merges; --poll checks GitHub now")
    pr.add_argument("--poll", action="store_true")
    pr.add_argument("--limit", type=int, default=25)
    pr.set_defaults(fn=cmd_prs)

    co = sub.add_parser("consolidate", help="run the nightly consolidation now")
    co.set_defaults(fn=cmd_consolidate)

    em = sub.add_parser("embed", help="compute missing vectors now (memd also does it in the background)")
    em.set_defaults(fn=cmd_embed)

    rc = sub.add_parser("recall", help="what proactive recall would add for a prompt; --log for its decisions")
    rc.add_argument("prompt", nargs="?")
    rc.add_argument("--project")
    rc.add_argument("--min-similarity", type=float)
    rc.add_argument("--log", action="store_true")
    rc.add_argument("--limit", type=int, default=20)
    rc.set_defaults(fn=cmd_recall)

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
