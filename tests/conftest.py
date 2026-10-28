import json
from pathlib import Path

import pytest

from memd.db import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "mem.db")


@pytest.fixture
def projects_dir(tmp_path):
    d = tmp_path / "projects"
    d.mkdir()
    return d


def rec(type_, content, ts, cwd="/nonexistent/repo", branch="main", **extra):
    base = {"type": type_, "timestamp": ts, "cwd": cwd, "gitBranch": branch, "sessionId": "s",
            "entrypoint": "cli", "isSidechain": False, "message": {"role": type_, "content": content}}
    base.update(extra)
    return base


def prompt(text, ts, **kw):
    kw.setdefault("origin", {"kind": "human"})
    return rec("user", text, ts, **kw)


def reply(blocks, ts, **kw):
    return rec("assistant", blocks, ts, **kw)


def tool_result(ts, **kw):
    return rec("user", [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}], ts, **kw)


def write_transcript(path: Path, records, mode="w"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode) as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")


@pytest.fixture(autouse=True)
def no_real_codex(tmp_path, monkeypatch):
    """Never read the real ~/.codex from a test."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
