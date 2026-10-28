import json

import pytest

from memd import config
from mem import install


@pytest.fixture(autouse=True)
def no_real_launchctl(monkeypatch):
    """launchctl acts on the real login session; a test that reaches it would stop the real memd."""
    real_run = install.subprocess.run

    def guarded(cmd, *a, **kw):
        assert cmd[0] != "launchctl", f"test tried to run {cmd}"
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(install.subprocess, "run", guarded)


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    claude = tmp_path / "claude"
    claude.mkdir()
    monkeypatch.setenv("MEM_CLAUDE_DIR", str(claude))
    monkeypatch.setenv("MEM_LAUNCH_AGENTS_DIR", str(tmp_path / "LaunchAgents"))
    monkeypatch.setenv("MEM_HOME", str(tmp_path / "memhome"))
    monkeypatch.setenv("MEM_PORT", "7999")
    return claude


ORIGINAL_SETTINGS = {
    "model": "opus",
    "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "sh back-to-claude.sh"}]}]},
}


def _files(folder):
    return sorted(p.name for p in folder.iterdir())


def test_strip_claude_md():
    s = install.CLAUDE_MD_SECTION
    assert install.strip_claude_md(s) == ""
    assert install.strip_claude_md("# Mine\nkeep me\n\n" + s) == "# Mine\nkeep me\n"
    assert install.strip_claude_md("# Mine\n\n" + s + "\n## Later\nalso mine\n") == "# Mine\n\n## Later\nalso mine\n"
    assert install.strip_claude_md("# nothing of ours\n") is None
    assert install.strip_claude_md(install.MARK_BEGIN + "\nno end marker") is None


def test_install_then_uninstall_restores_everything(sandbox, capsys):
    cfg = config.load()
    (sandbox / "settings.json").write_text(json.dumps(ORIGINAL_SETTINGS, indent=2) + "\n")
    (sandbox / "CLAUDE.md").write_text("# My rules\nUse uv.\n")

    install.run(cfg, only="hooks,claude-md,skill")
    assert "SessionStart" in json.loads((sandbox / "settings.json").read_text())["hooks"]
    assert install.MARK_BEGIN in (sandbox / "CLAUDE.md").read_text()

    install.uninstall(cfg, dry_run=True, only="hooks,claude-md,skill")
    assert install.MARK_BEGIN in (sandbox / "CLAUDE.md").read_text()  # dry run changed nothing

    install.uninstall(cfg, only="hooks,claude-md,skill")
    assert json.loads((sandbox / "settings.json").read_text()) == ORIGINAL_SETTINGS
    assert (sandbox / "CLAUDE.md").read_text() == "# My rules\nUse uv.\n"
    assert not (sandbox / "skills" / "memory").exists()
    # one backup from install, one from uninstall, even within the same second
    assert len([n for n in _files(sandbox) if n.startswith("settings.json.bak-")]) == 2
    pre_install = sorted(n for n in _files(sandbox) if n.startswith("settings.json.bak-"))[0]
    assert json.loads((sandbox / pre_install).read_text()) == ORIGINAL_SETTINGS
    assert any(n.startswith("CLAUDE.md.bak-") for n in _files(sandbox))

    capsys.readouterr()
    install.uninstall(cfg, only="hooks,claude-md,skill")  # second run is a no-op
    out = capsys.readouterr().out
    assert "no mem hooks" in out and "no mem section" in out and "no " in out


def test_uninstall_deletes_claude_md_it_created(sandbox):
    cfg = config.load()
    install.run(cfg, only="claude-md")
    install.uninstall(cfg, only="claude-md")
    assert not (sandbox / "CLAUDE.md").exists()
    assert any(n.startswith("CLAUDE.md.bak-") for n in _files(sandbox))


def test_settings_without_hooks_key_come_back_without_one(sandbox):
    cfg = config.load()
    (sandbox / "settings.json").write_text(json.dumps({"model": "opus"}))
    install.run(cfg, only="hooks")
    install.uninstall(cfg, only="hooks")
    assert json.loads((sandbox / "settings.json").read_text()) == {"model": "opus"}


def test_edited_skill_is_backed_up_not_lost(sandbox):
    cfg = config.load()
    install.run(cfg, only="skill")
    (sandbox / "skills" / "memory" / "SKILL.md").write_text("my edits")
    install.uninstall(cfg, only="skill")
    backups = [p for p in (sandbox / "skills").iterdir() if p.name.startswith("memory.bak-")]
    assert not (sandbox / "skills" / "memory").exists()
    assert len(backups) == 1 and (backups[0] / "SKILL.md").read_text() == "my edits"


def test_store_is_kept_unless_purged(sandbox, tmp_path):
    cfg = config.load()
    cfg.home.mkdir()
    (cfg.home / "mem.db").write_bytes(b"x" * 10)
    install.uninstall(cfg, only="data")
    assert (cfg.home / "mem.db").exists()
    install.uninstall(cfg, dry_run=True, purge=True, only="data")
    assert (cfg.home / "mem.db").exists()
    install.uninstall(cfg, purge=True, only="data")
    assert not cfg.home.exists()


def test_purge_refuses_a_folder_that_is_not_a_store(sandbox, tmp_path, monkeypatch):
    odd = tmp_path / "documents"
    odd.mkdir()
    (odd / "thesis.txt").write_text("precious")
    monkeypatch.setenv("MEM_HOME", str(odd))
    install.uninstall(config.load(), purge=True, only="data")
    assert (odd / "thesis.txt").exists()


def test_launchd_plist_removed(sandbox, tmp_path):
    cfg = config.load()
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    plist = agents / f"{install.LABEL}.plist"
    plist.write_bytes(b"<plist/>")
    install.uninstall(cfg, only="launchd")
    assert not plist.exists()


def test_unknown_component_is_rejected(sandbox):
    assert install.uninstall(config.load(), only="hooks,everything") == 2


def test_skill_update_keeps_backups_out_of_the_skill_folder(sandbox):
    cfg = config.load()
    install.run(cfg, only="skill")
    (sandbox / "skills" / "memory" / "SKILL.md").write_text("older shipped version")
    install.run(cfg, only="skill")
    assert _files(sandbox / "skills" / "memory") == ["SKILL.md"]
    assert list((cfg.home / "backups" / "skills" / "memory").iterdir())
    install.uninstall(cfg, only="skill")
    assert not [p for p in (sandbox / "skills").iterdir() if p.name.startswith("memory")]  # deleted, not kept as edited


def test_agents_install_and_uninstall(sandbox):
    cfg = config.load()
    install.run(cfg, only="agents")
    assert "name: main" in (sandbox / "agents" / "main.md").read_text()
    install.uninstall(cfg, only="agents")
    assert not (sandbox / "agents" / "main.md").exists()
