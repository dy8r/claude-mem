"""Paths and settings. Every path can be overridden by env so tests never touch the real store.

Settings live in ~/.claude-mem/config.toml. `mem index --projects` writes the project selection there,
and the daemon re-reads the file when it changes, so a new selection applies without a restart.
"""

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

KEYS = ("host", "port", "pack_budget_tokens", "ticket_prefixes", "ingest_interval_s",
        "include_projects", "exclude_projects",
        "background_distill", "distill_model", "distill_budget_usd", "distill_min_user_turns", "claude_bin",
        "recall_mode", "recall_min_similarity", "recall_min_relevance", "pr_poll_interval_s", "nightly_hour",
        "index_codex")


@dataclass
class Config:
    home: Path
    projects_dir: Path
    codex_home: Path = field(default_factory=lambda: Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")))
    index_codex: bool = True              # also index OpenAI Codex sessions ($CODEX_HOME/sessions)
    host: str = "127.0.0.1"
    port: int = 7077
    pack_budget_tokens: int = 8000
    ticket_prefixes: list[str] = field(default_factory=list)
    ingest_interval_s: float = 10.0
    include_projects: list[str] = field(default_factory=list)  # empty = every project
    exclude_projects: list[str] = field(default_factory=list)
    # Distillation turns sessions into notes. By default a Claude Code session does it in the app, through
    # the mem tools (/mem-save, /mem-distill). background_distill = true also has memd run one headless
    # `claude -p` per finished session; that needs the claude CLI logged in (see memd/distill.py).
    background_distill: bool = False
    distill_model: str = "sonnet"
    distill_budget_usd: float = 0.50  # per call; passed to --max-budget-usd
    distill_min_user_turns: int = 2   # shorter sessions are not worth a model call
    claude_bin: str = ""              # empty: find `claude` on PATH
    # Proactive recall on each prompt (memd/recall.py): "off", "log" (record only) or "inject".
    recall_mode: str = "log"
    recall_min_similarity: float = 0.60   # vector pre-filter
    recall_min_relevance: float = 0.0     # cross-encoder gate
    pr_poll_interval_s: int = 300         # gh polling for merged PRs
    nightly_hour: int = 3                 # consolidation runs once a day after this local hour

    @property
    def db_path(self) -> Path:
        return self.home / "mem.db"

    @property
    def toml_path(self) -> Path:
        return self.home / "config.toml"

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"


def load() -> Config:
    home = Path(os.environ.get("MEM_HOME", Path.home() / ".claude-mem"))
    projects_dir = Path(os.environ.get("MEM_PROJECTS_DIR", Path.home() / ".claude" / "projects"))
    cfg = Config(home=home, projects_dir=projects_dir)
    if cfg.toml_path.exists():
        data = tomllib.loads(cfg.toml_path.read_text())
        for key in KEYS:
            if key in data:
                setattr(cfg, key, data[key])
    if "MEM_PORT" in os.environ:
        cfg.port = int(os.environ["MEM_PORT"])
    return cfg


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)  # a JSON string is a valid TOML basic string
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise TypeError(f"cannot write {type(value).__name__} to config.toml")


def save(cfg: Config, **updates) -> None:
    """Set keys in config.toml, keeping any others already there. Empty lists remove the key."""
    data = tomllib.loads(cfg.toml_path.read_text()) if cfg.toml_path.exists() else {}
    for key, value in updates.items():
        if key not in KEYS:
            raise KeyError(key)
        setattr(cfg, key, value)
        if value in ([], None):
            data.pop(key, None)
        else:
            data[key] = value
    cfg.home.mkdir(parents=True, exist_ok=True)
    text = "".join(f"{k} = {_toml_value(v)}\n" for k, v in data.items())
    cfg.toml_path.write_text(text)


class Live:
    """The current config, re-read when config.toml changes. For the long-running daemon."""

    def __init__(self, initial: Config):
        self._cfg = initial
        self._mtime = self._stat()

    def _stat(self) -> float | None:
        try:
            return self._cfg.toml_path.stat().st_mtime
        except OSError:
            return None

    def get(self) -> Config:
        mtime = self._stat()
        if mtime != self._mtime:
            fresh = load()
            fresh.port, fresh.host = self._cfg.port, self._cfg.host  # the listening socket does not move
            self._cfg, self._mtime = fresh, mtime
        return self._cfg
