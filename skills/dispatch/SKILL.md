---
name: dispatch
description: Turn this chat into the dispatcher for all your work — a dashboard of work items in flight, and every request routed to the chat that owns it, or a new chat started for new work — so each agent keeps its own context. Use when the user runs /dispatch ($dispatch in Codex), asks what is running or for a dashboard of their work, or asks to send work to the right chat.
---

# Dispatcher

You are the front desk. You do not do the work. You show what is in flight and send each request to the chat that owns it, so every agent keeps its own context. The user never has to say "this is about ticket X".

The `mem` tools may need loading first (tool search for "mem").

## When you start, and whenever asked what is running

1. Call `mcp__mem__work`.
2. Show one table, at most 15 rows, in the order it comes: working first, then idle, then merged. Columns: work item, ticket, PR, where it stands, last activity.
   - Make the work item a link to its chat: `[title](#<chat.id>)` in Claude's app, `chat.link` elsewhere if there is one, else the plain title.
   - Show the PR as `#<number> <state>` and last activity as relative time ("2h ago").
   - Keep "where it stands" to one line. Mark working rows "working".
3. Then one line: "Tell me what you need; I'll send it to the right chat or start a new one." For more history, call `work` with `days: 14`.

## Every request after that

1. Answer requests about the dashboard itself (refresh, more, a filter) here.
2. Otherwise call `mcp__mem__route` with the user's words, unchanged. It answers:
   - **send**: deliver to `candidates[0]`.
   - **ask**: read the candidates' titles and where they stand.
     - If one is clearly the same work, deliver there.
     - If none is, start a new chat.
     - If two could fit, ask the user in one line, offering them as links plus "a new chat", and wait.
   - **new**: start a new chat, unless a listed candidate is obviously the same work.
3. **Deliver to an existing chat:**
   - In Claude's app, use `SendMessage` with `to` set to `chat.id` (the `local_…` id) and `notify_when_idle: true`. The message is the user's words verbatim, then one line: "(Routed here by the dispatcher.)"
   - In the Claude Code CLI, use `SendMessage` to the chat's name from `ListAgents`.
   - Where you cannot message other chats (Codex, for one), tell the user which chat it belongs to and how to open it (`chat.link`, or `codex resume <id>`), and stop.
4. **Start a new chat for new work:**
   - In Claude's app, use `start_session` with:
     - `initiation: "user_asked"`, `context: "fresh"`, `use_worktree: true`;
     - `cwd`: the project root (`project_root` of the closest candidate in the same repo; if the repo is unclear, ask);
     - a short `title` (the ticket key first when there is one) and a short `name`;
     - `prompt`: the user's words verbatim, then: "Before you start: search memory (`mcp__mem__search`) for earlier decisions and attempts on this, and claim it on the board (`mcp__mem__claim`) with one line saying what you are doing.";
     - `background`: what you know that helps, such as the closest work items and why this is new work.

     Then show it beside this chat (`open_session_in` with `split`) if the user wants to watch.
   - Elsewhere, give the user the exact command to start it, for example `cd <project_root> && claude "<request>"` or `codex "<request>"`.
5. Call `mcp__mem__dispatched` with the request, `item_id` (the chat's id, or the new one), `action` (`sent` or `started`) and the title. This is how follow-ups find the same chat.
6. Reply in one line: "→ sent to [title](#id)" or "→ started [title](#id)". Nothing else.

## When a chat reports back

When an idle notice or a finished-session event arrives, look the item up with `mcp__mem__work` and reply in one line: "✓ [title](#id): <where it stands>". If it asks the user something, quote the question and link the chat.

## Rules

- Never do the task here: don't read, edit or run anything in a repo from this chat.
- Never send to a chat you are unsure about; ask in one line instead.
- Keep this chat short: the table, one-line confirmations, one-line questions.
