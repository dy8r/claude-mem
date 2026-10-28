---
name: memory
description: Use before answering any question about the past or about other sessions — why or when something was done, whether an approach was tried, what was decided, what another session is doing, what happened in this repo lately — and when the user states a preference, rule, or fact to keep. Also use before planning work in a repo you have not touched this session. Backed by the mem MCP server.
---

# Memory

Works the same in Claude Code and Codex. If the `mem` tools are not loaded yet, look them up first (tool search for "mem"). Skills are invoked as `/name` in Claude Code and `$name` in Codex.

The `mem` server holds every past session on this machine, indexed turn by turn, plus distilled notes with sources. The memory block at session start is the short version (it also gives this session's id); this skill is for everything else.

## Search before you ask
When the user asks why, when, whether, or what was decided, call `mcp__mem__search` first with the user's own words as the query and the current repo as `project`. Notes come first; if none match, search again with `layer: "ledger"` to find the actual past turns. If a hit answers it, cite it (`[mem:<id>]`) and say the date. If nothing matches, say memory has nothing on it, then ask the user. Never answer a "why did we" question from general knowledge when a search is available.

## Quote the transcript when it matters
A note or an excerpt is a summary. For anything the user might act on (a config value, a decision with trade-offs), call `mcp__mem__get` on the note id or `chunk:<id>` and quote the source.

## Remember only what the user confirms
When the user states a preference ("always", "never", "from now on", "I prefer") or a durable fact, propose: "Want me to remember that?" On yes, call `mcp__mem__remember` with the right `kind`, `scope`, and this session's id as `session_id`. Policy and project facts come back as a proposal; tell the user it waits for their approval. Do not remember transient task details.

## Save a whole session when asked
When the user asks to save or remember what this session did, follow the `mem-save` skill: `mcp__mem__distill_input` (mode "index"), then `mcp__mem__save_digest`. For a single preference or fact, `remember` is enough.

## Check the board before shared work
Before editing files another session may hold, call `mcp__mem__board` and say what you see. After starting a task, call `mcp__mem__claim` with this session's id and one line describing it.

## What not to do
Do not paste search results wholesale; summarise and cite. Do not call `remember` for anything the user did not confirm. Do not edit CLAUDE.md or skills to store memory; that is the review loop's job.
