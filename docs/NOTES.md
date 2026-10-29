# Build notes

How claude-mem got here: what each phase of the [design doc](https://claude.ai/artifact/HpGzLC66mTrTKJtEtraD3t) built, what was checked on real data, what wasn't, and where the code departs from the doc. The [README](../README.md) is the user guide.

## Status

All seven phases of the doc are built, plus a dispatcher and a work dashboard. There are 90 tests, plus 2 for the plugin.

| Phase | What works | Verified on real data |
|---|---|---|
| 0 · backfill and search | Indexes every transcript into turn chunks with FTS5, redacts at ingest, and searches raw past turns. | 318 transcripts in 9 s. Three real "why did we…" questions each found the right turn. |
| 1 · daemon, MCP, startup block | `memd` under launchd, the `mem` MCP server, and the memory block at SessionStart (preferences, project facts and gotchas, sibling sessions, the last session's digest). | The SessionStart hook takes about 60 ms. A session degrades to plain behaviour when memd is down. |
| 2 · live tail and board | Transcript tail every 10 s, and a live board showing worktree, branch, ticket, PR, task and the files being edited. PreCompact leaves a checkpoint, and a compacted session is pointed back at its own record. | Two live sessions appeared on the board with their files. |
| 3 · distill and review | Sessions distill themselves in the chat (`mem-save`, `mem-distill`). Rules you state become proposals for `mem-review`. Approved global ones are mirrored into `CLAUDE.md` and `AGENTS.md`. | 26 real sessions were distilled in the app, giving 158 notes and 19 waiting proposals. |
| 4 · debriefs and consolidation | `gh` polling for merged PRs, `mem-debrief`, a nightly consolidation pass, and `mem-tidy` for judging pairs of notes. | 28 PRs polled. One real PR was debriefed in the app, and 5 real duplicate pairs were queued. |
| 5 · embeddings and recall | Local `bge-small-en-v1.5` vectors with hybrid search, and recall on each prompt gated by a cross-encoder. | Recall made 9/10 true matches with 0/22 false fires on real prompts. The prompt hook takes about 150 ms. |
| 6 · orchestrator | The `main` agent and the `mem-orchestrate` skill. Workers register themselves on the board with `claim`. | Unit-tested only (see below). |
| dispatcher | `/dispatch`, `mcp__mem__work`, `mcp__mem__route` and the `mem-work` plugin. | On 14 real requests, routing put the right chat first every time. Still rough in daily use. |

## Not verified yet

- **Codex against a real install.** Codex wasn't installed on the development machine. The parser, config, hooks and skills follow `codex-rs` v0.165's source and are tested on synthetic rollouts and a sandboxed `CODEX_HOME`. To check: install Codex, run one session, then run `mem index --list` and `mem doctor`.
- **The orchestrator on a real ticket.** Board registration through `claim` and the worker protocol are tested. A full run with two workers in two worktrees isn't.
- **Background `claude -p` mode.** It's tested with a stand-in model only. The in-app path needs no CLI.
- **Linux.** Everything but the launchd agent should work; nobody has run `memd` under systemd yet.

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
