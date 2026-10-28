"""mem: CLI for you and for scripts, and the one-liner every Claude Code hook runs.

`mem hook <event>` is on the hot path of every session, so it imports nothing beyond the standard library and
exits 0 with no output on any failure: with memd down, a session degrades to plain Claude Code.

Other commands read the store directly (WAL allows it alongside the daemon). `backfill` and `remember` also
write directly; they are you at the keyboard, not a session.
"""

import json
import os
import sys
import urllib.request

HOOK_TIMEOUTS = {"session-start": 4.0, "pre-compact": 4.0, "prompt": 2.5}


def _base_url() -> str:
    return f"http://127.0.0.1:{os.environ.get('MEM_PORT', '7077')}"


def hook(event: str) -> int:
    if os.environ.get("MEM_DISTILLER"):
        return 0  # memd's own `claude -p` runs must not register, or digest themselves
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if os.environ.get("CLAUDE_PROJECT_DIR"):
            payload["_project_dir"] = os.environ["CLAUDE_PROJECT_DIR"]
        req = urllib.request.Request(
            f"{_base_url()}/hook/{event}", data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urllib.request.urlopen(req, timeout=HOOK_TIMEOUTS.get(event, 1.0)) as resp:
            out = resp.read().decode()
        if out:
            sys.stdout.write(out)
    except Exception:
        pass
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) >= 2 and argv[0] == "hook":
        return hook(argv[1])
    from . import commands
    return commands.run(argv)


if __name__ == "__main__":
    sys.exit(main())
