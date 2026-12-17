"""What an agent run reports beyond talos.db (PP-007, observability phase 2): a JSON line in talos.log when it starts
and when it finishes, and OTLP metrics when it finishes.

Metrics go to OTEL_EXPORTER_OTLP_ENDPOINT when it is set (set but empty: off); when it isn't, to the local stack's
loopback endpoint while `p4m obs up` is in effect (installer/obs.py HOST_OTLP_ENDPOINT, ENABLED_MARKER). Otherwise
nothing is sent and Talos runs as before. The endpoint is resolved once per Talos process.

  p4m_agent_runs_total            counter    runs, per agent, model and outcome
  p4m_agent_run_duration_seconds  histogram  run duration
  p4m_agent_run_tokens_total      counter    tokens, one series per gen_ai.token.type (input, output)
  p4m_agent_run_cost_usd_total    counter    cost in USD: Claude's own, agy's notional one (config agyPrices)

Attributes: gen_ai.agent.name, gen_ai.request.model, gen_ai.provider.name and outcome. The GenAI keys are the ones
Ares pins (ares app/telemetry/genai.py, semantic conventions 1.37.0); change both together. Resource: service.name
talos, deployment.environment from DEPLOYMENT_ENVIRONMENT (as Hermes), else "development".

A workflow step that carries a W3C traceparent runs inside correlated(): its JSON lines then carry the trace id as
correlation_id, as Ares and Hermes log it. Nothing here raises into a run: a failure is logged and dropped.
"""

import math
import os
import re
import sys
import threading
from contextlib import contextmanager

from . import otlp
from .config import DEV_TOOLS, LOCAL_DIR, log, log_json

sys.path.insert(0, str(DEV_TOOLS / "installer"))
import obs  # noqa: E402  (stdlib only: where the local stack listens)

CONVENTIONS_VERSION = "1.37.0"
AGENT_NAME = "gen_ai.agent.name"
REQUEST_MODEL = "gen_ai.request.model"
PROVIDER_NAME = "gen_ai.provider.name"
TOKEN_TYPE = "gen_ai.token.type"
OUTCOME = "outcome"
PROVIDER = "anthropic"

RUNS = "p4m_agent_runs_total"
DURATION = "p4m_agent_run_duration_seconds"
TOKENS = "p4m_agent_run_tokens_total"
COST = "p4m_agent_run_cost_usd_total"
DURATION_BOUNDS = (30, 60, 120, 300, 600, 900, 1200, 1800, 2700, 3600, 5400, 7200)

SERVICE = "talos"
ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_ENDPOINT"
ENVIRONMENT_ENV = "DEPLOYMENT_ENVIRONMENT"
DEFAULT_ENVIRONMENT = "development"

_TRACEPARENT = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})(-.*)?$")
_local = threading.local()
_lock = threading.Lock()
_sink = None        # (Meter, Exporter, resource) once resolved; (None, None, None) when metrics are off


def correlation_id(traceparent):
    """The trace id of a W3C traceparent, None for anything that isn't one (the value is untrusted)."""
    match = _TRACEPARENT.match(traceparent.strip()) if isinstance(traceparent, str) else None
    if not match:
        return None
    version, trace_id, parent_id, _, rest = match.groups()
    if version == "ff" or (version == "00" and rest is not None) or set(trace_id) == {"0"} or set(parent_id) == {"0"}:
        return None
    return trace_id


@contextmanager
def correlated(traceparent):
    """Runs started in this thread inside the block log the traceparent's trace id as correlation_id."""
    previous = getattr(_local, "correlation_id", None)
    _local.correlation_id = correlation_id(traceparent)
    try:
        yield
    finally:
        _local.correlation_id = previous


def endpoint(env=None, local_dir=LOCAL_DIR):
    """The /v1/metrics URL to send to, None for off."""
    env = os.environ if env is None else env
    if ENDPOINT_ENV in env:
        return otlp.metrics_url(env[ENDPOINT_ENV])
    if local_dir.joinpath(*obs.ENABLED_MARKER).exists():
        return otlp.metrics_url(obs.HOST_OTLP_ENDPOINT)
    return None


def resource(env=None):
    env = os.environ if env is None else env
    return {"service.name": SERVICE,
            "deployment.environment": (env.get(ENVIRONMENT_ENV) or "").strip() or DEFAULT_ENVIRONMENT}


def started(run_id, agent, subject, iteration, model, resumed, status_at_start):
    """A run started: one JSON line."""
    _safely(lambda: log_json(_entry("agent_run_started", run_id, agent, subject, model,
                                    iteration=iteration, resumed=bool(resumed), status_at_start=status_at_start)))


def finished(run_id, agent, subject, model, outcome, duration_s, cost_usd, stats):
    """A run finished: one JSON line, and its metrics when they are on."""
    stats = stats or {}
    _safely(lambda: log_json(_entry("agent_run_finished", run_id, agent, subject, model, outcome=outcome,
                                    duration_s=duration_s, cost_usd=cost_usd,
                                    input_tokens=stats.get("input_tokens"),
                                    output_tokens=stats.get("output_tokens"))))
    _safely(lambda: _record(agent, model, outcome, duration_s, cost_usd, stats))


def record(meter, agent, model, outcome, duration_s, cost_usd, stats):
    """Add one finished run to a meter."""
    attrs = {AGENT_NAME: agent or "", REQUEST_MODEL: model or "", PROVIDER_NAME: PROVIDER, OUTCOME: outcome or ""}
    duration = _number(float, duration_s)
    tokens = [(token_type, _number(int, stats.get(key))) for token_type, key in (("input", "input_tokens"),
                                                                                ("output", "output_tokens"))]
    cost = _number(float, cost_usd)
    meter.add(RUNS, 1, attrs, "{run}", "Agent runs Talos finished")
    if duration is not None:
        meter.record(DURATION, duration, attrs, DURATION_BOUNDS, "s", "Agent run duration")
    for token_type, count in tokens:
        if count is not None:
            meter.add(TOKENS, count, {**attrs, TOKEN_TYPE: token_type}, "{token}", "Agent run tokens")
    if cost is not None:
        meter.add(COST, cost, attrs, "{USD}", "Agent run cost in USD as Claude reports it")


def _number(kind, value):
    """value as kind, or None when it is missing or not a finite number (that value is skipped, not the run)."""
    try:
        number = kind(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _record(agent, model, outcome, duration_s, cost_usd, stats):
    meter, exporter, res = _metrics()
    if meter is None:
        return
    record(meter, agent, model, outcome, duration_s, cost_usd, stats)
    exporter.send(meter.payload(res))


def _metrics():
    global _sink
    with _lock:
        if _sink is None:
            url = endpoint()
            _sink = ((otlp.Meter(SERVICE), otlp.Exporter(url, log), resource()) if url else (None, None, None))
            if url:
                log(f"telemetry: sending agent run metrics to {url}")
        return _sink


def _entry(event, run_id, agent, subject, model, **fields):
    entry = {"msg": event, "event": event, "run_id": run_id, "agent": agent, "subject": subject, "model": model,
             **fields}
    cid = getattr(_local, "correlation_id", None)
    if cid:
        entry["correlation_id"] = cid
    return entry


def _safely(action):
    try:
        action()
    except Exception as e:      # telemetry never breaks a run
        try:
            log(f"telemetry: {e}")
        except Exception:
            pass
