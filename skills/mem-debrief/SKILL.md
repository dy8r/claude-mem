---
name: mem-debrief
description: Debrief a merged pull request into memory — what it settled, what review changed, which plans it completes. Use when the user asks to debrief a PR, or when the memory block says a PR merged and the user agrees to record it.
---

# Debrief a merged PR

A merge settles questions; this records the answers so later sessions do not reopen them.

1. If the user named no PR, call `mcp__mem__debrief_input` with no `pr` to list merged PRs waiting for a debrief, and ask which (or do the one the user meant).
2. Call `mcp__mem__debrief_input` with the PR URL. It returns the rules, the PR's description, its reviews and inline comments, the sessions that worked on the branch with the notes they saved, and open plans for its ticket.
3. Following the rules, decide: a digest; one decision per question the merge settled (skip what existing notes already say); the ids of plans it completes; and proposals only for review feedback that should change future work.
4. Call `mcp__mem__save_debrief` with the PR URL and those fields.
5. Tell the user in a few lines what was recorded, and that any proposals wait in the `mem-review` skill.

Never invent anything the PR, its review or the notes do not show.
