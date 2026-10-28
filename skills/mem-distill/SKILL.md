---
name: mem-distill
description: Distill past agent sessions (Claude Code or Codex) that memory has indexed but not yet turned into notes. Optional arguments name a project, a start date, or how many sessions.
disable-model-invocation: true
---

# Distill past sessions into memory

Past sessions are already searchable as raw transcripts; this turns them into notes (summary, decisions, failed attempts, gotchas, and proposed rules for the `mem-review` skill). It runs here, in the app, with no extra setup.

1. Call `mcp__mem__sessions` with `undistilled: true`, plus `project` and `since` if the user gave them, and `limit` (the number the user asked for, else 200). Show how many there are and list the newest few with their prompt counts.
2. If there are more than 10 and the user did not give a number, ask how many to do now (newest first), and wait for the answer.
3. Work through them in batches of about 5 sessions. If you can start subagents, give each batch to one subagent (up to 3 at a time) with this brief, so the transcripts stay out of this conversation:
   "For each session id in [ids]: call mcp__mem__distill_input with that session_id and mode 'full'. Follow its instructions exactly to decide the digest, decisions, attempts, gotchas and proposals, citing turn numbers from the text. Then call mcp__mem__save_digest with the session_id and those fields. Never invent anything the turns do not show. Report, per session id, the saved counts and the digest title."
   Without subagents, do the same yourself, one session at a time.
4. When all are done, report one short table: session, digest title, decisions, gotchas, proposals. Then say how many proposals wait in the `mem-review` skill.

Never edit CLAUDE.md or skills; never approve proposals here.
