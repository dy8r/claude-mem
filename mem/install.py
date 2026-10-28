"""`mem install`, `mem uninstall` and `mem doctor`.

Install adds the four files that make Claude Code use memory without being asked, plus a launchd agent that
keeps memd running. Uninstall removes exactly those pieces and nothing else: other hooks, other MCP servers and
the rest of CLAUDE.md are left as they are. Every file either command changes or deletes is backed up beside
itself first, and --dry-run writes nothing.
"""

import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from memd.claude_md import MARK_BEGIN, MARK_END
from memd.claude_md import SECTION as CLAUDE_MD_SECTION

LABEL = "com.claude-mem.memd"
COMPONENTS = ["mcp", "hooks", "claude-md", "skill", "launchd"]
# Hooks go first so no session runs `mem` after the rest is gone; the store goes last, once memd is stopped.
UNINSTALL_ORDER = ["hooks", "claude-md", "skill", "mcp", "launchd", "data"]


def claude_dir() -> Path:
    return Path(os.environ.get("MEM_CLAUDE_DIR", Path.home() / ".claude"))


def launch_agents_dir() -> Path:
    return Path(os.environ.get("MEM_LAUNCH_AGENTS_DIR", Path.home() / "Library" / "LaunchAgents"))


def _drives_launchctl() -> bool:
    """launchctl acts on the real login session whatever folder the plist is in, so a sandboxed run
    (MEM_LAUNCH_AGENTS_DIR set, as in tests) must never call it: it would start or stop the real memd."""
    return sys.platform == "darwin" and "MEM_LAUNCH_AGENTS_DIR" not in os.environ


def _claude(*args: str) -> subprocess.CompletedProcess | None:
    """Run the claude CLI; with MEM_CLAUDE_DIR set, against that config dir instead of the real one."""
    claude = shutil.which("claude")
    if not claude:
        return None
    env = dict(os.environ)
    if "MEM_CLAUDE_DIR" in os.environ:
        env["CLAUDE_CONFIG_DIR"] = os.environ["MEM_CLAUDE_DIR"]
    return subprocess.run([claude, *args], capture_output=True, text=True, env=env)


def _bin(name: str) -> str:
    here = Path(sys.executable).parent / name
    if here.exists():
        return str(here)
    found = shutil.which(name)
    if not found:
        raise SystemExit(f"mem install: cannot find the `{name}` executable; install the package first")
    return found


def hook_config(mem_bin: str) -> dict:
    def h(event_arg: str, **extra) -> dict:
        return {"type": "command", "command": mem_bin, "args": ["hook", event_arg], **extra}

    return {
        "SessionStart": [{"matcher": "startup|resume|clear|compact|fork", "hooks": [h("session-start", timeout=5)]}],
        # Blocking (3 s cap) so proactive recall can add context; it answers in tens of ms, and with nothing
        # to add, or with memd down, it prints nothing.
        "UserPromptSubmit": [{"hooks": [h("prompt", timeout=3)]}],
        "PostToolUse": [{"matcher": "Edit|Write|MultiEdit|NotebookEdit", "hooks": [h("file-touched", **{"async": True})]}],
        "SessionEnd": [{"hooks": [h("session-end", timeout=1)]}],
    }


def _is_ours(handler: dict) -> bool:
    cmd = handler.get("command") or ""
    args = handler.get("args") or []
    return (cmd == "mem" or cmd.endswith("/mem")) and args[:1] == ["hook"]


def merge_hooks(settings: dict, ours: dict) -> dict:
    """Drop any earlier mem handlers, keep everything else, append ours. Idempotent; with ours={} it removes."""
    out = json.loads(json.dumps(settings))
    hooks = out.setdefault("hooks", {})
    for event in list(hooks):
        groups = []
        for group in hooks[event]:
            kept = [h for h in group.get("hooks", []) if not _is_ours(h)]
            if kept:
                groups.append({**group, "hooks": kept})
        hooks[event] = groups
    for event, groups in ours.items():
        hooks.setdefault(event, []).extend(groups)
    for event in [e for e, g in hooks.items() if not g]:
        del hooks[event]
    if not hooks and not ours:
        del out["hooks"]
    return out


def strip_claude_md(text: str) -> str | None:
    """CLAUDE.md with the mem section cut out, or None if no complete section is there."""
    if MARK_BEGIN not in text:
        return None
    start = text.index(MARK_BEGIN)
    end = text.find(MARK_END, start)
    if end == -1:
        return None
    before, after = text[:start].rstrip("\n"), text[end + len(MARK_END):].lstrip("\n")
    joined = before + ("\n\n" if before and after else "") + after
    return joined.rstrip("\n") + "\n" if joined.strip() else ""


def _backup(path: Path, into: Path | None = None) -> Path | None:
    """Copy `path` to <name>.bak-<timestamp>, beside it or in `into`."""
    if not path.exists():
        return None
    stamp = time.strftime("%Y%m%d%H%M%S")
    folder = into or path.parent
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"{path.name}.bak-{stamp}"
    n = 1
    while dest.exists():  # never overwrite an earlier backup, even within the same second
        dest = folder / f"{path.name}.bak-{stamp}-{n}"
        n += 1
    if path.is_dir():
        shutil.copytree(path, dest)
    else:
        shutil.copy2(path, dest)
    return dest


def _write(path: Path, text: str, dry_run: bool, what: str, backup_into: Path | None = None) -> None:
    if path.exists() and path.read_text() == text:
        print(f"  {what}: {path} already up to date")
        return
    if dry_run:
        print(f"  {what}: would write {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    bak = _backup(path, backup_into)
    path.write_text(text)
    print(f"  {what}: wrote {path}" + (f" (backup {bak})" if bak and backup_into else f" (backup {bak.name})" if bak else ""))


def _delete(path: Path, dry_run: bool, what: str, backup: bool = True) -> None:
    if dry_run:
        print(f"  {what}: would delete {path}" + (" (after backing it up)" if backup else ""))
        return
    bak = _backup(path) if backup else None
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()
    print(f"  {what}: deleted {path}" + (f" (backup {bak.name})" if bak else ""))


# --- install ---------------------------------------------------------------------------------------------

def install_mcp(cfg, dry_run: bool) -> None:
    url = f"{cfg.base_url}/mcp"
    got = _claude("mcp", "get", "mem")
    if got is None:
        print("  mcp: `claude` not on PATH; run: claude mcp add --scope user --transport http mem " + url)
        return
    if got.returncode == 0:
        note = "" if url in got.stdout else f" (but not at {url}; leaving it alone)"
        print("  mcp: server `mem` already registered" + note)
        return
    if dry_run:
        print(f"  mcp: would run claude mcp add --scope user --transport http mem {url}")
        return
    res = _claude("mcp", "add", "--scope", "user", "--transport", "http", "mem", url)
    print("  mcp: " + (res.stdout.strip().splitlines()[0] if res.stdout.strip() else res.stderr.strip() or "registered"))


def install_hooks(cfg, dry_run: bool) -> None:
    path = claude_dir() / "settings.json"
    settings = json.loads(path.read_text()) if path.exists() else {}
    merged = merge_hooks(settings, hook_config(_bin("mem")))
    _write(path, json.dumps(merged, indent=2) + "\n", dry_run, "hooks")


def install_claude_md(cfg, dry_run: bool) -> None:
    path = claude_dir() / "CLAUDE.md"
    text = path.read_text() if path.exists() else ""
    if MARK_BEGIN in text:
        # Never rewrite it: /mem-review mirrors approved policy under the managed heading.
        print(f"  claude-md: section already present in {path}")
        return
    new = text.rstrip("\n") + ("\n\n" if text.strip() else "") + CLAUDE_MD_SECTION
    _write(path, new, dry_run, "claude-md")


def _skills_src() -> Path:
    for cand in (Path(__file__).parent / "assets" / "skills", Path(__file__).resolve().parent.parent / "skills"):
        if cand.exists():
            return cand
    raise SystemExit("mem install: skills/ not found next to the package")


def _skill_names() -> list[str]:
    return sorted(p.name for p in _skills_src().iterdir() if (p / "SKILL.md").exists())


def install_skill(cfg, dry_run: bool) -> None:
    for name in _skill_names():
        src = _skills_src() / name / "SKILL.md"
        # Skill folders hold only SKILL.md: anything else there would be loaded or mistaken for your edits.
        _write(claude_dir() / "skills" / name / "SKILL.md", src.read_text(), dry_run, f"skill {name}",
               backup_into=cfg.home / "backups" / "skills" / name)


def launchd_plist(cfg) -> bytes:
    path_env = os.pathsep.join(dict.fromkeys(
        [str(Path(sys.executable).parent), str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin",
         "/usr/local/bin", "/usr/bin", "/bin"]))
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [_bin("memd")],
        "RunAtLoad": True,
        "KeepAlive": True,
        # Standard, not Background: macOS runs Background processes on the efficiency cores, which made
        # prompt-time recall ~10x slower. memd lowers its own background threads instead (embed.background_thread).
        "ProcessType": "Standard",
        "EnvironmentVariables": {"PATH": path_env},
        "StandardOutPath": str(cfg.home / "memd.log"),
        "StandardErrorPath": str(cfg.home / "memd.log"),
    })


def install_launchd(cfg, dry_run: bool) -> None:
    if sys.platform != "darwin":
        print("  launchd: not macOS; run `memd` under a systemd user service instead")
        return
    path = launch_agents_dir() / f"{LABEL}.plist"
    data = launchd_plist(cfg)
    if path.exists() and path.read_bytes() == data:
        print(f"  launchd: {path} already up to date")
    elif dry_run:
        print(f"  launchd: would write {path} and load it with launchctl")
        return
    else:
        cfg.home.mkdir(parents=True, exist_ok=True)  # the log lives there
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        print(f"  launchd: wrote {path}")
    if dry_run or not _drives_launchctl():
        return
    domain = f"gui/{os.getuid()}"
    _stop_agent(domain)
    for _ in range(5):  # right after a bootout launchd can still answer EIO (error 5); give it a moment
        res = subprocess.run(["launchctl", "bootstrap", domain, str(path)], capture_output=True, text=True)
        if res.returncode == 0:
            break
        time.sleep(1)
    print("  launchd: " + ("loaded, memd starting" if res.returncode == 0 else f"bootstrap failed: {res.stderr.strip()}"))


def _stop_agent(domain: str) -> None:
    """Boot the agent out and wait until launchd has really let it go."""
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    for _ in range(50):
        if subprocess.run(["launchctl", "print", f"{domain}/{LABEL}"], capture_output=True).returncode != 0:
            return
        time.sleep(0.1)


INSTALLERS = {
    "mcp": install_mcp, "hooks": install_hooks, "claude-md": install_claude_md,
    "skill": install_skill, "launchd": install_launchd,
}


def run(cfg, dry_run: bool = False, only: str | None = None) -> int:
    chosen = only.split(",") if only else COMPONENTS
    unknown = [c for c in chosen if c not in INSTALLERS]
    if unknown:
        print(f"mem install: unknown component(s) {unknown}; choose from {COMPONENTS}", file=sys.stderr)
        return 2
    print("mem install" + (" (dry run, nothing written)" if dry_run else ""))
    for name in chosen:
        INSTALLERS[name](cfg, dry_run)
    return 0


# --- uninstall -------------------------------------------------------------------------------------------

def uninstall_hooks(cfg, dry_run: bool) -> None:
    path = claude_dir() / "settings.json"
    if not path.exists():
        print(f"  hooks: no {path}")
        return
    settings = json.loads(path.read_text())
    cleaned = merge_hooks(settings, {})
    if cleaned == settings:
        print(f"  hooks: no mem hooks in {path}")
        return
    removed = [e for e, groups in settings.get("hooks", {}).items()
               for g in groups for h in g.get("hooks", []) if _is_ours(h)]
    if dry_run:
        print(f"  hooks: would remove the mem handlers for {', '.join(removed)} from {path}; other hooks stay")
        return
    bak = _backup(path)
    path.write_text(json.dumps(cleaned, indent=2) + "\n")
    print(f"  hooks: removed mem handlers for {', '.join(removed)} from {path} (backup {bak.name})")


def uninstall_claude_md(cfg, dry_run: bool) -> None:
    path = claude_dir() / "CLAUDE.md"
    text = path.read_text() if path.exists() else ""
    stripped = strip_claude_md(text)
    if stripped is None:
        note = " (start marker found but no end marker; edit it by hand)" if MARK_BEGIN in text else ""
        print(f"  claude-md: no mem section in {path}{note}")
        return
    if stripped == "":
        _delete(path, dry_run, "claude-md (it held only the mem section)")
        return
    if dry_run:
        print(f"  claude-md: would cut the mem section out of {path}; the rest stays")
        return
    bak = _backup(path)
    path.write_text(stripped)
    print(f"  claude-md: removed the mem section from {path} (backup {bak.name})")


def uninstall_skill(cfg, dry_run: bool) -> None:
    for name in _skill_names():
        folder = claude_dir() / "skills" / name
        if not folder.exists():
            print(f"  skill {name}: no {folder}")
            continue
        shipped = (_skills_src() / name / "SKILL.md").read_text()
        contents = sorted(p.name for p in folder.iterdir())
        untouched = contents == ["SKILL.md"] and (folder / "SKILL.md").read_text() == shipped
        # An edited skill or extra files are yours: back them up rather than lose them.
        _delete(folder, dry_run, f"skill {name}", backup=not untouched)


def uninstall_mcp(cfg, dry_run: bool) -> None:
    url = f"{cfg.base_url}/mcp"
    got = _claude("mcp", "get", "mem")
    if got is None:
        print("  mcp: `claude` not on PATH; run: claude mcp remove --scope user mem")
        return
    if got.returncode != 0:
        print("  mcp: no server named `mem` registered")
        return
    if url not in got.stdout:
        print(f"  mcp: a server named `mem` exists but not at {url}; leaving it alone")
        return
    if dry_run:
        print(f"  mcp: would run claude mcp remove --scope user mem (the server at {url})")
        return
    res = _claude("mcp", "remove", "--scope", "user", "mem")
    print("  mcp: " + ("removed server `mem`" if res.returncode == 0 else f"remove failed: {res.stderr.strip()}"))


def uninstall_launchd(cfg, dry_run: bool) -> None:
    path = launch_agents_dir() / f"{LABEL}.plist"
    domain = f"gui/{os.getuid()}"
    loaded = _drives_launchctl() and subprocess.run(
        ["launchctl", "print", f"{domain}/{LABEL}"], capture_output=True).returncode == 0
    if not path.exists() and not loaded:
        print("  launchd: no memd agent")
        return
    if dry_run:
        steps = (["stop memd (launchctl bootout)"] if loaded else []) + ([f"delete {path}"] if path.exists() else [])
        print("  launchd: would " + " and ".join(steps))
        return
    if loaded:
        _stop_agent(domain)
        print("  launchd: stopped memd")
    if path.exists():
        path.unlink()
        print(f"  launchd: deleted {path}")


def uninstall_data(cfg, dry_run: bool, purge: bool = False) -> None:
    home = cfg.home
    if not home.exists():
        print(f"  data: no {home}")
        return
    size = sum(p.stat().st_size for p in home.rglob("*") if p.is_file())
    if not purge:
        print(f"  data: kept {home} ({size / 1e6:.1f} MB); add --purge to delete it")
        return
    if home in (Path.home(), Path("/")) or not ((home / "mem.db").exists() or home.name == ".claude-mem"):
        print(f"  data: refusing to delete {home}: it does not look like a mem store")
        return
    # Rebuildable from transcripts except notes you approved; there is no backup of a purge.
    _delete(home, dry_run, f"data ({size / 1e6:.1f} MB, not backed up)", backup=False)


def _daemon_up(cfg) -> bool:
    try:
        with urllib.request.urlopen(f"{cfg.base_url}/health", timeout=0.5) as r:
            return r.status == 200
    except Exception:
        return False


def uninstall(cfg, dry_run: bool = False, purge: bool = False, only: str | None = None) -> int:
    chosen = only.split(",") if only else UNINSTALL_ORDER
    unknown = [c for c in chosen if c not in UNINSTALL_ORDER]
    if unknown:
        print(f"mem uninstall: unknown component(s) {unknown}; choose from {UNINSTALL_ORDER}", file=sys.stderr)
        return 2
    print("mem uninstall" + (" (dry run, nothing changed)" if dry_run else ""))
    steps = {
        "hooks": uninstall_hooks, "claude-md": uninstall_claude_md, "skill": uninstall_skill,
        "mcp": uninstall_mcp, "launchd": uninstall_launchd,
        "data": lambda c, d: uninstall_data(c, d, purge),
    }
    for name in UNINSTALL_ORDER:
        if name in chosen:
            steps[name](cfg, dry_run)
    if not dry_run and "launchd" in chosen and _daemon_up(cfg):
        print(f"  note: a memd started by hand still answers at {cfg.base_url}; stop it yourself")
    exe = Path(sys.executable)
    if "uv/tools/" in str(exe):
        print("  last step, run yourself: uv tool uninstall claude-mem")
    return 0


# --- doctor ----------------------------------------------------------------------------------------------

def doctor(cfg) -> int:
    ok = True

    def check(name: str, passed: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= passed
        print(f"  {'ok ' if passed else 'BAD'} {name}" + (f" — {detail}" if detail else ""))

    print("mem doctor")
    got = _claude("mcp", "get", "mem")
    check("mcp server `mem` registered", bool(got) and got.returncode == 0)
    settings_path = claude_dir() / "settings.json"
    settings = json.loads(settings_path.read_text()) if settings_path.exists() else {}
    for event in hook_config("mem"):
        present = any(_is_ours(h) for g in settings.get("hooks", {}).get(event, []) for h in g.get("hooks", []))
        check(f"hook {event}", present)
    md = claude_dir() / "CLAUDE.md"
    check("CLAUDE.md section", md.exists() and MARK_BEGIN in md.read_text())
    for name in _skill_names():
        check(f"skill {name}", (claude_dir() / "skills" / name / "SKILL.md").exists())
    check("daemon answers", _daemon_up(cfg), cfg.base_url)
    check("store exists", cfg.db_path.exists(), str(cfg.db_path))
    return 0 if ok else 1
