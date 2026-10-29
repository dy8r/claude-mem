# claude-mem

Memory and a live session board for Claude Code and Codex, running on your Mac.

- **Every chat starts knowing what earlier chats decided.** A short block at session start carries your preferences, this repo's facts and gotchas, the sessions running beside it, and where the last one left off.
- **Any chat can search every past session**, turn by turn, with keywords and local embeddings.
- **A board shows which chat holds which files**, so several chats can work on one repo, including chats that start other chats, without editing the same files.

Nothing leaves the machine. One daemon (`memd`) listens on `127.0.0.1:7077`, everything lives in one SQLite file at `~/.claude-mem/mem.db`, and the models run on the CPU.

## Install

You need macOS, [uv](https://docs.astral.sh/uv/) and the Claude Code CLI (`claude` on your PATH). `gh` is optional: with it, claude-mem tracks your PRs.

### Ask your agent to do it

```bash
git clone https://github.com/dy8r/claude-mem.git ~/code/claude-mem
```

```bash
cd ~/code/claude-mem && claude "install this"
```

Opening the folder in the Claude desktop app or in Codex and saying "install this" works too. The agent follows [INSTALL.md](INSTALL.md). It checks the prerequisites, asks which projects to index, shows you every file it will change, and installs only after you say yes. It takes about five minutes.

Keep the clone where it is. It's installed in editable mode, so `git pull` is how you update.

### Or by hand

```bash
uv tool install --editable .
mem index --list                          # projects found in your transcripts
mem index --projects sandwich,terraform   # or `mem index` for all of them
mem install --dry-run                     # every file it would change
mem install
mem doctor                                # every line should say ok
```

Then **start a new chat**: memory loads when a session starts.

### Check that it works

In the new chat, ask about something you worked on last week ("why did we make X a feature flag?"), or "what else is running right now?". The agent should search memory and cite notes as `[mem:<id>]`. On first use memd downloads two small models (about 150 MB) into `~/.claude-mem/models`; until they're in, search uses keywords only.

### What `mem install` changes

It backs up each file before writing, and `mem uninstall` removes exactly these pieces.

**Claude Code:**
- registers the `mem` MCP server (user scope);
- merges five hooks into `~/.claude/settings.json`, keeping your other hooks;
- appends a Memory section to `~/.claude/CLAUDE.md`;
- copies the skills to `~/.claude/skills/` and the `main` agent to `~/.claude/agents/`;
- loads a launchd agent that keeps `memd` running.

**Codex** (when `~/.codex` exists, or with `mem install --only codex`):
- a marked `[mcp_servers.mem]` block in `~/.codex/config.toml`;
- `~/.codex/hooks.json`, with the same `mem hook` commands;
- a marked section in `~/.codex/AGENTS.md`;
- the same skills in `~/.agents/skills/`.

Codex asks you to trust new hooks once, in its `/hooks` screen.

## Using it

Most of it needs nothing from you. The startup block arrives on its own, the `memory` skill loads on its own for "why / when / did we / what's running" questions, and the board fills itself from the transcripts.

| Skill (`/name` in Claude Code, `$name` in Codex) | What it does |
|---|---|
| `memory` | Searches before the agent asks you to re-explain anything. When you state a rule to keep, it offers to remember it. |
| `mem-save` | Saves the session you're in: what it did, what was decided, dead ends, gotchas and proposed rules, each citing its turns. |
| `mem-distill` | Saves past sessions that haven't been saved yet. |
| `mem-review` | Approve, edit or reject proposed preferences and project facts. Approved global rules are copied into `CLAUDE.md`. |
| `mem-debrief` | Records what a merged PR settled, from its description, reviews and the sessions on its branch. |
| `mem-tidy` | Judges pairs of notes that may repeat or contradict each other. |
| `mem-orchestrate` | Splits a ticket by files and runs one worker per part, using the board to keep them apart. |
| `dispatch` | Turns a chat into a front desk that routes each request to the chat that owns it. Experimental. |

Rules only become policy through `mem-review`: the agent proposes, you approve.

### Running several chats at once

In the Claude desktop app, a chat can start other chats (`start_session`) and message them (`SendMessage`). Each child gets its own context, and its own worktree if it needs one, and the parent hears back when the child finishes a turn. Use it to split off a bug you found on the way, or to fan one piece of work out over several chats. The desktop app provides the mechanics, and claude-mem adds two things they need:
- **Memory for the brief.** The parent writes each child's brief from what memory knows (your rules, past decisions, gotchas), and the child starts with the same memory block.
- **The board for file ownership.** Every chat's edits show up on `mcp__mem__board`, so a child can check before it touches a file another chat holds.

The pattern that works: one lead chat stays with you, and each child owns a named set of files. When work moves between children, the lead tells the old owner to stop and hands the files to the new one by message.

**`/dispatch`** (or `claude --agent main`) goes one step further: a chat that does no work itself, shows everything in flight, and sends each request you type to the chat that owns it, or starts a new chat for new work. Routing is still rough.

**`mem-work`** is a desktop-app plugin. It puts a work band above the prompt ("Work: 1 working · 14 idle · 3 PRs open") and adds a `/work` pane linking every chat:

```
/plugin install mem-work --marketplace dy8r/claude-mem
```

### The `mem` tools and CLI

The agent calls these on the `mem` MCP server (`mcp__mem__*`):
- `search`, `get`, `context`, `sessions`;
- `board`, `claim`, `work`, `route`, `dispatched`;
- `remember`, `supersede`, `forget`, `review`;
- `distill_input` / `save_digest`, `debrief_input` / `save_debrief`, `tidy`.

The CLI is for setup, scripts and a quick look:

```bash
mem search "why is X a feature flag"   # notes, falling back to raw turns; --layer ledger, --keywords-only
mem board                              # live sessions and the files they hold
mem status | mem sessions | mem get chunk:<id> | mem config [key [value]]
mem recall "a prompt"                  # what recall would add; --log for its decisions
mem review | mem prs --poll | mem consolidate | mem embed | mem distill --dry-run
```

## How it works

```
 Claude Code / Codex session
   │ hooks: SessionStart · UserPromptSubmit · PostToolUse · PreCompact · SessionEnd
   │ MCP:   mcp__mem__*
   ▼
 memd  127.0.0.1:7077 ──── tails ~/.claude/projects/**/*.jsonl and ~/.codex/sessions every 10 s
   │
   ▼
 ~/.claude-mem/mem.db   SQLite: turns (FTS5 + sqlite-vec), notes, board, PRs
```

- **Ingest.** A turn is one prompt plus everything up to the next one. Assistant work is split into chunks of about 3K characters, so long agentic turns stay searchable. Tool output is dropped. Tokens, emails, IPs and home paths are redacted before anything is indexed.
- **Search.** Notes are scored `0.45·bm25 + 0.45·cosine + 0.10·path`, times recency and confidence. Raw turns are scored `(0.6·bm25 + 0.4·cosine) × (0.5 + 0.5·recency)`. Vectors are `bge-small-en-v1.5` and live in the same SQLite file.
- **Recall.** On every prompt memd searches notes, and a note is added only if it passes two gates: similarity of at least 0.60, and a cross-encoder (`ms-marco-MiniLM-L-6`) judging it relevant. Recall starts in log-only mode. `mem recall --log` shows what it would have added, and `mem config recall_mode inject` turns it on.
- **Distill.** The agent you're talking to reads the session (`distill_input`) and writes notes (`save_digest`). Items that cite no real turn are dropped. A repeated item raises the existing note's confidence, and a rule you rejected is never raised again.
- **PRs.** `gh` is polled every 5 minutes for PRs your sessions linked. A merge puts a nudge in that repo's startup block until the PR is debriefed.
- **Nightly upkeep** (after 03:00, no model): releases stale board rows, folds near-copy proposals, merges near-identical notes, and queues borderline pairs for `mem-tidy`.
- **Hooks fail open.** With memd down, `mem hook` prints nothing and exits 0, and the session runs as plain Claude Code.

## Configuration

`mem config` lists every key, and `mem config <key> <value>` sets one. memd picks up the change without a restart.

| Key | Default | Meaning |
|---|---|---|
| `include_projects` / `exclude_projects` | none | Which projects are indexed (or use `mem index --projects`) |
| `recall_mode` | `log` | `off`, `log` or `inject` |
| `recall_min_similarity` / `recall_min_relevance` | 0.60 / 0.0 | Recall's two gates |
| `background_distill` | false | Distill finished sessions and debrief merged PRs with headless `claude -p` |
| `pr_poll_interval_s` / `nightly_hour` | 300 / 3 | Upkeep timing |
| `index_codex` | true | Also index `$CODEX_HOME/sessions` |

**Choosing projects.** `mem index --projects a,b` keeps only those projects. A name matches a repo name (`sandwich` matches `org/sandwich` but not `sandwich-streaming`), a full name, a glob or a path. `--exclude a,b` leaves projects out, and `--all` clears both lists. The choice is saved, and the live tail follows it. Projects you leave out are removed from the index, but their transcripts are kept. A name that matches nothing is refused, so a typo can't empty the index.

## Troubleshooting

| Symptom | Fix |
|---|---|
| No memory in a chat | Start a new chat; hooks load at session start. Then run `mem doctor`. |
| `mem doctor`: daemon doesn't answer | Run `tail -50 ~/.claude-mem/memd.log`, then restart memd with `launchctl kickstart -k gui/$(id -u)/com.claude-mem.memd`. |
| `mem: command not found` | Run `uv tool update-shell` and open a new terminal, or call `~/.local/bin/mem`. |
| `mcp: claude not on PATH` | Install the Claude Code CLI, then run `mem install` again. |
| Codex ignores the hooks | Approve them once in Codex's `/hooks` screen. |

## Uninstall

```bash
mem uninstall --dry-run
mem uninstall
uv tool uninstall claude-mem
```

`mem uninstall` removes only what `mem install` added, and backs up every file it changes. The store at `~/.claude-mem` is kept unless you add `--purge`.

## Development

```bash
uv run pytest                         # 90 tests; they sandbox ~/.claude and never touch launchd
claude plugin test plugin/mem-work    # the dashboard plugin's tests
```

`memd/` daemon (db, ingest, codex, redact, projects, search, embed, recall, pack, hooks, memory, distill, review, prs, consolidate, work, jobs, server) · `mem/` CLI and installer · `skills/` · `agents/` · `prompts/` · `plugin/mem-work/` the dashboard plugin · `tests/`

[docs/NOTES.md](docs/NOTES.md) has what each phase built, what was verified on real data, what wasn't, and where the code departs from the design doc.
