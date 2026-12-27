"""Talos's SQLite store (state/talos.db): current state per issue, and one row per Claude run.

Kept plain (stdlib sqlite3, WAL) so other tools, e.g. a Projects4Me UI, can read it while Talos runs.
"""

import json
import sqlite3
import threading

from .config import STATE_DIR

DB_FILE = STATE_DIR / "talos.db"
LEGACY_SESSIONS = STATE_DIR / "sessions.json"

SCHEMA = """
CREATE TABLE IF NOT EXISTS issues (
    agent               TEXT    NOT NULL,
    issue               INTEGER NOT NULL,
    session_id          TEXT,               -- Claude session to resume
    session_cost_usd    REAL    DEFAULT 0,  -- that session's cumulative cost as Claude reports it
    running             INTEGER DEFAULT 0,
    runs                INTEGER DEFAULT 0,  -- runs counted toward maxIterations (reset by `talos reset`)
    escalated           INTEGER DEFAULT 0,
    last_model          TEXT,
    live_session_id     TEXT,               -- session of the run in flight
    started_at          TEXT,               -- start of the latest run
    last_ended_at       TEXT,               -- end of the latest run (decides warm vs cold resume)
    handoff_reason      TEXT,               -- reason code of the latest handback (see dispatcher._hand_off)
    handoff_detail      TEXT,               -- JSON with the code's details, when it has any
    handoff_at          TEXT,
    auto_retries        INTEGER DEFAULT 0,  -- automatic restarts after mechanical stops (cleared by `talos reset`)
    pending_status      TEXT,               -- status of a handback Gaia refused, retried until it succeeds
    pending_assignee    TEXT,               -- assignee of that handback
    pending_tries       INTEGER DEFAULT 0,  -- retries of it so far
    PRIMARY KEY (agent, issue)
);
CREATE TABLE IF NOT EXISTS runs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    agent               TEXT    NOT NULL,
    issue               INTEGER NOT NULL,
    iteration           INTEGER,
    model               TEXT,
    session_id          TEXT,
    resumed             INTEGER DEFAULT 0,
    status_at_start     TEXT,
    started_at          TEXT,
    ended_at            TEXT,               -- NULL while running
    duration_s          REAL,
    outcome             TEXT,               -- done, needs_input, blocked, escalate, failed
    summary             TEXT,
    cost_usd            REAL,               -- this run only
    session_cost_usd    REAL,               -- the session's cumulative cost after this run
    turns               INTEGER,            -- assistant messages in this run (main session)
    input_tokens        INTEGER,
    cache_read_tokens   INTEGER,
    cache_write_tokens  INTEGER,
    output_tokens       INTEGER,
    peak_context_tokens INTEGER,
    log_file            TEXT
);
CREATE TABLE IF NOT EXISTS ideas (
    agent               TEXT    NOT NULL,
    idea                INTEGER NOT NULL,
    session_id          TEXT,               -- Claude session to resume
    session_cost_usd    REAL    DEFAULT 0,  -- that session's cumulative cost as Claude reports it
    note                TEXT,               -- told to the agent at the start of its next turn
    answered_upto       INTEGER DEFAULT 0,  -- id of the last engineer message a turn has taken in
    last_ended_at       TEXT,
    PRIMARY KEY (agent, idea)
);
CREATE TABLE IF NOT EXISTS records (       -- workflow step runs on a record that isn't an issue (record_runs.py)
    agent               TEXT    NOT NULL,
    record              TEXT    NOT NULL,   -- type:id, e.g. milestone:<id>
    session_id          TEXT,               -- Claude session to resume
    session_cost_usd    REAL    DEFAULT 0,  -- that session's cumulative cost as Claude reports it
    last_ended_at       TEXT,               -- end of the latest run (decides warm vs cold resume)
    PRIMARY KEY (agent, record)
);
CREATE TABLE IF NOT EXISTS orchestrators (
    agent               TEXT    PRIMARY KEY,    -- an orchestrator agent (kind orchestrator)
    paused              INTEGER DEFAULT 0,      -- `talos pause`, or the circuit breaker
    pause_reason        TEXT,
    paused_at           TEXT,
    fail_streak         INTEGER DEFAULT 0,      -- consecutive failed or blocked handbacks of the issues it fed
    seen_upto           TEXT,                   -- handbacks and run ends up to here are counted in fail_streak
    last_sweep_at       TEXT,
    last_sweep          TEXT                    -- what the latest sweep did
);
CREATE TABLE IF NOT EXISTS orchestrated (
    agent               TEXT    NOT NULL,       -- the orchestrator
    issue               INTEGER NOT NULL,
    worker              TEXT    NOT NULL,       -- the agent it was assigned to
    assigned_at         TEXT,                   -- the latest assignment
    assignments         INTEGER DEFAULT 0,
    PRIMARY KEY (agent, issue)
);
CREATE TABLE IF NOT EXISTS auto_merges (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    agent               TEXT    NOT NULL,       -- the orchestrator that merges
    issue               INTEGER NOT NULL,
    repo                TEXT,
    pr                  INTEGER,
    first_seen_at       TEXT,                   -- when it was first found waiting to be merged
    ended_at            TEXT,                   -- NULL while it waits (gate pending)
    outcome             TEXT,                   -- merged, or handed_back
    merge_sha           TEXT,
    detail              TEXT                    -- why it was handed back
);
CREATE TABLE IF NOT EXISTS overlap_holds (
    agent               TEXT    NOT NULL,       -- the orchestrator holding the issue
    issue               INTEGER NOT NULL,       -- a ready issue not assigned because its files overlap
    repo                TEXT,
    blocker             INTEGER,                -- the in-flight issue it waits for
    files               TEXT,                   -- the shared files, JSON list
    held_at             TEXT,                   -- since when (the issue was commented on then)
    checked_at          TEXT,                   -- the latest sweep that found the overlap
    PRIMARY KEY (agent, issue)
);
CREATE TABLE IF NOT EXISTS dependency_holds (   -- issues waiting on blocking issues; survives a restart
    agent               TEXT    NOT NULL,
    issue               INTEGER NOT NULL,
    dependencies        TEXT,                   -- JSON list of issue numbers
    waiting_on          TEXT,                   -- JSON list last commented on; NULL when statuses were unreadable
    PRIMARY KEY (agent, issue)
);
CREATE TABLE IF NOT EXISTS aga_incidents (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    issue               INTEGER NOT NULL,
    type                TEXT    NOT NULL,       -- the incident type (premise.json)
    opened_at           TEXT,
    closed_at           TEXT,                   -- NULL while open: aga acts only for an open incident
    note                TEXT,                   -- how it ended
    source              TEXT,                   -- where it came from: handback, merge or conflict (triage.py)
    model               TEXT,                   -- the triage session's model; NULL when no session was run
    outcome             TEXT,                   -- resolved, owner (handed to the owner) or declined (no session)
    cost_usd            REAL    DEFAULT 0       -- the triage session's cost
);
CREATE TABLE IF NOT EXISTS aga_actions (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    incident            INTEGER NOT NULL,       -- aga_incidents.id
    issue               INTEGER NOT NULL,
    verb                TEXT    NOT NULL,
    args                TEXT,                   -- JSON
    state_before        TEXT,                   -- JSON: SHAs, statuses, assignees the verb read before acting
    state_after         TEXT,                   -- JSON: the same after acting; undo refuses when it has moved since
    why                 TEXT,                   -- the reasoning given
    undo                TEXT,                   -- JSON undo operation, NULL when the action cannot be undone
    undo_note           TEXT,                   -- the undo command, or why there is none
    at                  TEXT,
    undone_at           TEXT,
    undone_note         TEXT
);
CREATE TABLE IF NOT EXISTS aga_holds (
    issue               INTEGER PRIMARY KEY,
    until               TEXT    NOT NULL,       -- given back to the worker by the orchestrator's sweep after this (a condition hold: the owner gets it then)
    assignee            TEXT,                   -- who had the issue before the hold
    released_at         TEXT
);
CREATE TABLE IF NOT EXISTS event_runs (     -- an events agent's runs: one per (agent, event, resource) at most
    agent               TEXT    NOT NULL,
    event               TEXT    NOT NULL,   -- Hermes event name, e.g. milestone.completed
    resource_id         TEXT    NOT NULL,   -- the event's resource (e.g. the milestone's id)
    project_id          TEXT,
    envelope            TEXT,               -- the event as received (JSON), so a queued one survives a restart
    status              TEXT    NOT NULL,   -- queued, running, done, failed, interrupted
    received_at         TEXT,
    started_at          TEXT,
    ended_at            TEXT,
    outcome             TEXT,               -- Claude's outcome, or failed / limited
    summary             TEXT,
    detail              TEXT,               -- Claude's comment, or the error
    run_id              INTEGER,            -- the latest row in runs
    PRIMARY KEY (agent, event, resource_id)
);
CREATE INDEX IF NOT EXISTS aga_actions_by_at ON aga_actions (at);
CREATE INDEX IF NOT EXISTS auto_merges_by_issue ON auto_merges (agent, issue);
CREATE INDEX IF NOT EXISTS runs_by_issue ON runs (agent, issue);
CREATE INDEX IF NOT EXISTS runs_by_start ON runs (started_at);
"""

# Columns added after the first release: (table, column, definition), added when an older database lacks them.
MIGRATIONS = (
    ("issues", "handoff_reason", "TEXT"),
    ("issues", "handoff_detail", "TEXT"),
    ("issues", "handoff_at", "TEXT"),
    ("issues", "auto_retries", "INTEGER DEFAULT 0"),
    ("issues", "next_action", "TEXT"),            # an action an orchestrator chose for the next run (merge_conflict)
    ("issues", "conflict_attempts", "INTEGER DEFAULT 0"),   # merge-conflict resolutions handed to the agent
    ("issues", "ci_fix_attempts", "INTEGER DEFAULT 0"),     # CI fixes the merge sweep handed to the agent
    ("issues", "adopted_head", "TEXT"),           # PR head the orchestrator last took from the owner to merge
    ("issues", "pending_status", "TEXT"),         # a handback that failed (reason handoff_failed), retried
    ("issues", "pending_assignee", "TEXT"),
    ("issues", "pending_tries", "INTEGER DEFAULT 0"),
    ("issues", "conflict_noted", "TEXT"),         # PR head the reviewer was told about once the attempts ran out
    ("issues", "conflict_test_running", "INTEGER DEFAULT 0"),  # an Agamemnon resolve-conflict test uses the workspace
    ("issues", "conflict_test_at", "TEXT"),       # start of that test while it runs, its end after (docker_free)
    ("auto_merges", "ci_rerun_sha", "TEXT"),      # PR head whose failed CI job(s) were re-run
    ("auto_merges", "ci_rerun_at", "TEXT"),
    ("auto_merges", "ci_rerun_count", "INTEGER DEFAULT 0"),   # re-runs started at ci_rerun_sha
    ("auto_merges", "ci_rerun_errors", "INTEGER DEFAULT 0"),  # re-run commands that failed at ci_rerun_sha
    ("auto_merges", "ci_rerun_error", "TEXT"),                # the last of those errors
    ("auto_merges", "note", "TEXT"),              # steps taken before the end (daily-limit hold, CI re-run)
    ("aga_incidents", "source", "TEXT"),          # triage sessions (agamemnon/triage.py)
    ("aga_incidents", "model", "TEXT"),
    ("aga_incidents", "outcome", "TEXT"),
    ("aga_incidents", "cost_usd", "REAL DEFAULT 0"),
    ("aga_holds", "condition", "TEXT"),           # "docker": given back when Docker is ok, `until` is the latest
    ("issues", "engine", "TEXT"),                 # the engine (engines/) that made session_id; NULL: told by last_model
    ("records", "engine", "TEXT"),                # the same for a record's session
    ("runs", "engine", "TEXT"),                   # the engine the run was made with; NULL: told by model
    ("issues", "gaia_block", "TEXT"),             # a block Gaia retries (block_retries.py): the issue waits for it
    ("issues", "gaia_retrying", "INTEGER DEFAULT 0"),   # Gaia asked to retry gaia_block: the queued or running run does
)

_init_lock = threading.Lock()
_initialized = set()


def migrate(conn):
    """Add the columns an older database lacks; safe to run any number of times."""
    for table, column, definition in MIGRATIONS:
        if column not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    conn.commit()


def connect(path=None):
    """A new connection (one per call keeps threads independent); creates and migrates on first use."""
    path = path or DB_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    with _init_lock:
        if str(path) not in _initialized:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            migrate(conn)
            _initialized.add(str(path))
    return conn


def import_legacy():
    """Import state/sessions.json (the pre-SQLite store) and rename it. Called only when the daemon
    starts, so a Talos still running the old code never has its file moved underneath it."""
    if not LEGACY_SESSIONS.exists():
        return 0
    with open(LEGACY_SESSIONS, encoding="utf-8") as f:
        data = json.load(f)
    conn = connect()
    with conn:
        for key, e in data.items():
            agent, _, issue = key.rpartition(":")
            conn.execute(
                "INSERT OR REPLACE INTO issues (agent, issue, session_id, running, runs, escalated, last_model, "
                "live_session_id, started_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (agent, int(issue), e.get("sessionId"), int(bool(e.get("running"))), int(e.get("runs", 0)),
                 int(bool(e.get("escalated"))), e.get("lastModel") or e.get("model"),
                 e.get("liveSessionId"), e.get("startedAt")))
    conn.close()
    LEGACY_SESSIONS.replace(LEGACY_SESSIONS.with_suffix(".json.imported"))
    return len(data)
