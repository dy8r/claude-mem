"""Background jobs: a queue in the `jobs` table and one worker thread in memd that runs them in order.

Only `digest` exists so far (enqueued by SessionEnd). Jobs never run in a hook's request path; a hook only
enqueues and returns. A job left `running` by a crash goes back to `pending` when memd starts.
"""

import json
import logging
import threading

from . import db, distill, ingest, projects
from .db import Store

log = logging.getLogger("memd.jobs")


def enqueue(store: Store, kind: str, target: str) -> str | None:
    """Queue a job unless the same one is already waiting or running."""
    with store.write() as w:
        if w.execute(
            "SELECT 1 FROM jobs WHERE kind = ? AND target = ? AND status IN ('pending', 'running')", (kind, target)
        ).fetchone():
            return None
        job_id = db.ulid()
        w.execute("INSERT INTO jobs(id, kind, target, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
                  (job_id, kind, target, db.now_iso()))
    return job_id


def claim_next(store: Store):
    with store.write() as w:
        row = w.execute("SELECT * FROM jobs WHERE status = 'pending' ORDER BY created_at LIMIT 1").fetchone()
        if row is None:
            return None
        w.execute("UPDATE jobs SET status = 'running', started_at = ? WHERE id = ?", (db.now_iso(), row["id"]))
    return row


def finish(store: Store, job_id: str, result: dict | None = None, error: str | None = None) -> None:
    with store.write() as w:
        w.execute(
            "UPDATE jobs SET status = ?, finished_at = ?, result = ?, error = ? WHERE id = ?",
            ("error" if error else "done", db.now_iso(), json.dumps(result) if result else None, error, job_id),
        )


def recover(store: Store) -> int:
    with store.write() as w:
        return w.execute("UPDATE jobs SET status = 'pending', started_at = NULL WHERE status = 'running'").rowcount


def recent(store: Store, limit: int = 20) -> list[dict]:
    rows = store.conn().execute(
        """SELECT j.*, s.title AS session_title FROM jobs j LEFT JOIN sessions s ON s.id = j.target
           ORDER BY j.created_at DESC LIMIT ?""", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


def run_job(store: Store, cfg, job, runner=distill.run_claude) -> dict:
    if job["kind"] == "digest":
        ing = ingest.Ingester(store, cfg.projects_dir, cfg.ticket_prefixes, projects.Selection.from_config(cfg))
        return distill.digest_session(store, cfg, job["target"], runner=runner, ingester=ing)
    raise ValueError(f"unknown job kind {job['kind']}")


class Worker(threading.Thread):
    def __init__(self, store: Store, live, stop: threading.Event, runner=distill.run_claude):
        super().__init__(name="jobs", daemon=True)
        self.store, self.live, self.stop, self.runner = store, live, stop, runner
        self.wake = threading.Event()

    def run(self) -> None:
        from . import embed

        embed.background_thread()
        recover(self.store)
        while not self.stop.is_set():
            job = claim_next(self.store)
            if job is None:
                self.wake.wait(30)
                self.wake.clear()
                continue
            try:
                result = run_job(self.store, self.live.get(), job, self.runner)
                finish(self.store, job["id"], result=result)
                log.info("job %s %s done: %s", job["kind"], job["target"], result)
            except Exception as exc:
                finish(self.store, job["id"], error=str(exc)[:500])
                log.warning("job %s %s failed: %s", job["kind"], job["target"], exc)
