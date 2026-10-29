import json
import os
import time

import pytest
from conftest import prompt, reply, write_transcript
from test_vectors import FakeEmbedder

from memd import db, ingest, prs, projects, work


@pytest.fixture
def app(tmp_path, monkeypatch):
    d = tmp_path / "app-sessions"
    (d / "acct" / "org").mkdir(parents=True)
    monkeypatch.setenv("MEM_APP_SESSIONS_DIR", str(d))
    return d / "acct" / "org"


def chat(app, local, cli, title, cwd, archived=False):
    (app / f"{local}.json").write_text(json.dumps({
        "sessionId": local, "cliSessionId": cli, "title": title, "cwd": cwd, "worktreePath": cwd,
        "branch": "claude/x", "isArchived": archived, "lastActivityAt": int(time.time() * 1000)}))


def session(projects_dir, store, sid, cwd, prompts, branch="main", recap=None, pr_url=None, title=None):
    recs = []
    for k, p in enumerate(prompts):
        recs.append(prompt(p, f"2026-10-2{k}T10:00:00Z", cwd=cwd, branch=branch))
        blocks = [{"type": "text", "text": f"worked on: {p}"}]
        if recap and k == len(prompts) - 1:
            blocks.append({"type": "tool_use", "name": "mcp__ccd_turn__wrap_up", "input": {"recap": recap}})
        recs.append(reply(blocks, f"2026-10-2{k}T10:00:01Z", cwd=cwd, branch=branch))
    if pr_url:
        recs.append({"type": "pr-link", "sessionId": sid, "prUrl": pr_url})
    if title:
        recs.append({"type": "custom-title", "customTitle": title, "sessionId": sid})
    path = projects_dir / "-shop" / f"{sid}.jsonl"
    write_transcript(path, recs)
    old = time.time() - 3600
    os.utime(path, (old, old))
    ingest.Ingester(store, projects_dir).ingest_file(path)
    return path


@pytest.fixture
def world(store, projects_dir, app):
    session(projects_dir, store, "s-cache", "/nonexistent/shop/.claude/worktrees/cache", ["fix the flaky timing race in retry tests"],
            branch="ABC-7/clock-race", recap="PR #42 is open; the clock is frozen in the retry tests", title="Flaky retry tests",
            pr_url="https://github.com/acme/shop/pull/42")
    session(projects_dir, store, "s-login", "/nonexistent/shop/.claude/worktrees/login", ["make the login cookies per app"],
            title="Login cookies", branch="claude/login-xyz")
    session(projects_dir, store, "s-gone", "/nonexistent/shop/.claude/worktrees/gone", ["old rebase work on main branch"],
            title="Archived thing")
    session(projects_dir, store, "s-terra", "/nonexistent/infra", ["copy params to ca-west-1"],
            title="[prod] copy params to ca-west-1")
    chat(app, "local_cache", "s-cache", "Flaky retry tests", "/nonexistent/shop/.claude/worktrees/cache")
    chat(app, "local_login", "s-login", "Login cookies", "/nonexistent/shop/.claude/worktrees/login")
    chat(app, "local_gone", "s-gone", "Archived thing", "/nonexistent/shop/.claude/worktrees/gone", archived=True)
    chat(app, "local_terra", "s-terra", "[prod] copy params to ca-west-1", "/nonexistent/infra")
    return store


def test_items_join_app_chats_and_skip_archived(world):
    its = {i["title"]: i for i in work.items(world, days=30)}
    assert set(its) == {"Flaky retry tests", "Login cookies", "[prod] copy params to ca-west-1"}
    cache = its["Flaky retry tests"]
    assert cache["chat"]["id"] == "local_cache" and cache["chat"]["link"] == "claude://claude.ai/epitaxy/local_cache"
    assert cache["ticket"] == "ABC-7" and cache["pr"]["url"].endswith("/42")
    assert cache["where_it_stands"] == "PR #42 is open; the clock is frozen in the retry tests"
    assert its["[prod] copy params to ca-west-1"]["ticket"] is None  # "ca-west-1" is not a ticket
    assert its["Login cookies"]["status"] == "idle"


def test_status_working_merged_and_selection(world, projects_dir):
    path = projects_dir / "-shop" / "s-login.jsonl"
    os.utime(path, None)  # written just now: its agent is mid-turn
    prs.poll(world, view=lambda url: {"state": "MERGED", "mergedAt": db.now_iso(), "title": "t", "headRefName": "h"},
             min_age_s=0)
    its = work.items(world, days=30)
    assert [i["status"] for i in its][:1] == ["working"] and its[-1]["status"] == "merged"
    only_infra = work.items(world, projects.Selection(include=("infra",)), days=30)
    assert [i["title"] for i in only_infra] == ["[prod] copy params to ca-west-1"]


def test_route_exact_ticket_and_unknown_pr(world):
    emb = FakeEmbedder()
    r = work.route(world, emb, "for abc-7 add one more test")
    assert r["action"] == "send" and r["candidates"][0]["id"] == "local_cache"
    r = work.route(world, emb, "review PR 977 about the timing race")
    assert r["action"] == "new" and r["candidates"]  # unknown PR: new work, with the closest items listed


def test_route_by_topic_and_new_work(world):
    emb = FakeEmbedder()
    r = work.route(world, emb, "the timing race flaky clock thing is back")
    assert r["action"] in ("send", "ask") and r["candidates"][0]["id"] == "local_cache"
    r = work.route(world, emb, "write a haiku about databases")
    assert r["action"] == "new"


def test_dispatch_log_feeds_routing_text(world):
    work.log_dispatch(world, "also rename the cookie helper", "local_login", "sent", "Login cookies")
    item = next(i for i in work.items(world, days=30) if i["id"] == "local_login")
    assert "also rename the cookie helper" in work._item_text(world.conn(), item)


def test_without_the_app_items_come_from_sessions(store, projects_dir, monkeypatch, tmp_path):
    monkeypatch.setenv("MEM_APP_SESSIONS_DIR", str(tmp_path / "none"))
    session(projects_dir, store, "cli-1", "/nonexistent/shop", ["fix the flaky timing race"], title="CLI work")
    its = work.items(store, days=30)
    assert [(i["id"], i["chat"]["link"]) for i in its] == [("cli-1", None)]


def test_route_answer_is_compact(world):
    r = work.route(world, FakeEmbedder(), "the timing race flaky clock thing is back")
    top, rest = r["candidates"][0], r["candidates"][1:]
    assert top["chat"]["id"] == "local_cache" and top["project_root"]
    assert all("chat" not in c and len(c["where_it_stands"]) <= 160 for c in rest)
