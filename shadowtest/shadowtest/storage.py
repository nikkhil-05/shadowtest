"""
storage.py — SQLite persistence for ShadowTest.

Tables
------
recordings      one row per HTTP exchange captured by the recording proxy
replay_results  one row per replayed recording: the "primary again" (v1)
                response, the candidate (v2) response, and the differ's
                verdict and list of differences
noise_fields    fields the differ auto-detected as noise, per endpoint
replay_runs     metadata about each replay run (URLs, counts, time)

The DB file defaults to <project root>/shadowtest.db.  Set the SHADOWTEST_DB
environment variable to use another file.
"""
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parent.parent / "shadowtest.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    session          TEXT    NOT NULL,
    method           TEXT    NOT NULL,
    path             TEXT    NOT NULL,
    query            TEXT    NOT NULL DEFAULT '',
    request_headers  TEXT,              -- JSON object (Authorization/Cookie stripped)
    request_body     TEXT,
    status           INTEGER,
    response_headers TEXT,              -- JSON object
    response_body    TEXT,
    latency_ms       REAL,
    recorded_at      REAL
);
CREATE INDEX IF NOT EXISTS idx_recordings_session ON recordings(session);

CREATE TABLE IF NOT EXISTS replay_results (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    session              TEXT    NOT NULL,
    recording_id         INTEGER NOT NULL REFERENCES recordings(id),
    endpoint             TEXT    NOT NULL,   -- e.g. "GET /users/{id}"
    primary_status       INTEGER,
    primary_body         TEXT,
    primary_latency_ms   REAL,
    primary_error        TEXT,
    candidate_status     INTEGER,
    candidate_body       TEXT,
    candidate_latency_ms REAL,
    candidate_error      TEXT,
    verdict              TEXT,               -- PASS / FAIL (set by differ)
    diffs                TEXT,               -- JSON list of differences
    replayed_at          REAL
);
CREATE INDEX IF NOT EXISTS idx_replay_session ON replay_results(session);

CREATE TABLE IF NOT EXISTS noise_fields (
    session     TEXT NOT NULL,
    endpoint    TEXT NOT NULL,
    field       TEXT NOT NULL,
    occurrences INTEGER NOT NULL,
    example_a   TEXT,
    example_b   TEXT
);

CREATE TABLE IF NOT EXISTS replay_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session        TEXT NOT NULL,
    primary_url    TEXT,
    candidate_url  TEXT,
    concurrency    INTEGER,
    include_writes INTEGER,
    replayed       INTEGER,
    skipped        INTEGER,
    started_at     REAL,
    finished_at    REAL
);
"""

_schema_ready = set()   # DB paths whose schema has already been created


def db_path() -> str:
    return os.environ.get("SHADOWTEST_DB", str(DEFAULT_DB))


@contextmanager
def connect():
    """Open a connection, create the schema on first use, commit on success."""
    path = db_path()
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        if path not in _schema_ready:
            # WAL lets the dashboard read while the proxy is writing.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            _schema_ready.add(path)
        yield conn
        conn.commit()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Recordings (written by the proxy)                                           #
# --------------------------------------------------------------------------- #
def save_recording(session, method, path, query, request_headers, request_body,
                   status, response_headers, response_body, latency_ms):
    """Insert one captured exchange.  The proxy calls this in a background task."""
    with connect() as conn:
        conn.execute(
            """INSERT INTO recordings (session, method, path, query, request_headers,
                   request_body, status, response_headers, response_body,
                   latency_ms, recorded_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (session, method, path, query, json.dumps(request_headers), request_body,
             status, json.dumps(response_headers), response_body, latency_ms, time.time()),
        )


def get_recordings(session):
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM recordings WHERE session = ? ORDER BY id", (session,)
        ).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d["request_headers"] = json.loads(d["request_headers"] or "{}")
        d["response_headers"] = json.loads(d["response_headers"] or "{}")
        result.append(d)
    return result


def list_sessions():
    """All sessions with recording/replay counts, most recent first."""
    with connect() as conn:
        rows = conn.execute(
            """SELECT r.session,
                      COUNT(*)            AS recordings,
                      MAX(r.recorded_at)  AS last_recorded,
                      (SELECT COUNT(*) FROM replay_results x WHERE x.session = r.session) AS replayed
               FROM recordings r GROUP BY r.session ORDER BY last_recorded DESC"""
        ).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------- #
# Replay results (written by replay.py, analysed by differ.py)                #
# --------------------------------------------------------------------------- #
def clear_replay(session):
    """Remove old replay output for a session so a re-run starts clean."""
    with connect() as conn:
        conn.execute("DELETE FROM replay_results WHERE session = ?", (session,))
        conn.execute("DELETE FROM noise_fields WHERE session = ?", (session,))


def save_replay_results(session, results):
    """Bulk-insert replay results (a list of dicts produced by replay.py)."""
    now = time.time()
    with connect() as conn:
        conn.executemany(
            """INSERT INTO replay_results (session, recording_id, endpoint,
                   primary_status, primary_body, primary_latency_ms, primary_error,
                   candidate_status, candidate_body, candidate_latency_ms, candidate_error,
                   replayed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(session, r["recording_id"], r["endpoint"],
              r["primary_status"], r["primary_body"], r["primary_latency_ms"], r["primary_error"],
              r["candidate_status"], r["candidate_body"], r["candidate_latency_ms"], r["candidate_error"],
              now) for r in results],
        )


_RESULT_SELECT = """
    SELECT x.*, r.method, r.path, r.query, r.request_headers, r.request_body,
           r.status AS recorded_status, r.response_body AS recorded_body,
           r.latency_ms AS recorded_latency_ms
    FROM replay_results x JOIN recordings r ON r.id = x.recording_id
"""


def _decode_result(row):
    d = dict(row)
    d["diffs"] = json.loads(d["diffs"]) if d.get("diffs") else []
    d["request_headers"] = json.loads(d["request_headers"] or "{}")
    return d


def get_replay_results(session):
    with connect() as conn:
        rows = conn.execute(_RESULT_SELECT + " WHERE x.session = ? ORDER BY x.id",
                            (session,)).fetchall()
    return [_decode_result(r) for r in rows]


def get_replay_result(result_id):
    with connect() as conn:
        row = conn.execute(_RESULT_SELECT + " WHERE x.id = ?", (result_id,)).fetchone()
    return _decode_result(row) if row else None


def save_analysis(session, verdicts, noise_rows):
    """Store the differ's output.

    verdicts   : list of (verdict, diffs_list, result_id)
    noise_rows : list of (endpoint, field, occurrences, example_a, example_b)
    """
    with connect() as conn:
        conn.executemany(
            "UPDATE replay_results SET verdict = ?, diffs = ? WHERE id = ?",
            [(v, json.dumps(d), rid) for v, d, rid in verdicts],
        )
        conn.execute("DELETE FROM noise_fields WHERE session = ?", (session,))
        conn.executemany(
            """INSERT INTO noise_fields (session, endpoint, field, occurrences, example_a, example_b)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [(session, *n) for n in noise_rows],
        )


def get_noise_fields(session, endpoint=None):
    with connect() as conn:
        if endpoint:
            rows = conn.execute(
                "SELECT * FROM noise_fields WHERE session = ? AND endpoint = ? ORDER BY field",
                (session, endpoint)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM noise_fields WHERE session = ? ORDER BY field, endpoint",
                (session,)).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------- #
# Replay run metadata                                                         #
# --------------------------------------------------------------------------- #
def start_run(session, primary_url, candidate_url, concurrency, include_writes):
    with connect() as conn:
        cur = conn.execute(
            """INSERT INTO replay_runs (session, primary_url, candidate_url, concurrency,
                   include_writes, started_at) VALUES (?, ?, ?, ?, ?, ?)""",
            (session, primary_url, candidate_url, concurrency, int(include_writes), time.time()))
        return cur.lastrowid


def finish_run(run_id, replayed, skipped):
    with connect() as conn:
        conn.execute(
            "UPDATE replay_runs SET replayed = ?, skipped = ?, finished_at = ? WHERE id = ?",
            (replayed, skipped, time.time(), run_id))


def get_latest_run(session):
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM replay_runs WHERE session = ? ORDER BY id DESC LIMIT 1",
            (session,)).fetchone()
    return dict(row) if row else None
