---
name: mem-orchestrate
description: Use when acting as the main (orchestrator) session — splitting a ticket into independent parts, handing each to a worker in its own git worktree, and steering the workers — or when the user asks to run several sessions on one ticket. Uses the mem board so workers never collide.
---

# Orchestrate workers on one ticket

You route work; workers write code. You hold the memory block and the board, not the code.

1. **Look before you split.** Call `mcp__mem__board` (who is running, on which branch, holding which files), `mcp__mem__search` with the ticket key and its topic (past decisions, failed attempts, gotchas), and `mcp__mem__sessions` for the repo. Mention anything that changes the plan.
2. **Split into parts that touch different files.** For each part write: goal, the files it owns, the files it must not touch, and when it is done. If two parts must edit the same file, make them one part. Show the user the split and get a yes before starting anything.
3. **Start one worker per part, each in its own git worktree on its own branch** (`<TICKET>/<slug>`):
   - Claude Code: the Agent tool with `isolation: "worktree"`, in the background; or a new session in that worktree.
   - Codex: a subagent, or `codex` started inside the worktree.

   Give each worker this brief, filled in: its part and owned files; the sibling parts and who owns which files; and these rules —
   "First call `mcp__mem__claim` with session_id `worker-<ticket>-<part>` (or your own session id if you have one), a one-line task, your worktree path, branch and ticket. Before editing a file you do not own, call `mcp__mem__board`; if another worker holds it, stop and report instead. When done, save your work with the mem-save skill and name the sibling parts in your digest. Report: branch, what changed, tests run, anything left."
4. **While they run,** check `mcp__mem__board` for progress and for two workers touching the same file; steer with the messaging the platform offers (SendMessage in Claude Code). Do not edit code yourself.
5. **When all report,** give the user one table: part, branch, what changed, tests, PR (if opened), anything left. Then say which PRs need their review.

Never start workers before the user agrees to the split, and never merge or push for a worker unless the user asks.
