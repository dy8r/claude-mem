import json
import threading
import time

import pytest
from conftest import prompt, reply, write_transcript

from memd import claude_md, config, distill, ingest, jobs, memory, pack, review
from mem import cli


def fake_runner(output, calls=None):
    def run(cfg, system_prompt, user_text, schema):
        assert "source_turns" in system_prompt and schema is distill.SCHEMA
        if calls is not None:
            calls.append(user_text)
        return {"output": output, "cost_usd": 0.01}
    return run


OUTPUT = {
    "digest": {"title": "Fixed the flaky webhook test", "body": "Froze the clock in the retry test.", "source_turns": [0, 1]},
    "decisions": [{"title": "Freeze time instead of sleeping", "body": "Sleeps made CI slow and flaky.",
                   "source_turns": [1], "entities": ["ticket:ABC-1"]}],
    "attempts": [{"title": "Retrying the test three times", "body": "Hid the race.", "source_turns": [99]}],  # bad turn
    "gotchas": [{"title": "Webhook retry uses wall clock", "body": "Patch time.monotonic.", "source_turns": [0],
                 "paths": ["src/webhook/*.py"]}],
    "proposals": [{"kind": "policy", "scope": "global", "title": "Always rebase, never merge",
                   "body": "Update branches with git rebase.", "problem": "Merge commits in PR", "cause": "used merge",
                   "fix": "rebase onto main", "where": "~/.claude/CLAUDE.md", "source_turns": [1]}],
}


@pytest.fixture
def env(tmp_path, monkeypatch, store, projects_dir):
    monkeypatch.setenv("MEM_HOME", str(store.path.parent))
    monkeypatch.setenv("MEM_PROJECTS_DIR", str(projects_dir))
    claude = tmp_path / "claude"
    claude.mkdir()
    (claude / "CLAUDE.md").write_text("# Mine\n\n" + claude_md.SECTION)
    monkeypatch.setenv("MEM_CLAUDE_DIR", str(claude))
    path = projects_dir / "-repo" / "s1.jsonl"
    write_transcript(path, [
        prompt("the webhook retry test is flaky, look into it", "2026-10-01T10:00:00Z"),
        reply([{"type": "text", "text": "It races the clock."}], "2026-10-01T10:00:01Z"),
        prompt("no, don't merge main into the branch. always rebase", "2026-10-01T10:05:00Z"),
        reply([{"type": "text", "text": "Rebased onto main."}], "2026-10-01T10:05:01Z"),
    ])
    ingest.Ingester(store, projects_dir).ingest_file(path)
    cfg = config.load()
    return cfg, claude


def test_session_input_marks_corrections(store, env):
    text, info = distill.session_input(store, "s1")
    assert info["turns"] == [0, 1] and info["user_turns"] == 2 and info["corrections"] == 1
    assert "### Turn 1 · user [possible correction]" in text
    assert "### Turn 0 · user · " in text and "[possible correction]" not in text.split("### Turn 1")[0]


def test_digest_writes_notes_with_sources_and_queues_proposals(store, env):
    cfg, _ = env
    res = distill.digest_session(store, cfg, "s1", runner=fake_runner(OUTPUT))
    assert res["digest"] == 1 and res["decision"] == 1 and res["gotcha"] == 1 and res["proposal"] == 1
    assert res["dropped"] == 1  # the attempt cited a turn that does not exist
    conn = store.conn()
    gotcha = conn.execute("SELECT * FROM notes WHERE kind = 'gotcha'").fetchone()
    assert gotcha["scope"] == "path:src/webhook/*.py" and gotcha["status"] == "active"
    decision = conn.execute("SELECT * FROM notes WHERE kind = 'decision'").fetchone()
    chunk_turns = {r["turn_index"] for r in conn.execute(
        f"SELECT turn_index FROM chunks WHERE id IN ({','.join(map(str, json.loads(decision['source_chunk_ids'])))})")}
    assert chunk_turns == {1} and decision["confidence"] == 0.6
    assert conn.execute("SELECT entity_id FROM note_entities").fetchone()[0] == "ticket:ABC-1"
    policy = conn.execute("SELECT * FROM notes WHERE kind = 'policy'").fetchone()
    assert policy["status"] == "proposed"
    q = review.pending(store)
    assert len(q) == 1 and q[0]["problem"] == "Merge commits in PR" and q[0]["fix"] == "rebase onto main"
    sess = conn.execute("SELECT digest_note_id, digested_turn FROM sessions WHERE id = 's1'").fetchone()
    assert sess["digested_turn"] == 1 and sess["digest_note_id"]
    # nothing new: no second model call
    calls = []
    again = distill.digest_session(store, cfg, "s1", runner=fake_runner(OUTPUT, calls))
    assert "skipped" in again and calls == []


def test_restatement_raises_confidence_and_rejections_stay_rejected(store, env):
    cfg, _ = env
    distill.digest_session(store, cfg, "s1", runner=fake_runner(OUTPUT))
    review.decide(store, review.pending(store)[0]["id"], "reject")
    distill.digest_session(store, cfg, "s1", runner=fake_runner(OUTPUT), force=True)
    conn = store.conn()
    assert review.pending(store) == []  # the rejected rule is not raised again
    assert conn.execute("SELECT confidence FROM notes WHERE kind = 'decision'").fetchone()[0] == pytest.approx(0.7)
    digests = conn.execute("SELECT status, supersedes FROM notes WHERE kind = 'digest' ORDER BY created_at").fetchall()
    assert [d["status"] for d in digests] == ["superseded", "active"] and digests[1]["supersedes"]


def test_short_sessions_are_skipped(store, env, projects_dir):
    cfg, _ = env
    path = projects_dir / "-repo" / "tiny.jsonl"
    write_transcript(path, [prompt("hi", "2026-10-01T10:00:00Z")])
    ingest.Ingester(store, projects_dir).ingest_file(path)
    calls = []
    res = distill.digest_session(store, cfg, "tiny", runner=fake_runner(OUTPUT, calls))
    assert "skipped" in res and calls == []


def test_approving_a_policy_mirrors_it_and_the_pack_stops_repeating_it(store, env, tmp_path):
    cfg, claude = env
    distill.digest_session(store, cfg, "s1", runner=fake_runner(OUTPUT))
    item = review.pending(store)[0]
    res = review.decide(store, item["id"], "approve", backup_dir=tmp_path / "bk")
    assert res["decision"] == "approved" and res["mirrored_to"]
    text = (claude / "CLAUDE.md").read_text()
    assert text.startswith("# Mine\n") and "- Always rebase, never merge: Update branches with git rebase." in text
    assert text.index("Always rebase") > text.index(claude_md.MANAGED_HEADING)
    assert list((tmp_path / "bk").iterdir())  # previous CLAUDE.md backed up
    pk = pack.build(store, None, "x", 8000)
    assert "Always rebase" not in pk  # CLAUDE.md already carries it
    # retiring it takes it back out of CLAUDE.md
    rid = memory.forget(store, item["note_id"], "changed my mind", session_id="s1")["proposal_id"]
    review.decide(store, rid, "approve", backup_dir=tmp_path / "bk")
    assert "Always rebase" not in (claude / "CLAUDE.md").read_text()


def test_edit_and_reject(store, env, tmp_path):
    cfg, claude = env
    distill.digest_session(store, cfg, "s1", runner=fake_runner(OUTPUT))
    item = review.pending(store)[0]
    review.decide(store, item["id"], "edit", edited_body="Rebase feature branches; never merge main in.",
                  backup_dir=tmp_path / "bk")
    note = store.conn().execute("SELECT * FROM notes WHERE id = ?", (item["note_id"],)).fetchone()
    assert note["status"] == "active" and note["body"].startswith("Rebase feature branches")
    with pytest.raises(memory.MemError):
        review.decide(store, item["id"], "reject")  # already decided


def test_pack_mentions_waiting_proposals(store, env):
    cfg, _ = env
    distill.digest_session(store, cfg, "s1", runner=fake_runner(OUTPUT))
    assert "1 memory proposal(s) wait" in pack.build(store, None, "x", 8000)


def test_supersede_and_forget(store, env, tmp_path):
    d = memory.remember(store, "decision", "Use Redis for the queue", "fast enough", source_session_id="s1")
    new = memory.supersede(store, d["id"], "Use SQS for the queue", "Redis lost jobs on failover", session_id="s1")
    conn = store.conn()
    assert conn.execute("SELECT status, superseded_by FROM notes WHERE id = ?", (d["id"],)).fetchone()[:] == ("superseded", new["id"])
    got = memory.get(store, new["id"])["notes"][0]
    assert [n["id"] for n in got["supersession_chain"]] == [d["id"]]
    memory.forget(store, new["id"], "not true anymore", session_id="s1")
    assert conn.execute("SELECT status FROM notes WHERE id = ?", (new["id"],)).fetchone()[0] == "tombstone"
    # a policy supersede only proposes, and approval swaps both notes
    p = memory.remember(store, "policy", "Squash merges", "squash", typed_by_user=True)
    prop = memory.supersede(store, p["id"], "Rebase merges", "rebase and merge", session_id="s1")
    assert prop["status"] == "proposed"
    review.decide(store, prop["proposal_id"], "approve", backup_dir=tmp_path / "bk")
    assert conn.execute("SELECT status FROM notes WHERE id = ?", (p["id"],)).fetchone()[0] == "superseded"


def test_jobs_queue_and_worker(store, env):
    cfg, _ = env
    assert jobs.enqueue(store, "digest", "s1")
    assert jobs.enqueue(store, "digest", "s1") is None  # already waiting
    stop = threading.Event()
    worker = jobs.Worker(store, config.Live(cfg), stop, runner=fake_runner(OUTPUT))
    worker.start()
    worker.wake.set()
    for _ in range(100):
        row = store.conn().execute("SELECT status, result FROM jobs").fetchone()
        if row["status"] != "pending" and row["status"] != "running":
            break
        time.sleep(0.05)
    stop.set()
    worker.wake.set()
    assert row["status"] == "done" and json.loads(row["result"])["digest"] == 1


def test_failed_job_records_the_error(store, env):
    cfg, _ = env
    def broken(*_a):
        raise distill.DistillError("claude -p failed: Failed to authenticate")
    jobs.enqueue(store, "digest", "s1")
    job = jobs.claim_next(store)
    with pytest.raises(distill.DistillError):
        jobs.run_job(store, cfg, job, runner=broken)
    jobs.finish(store, job["id"], error="Failed to authenticate")
    assert jobs.recent(store)[0]["status"] == "error"
    assert jobs.recover(store) == 0


def test_hook_does_nothing_inside_a_distiller_run(monkeypatch, capsys):
    monkeypatch.setenv("MEM_DISTILLER", "1")
    monkeypatch.setattr(cli.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("called")))
    assert cli.hook("session-start") == 0
    assert capsys.readouterr().out == ""


def test_in_app_save_uses_the_same_rules(store, env):
    idx = distill.session_index(store, "s1")
    assert [t["turn"] for t in idx] == [0, 1] and idx[1]["prompt"].startswith("no, don't merge")
    counts = distill.save(store, "s1", OUTPUT)
    assert counts["digest"] == 1 and counts["proposal"] == 1 and counts["dropped"] == 1
    assert store.conn().execute("SELECT digested_turn FROM sessions WHERE id = 's1'").fetchone()[0] == 1
    # saving again restates instead of duplicating
    again = distill.save(store, "s1", OUTPUT)
    assert again["restated"] >= 2 and again["decision"] == 0


def test_undistilled_sessions_filter(store, env):
    rows = memory.sessions(store, undistilled_min_prompts=2)
    assert [r["id"] for r in rows] == ["s1"] and rows[0]["prompts"] == 2
    distill.save(store, "s1", OUTPUT)
    assert memory.sessions(store, undistilled_min_prompts=2) == []
    assert memory.sessions(store, undistilled_min_prompts=3) == []


def test_in_app_input_fits_the_mcp_result_limit(store, env):
    parts, info = distill.session_parts(store, "s1")
    assert len(parts) == 1 and len(parts[0]) <= distill.IN_APP_PART_CHARS and info["turns"] == [0, 1]
    assert "source_turns" in distill.instructions()
