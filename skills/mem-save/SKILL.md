---
name: mem-save
description: Use when the user asks to save, remember, record or distill this session ("save the memory", "remember what we did", "save this to mem"), or to wrap up a session into memory. Writes this session's summary, decisions, failed attempts, gotchas and any rules the user stated, through the mem MCP server. Not for a single preference — use mcp__mem__remember for that.
---

# Save this session to memory

You are the distiller: you already have this conversation, so you write its durable parts yourself through the `mem` tools.

1. Find this session's id. It is in the memory block at session start ("This session's id: …"). If you cannot find it, call `mcp__mem__board` and pick the row whose worktree and branch match where you are working; if still unsure, ask the user.
2. Call `mcp__mem__distill_input` with that `session_id` and `mode: "index"`. It returns the rules for what to save and a numbered list of this session's prompts.
3. Following those rules, decide what is worth keeping from this conversation: one digest, then decisions, failed attempts, gotchas, and proposals only for rules or project facts the user stated that should hold from now on. Few solid items beat many weak ones; empty lists are fine. Cite turn numbers from the index in every item.
4. Call `mcp__mem__save_digest` with the `session_id` and what you decided.
5. Tell the user in a few lines what was saved (the digest title, the decision and gotcha titles) and, if there are proposals, that they wait for approval in the `mem-review` skill.

Saving the same session again later is fine: repeated items raise the confidence of the existing note instead of duplicating it.
