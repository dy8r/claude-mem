import os

import pytest
from conftest import prompt, reply, write_transcript

from memd import config, hooks, ingest, memory
from memd.db import Store
from memd.projects import Selection, matches
from mem import commands


def _session(projects_dir, dirname, sid, cwd, text):
    write_transcript(projects_dir / dirname / f"{sid}.jsonl", [
        prompt(text, "2026-10-01T10:00:00Z", cwd=cwd),
        reply([{"type": "text", "text": f"answer about {text}"}], "2026-10-01T10:00:01Z", cwd=cwd),
    ])


@pytest.fixture
def world(tmp_path, monkeypatch, projects_dir):
    monkeypatch.setenv("MEM_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MEM_PROJECTS_DIR", str(projects_dir))
    _session(projects_dir, "-nx-sandwich", "s1", "/nonexistent/work/sandwich", "billing flag")
    _session(projects_dir, "-nx-sandwich-streaming", "s2", "/nonexistent/work/sandwich-streaming", "stream buffer")
    _session(projects_dir, "-nx-terraform", "s3", "/nonexistent/work/terraform", "bucket policy")
    _session(projects_dir, "-nx-Documents", "s4", "/nonexistent/Documents", "french verbs")
    return projects_dir


def _indexed(cfg):
    rows = Store(cfg.db_path).conn().execute("SELECT DISTINCT p.name FROM sessions s JOIN projects p ON p.id = s.project_id")
    return sorted(r["name"] for r in rows)


def test_matches():
    assert matches("sandwich", "acme/sandwich", "/u/sandwich")
    assert not matches("sandwich", "sandwich-streaming", "/u/sandwich-streaming")
    assert matches("sandwich*", "sandwich-streaming", "/u/sandwich-streaming")
    assert matches("acme/*", "acme/terraform", "/u/terraform")
    assert matches("SANDWICH", "acme/sandwich", "/u/sandwich")
    assert not matches("", "x", "/x")


def test_selection_rules():
    assert Selection().allows("anything", "/x") and Selection().everything
    only = Selection(include=("sandwich", "terraform"))
    assert only.allows("org/sandwich", "/u/sandwich") and not only.allows("Documents", "/u/Documents")
    both = Selection(include=("org/*",), exclude=("terraform",))
    assert both.allows("org/sandwich", "/u/s") and not both.allows("org/terraform", "/u/t")


def test_config_save_keeps_other_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("MEM_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text('ticket_prefixes = ["HC"]\n')
    cfg = config.load()
    config.save(cfg, include_projects=["sandwich", 'we"ird'])
    again = config.load()
    assert again.include_projects == ["sandwich", 'we"ird'] and again.ticket_prefixes == ["HC"]
    config.save(again, include_projects=[])
    assert "include_projects" not in (tmp_path / "config.toml").read_text()


def test_index_with_projects_saves_selection_prunes_and_skips(world, capsys):
    assert commands.run(["index"]) == 0
    cfg = config.load()
    assert _indexed(cfg) == ["Documents", "sandwich", "sandwich-streaming", "terraform"]

    assert commands.run(["index", "--projects", "sandwich,terraform", "--dry-run"]) == 0
    assert _indexed(cfg) == ["Documents", "sandwich", "sandwich-streaming", "terraform"]  # dry run
    out = capsys.readouterr().out
    assert "would remove from the store: Documents" in out

    assert commands.run(["index", "--projects", "sandwich,terraform"]) == 0
    cfg = config.load()
    assert cfg.include_projects == ["sandwich", "terraform"]
    assert _indexed(cfg) == ["sandwich", "terraform"]

    # the saved selection holds for later runs and for new transcripts
    _session(world, "-nx-Documents", "s5", "/nonexistent/Documents", "more french")
    assert commands.run(["backfill"]) == 0
    assert _indexed(cfg) == ["sandwich", "terraform"]

    assert commands.run(["index", "--all"]) == 0
    assert config.load().include_projects == []
    assert len(_indexed(cfg)) == 4


def test_typo_in_projects_changes_nothing(world, capsys):
    commands.run(["index"])
    assert commands.run(["index", "--projects", "sandwhich"]) == 2
    assert "no project matches 'sandwhich'" in capsys.readouterr().err
    cfg = config.load()
    assert cfg.include_projects == [] and len(_indexed(cfg)) == 4


def test_prune_keeps_notes(world):
    commands.run(["index"])
    cfg = config.load()
    store = Store(cfg.db_path)
    pid = store.conn().execute("SELECT id FROM projects WHERE name = 'Documents'").fetchone()["id"]
    memory.remember(store, "decision", "Keep this", "approved", scope=f"project:{pid}", source_session_id="s4")
    commands.run(["index", "--exclude", "Documents"])
    assert "Documents" not in _indexed(cfg)
    assert store.conn().execute("SELECT COUNT(*) FROM notes WHERE project_id = ?", (pid,)).fetchone()[0] == 1


def test_hooks_skip_projects_left_out(store):
    sel = Selection(include=("sandwich",))
    out = hooks.handle(store, "session-start", {"session_id": "d1", "cwd": "/nonexistent/Documents",
                                                "transcript_path": "/t"}, selection=sel)
    assert out.startswith("Memory:")  # global policy still reaches the session
    hooks.handle(store, "prompt", {"session_id": "d1", "cwd": "/nonexistent/Documents"}, selection=sel)
    assert memory.board(store) == []
    assert store.conn().execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    hooks.handle(store, "session-start", {"session_id": "w1", "cwd": "/nonexistent/sandwich",
                                          "transcript_path": "/t"}, selection=sel)
    assert [r["session_id"] for r in memory.board(store)] == ["w1"]


def test_live_config_picks_up_a_new_selection(tmp_path, monkeypatch):
    monkeypatch.setenv("MEM_HOME", str(tmp_path))
    live = config.Live(config.load())
    assert live.get().include_projects == []
    config.save(config.load(), include_projects=["sandwich"])
    os.utime(tmp_path / "config.toml", (1, 1))  # make the change visible even within one mtime tick
    assert live.get().include_projects == ["sandwich"]


def test_moved_session_belongs_to_where_it_ended_up(world):
    write_transcript(world / "-nx-sandwich-streaming" / "moved.jsonl", [
        prompt("started in sandwich", "2026-10-01T10:00:00Z", cwd="/nonexistent/work/sandwich"),
        {"type": "relocated", "sessionId": "moved", "relocatedCwd": "/nonexistent/work/sandwich-streaming"},
        reply([{"type": "text", "text": "continued in streaming"}], "2026-10-01T10:00:01Z",
              cwd="/nonexistent/work/sandwich-streaming"),
    ])
    found = {p["name"]: p["sessions"] for p in ingest.discover(world)}
    assert found["sandwich-streaming"] == 2 and found["sandwich"] == 1
    for _ in range(2):  # a second run must not bring it back
        assert commands.run(["index", "--projects", "sandwich"]) == 0
        assert _indexed(config.load()) == ["sandwich"]


def test_ingester_skips_unselected_files(store, world):
    ing = ingest.Ingester(store, world, selection=Selection(include=("terraform",)))
    stats = ing.run()
    assert stats["files"] == 1 and stats["skipped"] == 3


def test_mem_config_sets_typed_values(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MEM_HOME", str(tmp_path))
    assert commands.run(["config", "recall_mode", "inject"]) == 0
    assert commands.run(["config", "recall_min_relevance", "1.5"]) == 0
    assert commands.run(["config", "background_distill", "true"]) == 0
    assert commands.run(["config", "recall_mode", "loud"]) == 2
    cfg = config.load()
    assert (cfg.recall_mode, cfg.recall_min_relevance, cfg.background_distill) == ("inject", 1.5, True)
