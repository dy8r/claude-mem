import json

import pytest
from conftest import prompt, reply, write_transcript

from memd import hooks, ingest, memory, pack, projects, search
from mem.install import merge_hooks, hook_config


def test_ledger_search_finds_the_turn(store, projects_dir):
    path = projects_dir / "-repo" / "s1.jsonl"
    write_transcript(path, [
        prompt("why is billing behind a feature flag?", "2026-10-01T10:00:00Z"),
        reply([{"type": "text", "text": "Because the Stripe migration is half done; the flag gates the new path."}],
              "2026-10-01T10:00:01Z"),
        prompt("unrelated question about css", "2026-10-02T10:00:00Z"),
    ])
    ingest.Ingester(store, projects_dir).ingest_file(path)
    rows = search.search_ledger(store.conn(), "why is billing a feature flag")
    assert rows and rows[0]["session_id"] == "s1" and rows[0]["turn"] == 0
    assert "«" in rows[0]["excerpt"]
    assert search.search_ledger(store.conn(), "the of and") == []  # stopwords only


def test_remember_gates_policy_and_requires_source(store):
    with pytest.raises(memory.MemError):
        memory.remember(store, "decision", "Chose X", "because Y")  # no source
    res = memory.remember(store, "policy", "Rebase, never merge", "Always rebase.", source_session_id="s1")
    assert res["status"] == "proposed" and "proposal_id" in res
    assert store.conn().execute("SELECT COUNT(*) FROM review_queue").fetchone()[0] == 1
    mine = memory.remember(store, "policy", "Rebase, never merge", "Always rebase.", typed_by_user=True)
    assert mine["status"] == "active"
    d = memory.remember(store, "decision", "Chose FTS first", "Vectors later.", source_session_id="s1")
    assert d["status"] == "active"


def test_notes_search_excludes_superseded_and_proposed(store):
    old = memory.remember(store, "decision", "Use Redis for the queue", "chosen in March", source_session_id="s1")
    memory.remember(store, "policy", "Queue policy proposal", "queue things", source_session_id="s1")
    store.conn().execute("UPDATE notes SET status = 'superseded', superseded_by = 'x' WHERE id = ?", (old["id"],))
    assert search.search_notes(store.conn(), "queue") == []
    hist = search.search_notes(store.conn(), "queue", include_history=True)
    assert [n["id"] for n in hist] == [old["id"]] and hist[0]["superseded_by"] == "x"


def test_hot_pack_order_and_budget(store):
    memory.remember(store, "policy", "Rebase, never merge", "Always rebase.", typed_by_user=True)
    memory.remember(store, "gotcha", "Snapshot drifts", "run make db-snapshot", scope="project:p1",
                    source_session_id="s1")
    for sid in ("a", "b"):
        hooks._register(store, {"session_id": sid, "cwd": "/nonexistent/p1", "transcript_path": "/t"})
    pid = store.conn().execute("SELECT project_id FROM board WHERE session_id = 'a'").fetchone()[0]
    store.conn().execute("UPDATE notes SET project_id = ? WHERE kind = 'gotcha'", (pid,))
    text = pack.build(store, pid, "a", 8000, "repo")
    assert text.startswith("Memory: call mcp__mem__search")
    assert "This session's id: a." in text
    i_policy, i_project, i_board = (text.index("Rebase"), text.index("Snapshot drifts"), text.index("session b"))
    assert i_policy < i_project < i_board
    assert "session a " not in text  # never list yourself as a sibling
    tiny = pack.build(store, pid, "a", 60, "repo")
    assert len(tiny) // 4 <= 70 and "Snapshot drifts" not in tiny


def test_hooks_track_files_and_release(store):
    payload = {"session_id": "s9", "cwd": "/nonexistent/repo", "transcript_path": "/t"}
    out = hooks.handle(store, "session-start", payload)
    assert out.startswith("Memory:")
    hooks.handle(store, "file-touched", {**payload, "tool_input": {"file_path": "/nonexistent/repo/a.py"}})
    hooks.handle(store, "file-touched", {**payload, "tool_input": {"file_path": "/nonexistent/repo/a.py"}})
    rows = memory.board(store)
    assert rows[0]["files"] == ["/nonexistent/repo/a.py"]
    assert hooks.handle(store, "prompt", payload) == ""
    hooks.handle(store, "session-end", payload)
    assert memory.board(store) == []
    assert hooks.handle(store, "no-such-event", payload) == ""


def test_ticket_from_branch():
    assert hooks._ticket("HC-2142/assistant-resources") == "HC-2142"
    assert hooks._ticket("hc-2727-referral-pdf") == "HC-2727"
    assert hooks._ticket("claude/forms-grouping-enterprise-238e31") is None
    assert hooks._ticket("claude/pr-4215-review-3b31b6") is None
    assert hooks._ticket(None) is None


def test_prompt_hook_registers_a_session_the_daemon_missed(store):
    hooks.handle(store, "prompt", {"session_id": "late", "cwd": "/nonexistent/repo", "transcript_path": "/t"})
    assert [r["session_id"] for r in memory.board(store)] == ["late"]


def test_claim_sets_task(store):
    hooks.handle(store, "session-start", {"session_id": "c1", "cwd": "/nonexistent/repo", "transcript_path": "/t"})
    memory.claim(store, "c1", "reviewing PR 42")
    assert memory.board(store)[0]["task"] == "reviewing PR 42"
    with pytest.raises(memory.MemError):
        memory.claim(store, "nobody", "x")


def test_merge_hooks_is_idempotent_and_keeps_other_hooks():
    existing = {
        "model": "opus",
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "sh back-to-claude.sh"}]}],
                  "SessionStart": [{"hooks": [{"type": "command", "command": "/old/bin/mem",
                                                "args": ["hook", "session-start"]}]}]},
    }
    once = merge_hooks(existing, hook_config("/new/bin/mem"))
    twice = merge_hooks(once, hook_config("/new/bin/mem"))
    assert once == twice
    assert once["model"] == "opus"
    assert once["hooks"]["Stop"] == existing["hooks"]["Stop"]
    starts = [h for g in once["hooks"]["SessionStart"] for h in g["hooks"]]
    assert [h["command"] for h in starts] == ["/new/bin/mem"]
    assert json.dumps(once)  # serialisable


def test_pre_compact_checkpoint_and_compacted_start(store, projects_dir):
    path = projects_dir / "-repo" / "c1.jsonl"
    write_transcript(path, [prompt("set the retry limit to 7 in billing", "2026-10-01T10:00:00Z"),
                            reply([{"type": "text", "text": "done"}], "2026-10-01T10:00:01Z")])
    payload = {"session_id": "c1", "cwd": "/nonexistent/repo", "transcript_path": str(path)}
    hooks.handle(store, "session-start", payload)
    hooks.handle(store, "file-touched", {**payload, "tool_input": {"file_path": "/nonexistent/repo/billing.py"}})
    ing = ingest.Ingester(store, projects_dir)
    assert hooks.handle(store, "pre-compact", {**payload, "trigger": "auto"},
                        ingest=lambda p: ing.ingest_file(__import__("pathlib").Path(p))) == ""
    rows = search.search_ledger(store.conn(), "retry limit billing", session_id="c1")
    texts = " ".join(r["excerpt"] for r in rows)
    assert "checkpoint before compaction" in texts or any(r["turn"] == -1 for r in rows)
    cp = store.conn().execute("SELECT text FROM chunks WHERE session_id = 'c1' AND turn_index = -1").fetchone()[0]
    assert "billing.py" in cp and "set the retry limit to 7" in cp
    # a later tail pass rewrites the open turn but keeps the checkpoint
    write_transcript(path, [reply([{"type": "text", "text": "more"}], "2026-10-01T10:00:02Z")], mode="a")
    ing.ingest_file(path)
    assert store.conn().execute("SELECT COUNT(*) FROM chunks WHERE session_id = 'c1' AND turn_index = -1").fetchone()[0] == 1
    out = hooks.handle(store, "session-start", {**payload, "source": "compact"})
    assert "just compacted" in out and "session_id 'c1'" in out


def test_workers_without_a_session_start_register_by_claiming(store):
    # an orchestrator's two workers, each in its own worktree of the same repo
    for part, wt in (("api", "/nonexistent/shop/.claude/worktrees/abc-1-api"), ("ui", "/nonexistent/shop/.claude/worktrees/abc-1-ui")):
        res = memory.claim(store, f"worker-ABC-1-{part}", f"ABC-1 {part} part", worktree=wt, branch=f"ABC-1/{part}",
                           ticket="ABC-1")
        assert res["ok"] and "registered" in res["summary"]
    rows = {r["session_id"]: r for r in memory.board(store)}
    assert set(rows) == {"worker-ABC-1-api", "worker-ABC-1-ui"}
    pid = store.conn().execute("SELECT DISTINCT project_id FROM board").fetchall()
    assert len(pid) == 1  # both worktrees are one project, so each sees the other
    assert [r["session_id"] for r in memory.board(store, pid[0][0], exclude_session="worker-ABC-1-api")] == ["worker-ABC-1-ui"]
    assert memory.claim(store, "worker-ABC-1-api", "ABC-1 api part: tests")["summary"].startswith("claimed")
    with pytest.raises(memory.MemError):
        memory.claim(store, "stranger", "no place given")
    with pytest.raises(memory.MemError):
        memory.claim(store, "outsider", "x", cwd="/nonexistent/other", selection=projects.Selection(include=("shop",)))
