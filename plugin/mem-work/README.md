# mem-work

The work dashboard for [claude-mem](../../README.md): every chat in flight, from the `mem` memory server (`memd`) running on `127.0.0.1:7077`.

- **Band above the prompt** in every chat: how many items are working, idle, and how many PRs are open, with a Dashboard button. Hidden when memd is down or nothing is in flight.
- **`/work`** opens a pane beside the chat, grouped Working / Idle / Merged. Each item shows its ticket, PR state, last activity and where it stands (its chat's latest recap), and its title button switches the app to that chat.

Pair it with the `dispatch` skill (`/dispatch`), which routes each request to the chat that owns it or starts a new one.

## Install

```
/plugin install mem-work --marketplace dy8r/claude-mem
```

It needs memd running (`mem doctor`). Opening chats uses macOS `open` with the app's `claude://` links.
