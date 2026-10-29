# claude-mem

A local memory layer for coding agents (Claude Code and OpenAI Codex), built from the [design doc](https://claude.ai/artifact/HpGzLC66mTrTKJtEtraD3t). You use it from the chat with your agent: a short memory block arrives when each session starts, skills save and review what matters, and tools search everything that came before. Nothing leaves the machine.

`memd` is one local daemon on `127.0.0.1:7077`. It owns the SQLite store at `~/.claude-mem/mem.db` and serves agent hooks at `/hook/<event>` and an MCP server at `/mcp`. `mem` is the CLI for setup and scripts.

## Status

All seven phases of the doc are built, plus a dispatcher and a work dashboard. There are 90 tests, plus 2 for the plugin.

| Phase | What works | Verified on real data |
|---|---|---|
| 0 · backfill and search | Indexes every transcript into turn chunks with FTS5, redacts at ingest, and searches raw past turns. | 318 transcripts in 9 s. Three real "why did we…" questions each found the right turn. |
| 1 · daemon, MCP, startup block | `memd` under launchd, the `mem` MCP server, and the memory block at SessionStart (preferences, project facts and gotchas, sibling sessions, the last session's digest). | The SessionStart hook takes about 60 ms. A session degrades to plain behaviour when memd is down. |
| 2 · live tail and board | Transcript tail every 10 s, and a live board showing worktree, branch, ticket, PR, task and the files being edited. PreCompact leaves a checkpoint, and a compacted session is pointed back at its own record. | Your two live sandwich sessions appeared on the board with their files. |
| 3 · distill and review | Sessions distill themselves in the chat (`mem-save`, `mem-distill`). Rules you state become proposals for `mem-review`. Approved global ones are mirrored into `CLAUDE.md` and `AGENTS.md`. | 26 real sessions were distilled in the app, giving 158 notes and 19 waiting proposals. |
| 4 · debriefs and consolidation | `gh` polling for merged PRs, `mem-debrief`, a nightly consolidation pass, and `mem-tidy` for judging pairs of notes. | 28 PRs polled. One real PR (#4214) was debriefed in the app, and 5 real duplicate pairs were queued. |
| 5 · embeddings and recall | Local `bge-small-en-v1.5` vectors with hybrid search, and recall on each prompt gated by a cross-encoder. | Recall made 9/10 true matches with 0/22 false fires on real prompts. The prompt hook takes about 150 ms. |
| 6 · orchestrator | The `main` agent and the `mem-orchestrate` skill. Workers register themselves on the board with `claim`. | Unit-tested only (see below). |

## Install

```bash
uv tool install --editable .
mem index --list                          # projects found in your transcripts (Claude Code and Codex)
mem index --projects sandwich,terraform   # or `mem index` for every project
mem install --dry-run
mem install                               # Claude Code; also Codex when ~/.codex exists
mem doctor
```

**Claude Code:** `mem install` sets up everything below and backs up each file before writing:
- registers the MCP server (user scope)
- merges five hooks into `~/.claude/settings.json`, keeping your other hooks
- appends a Memory section to `~/.claude/CLAUDE.md`
- copies the skills to `~/.claude/skills/` and the `main` agent to `~/.claude/agents/`
- loads a launchd agent that keeps `memd` running

**Codex:** run `mem install --only codex`, or let it happen automatically when `~/.codex` exists. It writes:
- a marked `[mcp_servers.mem]` block in `~/.codex/config.toml`
- `~/.codex/hooks.json`, with the same `mem hook` commands
- a marked section in `~/.codex/AGENTS.md`
- the same skills in `~/.agents/skills/`. The explicit-only ones include `agents/openai.yaml` with `allow_implicit_invocation: false`.

Codex asks you to trust new hooks once, in its `/hooks` screen. Codex sessions (`~/.codex/sessions/**/rollout-*.jsonl`) are indexed alongside Claude Code's.

## Use it from the chat

| Skill (`/name` in Claude Code, `$name` in Codex) | What it does |
|---|---|
| `memory` | Loads on its own for "why / when / did we / what's running" questions, and when you state a rule to keep. |
| `mem-save` | Saves the session you're in: its digest, decisions, dead ends, gotchas and proposed rules, each citing its turns. |
| `mem-distill` | Saves past sessions that aren't saved yet, in batches handed to subagents. |
| `mem-review` | Approve, edit or reject proposed preferences and project facts. Proposals that look like duplicates are shown together. |
| `mem-debrief` | Records what a merged PR settled, from its description, reviews and the notes of the sessions on its branch. |
| `mem-tidy` | Judges note pairs that may repeat or contradict each other: same, newer or different. |
| `mem-orchestrate` / `claude --agent main` | Splits a ticket by files, runs one worker per worktree, and keeps workers out of each other's files using the board. |

**Tools** on the `mem` server (`mcp__mem__*`):
- `search` (notes, or `layer: "ledger"` for raw turns; `session_id` narrows to one session)
- `get`, `context`, `sessions`, `board`, `claim`
- `remember`, `supersede`, `forget`, `review`
- `distill_input` / `save_digest`, `debrief_input` / `save_debrief`, `tidy`

Policy and project facts only ever change through `review`.

**CLI:** for setup, scripts and a quick look.

```bash
mem search "why is X a feature flag"      # notes, falling back to raw turns; add --layer ledger, --keywords-only
mem recall "a prompt"                     # what recall would add; mem recall --log for its decisions
mem review | mem prs --poll | mem consolidate | mem embed | mem distill --dry-run
mem status | mem board | mem sessions | mem get chunk:<id> | mem config [key [value]]
```

## The dispatcher and the work dashboard

Run **`/dispatch`** (or `claude --agent main`) in a fresh chat to make it the front desk:
1. It shows every work item in flight as a table, with links to each chat.
2. Each request you type goes to the chat that owns it (`route`, then `SendMessage`), or starts a new chat in its own worktree for new work (`start_session`). New chats are briefed with what memory knows.
3. It confirms each in one line with a link, so the dispatcher's own context stays small.

You never have to say "this is about ticket X".

How a request is matched:
- **A ticket key or PR number decides outright.** Naming one that no open item has means new work.
- **Otherwise similarity ranks the candidates** (on 14 real requests it put the right chat first every time), and a cross-encoder confirms a clear match.
- **Close calls go to the dispatcher,** which asks you only when two chats genuinely fit.

Each delivery is logged, so follow-ups find the same chat. Work items come from memd's sessions, the board and PR polling. Where Claude's desktop app is present, its chat records add each chat's ID, deep link and archived state. In Codex, which can't message other chats, the dispatcher names the chat and the command to open it.

The **`mem-work`** Claude Code plugin adds the dashboard to every chat:
- a band above the prompt: "Work: 1 working · 14 idle · 3 PRs open";
- `/work`, a pane grouped by status with each item's ticket, PR, age and where it stands; its title button switches to that chat.

```
/plugin install mem-work --marketplace dy8r/claude-mem
```

## How it works

- **Ingest.**
  - One turn means one prompt plus everything until the next. Assistant work is split into ~3K-character chunks so long agentic turns stay searchable.
  - Tool output is dropped. Tokens, emails, IPs and home paths are redacted before indexing.
  - Offsets make the tail incremental. A session that moved between worktrees is indexed once, under the project it ended in.
- **Search.**
  - Notes score `0.45·bm25 + 0.45·cosine + 0.10·path × recency × confidence`.
  - The ledger scores `(0.6·bm25 + 0.4·cosine) × recency`.
  - Candidates come from both keywords and nearest neighbours. Vectors live in the same SQLite file (sqlite-vec).
- **Recall** on every prompt searches notes only and passes two gates:
  - vector similarity of at least 0.60, which conversational prompts rarely pass;
  - a cross-encoder (ms-marco-MiniLM-L-6) that must judge the note relevant.

  It never repeats a note already in the startup block or already offered in the session. It starts in log-only mode, as the doc asks: `mem recall --log` shows what it would have added, and `mem config recall_mode inject` turns it on.
- **Distill** happens in the chat. The agent you're talking to reads the rules and the session (`distill_input`, in parts for long sessions) and writes notes (`save_digest`).
  - Items that cite no real turn are dropped.
  - A repeated item raises the confidence of the existing note.
  - A rule you rejected is never raised again.
  - A newer digest replaces the older one for the same session.
- **PRs.** `gh` is polled every 5 minutes for PRs your sessions linked. A merge puts a nudge in that repo's startup block until it's debriefed.
- **Consolidation** runs nightly after 03:00 with no model:
  - releases stale board rows;
  - folds near-copy proposals (similarity 0.88 or higher);
  - merges near-identical episode notes (0.95 or higher; never preferences or project facts);
  - queues 0.82–0.95 pairs for `mem-tidy`.
- **Optional background mode.** `mem config background_distill true` makes memd distill each finished session and debrief each merged PR on its own, with headless `claude -p`. It needs the `claude` CLI logged in.

## Configuration

`mem config` lists every key, and `mem config <key> <value>` sets one. memd picks the change up without a restart.

| Key | Default | Meaning |
|---|---|---|
| `include_projects` / `exclude_projects` | none | Which projects are indexed (or use `mem index --projects`) |
| `recall_mode` | `log` | `off`, `log` or `inject` |
| `recall_min_similarity` / `recall_min_relevance` | 0.60 / 0.0 | Recall's two gates |
| `background_distill` | false | Headless `claude -p` digests and debriefs |
| `pr_poll_interval_s` / `nightly_hour` | 300 / 3 | Upkeep timing |
| `index_codex` | true | Also index `$CODEX_HOME/sessions` |

## Choosing projects

`mem index --projects a,b` keeps only those projects. A name matches a repo name (`sandwich` matches `org/sandwich` but not `sandwich-streaming`), a full name, a glob or a path. `--exclude a,b` leaves projects out, and `--all` clears both lists.

The choice is saved, and the live tail follows it. Projects you leave out are removed from the index, but their transcripts and notes are kept. A name that matches nothing is refused, so a typo can't empty the index. Sessions in left-out projects still get your global preferences.

## Uninstall

```bash
mem uninstall --dry-run
mem uninstall
uv tool uninstall claude-mem
```

`mem uninstall` removes exactly what was installed, and only that, in this order:
1. the hooks
2. the Codex pieces
3. the marked sections of `CLAUDE.md` and `AGENTS.md`
4. the skills and the agent
5. the MCP server (only if it points at memd)
6. the launchd agent

It backs up every file it changes. The store is kept unless you add `--purge`.

## Not verified yet

- **Codex against a real install.** Codex isn't installed on the development machine. The parser, config, hooks and skills follow `codex-rs` v0.165's source and are tested on synthetic rollouts and a sandboxed `CODEX_HOME`. Install Codex, run one session, and check `mem index --list` and `mem doctor`.
- **The orchestrator on a real ticket.** Board registration through `claim` and the worker protocol are tested. A full run with two workers in two worktrees isn't.
- **Background `claude -p` mode.** It's tested with a stand-in model only, because the `claude` CLI login on the development machine had expired. The in-app path needs no CLI.

## Where this departs from the doc

- **Distillation happens in the chat by default.** The doc runs headless `claude -p`. Here the agent you talk to does the work through the tools, so no API key or CLI login is needed. The headless path is optional.
- **Recall needs a cross-encoder to agree.** No similarity threshold separated real prompts well on this model (bge-small scores related text about 0.6 and unrelated text about 0.5).
- **memd runs at standard priority and lowers only its background threads.** launchd's `Background` process type put recall on the efficiency cores, making it about 10× slower.
- **Long turns are split, and long sessions are paged** to fit tool-result limits.
- **The default search falls back to raw turns** when no note matches.
- **The startup block carries the session id**, because MCP calls don't identify their session.
- **Redaction is a local equivalent of the Workflow Market leak-scan list.** Ticket keys survive only for prefixes seen in your branch names.
- **The schema has extra tables:** `prs`, `consolidation`, `recall_log`, `meta`, and vector state tables.
- **It uses `mcp` 2.x,** where `FastMCP` is now `MCPServer`.

## Layout

`memd/` daemon (db, ingest, codex, redact, projects, search, embed, recall, pack, hooks, memory, distill, review, prs, consolidate, work, jobs, server) · `mem/` CLI and installer · `skills/` · `agents/` · `prompts/` · `plugin/mem-work/` (the dashboard plugin) · `tests/`
