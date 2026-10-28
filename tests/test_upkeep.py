import json

import pytest
from test_vectors import FakeEmbedder

from memd import consolidate, db, embed, hooks, jobs, memory, pack, prs, review
from memd.config import Config

URL = "https://github.com/acme/shop/pull/42"


def _session(store, sid="s1", pr=URL, branch="ABC-7/cache-fix", project="p1"):
    with store.write() as w:
        w.execute("INSERT OR IGNORE INTO projects(id, name, root_path, updated_at) VALUES (?, 'acme/shop', '/x', ?)",
                  (project, db.now_iso()))
        w.execute("""INSERT INTO sessions(id, project_id, transcript_path, branch, pr, title, started_at)
                     VALUES (?, ?, '/t', ?, ?, 'cache fix', ?)""", (sid, project, branch, pr, db.now_iso()))


def fake_view(state="MERGED"):
    return lambda url: {"number": 42, "state": state, "mergedAt": db.now_iso(), "title": "fix: cache key per tenant",
                        "headRefName": "ABC-7/cache-fix"}


def fake_fetch(args):
    if args[:2] == ["pr", "view"]:
        return {"number": 42, "title": "fix: cache key per tenant", "body": "Cache keys now include the tenant.",
                "state": "MERGED", "mergedAt": "2026-10-27T10:00:00Z", "headRefName": "ABC-7/cache-fix",
                "author": {"login": "me"}, "labels": [],
                "reviews": [{"author": {"login": "rev"}, "state": "CHANGES_REQUESTED", "body": "Add a test for two tenants."}],
                "comments": []}
    if args[0] == "api":
        return [{"user": {"login": "rev"}, "path": "cache.py", "body": "Use the tenant id, not the name."}]
    return None


def test_poll_finds_merges_and_debrief_round_trip(store):
    _session(store)
    plan = memory.remember(store, "plan", "Fix the cache key", "per tenant", scope="project:p1",
                           entities=["ticket:ABC-7"], source_session_id="s1")
    assert prs.poll(store, view=fake_view("OPEN"), min_age_s=0)["checked"] == 1
    assert prs.pending(store) == []
    res = prs.poll(store, view=fake_view("MERGED"), min_age_s=0)
    assert res["newly_merged"] == [URL]
    assert [p["url"] for p in prs.pending(store, "p1")] == [URL]
    assert "PR merged: fix: cache key per tenant" in pack.build(store, "p1", "x")

    material = prs.debrief_input(store, URL, fetch=fake_fetch)
    assert material["pr"]["ticket"] == "ABC-7" and material["sessions"][0]["id"] == "s1"
    assert material["reviews"][0]["body"].startswith("Add a test")
    assert material["inline_comments"][0]["path"] == "cache.py"
    assert [p["id"] for p in material["open_plans"]] == [plan["id"]]

    counts = prs.save_debrief(store, URL, {"title": "Cache keys per tenant merged", "body": "..."},
                              [{"title": "Key by tenant id, not name", "body": "names are not unique"}],
                              [{"kind": "policy", "scope": "global", "title": "Add a multi-tenant test for cache changes",
                                "body": "review asked twice", "problem": "p", "cause": "c", "fix": "f", "where": "w"}],
                              [plan["id"]])
    assert counts == {"digest": 1, "decision": 1, "proposal": 1, "restated": 0, "plans_closed": 1}
    conn = store.conn()
    assert conn.execute("SELECT status FROM notes WHERE id = ?", (plan["id"],)).fetchone()[0] == "superseded"
    assert conn.execute("SELECT COUNT(*) FROM note_entities WHERE entity_id = 'pr:acme/shop#42'").fetchone()[0] >= 2
    assert prs.pending(store) == [] and len(review.pending(store)) == 1
    assert "PR merged" not in pack.build(store, "p1", "x")


def test_debrief_job_in_background_mode(store, monkeypatch):
    _session(store)
    prs.poll(store, view=fake_view(), min_age_s=0)
    monkeypatch.setattr(prs, "gh_json", fake_fetch)
    out = {"digest": {"title": "Merged", "body": "b"}, "decisions": [], "closed_plans": [], "proposals": []}
    runner = lambda cfg, sp, text, schema: {"output": out, "cost_usd": 0.02}  # noqa: E731
    jobs.enqueue(store, "debrief", URL)
    job = jobs.claim_next(store)
    res = jobs.run_job(store, Config(home=store.path.parent, projects_dir=store.path.parent), job, runner)
    assert res["digest"] == 1 and prs.pending(store) == []


pytestmark = pytest.mark.skipif(not db.VEC_AVAILABLE, reason="sqlite-vec does not load here")


@pytest.fixture
def emb():
    return FakeEmbedder()


def test_duplicate_proposals_fold_into_one(store, emb):
    for i in range(3):
        memory.remember(store, "project_fact", "Branches are named TICKET-n/slug", f"seen in session {i}",
                        scope="project:p1", source_session_id=f"s{i}")
    memory.remember(store, "project_fact", "Rebase onto main before merging", "never merge main in",
                    scope="project:p1", source_session_id="s9")
    embed.embed_pending(store, emb)
    assert consolidate.fold_duplicate_proposals(store) == 2
    left = review.pending(store)
    assert len(left) == 2
    kept = store.conn().execute("SELECT confidence FROM notes WHERE title LIKE 'Branches%' AND status = 'proposed'").fetchall()
    assert len(kept) == 1 and kept[0][0] == pytest.approx(0.8)


def test_near_duplicates_merge_and_similar_pairs_queue(store, emb):
    a = memory.remember(store, "gotcha", "Freeze time in flaky tests", "clock race", scope="project:p1", source_session_id="s1")
    b = memory.remember(store, "gotcha", "Flaky tests: freeze the clock", "time race", scope="project:p1", source_session_id="s2")
    c = memory.remember(store, "gotcha", "Flaky timing race tests", "seen on main", scope="project:p1",
                        source_session_id="s3")
    d = memory.remember(store, "gotcha", "Login cookies clash", "session names", scope="project:p1", source_session_id="s4")
    embed.embed_pending(store, emb)
    assert consolidate.merge_near_duplicates(store) == 1
    conn = store.conn()
    assert conn.execute("SELECT status, superseded_by FROM notes WHERE id = ?", (b["id"],)).fetchone()[:] == ("superseded", a["id"])
    assert consolidate.queue_candidates(store) >= 1
    pairs = consolidate.pending(store)
    assert {(p["older"]["id"], p["newer"]["id"]) for p in pairs} == {(a["id"], c["id"])}
    assert d["id"] not in json.dumps(pairs)
    # different: kept, and never asked again
    assert consolidate.decide(store, pairs[0]["id"], "different")["verdict"] == "different"
    assert consolidate.pending(store) == []
    consolidate.queue_candidates(store)
    assert consolidate.pending(store) == []


def test_newer_verdict_supersedes_and_gated_kinds_only_propose(store, emb):
    old = memory.remember(store, "decision", "Flaky timing tests: sleep 1s", "clock race", scope="project:p1", source_session_id="s1")
    new = memory.remember(store, "decision", "Flaky timing tests: freeze time instead", "on main branch",
                          scope="project:p1", source_session_id="s2")
    p_old = memory.remember(store, "policy", "Rebase on main always", "rebase branch", typed_by_user=True)
    p_new = memory.remember(store, "policy", "Rebase on main, merge the branch with squash", "rebase merge branch",
                            typed_by_user=True)
    embed.embed_pending(store, emb)
    consolidate.queue_candidates(store)
    by_kind = {p["kind"]: p for p in consolidate.pending(store)}
    consolidate.decide(store, by_kind["decision"]["id"], "newer")
    got = memory.get(store, new["id"])["notes"][0]
    assert [n["id"] for n in got["supersession_chain"]] == [old["id"]]
    assert search_ids(store, "flaky timing tests") == [new["id"]]
    res = consolidate.decide(store, by_kind["policy"]["id"], "newer")
    assert "proposed" in res["summary"]
    assert store.conn().execute("SELECT status FROM notes WHERE id = ?", (p_old["id"],)).fetchone()[0] == "active"
    assert [r["action"] for r in review.pending(store)] == ["retire"]
    assert p_new["status"] == "active"


def search_ids(store, q):
    from memd import search
    return [n["id"] for n in search.search_notes(store.conn(), q, kinds=["decision"])]


def test_nightly_releases_stale_board_rows(store):
    hooks.handle(store, "session-start", {"session_id": "old", "cwd": "/nonexistent/r", "transcript_path": "/t"})
    store.conn().execute("UPDATE board SET heartbeat_at = '2020-01-01T00:00:00Z'")
    res = consolidate.nightly(store)
    assert res["board_released"] == 1
    assert db.get_meta(store.conn(), "last_consolidation")


def test_review_points_similar_proposals_at_each_other(store, emb):
    a = memory.remember(store, "project_fact", "Branches are TICKET/slug", "flaky timing", scope="project:p1", source_session_id="s1")
    b = memory.remember(store, "project_fact", "Use ticket branch names", "flaky race", scope="project:p1", source_session_id="s2")
    memory.remember(store, "project_fact", "Login cookies are per app", "cookie", scope="project:p1", source_session_id="s3")
    embed.embed_pending(store, emb)
    items = {i["note_id"]: i for i in review.pending(store)}
    assert items[a["note_id"]]["similar_to"] == [items[b["note_id"]]["id"]]
    assert "similar_to" not in [i for i in items.values() if i["title"].startswith("Login")][0]
