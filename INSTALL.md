# Installing claude-mem

These steps are for the coding agent (Claude Code or Codex) the person asked to "install this". Run the commands yourself, in order, from the root of the main clone (step 2 shows how to find it). Stop and ask only where a step says to. Tell the person in one line what each step found.

Ground rules:
- Never edit anything under `~/.claude`, `~/.codex` or `~/Library/LaunchAgents` by hand. `mem install` writes those files and backs each one up first.
- Never use `sudo`.
- Index only the projects the person picks.
- If a command fails in a way these steps don't cover, stop, show the person the output and ask. Don't improvise around it.

## 1. Check the machine

Run these and report what's there:

```bash
uname -s
uv --version
claude --version
gh auth status
curl -s -m 1 http://127.0.0.1:7077/health
```

- **`uname -s` isn't `Darwin`:** stop. memd is kept running by launchd, which is macOS only. Tell the person that Linux would need a systemd user service running `memd`, and that this isn't scripted yet.
- **No `uv`:** ask before installing it. Offer `brew install uv` if `brew` exists, else `curl -LsSf https://astral.sh/uv/install.sh | sh`.
- **No `claude`:** the installer registers the MCP server through the Claude Code CLI. Ask the person to install the CLI first (`curl -fsSL https://claude.ai/install.sh | bash`), or carry on and give them the `claude mcp add` line that step 4 prints.
- **No `gh`, or not logged in:** carry on. Tell the person that PR tracking stays off until `gh auth login`.
- **The health check answers:** claude-mem is already installed, maybe from another clone. Run `which mem` and `mem doctor` and show the person. Ask whether to reinstall from this clone before going further.

## 2. Install the package

Install from the main clone, never from a git worktree. The Claude desktop app often runs a session in a worktree under `.claude/worktrees/`, and the app deletes those later; an editable install pointing there would break. This finds the main clone either way:

```bash
cd "$(git worktree list --porcelain | head -1 | cut -d' ' -f2-)"
uv tool install --editable .
mem --help
```

If `mem` isn't found, run `uv tool update-shell` and use `~/.local/bin/mem` for the rest of these steps. Tell the person that new terminals will find `mem` from now on.

The install is editable: it runs from this folder, so the person must keep the clone where it is. `git pull` updates it.

## 3. Choose projects to index

```bash
mem index --list
```

Show the person the table: each project with its number of sessions. Explain in two sentences:
- claude-mem keeps a searchable copy of these transcripts in `~/.claude-mem/mem.db`, on this machine only.
- Tokens, emails, IP addresses and home paths are redacted before indexing.

Ask which projects to index. Work repos are the usual choice; everything is fine too. Then run one of:

```bash
mem index --projects <name>,<name>
mem index
```

The first indexes only the chosen projects, and the second indexes all of them. Either takes from a few seconds to a minute. If the list is empty (a new machine, no past sessions), skip this step: new sessions are indexed as they happen.

## 4. Show the plan, then install

```bash
mem install --dry-run
```

Summarise what it will change in a short list. The list is in the README under "What `mem install` changes": hooks in `settings.json`, a section in `CLAUDE.md`, skills, the `main` agent, the MCP server, the launchd agent, and the Codex files if Codex is present. Say that every file is backed up first and that `mem uninstall` removes exactly these pieces. **Ask for a yes.** Then:

```bash
mem install
```

If it printed `mcp: claude not on PATH`, give the person the `claude mcp add …` line it printed, to run once the CLI is installed.

## 5. Check it

```bash
mem doctor
```

Every line should say `ok`. memd can take a few seconds to start. If `daemon answers` is `BAD`, wait five seconds and run `mem doctor` again. If it's still `BAD`, show the person `tail -50 ~/.claude-mem/memd.log`.

On its first run memd downloads two models (about 150 MB) into `~/.claude-mem/models`, in the background. Until they're in, search uses keywords only.

## 6. Offer the extras

Offer each in one line. Do only the ones the person wants.

- **Codex**, if they use it but `~/.codex` didn't exist during step 4: `mem install --only codex`. They then approve the hooks once in Codex's `/hooks` screen.
- **The work dashboard** (Claude desktop app). They type `/plugin install mem-work --marketplace dy8r/claude-mem` in a chat themselves, because it's a slash command.
- **Background distill:** `mem config background_distill true`. memd then saves each finished session and debriefs each merged PR on its own, with headless `claude -p`. This needs the `claude` CLI logged in.

## 7. Hand over

Tell the person:
1. **Start a new chat.** Memory loads when a session starts, so this chat doesn't have it.
2. **Things to try there:** ask about past work ("why did we…?"), or "what else is running?". At the end of a piece of work, run `/mem-save`. Once a week or so, run `/mem-review` to approve the rules it has proposed.
3. **To remove it:** `mem uninstall`, then `uv tool uninstall claude-mem`.
