import json
import tomllib

import pytest

from memd import codex, config, hooks, ingest, memory, projects
from mem import install

UUID = "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"


def line(type_, payload, ts="2026-10-28T10:00:00.000Z"):
    return json.dumps({"timestamp": ts, "type": type_, "payload": payload})


def rollout(home, cwd="/nonexistent/shop", name=None):
    path = home / "sessions" / "2026" / "10" / "28" / (name or f"rollout-2026-10-28T10-00-00-{UUID}.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    msg = lambda role, text, kind: {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}  # noqa: E731
    path.write_text("\n".join([
        line("session_meta", {"id": UUID, "cwd": cwd, "cli_version": "0.165.0", "history_mode": "paginated",
                              "git": {"branch": "ABC-9/retry-fix", "repository_url": "git@github.com:acme/shop.git"}}),
        line("turn_context", {"turn_id": "t1", "cwd": cwd, "model": "gpt-5"}),
        line("response_item", msg("user", "# AGENTS.md instructions for /x\n\n<INSTRUCTIONS>be nice", "input_text")),
        line("response_item", msg("user", "<environment_context>cwd</environment_context>", "input_text")),
        line("response_item", msg("user", "why does the webhook retry test flake?", "input_text")),
        line("event_msg", {"type": "user_message", "message": "why does the webhook retry test flake?"}),
        line("response_item", {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Likely a clock race."}]}),
        line("response_item", {"type": "function_call", "namespace": "mcp__mem", "name": "search",
                               "arguments": json.dumps({"query": "webhook retry flaky"}), "call_id": "c1"}),
        line("response_item", {"type": "function_call_output", "call_id": "c1", "output": "...big..."}),
        line("response_item", {"type": "function_call", "name": "shell",
                               "arguments": json.dumps({"command": ["pytest", "-k", "retry"]}), "call_id": "c2"}),
        line("response_item", {"type": "custom_tool_call", "name": "apply_patch", "call_id": "c3",
                               "input": "*** Begin Patch\n*** Update File: src/webhook.py\n@@\n-x\n+y\n*** End Patch"}),
        line("response_item", msg("assistant", "Froze the clock; the retry test is stable now.", "output_text")),
        line("response_item", msg("user", "great, open a PR", "input_text")),
    ]) + "\n")
    return path


@pytest.fixture
def codex_home(tmp_path, monkeypatch):
    home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home


def test_parser_reads_turns_tools_and_files(store, codex_home, projects_dir):
    path = rollout(codex_home)
    assert codex.session_id(path) == UUID
    ing = ingest.Ingester(store, projects_dir, codex_home=codex_home)
    assert ing.ingest_file(path) == 3
    conn = store.conn()
    rows = conn.execute("SELECT turn_index, role, text, tools_used, files_touched FROM chunks WHERE session_id = ? ORDER BY id",
                        (UUID,)).fetchall()
    assert [(r["turn_index"], r["role"]) for r in rows] == [(0, "user"), (0, "assistant"), (1, "user")]
    assert rows[0]["text"] == "why does the webhook retry test flake?"  # injected context is not a prompt
    a = rows[1]
    assert "[thinking] Likely a clock race." in a["text"] and "[mcp__mem__search] webhook retry flaky" in a["text"]
    assert "[shell] pytest -k retry" in a["text"] and "Froze the clock" in a["text"] and "...big..." not in a["text"]
    assert json.loads(a["files_touched"]) == ["src/webhook.py"]
    s = conn.execute("SELECT entrypoint, branch, cwd FROM sessions WHERE id = ?", (UUID,)).fetchone()
    assert s["entrypoint"] == "codex" and s["branch"] == "ABC-9/retry-fix" and s["cwd"] == "/nonexistent/shop"
    assert ing.ingest_file(path) == 0


def test_codex_sessions_join_the_index_and_follow_the_selection(store, codex_home, projects_dir):
    rollout(codex_home, cwd="/nonexistent/shop")
    rollout(codex_home, cwd="/nonexistent/Documents", name="rollout-2026-10-28T11-00-00-0199a1b2-c3d4-7e5f-8a9b-000000000000.jsonl")
    stats = ingest.Ingester(store, projects_dir, codex_home=codex_home,
                            selection=projects.Selection(include=("shop",))).run()
    assert stats["files"] == 1 and stats["skipped"] == 1
    assert {p["name"] for p in ingest.discover(projects_dir, codex_home)} == {"shop", "Documents"}


def test_codex_apply_patch_shows_on_the_board(store):
    payload = {"session_id": UUID, "cwd": "/nonexistent/shop", "transcript_path": "/t"}
    hooks.handle(store, "session-start", payload)
    hooks.handle(store, "file-touched", {**payload, "tool_name": "apply_patch",
                                         "tool_input": {"input": "*** Update File: src/a.py\n*** Add File: /abs/b.py\n"}})
    assert memory.board(store)[0]["files"] == ["/nonexistent/shop/src/a.py", "/abs/b.py"]


@pytest.fixture
def sandbox(tmp_path, monkeypatch, codex_home):
    monkeypatch.setenv("MEM_CLAUDE_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("MEM_AGENTS_SKILLS_DIR", str(tmp_path / "agents-skills"))
    monkeypatch.setenv("MEM_LAUNCH_AGENTS_DIR", str(tmp_path / "LaunchAgents"))
    monkeypatch.setenv("MEM_HOME", str(tmp_path / "memhome"))
    monkeypatch.setenv("MEM_PORT", "7999")
    codex_home.mkdir()
    return codex_home


def test_codex_install_round_trip(sandbox, tmp_path):
    original = 'model = "gpt-5"\n\n[mcp_servers.other]\nurl = "http://x/mcp"\n'
    (sandbox / "config.toml").write_text(original)
    (sandbox / "hooks.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "say done"}]}]}}))
    cfg = config.load()
    assert install.run(cfg, only="codex") == 0
    conf = tomllib.loads((sandbox / "config.toml").read_text())
    assert conf["mcp_servers"]["mem"]["url"] == "http://127.0.0.1:7999/mcp" and conf["mcp_servers"]["other"]
    hooks_json = json.loads((sandbox / "hooks.json").read_text())["hooks"]
    assert hooks_json["Stop"][0]["hooks"][0]["command"] == "say done"
    assert hooks_json["SessionStart"][0]["hooks"][0]["command"].endswith("mem hook session-start")
    assert hooks_json["UserPromptSubmit"][0]["hooks"][0]["timeout"] == 3
    assert "mem:begin" in (sandbox / "AGENTS.md").read_text()
    skills = tmp_path / "agents-skills"
    assert (skills / "mem-save" / "SKILL.md").exists()
    assert "allow_implicit_invocation: false" in (skills / "mem-review" / "agents" / "openai.yaml").read_text()
    install.run(cfg, only="codex")  # idempotent
    assert (sandbox / "config.toml").read_text().count("[mcp_servers.mem]") == 1
    install.uninstall(cfg, only="codex")
    assert (sandbox / "config.toml").read_text() == original
    assert json.loads((sandbox / "hooks.json").read_text()) == {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "say done"}]}]}}
    assert not (sandbox / "AGENTS.md").exists() and not (skills / "mem-save").exists()


def test_codex_not_installed_by_default_when_absent(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "nope"))
    monkeypatch.setattr(install.shutil, "which", lambda name: None)
    assert not install.codex_detected()


def test_approved_policy_reaches_codex_agents_md_too(store, sandbox, tmp_path):
    from memd import claude_md, review
    (tmp_path / "claude").mkdir(exist_ok=True)
    (tmp_path / "claude" / "CLAUDE.md").write_text(claude_md.SECTION)
    (sandbox / "AGENTS.md").write_text("# Codex rules\n\n" + claude_md.SECTION)
    memory.remember(store, "policy", "Rebase, never merge", "always rebase", source_session_id="s1")
    item = review.pending(store)[0]
    res = review.decide(store, item["id"], "approve", backup_dir=tmp_path / "bk")
    assert "AGENTS.md" in res["mirrored_to"] and "CLAUDE.md" in res["mirrored_to"]
    assert "Rebase, never merge" in (sandbox / "AGENTS.md").read_text()
    assert (sandbox / "AGENTS.md").read_text().startswith("# Codex rules")
