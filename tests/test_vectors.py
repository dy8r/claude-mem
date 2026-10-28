import json
from pathlib import Path

import pytest
from conftest import prompt, reply, write_transcript

from memd import db, embed, hooks, ingest, memory, projects, recall, search
from memd.config import Config

pytestmark = pytest.mark.skipif(not db.VEC_AVAILABLE, reason="sqlite-vec does not load here")

TOPICS = [
    {"clock", "time", "timing", "freeze", "flaky", "race", "sleep"},
    {"rebase", "merge", "branch", "main"},
    {"snapshot", "migration", "migrations", "database", "db"},
    {"cookie", "cookies", "login", "session", "auth"},
]


class FakeEmbedder:
    """Unit vectors by topic: texts sharing a topic are similar, others are not. No model, no network."""

    available = True

    def _vec(self, text: str):
        import numpy as np
        words = set(text.lower().replace(",", " ").replace(".", " ").split())
        v = np.zeros(embed.DIM, dtype="float32")
        for i, topic in enumerate(TOPICS):
            v[i] = len(words & topic)
        v[100] = 0.15  # a little shared background, like real models
        return (v / np.linalg.norm(v)).astype("float32")

    def query(self, text):
        return self._vec(text).tobytes()

    def passages(self, texts):
        return [self._vec(t).tobytes() for t in texts]

    def rerank(self, query, passages):
        """Relevant (positive) when query and passage share a topic, else negative, like the real logits."""
        q = self._vec(query)
        return [float((q @ self._vec(p)) * 10 - 5) for p in passages]


@pytest.fixture
def emb():
    return FakeEmbedder()


def _cfg(tmp_path, **kw):
    cfg = Config(home=tmp_path, projects_dir=tmp_path / "projects")
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


def test_embed_pending_fills_and_refreshes(store, emb, projects_dir):
    path = projects_dir / "-repo" / "s1.jsonl"
    write_transcript(path, [prompt("the retry test is flaky, a clock race", "2026-10-01T10:00:00Z"),
                            reply([{"type": "text", "text": "froze time"}], "2026-10-01T10:00:01Z")])
    ingest.Ingester(store, projects_dir).ingest_file(path)
    n = memory.remember(store, "gotcha", "Freeze time in retry tests", "sleep makes them flaky", source_session_id="s1")
    first = embed.embed_pending(store, emb)
    assert first == {"notes": 1, "chunks": 2, "available": True}
    assert embed.embed_pending(store, emb) == {"notes": 0, "chunks": 0, "available": True}
    store.conn().execute("UPDATE notes SET body = 'patch time.monotonic' WHERE id = ?", (n["id"],))
    assert embed.embed_pending(store, emb)["notes"] == 1  # changed text is re-embedded
    # an open turn rewritten by the tail gets new chunk ids; old vectors go away
    write_transcript(path, [reply([{"type": "text", "text": "more"}], "2026-10-01T10:00:02Z")], mode="a")
    ingest.Ingester(store, projects_dir).ingest_file(path)
    embed.embed_pending(store, emb)
    cov = embed.coverage(store)
    assert cov["chunks"] == cov["chunks_total"] == 2
    assert store.conn().execute("SELECT COUNT(*) FROM chunks_vec").fetchone()[0] == 2


def test_vector_only_match_is_found_and_keyword_matches_still_rank(store, emb):
    a = memory.remember(store, "decision", "Freeze time in retry tests", "sleep made CI flaky", source_session_id="s")
    memory.remember(store, "decision", "Rebase onto main", "never merge main in", source_session_id="s")
    embed.embed_pending(store, emb)
    q = "why was the clock unreliable"  # no word (or stem) in common with the note's text
    assert search.search_notes(store.conn(), q) == []
    hits = search.search_notes(store.conn(), q, qvec=emb.query(q))
    assert hits[0]["id"] == a["id"] and hits[0]["similarity"] > 0.9
    hits = search.search_notes(store.conn(), "rebase", qvec=emb.query("rebase"))
    assert hits[0]["title"] == "Rebase onto main"


def test_min_cos_filters_weak_matches(store, emb):
    memory.remember(store, "decision", "Rebase onto main", "never merge main in", source_session_id="s")
    embed.embed_pending(store, emb)
    q = "rebase the cookie login"
    assert search.search_notes(store.conn(), q, qvec=emb.query(q), min_cos=0.95) == []
    assert search.search_notes(store.conn(), q, qvec=emb.query(q), min_cos=0.4)


def test_ledger_semantic_match(store, emb, projects_dir):
    path = projects_dir / "-repo" / "s2.jsonl"
    write_transcript(path, [prompt("regenerate the snapshot, it is 31 migrations behind", "2026-10-01T10:00:00Z")])
    ingest.Ingester(store, projects_dir).ingest_file(path)
    embed.embed_pending(store, emb)
    q = "database got stale"
    rows = search.search_ledger(store.conn(), q, qvec=emb.query(q))
    assert rows and rows[0]["session_id"] == "s2"


def _payload(text, sid="live1", cwd="/nonexistent/repo"):
    return {"session_id": sid, "cwd": cwd, "prompt": text, "transcript_path": "/t"}


def test_recall_logs_without_injecting_in_log_mode(store, emb, tmp_path):
    pid = projects.resolve("/nonexistent/repo").id
    memory.remember(store, "decision", "Freeze time in retry tests", "sleep made CI flaky",
                    scope=f"project:{pid}", source_session_id="s")
    embed.embed_pending(store, emb)
    cfg = _cfg(tmp_path, recall_mode="log", recall_min_similarity=0.8, recall_min_relevance=0.0)
    assert recall.on_prompt(store, emb, cfg, _payload("the timing test is flaky again, why?")) == ""
    row = store.conn().execute("SELECT * FROM recall_log").fetchone()
    assert row["mode"] == "log" and row["injected"] == 0 and len(json.loads(row["note_ids"])) == 1


def test_recall_injects_once_and_skips_pack_notes(store, emb, tmp_path):
    pid = projects.resolve("/nonexistent/repo").id
    d = memory.remember(store, "decision", "Freeze time in retry tests", "sleep made CI flaky",
                        scope=f"project:{pid}", source_session_id="s")
    memory.remember(store, "gotcha", "Clock races in flaky tests", "always freeze time",
                    scope=f"project:{pid}", source_session_id="s")  # a gotcha: it is in the hot pack
    embed.embed_pending(store, emb)
    cfg = _cfg(tmp_path, recall_mode="inject", recall_min_similarity=0.8, recall_min_relevance=0.0)
    out = recall.on_prompt(store, emb, cfg, _payload("the timing test is flaky again, why?"))
    ctx = json.loads(out)["hookSpecificOutput"]
    assert ctx["hookEventName"] == "UserPromptSubmit"
    assert d["id"] in ctx["additionalContext"] and "Clock races" not in ctx["additionalContext"]
    # the same note is not offered twice in one session, but another session gets it
    assert recall.on_prompt(store, emb, cfg, _payload("still flaky timing, any idea?")) == ""
    assert recall.on_prompt(store, emb, cfg, _payload("the timing test is flaky", sid="other"))


def test_recall_is_silent_when_nothing_is_close(store, emb, tmp_path):
    memory.remember(store, "decision", "Rebase onto main", "never merge main in", source_session_id="s")
    embed.embed_pending(store, emb)
    cfg = _cfg(tmp_path, recall_mode="inject", recall_min_similarity=0.8, recall_min_relevance=0.0)
    assert recall.on_prompt(store, emb, cfg, _payload("write the cookie login form")) == ""
    assert recall.on_prompt(store, emb, cfg, _payload("ok")) == ""  # too short to be a query


def test_recall_respects_project_selection(store, emb, tmp_path):
    memory.remember(store, "decision", "Freeze time in retry tests", "flaky", source_session_id="s")
    embed.embed_pending(store, emb)
    cfg = _cfg(tmp_path, recall_mode="inject", recall_min_similarity=0.5, recall_min_relevance=0.0)
    sel = projects.Selection(include=("somethingelse",))
    assert recall.on_prompt(store, emb, cfg, _payload("timing test flaky"), sel) == ""


def test_prompt_hook_returns_recall_output(store, emb, tmp_path):
    out = hooks.handle(store, "prompt", _payload("anything at all here"), recall=lambda p: "RECALLED")
    assert out == "RECALLED"


MODEL_DIR = Path.home() / ".claude-mem" / "models"


@pytest.mark.skipif(not MODEL_DIR.exists(), reason="the bge model is not downloaded")
def test_real_model_ranks_paraphrases_above_unrelated_text():
    import numpy as np
    e = embed.Embedder(MODEL_DIR)
    q = np.frombuffer(e.query("why is the webhook retry test flaky?"), dtype="float32")
    good, bad = (np.frombuffer(v, dtype="float32") for v in e.passages([
        "The retry test races the wall clock; freezing time fixed the intermittent failures.",
        "Updated the copy on the enterprise forms page.",
    ]))
    # bge-small compresses similarities: a true paraphrase ~0.6, unrelated text ~0.5
    assert float(q @ good) > float(q @ bad) + 0.05
