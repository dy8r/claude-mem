# claude-mem

- **When the person asks to install or set up claude-mem** ("install this", "set this up"), follow [INSTALL.md](INSTALL.md) step by step.
- **When working on the code:** run the tests with `uv run pytest`. They sandbox `~/.claude`, `~/.codex` and LaunchAgents through the `MEM_*` environment variables (see `tests/test_install.py`). Keep it that way: a test that reaches the real `launchctl` stops the person's running memd.
- [README.md](README.md) is the user guide, and [docs/NOTES.md](docs/NOTES.md) holds the build notes.
