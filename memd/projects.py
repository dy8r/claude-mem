"""Project identity: sha1 of the normalised git remote URL, falling back to the main checkout's path.

Worktrees resolve to their main repo, so every worktree of one repo is one project. Worktrees that
have since been deleted still resolve: we walk up to the nearest existing ancestor and ask git there.
"""

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True)
class Project:
    id: str
    name: str
    root_path: str
    remote_url: str | None
    worktree: str | None  # the worktree path when cwd is inside a linked worktree


def _git(cwd: str, *args: str) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", cwd, *args], capture_output=True, text=True, timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def normalise_remote(url: str) -> str:
    """git@github.com:org/repo.git and https://github.com/org/repo both become github.com/org/repo."""
    u = url.strip()
    u = re.sub(r"^[a-z+]+://", "", u)
    u = re.sub(r"^[^@/]+@", "", u)
    u = u.replace(":", "/", 1) if re.match(r"^[^/]+:[^/]", u) else u
    u = re.sub(r"\.git/?$", "", u).rstrip("/")
    return u.lower()


def _id(key: str) -> str:
    return hashlib.sha1(key.encode()).hexdigest()[:16]


_WORKTREE_DIR = re.compile(r"^(.*?)/\.claude/worktrees/([^/]+)")


@lru_cache(maxsize=2048)
def resolve(cwd: str) -> Project:
    path = os.path.realpath(os.path.expanduser(cwd)) if cwd else "/"
    probe = Path(path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent

    worktree = None
    m = _WORKTREE_DIR.match(path)
    if m:
        worktree = f"{m.group(1)}/.claude/worktrees/{m.group(2)}"

    toplevel = _git(str(probe), "rev-parse", "--show-toplevel") if probe.exists() else None
    if toplevel is None:
        root = m.group(1) if m else path
        return Project(_id(root), os.path.basename(root) or root, root, None, worktree)

    common = _git(str(probe), "rev-parse", "--path-format=absolute", "--git-common-dir")
    root = toplevel
    if common and os.path.basename(common) == ".git":
        root = os.path.dirname(common)
    if probe == Path(path) and os.path.realpath(toplevel) != os.path.realpath(root):
        worktree = toplevel
    elif probe != Path(path) and m is None:
        # cwd is gone and is not a Claude worktree; the ancestor's repo is not necessarily ours.
        return Project(_id(path), os.path.basename(path), path, None, None)

    remote = _git(root, "config", "--get", "remote.origin.url")
    if remote:
        norm = normalise_remote(remote)
        name = "/".join(norm.split("/")[-2:])
        return Project(_id(norm), name, root, remote, worktree)
    return Project(_id(root), os.path.basename(root), root, None, worktree)


def current_branch(cwd: str) -> str | None:
    if not cwd or not os.path.isdir(cwd):
        return None
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    return None if branch in (None, "HEAD") else branch


def upsert(conn, project: Project, now: str) -> None:
    conn.execute(
        """INSERT INTO projects(id, name, root_path, remote_url, updated_at) VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET name = excluded.name, root_path = excluded.root_path,
             remote_url = COALESCE(excluded.remote_url, projects.remote_url), updated_at = excluded.updated_at""",
        (project.id, project.name, project.root_path, project.remote_url, now),
    )


def matches(pattern: str, name: str, root_path: str) -> bool:
    """'sandwich' matches acme/sandwich (repo name), but not sandwich-streaming; globs and full
    names ('acme/*', 'acme/sandwich') and paths ('~/Documents/fr') work too."""
    from fnmatch import fnmatch

    p = pattern.strip().lower().rstrip("/")
    if not p:
        return False
    root = root_path.rstrip("/")
    candidates = {name.lower(), name.lower().split("/")[-1], root.lower(), os.path.basename(root).lower()}
    if p.startswith(("~", "/")):
        return os.path.realpath(os.path.expanduser(p)) == os.path.realpath(root)
    return any(fnmatch(c, p) for c in candidates)


@dataclass(frozen=True)
class Selection:
    """Which projects memd indexes. No include list means every project; exclude always wins."""

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    @classmethod
    def from_config(cls, cfg) -> "Selection":
        return cls(tuple(cfg.include_projects or ()), tuple(cfg.exclude_projects or ()))

    def allows(self, name: str, root_path: str) -> bool:
        if any(matches(p, name, root_path) for p in self.exclude):
            return False
        return not self.include or any(matches(p, name, root_path) for p in self.include)

    def allows_project(self, project: "Project") -> bool:
        return self.allows(project.name, project.root_path)

    @property
    def everything(self) -> bool:
        return not self.include and not self.exclude
