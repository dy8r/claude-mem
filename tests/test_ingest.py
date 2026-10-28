import json

from conftest import prompt, reply, tool_result, write_transcript

from memd import ingest


def _chunks(store, session_id):
    return store.conn().execute(
        "SELECT turn_index, role, text, tools_used, files_touched FROM chunks WHERE session_id = ? ORDER BY turn_index, id",
        (session_id,),
    ).fetchall()


def test_turns_become_user_and_assistant_chunks(store, projects_dir):
    path = projects_dir / "-repo" / "s1.jsonl"
    write_transcript(path, [
        {"type": "ai-title", "aiTitle": "Flaky webhook test", "sessionId": "s1"},
        prompt("why is the webhook retry test flaky?", "2026-10-01T10:00:00Z"),
        reply([{"type": "thinking", "thinking": "Probably a clock race."},
               {"type": "text", "text": "Looking at the retry loop."},
               {"type": "tool_use", "name": "Edit", "input": {"file_path": "/repo/src/webhook.py"}}],
              "2026-10-01T10:00:05Z"),
        tool_result("2026-10-01T10:00:06Z"),
        reply([{"type": "text", "text": "Fixed: froze the clock."}], "2026-10-01T10:00:09Z"),
        prompt("<task-notification>agent done</task-notification>", "2026-10-01T10:01:00Z", origin={"kind": "task-notification"}),
        prompt("skill body", "2026-10-01T10:01:01Z", isMeta=True),
    ])
    n =ingest.Ingester(store, projects_dir).ingest_file(path)
    rows = _chunks(store, "s1")
    assert n == 3
    assert [(r["turn_index"], r["role"]) for r in rows] == [(0, "user"), (0, "assistant"), (1, "tool")]
    assistant = rows[1]
    assert "[thinking] Probably a clock race." in assistant["text"]
    assert "[Edit] /repo/src/webhook.py" in assistant["text"]
    assert "Fixed: froze the clock." in assistant["text"]
    assert json.loads(assistant["tools_used"]) == ["Edit"]
    assert json.loads(assistant["files_touched"]) == ["/repo/src/webhook.py"]
    title = store.conn().execute("SELECT title FROM sessions WHERE id = 's1'").fetchone()["title"]
    assert title == "Flaky webhook test"


def test_incremental_ingest_rewrites_only_the_open_turn(store, projects_dir):
    path = projects_dir / "-repo" / "s2.jsonl"
    ing = ingest.Ingester(store, projects_dir)
    write_transcript(path, [
        prompt("first question", "2026-10-01T10:00:00Z"),
        reply([{"type": "text", "text": "first answer"}], "2026-10-01T10:00:01Z"),
        prompt("second question", "2026-10-01T10:01:00Z"),
        reply([{"type": "text", "text": "partial"}], "2026-10-01T10:01:01Z"),
    ])
    ing.ingest_file(path)
    assert ing.ingest_file(path) == 0  # unchanged file is a no-op
    write_transcript(path, [reply([{"type": "text", "text": "more of the second answer"}], "2026-10-01T10:01:02Z"),
                            prompt("third question", "2026-10-01T10:02:00Z")], mode="a")
    ing.ingest_file(path)
    rows = _chunks(store, "s2")
    assert [(r["turn_index"], r["role"]) for r in rows] == [
        (0, "user"), (0, "assistant"), (1, "user"), (1, "assistant"), (2, "user")]
    assert "partial" in rows[3]["text"] and "more of the second answer" in rows[3]["text"]
    # a full re-ingest from scratch gives the same chunks
    fresh = ingest.Ingester(type(store)(store.path.with_name("fresh.db")), projects_dir)
    fresh.ingest_file(path)
    assert [tuple(r) for r in _chunks(fresh.store, "s2")] == [tuple(r) for r in rows]


def test_long_turn_splits_into_segments_and_keeps_its_tail(store, projects_dir):
    path = projects_dir / "-repo" / "s6.jsonl"
    steps = [reply([{"type": "text", "text": f"step {i} " + "x" * 900}], f"2026-10-01T10:00:{i:02d}Z") for i in range(12)]
    steps.append(reply([{"type": "text", "text": "final finding: the cache key omits the tenant"}], "2026-10-01T10:00:59Z"))
    write_transcript(path, [prompt("one long agentic task", "2026-10-01T10:00:00Z"), *steps])
    ingest.Ingester(store, projects_dir).ingest_file(path)
    rows = _chunks(store, "s6")
    assistant = [r for r in rows if r["role"] == "assistant"]
    assert len(assistant) >= 4 and {r["turn_index"] for r in rows} == {0}
    assert all(len(r["text"]) <= 3200 for r in assistant)
    assert "cache key omits the tenant" in assistant[-1]["text"]


def test_partial_last_line_waits_for_next_pass(store, projects_dir):
    path = projects_dir / "-repo" / "s3.jsonl"
    write_transcript(path, [prompt("hello there", "2026-10-01T10:00:00Z")])
    with open(path, "a") as fh:
        fh.write('{"type": "assistant", "message": {"content": [{"type": "te')
    ing = ingest.Ingester(store, projects_dir)
    ing.ingest_file(path)
    assert [r["role"] for r in _chunks(store, "s3")] == ["user"]


def test_relocated_session_uses_the_largest_copy(store, projects_dir):
    short = [prompt("start here", "2026-10-01T10:00:00Z")]
    long = short + [reply([{"type": "text", "text": "continued in the new worktree"}], "2026-10-01T10:00:01Z")]
    write_transcript(projects_dir / "-repo-old" / "s4.jsonl", short)
    write_transcript(projects_dir / "-repo-new" / "s4.jsonl", long)
    paths = list(ingest.iter_transcripts(projects_dir))
    assert paths == [projects_dir / "-repo-new" / "s4.jsonl"]
    stats = ingest.Ingester(store, projects_dir).run()
    assert stats["errors"] == 0
    assert len(_chunks(store, "s4")) == 2


def test_subagent_transcripts_link_to_parent(store, projects_dir):
    sub = projects_dir / "-repo" / "parent1" / "subagents" / "agent-abc.jsonl"
    write_transcript(sub, [prompt("search the repo", "2026-10-01T10:00:00Z", isSidechain=True),
                           reply([{"type": "text", "text": "found it"}], "2026-10-01T10:00:01Z", isSidechain=True)])
    ingest.Ingester(store, projects_dir).ingest_file(sub)
    row = store.conn().execute("SELECT parent_session_id FROM sessions WHERE id = 'agent-abc'").fetchone()
    assert row["parent_session_id"] == "parent1"
    assert len(_chunks(store, "agent-abc")) == 2


def test_sidechain_lines_in_main_transcripts_are_skipped(store, projects_dir):
    path = projects_dir / "-repo" / "s5.jsonl"
    write_transcript(path, [prompt("main prompt", "2026-10-01T10:00:00Z"),
                            reply([{"type": "text", "text": "sidechain noise"}], "2026-10-01T10:00:01Z", isSidechain=True)])
    ingest.Ingester(store, projects_dir).ingest_file(path)
    assert [r["role"] for r in _chunks(store, "s5")] == ["user"]
