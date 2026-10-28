---
name: mem-review
description: Review proposed memory changes — preferences and project facts distilled from past sessions — and approve, edit, or reject each one.
disable-model-invocation: true
---

# Review memory proposals

Durable memory (standing preferences and project facts) changes only through this review. Nothing is approved unless the user says so in this conversation.

1. Call `mcp__mem__review` with `action: "list"`.
2. If there are none, say "No memory proposals waiting." and stop.
3. Show one table, one row per proposal: number, kind and scope, the proposal (title, then body), problem, cause, fix, where, and the source session with its date. For a `supersede`, show what it replaces; for a `retire`, say which note would stop being used. Proposals with `similar_to` probably state the same rule in different words (several sessions raised it): put them next to each other and suggest approving the clearest one and rejecting the others as duplicates.
4. Ask once for a decision on every row: approve, edit (with the new wording), or reject. Accept answers like "approve all", "1 and 3 approve, 2 reject", or "edit 2: …".
5. For each row the user decided, call `mcp__mem__review` with `action: "decide"`, the row's `id`, and `decision`. For an edit, pass `edited_title` and/or `edited_body` in the user's words. Leave undecided rows alone.
6. Report in one short list what changed: which notes are now active, which were rejected (they will not be proposed again), and whether `~/.claude/CLAUDE.md` was updated under "Memory (managed)".

Never approve, edit or reject a row the user did not decide. Never edit CLAUDE.md or skill files directly; the review tool does that.
