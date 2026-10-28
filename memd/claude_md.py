"""The mem section of ~/.claude/CLAUDE.md: written once by `mem install`, its managed part rewritten by the
review loop whenever an approved global policy note changes. Nothing outside the markers is ever touched."""

import os
import shutil
import time
from pathlib import Path

MARK_BEGIN = "<!-- mem:begin (written by `mem install`) -->"
MARK_END = "<!-- mem:end -->"
MANAGED_HEADING = "## Memory (managed)"
MANAGED_NOTE = "<!-- policy notes mirrored here by /mem-review; edit through the review loop -->"
SECTION = f"""{MARK_BEGIN}
## Memory
A memory server (`mem`) holds past sessions and decisions. The session-start block above it is the short version.
Search it before asking me to re-explain anything; cite notes as [mem:<id>].
Propose remembering preferences I state; never write policy without my approval.
Check the board before touching files another session may hold.

{MANAGED_HEADING}
{MANAGED_NOTE}
{MARK_END}
"""


def claude_dir() -> Path:
    return Path(os.environ.get("MEM_CLAUDE_DIR", Path.home() / ".claude"))


def path() -> Path:
    return claude_dir() / "CLAUDE.md"


def render_managed(text: str, lines: list[str]) -> str | None:
    """`text` with the managed block replaced by `lines`, or None when the mem section is not there."""
    start = text.find(MARK_BEGIN)
    end = text.find(MARK_END, start) if start != -1 else -1
    if start == -1 or end == -1:
        return None
    section = text[start:end]
    head = section.find(MANAGED_HEADING)
    if head == -1:
        return None
    body = "\n".join([MANAGED_HEADING, MANAGED_NOTE, *lines]) + "\n"
    return text[:start] + section[:head] + body + text[end:]


def targets() -> list[Path]:
    """Every instructions file that carries the mem section: Claude Code's CLAUDE.md and Codex's AGENTS.md."""
    codex = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "AGENTS.md"
    return [p for p in (path(), codex) if p.exists() and MARK_BEGIN in p.read_text()]


def write_managed(lines: list[str], backup_dir: Path, target: Path | None = None) -> Path | None:
    """Rewrite the managed block; back up the previous file into backup_dir. None if nothing to do."""
    target = target or path()
    if not target.exists():
        return None
    old = target.read_text()
    new = render_managed(old, lines)
    if new is None or new == old:
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(target, backup_dir / f"{target.name}.{time.strftime('%Y%m%d%H%M%S')}.{os.getpid()}")
    target.write_text(new)
    return target
