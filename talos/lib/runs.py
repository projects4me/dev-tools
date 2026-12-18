"""One row per Claude run in state/talos.db: what ran, how it ended, what it cost. Every run kind (issue, record,
idea, event) starts and finishes here, so this is also where run_telemetry hears about them."""

from . import db, run_telemetry

STATS = ("turns", "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens",
         "peak_context_tokens")


IDEA = "idea"   # status_at_start of an ideas agent's turn; its `issue` is the idea id (Gaia's are GUIDs)
EVENT = "event"  # status_at_start of an events agent's run; its `issue` is the event's resource id
RECORD = "record"   # status_at_start of a workflow step's run on a record; its `issue` is the record's type:id


def start(agent, issue, iteration, model, session_id, resumed, status_at_start, started_at, summary=None, engine=None):
    """Record a run as it starts (ended_at stays NULL while it runs). Returns the run id. `engine`: the engine it is
    made with (None: told by the model, engines.owner)."""
    conn = db.connect()
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO runs (agent, issue, iteration, model, session_id, resumed, status_at_start, started_at, "
                "summary, engine) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (agent, issue, iteration, model, session_id, int(resumed), status_at_start, started_at, summary,
                 engine))
            run_id = cur.lastrowid
    finally:
        conn.close()
    run_telemetry.started(run_id, agent, issue, iteration, model, resumed, status_at_start)
    return run_id


def finish(run_id, ended_at, duration_s, outcome, summary, cost_usd, session_cost_usd, stats, log_file,
           session_id=None):
    """Close a run. `session_id`: the session the engine reported, when it differs from the one recorded at the
    start (agy names its own sessions, so the id Talos made up at the start is not its transcript's); None or ""
    keeps the one recorded at the start."""
    sets = ("ended_at = ?, duration_s = ?, outcome = ?, summary = ?, cost_usd = ?, session_cost_usd = ?, "
            + ", ".join(f"{k} = ?" for k in STATS) + ", log_file = ?, session_id = COALESCE(NULLIF(?, ''), session_id)")
    values = (ended_at, duration_s, outcome, summary, cost_usd, session_cost_usd, *[stats.get(k) for k in STATS],
              log_file, session_id, run_id)
    conn = db.connect()
    try:
        with conn:
            # the first finish closes the open row (atomically, so only it reports); a later one only overwrites
            first = conn.execute(f"UPDATE runs SET {sets} WHERE id = ? AND ended_at IS NULL", values).rowcount == 1
            if not first:
                conn.execute(f"UPDATE runs SET {sets} WHERE id = ?", values)
        row = conn.execute("SELECT agent, issue, model FROM runs WHERE id = ?", (run_id,)).fetchone() if first else None
    finally:
        conn.close()
    if row:
        run_telemetry.finished(run_id, row[0], str(row[1]), row[2], outcome, duration_s, cost_usd, stats)


def close_unfinished(agent, issue, ended_at, outcome="interrupted"):
    """Mark runs left open by a Talos restart."""
    conn = db.connect()
    try:
        with conn:
            conn.execute("UPDATE runs SET ended_at = ?, outcome = ? WHERE agent = ? AND issue = ? AND ended_at IS NULL",
                         (ended_at, outcome, agent, issue))
    finally:
        conn.close()


def close_unfinished_ideas(agent, ended_at, outcome="interrupted"):
    """Mark an ideas agent's turns left open by a Talos restart."""
    conn = db.connect()
    try:
        with conn:
            conn.execute("UPDATE runs SET ended_at = ?, outcome = ? WHERE agent = ? AND status_at_start = ? "
                         "AND ended_at IS NULL", (ended_at, outcome, agent, IDEA))
    finally:
        conn.close()


def running_ideas():
    """Ideas agents' turns in flight, oldest first."""
    conn = db.connect()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM runs WHERE status_at_start = ? AND ended_at IS NULL "
                                              "ORDER BY id", (IDEA,))]
    finally:
        conn.close()


def recent(limit=20, issue=None):
    conn = db.connect()
    try:
        if issue is None:
            rows = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))
        else:
            rows = conn.execute("SELECT * FROM runs WHERE issue = ? ORDER BY id DESC LIMIT ?", (issue, limit))
        return [dict(r) for r in rows]
    finally:
        conn.close()


def last_finished(agent, issue):
    """The latest finished run of the agent on the issue (or record key), or None."""
    conn = db.connect()
    try:
        row = conn.execute("SELECT * FROM runs WHERE agent = ? AND issue = ? AND ended_at IS NOT NULL "
                           "ORDER BY id DESC LIMIT 1", (agent, issue)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def incremental_cost(reported, previous_session_total, resumed):
    """This run's own cost. Claude reports a resumed session's cumulative cost, so subtract what the
    session had already cost; a fresh session's report is all this run's."""
    if reported is None:
        return None
    if resumed and previous_session_total and reported >= previous_session_total:
        return round(reported - previous_session_total, 6)
    return round(reported, 6)


def peak_context(session_id):
    """The context size (tokens) the latest finished run of the Claude session peaked at; None when unknown."""
    conn = db.connect()
    try:
        row = conn.execute("SELECT peak_context_tokens FROM runs WHERE session_id = ? AND ended_at IS NOT NULL "
                           "ORDER BY id DESC LIMIT 1", (session_id,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()
