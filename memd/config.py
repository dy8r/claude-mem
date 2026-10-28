"""Paths and settings. Every path can be overridden by env so tests never touch the real store."""

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Config:
    home: Path
    projects_dir: Path
    host: str = "127.0.0.1"
    port: int = 7077
    pack_budget_tokens: int = 8000
    ticket_prefixes: list[str] = field(default_factory=list)
    ingest_interval_s: float = 10.0

    @property
    def db_path(self) -> Path:
        return self.home / "mem.db"

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"


def load() -> Config:
    home = Path(os.environ.get("MEM_HOME", Path.home() / ".claude-mem"))
    projects_dir = Path(os.environ.get("MEM_PROJECTS_DIR", Path.home() / ".claude" / "projects"))
    cfg = Config(home=home, projects_dir=projects_dir)
    toml_path = home / "config.toml"
    if toml_path.exists():
        data = tomllib.loads(toml_path.read_text())
        for key in ("host", "port", "pack_budget_tokens", "ticket_prefixes", "ingest_interval_s"):
            if key in data:
                setattr(cfg, key, data[key])
    if "MEM_PORT" in os.environ:
        cfg.port = int(os.environ["MEM_PORT"])
    return cfg
