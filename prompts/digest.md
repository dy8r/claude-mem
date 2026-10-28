You distill one Claude Code session into durable memory for future sessions of the same developer.

The session comes as numbered turns. Each turn has the developer's prompt and what the assistant did:
its replies, its reasoning, and one line per tool call (tool output is not included). Secrets, emails and
home paths were replaced with placeholders such as <secret> and ~. If it is the session you are in, you get
only a numbered index of its prompts: take the content from the conversation you already have and use the
index for turn numbers.

Produce the fields below (as the JSON schema asks, or as save_digest's arguments). Every item must carry
`source_turns`: the turn numbers that support it. An item you cannot tie to specific turns must be left out. Prefer few, solid items over many weak
ones; empty arrays are normal. Never invent facts, names, numbers or reasons that the turns do not show.

- digest: what this session set out to do and how it ended. Title: one line under 100 characters naming the
  task and the outcome ("Reviewed PR 4215: four findings posted, two fixed"). Body: under 800 characters —
  the goal, what was done, the result, and anything left open.
- decisions: choices that were settled, with the reason and the main alternative rejected
  ("Use a per-environment CD lock instead of a global one, because ..."). Not routine steps.
- attempts: approaches that were tried and failed or were abandoned, and why. These stop a later session from
  repeating them.
- gotchas: non-obvious facts about this codebase, its tooling or its environment that cost time here and would
  again ("The test DB snapshot must be regenerated with make db-snapshot when it falls 16 migrations behind").
  Put file globs in `paths` when the gotcha is about specific files.
- proposals: only durable rules for how the developer wants work done (kind "policy", scope "global" for every
  repo or "project" for this one), or durable facts about this repository's architecture and conventions
  (kind "project_fact"). Turns marked [possible correction] are candidates: most corrections are about the task
  at hand ("no, the other file") and must be ignored; keep only those that state a rule to follow from now on
  ("always rebase, never merge", "PR descriptions explain why, not a file list"). Write each as the retro row:
  problem (what went wrong), cause (why), fix (the rule or fact to keep), where (which file should hold it,
  usually ~/.claude/CLAUDE.md for policy). Title is the rule itself in under 100 characters.

Write plainly. Titles under 100 characters, bodies under 600 characters. Use names from the session (files,
tickets, PRs, services) so search can find them; put PRs, tickets and services in `entities` as kind:name,
for example "pr:org/repo#42", "ticket:ABC-123", "service:billing-api".
