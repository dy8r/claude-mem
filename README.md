# claude-mem

A local memory layer for Claude Code, built from the [design doc](https://claude.ai/artifact/HpGzLC66mTrTKJtEtraD3t). `memd` owns one SQLite store (`~/.claude-mem/mem.db`) and serves Claude Code hooks at `/hook/<event>` and an MCP server at `/mcp`, both on `127.0.0.1:7077`. `mem` is the CLI in front of it.

## Status

| Phase | State |
|---|---|
| 0 · backfill and search | Done. 318 transcripts index in about 9 s; ledger search returns the right turn in about 0.1 s. |
| 1 · daemon, MCP, hot pack | Done. `context`, `search`, `get` plus `remember`, `board`, `claim`, `sessions`. The pack is built at SessionStart in about 60 ms. |
| 2 · live ingestion and board | Mostly done. The tail polls every 10 s. Board hooks (prompt heartbeat, file tracking, session end) and the `memory` skill are in. SubagentStop and PreCompact are stubs and not installed. |
| 3 · digest and review | Done. Sessions save themselves in the app (`/mem-save`, `/mem-distill`). Rules you state become proposals for `/mem-review`, and approved global ones are mirrored into `~/.claude/CLAUDE.md`. A background `claude -p` path is optional. |
| 4 · debrief and consolidation | Not started. |
| 5 · embeddings and recall | Not started. The vector term is zero and `UserPromptSubmit` is async. |
| 6 · orchestrator | Not started. |

## Install

```bash
uv tool install --editable .
mem index --list                      # the projects found in your transcripts
mem index --projects sandwich,terraform   # or just `mem index` for every project
mem install --dry-run
mem install
mem doctor
```

`mem install` registers the MCP server (user scope) and merges four hooks into `~/.claude/settings.json`, keeping your other hooks. It also appends the Memory section to `~/.claude/CLAUDE.md`, copies `skills/memory` and loads a launchd agent that keeps `memd` running. It backs up every file before it writes. `--only hooks,skill` limits it to the parts you name.

## Saving sessions to memory

Raw transcripts are searchable as soon as they're indexed. Turning a session into notes (a digest, decisions, failed attempts, gotchas, and proposed rules) is done by Claude Code itself, in the app, through the `mem` tools. No API key or extra login is needed.

- **The session you're in:** say "save this to memory", or run `/mem-save`. The session reads the rules and a numbered index of its own prompts (`distill_input`), then writes what it kept (`save_digest`). Every note cites the turns it came from.
- **Past sessions:** run `/mem-distill`, optionally with a project, a date or a count. It finds sessions not yet saved and hands batches to subagents, so the transcripts stay out of your conversation.
- **Review:** `/mem-review`, or `mem review` in a terminal. Preferences and project facts change only when you approve them. Approved global preferences go under "Memory (managed)" in `~/.claude/CLAUDE.md`, backed up first. A rejected rule is never proposed again.

**Optional, off by default:** `background_distill = true` in `~/.claude-mem/config.toml` makes memd distill every finished session on its own, with one headless `claude -p` call. That needs the `claude` CLI logged in. `mem distill --dry-run` shows what it would run and how many tokens.

## Choosing projects

`mem index` indexes every transcript on disk. To limit it:

- `--projects a,b` keeps only those projects. A name matches a repo name (`sandwich` matches `org/sandwich` but not `sandwich-streaming`), a full name, a glob (`org/*`) or a path (`~/Documents/fr`).
- `--exclude a,b` leaves those projects out.
- `--all` clears both lists.

The choice is saved to `~/.claude-mem/config.toml`, and the daemon's live tail picks it up within one 10 s pass without a restart. Projects you leave out are removed from the store. Their transcripts and any notes are kept, so `--all` brings them back. Sessions in those projects still get your global preferences at startup but aren't recorded. `--dry-run` shows the table and what would be removed, and a name that matches no project is refused, so a typo can't empty the index. A session that moved between projects belongs to the one it ended in.

## Uninstall

```bash
mem uninstall --dry-run
mem uninstall
uv tool uninstall claude-mem
```

`mem uninstall` reverses `mem install` and touches nothing else, working in this order:

1. Removes the mem hook handlers from `settings.json`.
2. Cuts the marked section out of `CLAUDE.md`, deleting the file if that section was all it held.
3. Deletes `skills/memory`.
4. Removes the `mem` MCP server, but only if it points at memd.
5. Stops memd and deletes its launchd plist.

It backs up every file it changes beside the original (`*.bak-<timestamp>`). The store in `~/.claude-mem` is kept unless you add `--purge`, and a purge is not backed up. Running it a second time changes nothing.

## Use

```bash
mem search "why is X a feature flag" --layer ledger   # raw past turns
mem search "rebase" --history                          # distilled notes, including superseded ones
mem remember --kind policy --title "Rebase, never merge" --body "..."   # seed a preference (active at once)
mem context                                            # the pack a session here would get
mem status | mem board | mem sessions | mem get chunk:<id>
```

`MEM_HOME`, `MEM_PROJECTS_DIR`, `MEM_PORT` and `MEM_CLAUDE_DIR` redirect every path, so tests and experiments never touch the real store or `~/.claude`.

## Where this departs from the doc

- **Long turns are split.** An agentic turn becomes one assistant chunk per ~3K characters, all with the same `turn_index`. One chunk per turn truncated hours-long sessions and diluted BM25.
- **The default search falls back to the ledger.** Until Phase 3 distils notes, a notes-only search would always be empty. When no note matches, `search` returns transcript excerpts in the same call.
- **The pack carries the session id.** MCP calls do not identify the calling session, so `remember` (provenance) and `claim` take `session_id`. The pack's first line provides it.
- **Moved sessions.** A session that moved between worktrees leaves a copy of its transcript in each project dir. The largest copy, which contains the others, is the one indexed.
- **Redaction.** This repo does not have the Workflow Market leak-scan regex set, so `memd/redact.py` uses a local equivalent. Ticket keys are redacted unless their prefix appears in one of your branch names (`ABC` from `ABC-123/fix-login`) or in `ticket_prefixes` in `~/.claude-mem/config.toml`.
- **Schema additions.** `sessions` gains `title`, `pr`, `file_size` and `last_line`, and a `meta` table holds learned settings. The `vec0` tables arrive in Phase 5.
- **Writers.** `mem backfill` and `mem remember` write directly, because they are you at the keyboard. WAL keeps that safe alongside the daemon, and sessions still write only through MCP.
- **MCP SDK.** It uses `mcp` 2.x, where `FastMCP` is now `MCPServer`.

## Layout

`memd/` daemon (db, ingest, redact, projects, search, pack, hooks, memory, server) · `mem/` CLI and installer · `skills/` · `tests/`
