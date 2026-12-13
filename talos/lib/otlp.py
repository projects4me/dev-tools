"""OTLP/HTTP JSON metrics with the standard library only (dev-tools takes no third-party packages, so no OTel SDK).

Meter keeps cumulative counters and histograms in memory, like the SDK's default temporality, and builds the
/v1/metrics JSON body (ExportMetricsServiceRequest, proto3 JSON mapping: 64-bit integers as strings). Exporter posts
such bodies from one background thread: send() only queues, so a run never waits on the collector; a failed post
is dropped with one warning until a post succeeds again. Being cumulative, a dropped body loses nothing for good:
the next one carries the totals.

https://opentelemetry.io/docs/specs/otlp/#otlphttp-request  (JSON encoding)
"""

import json
import queue
import threading
import time
import urllib.parse
import urllib.request

METRICS_PATH = "/v1/metrics"
CUMULATIVE = 2          # AggregationTemporality.AGGREGATION_TEMPORALITY_CUMULATIVE
POST_TIMEOUT_S = 5
QUEUE_SIZE = 32         # bodies waiting to be sent; beyond that new ones are dropped


def metrics_url(base):
    """The /v1/metrics URL for OTEL_EXPORTER_OTLP_ENDPOINT (the base URL of all signals), None when it is blank."""
    base = (base or "").strip()
    return base.rstrip("/") + METRICS_PATH if base else None


def attributes(values):
    """OTLP KeyValue list for a {key: str|int|float|bool} dict, in key order."""
    out = []
    for key in sorted(values):
        value = values[key]
        if isinstance(value, bool):
            any_value = {"boolValue": value}
        elif isinstance(value, int):
            any_value = {"intValue": str(value)}
        elif isinstance(value, float):
            any_value = {"doubleValue": value}
        else:
            any_value = {"stringValue": str(value)}
        out.append({"key": key, "value": any_value})
    return out


class Meter:
    """Cumulative sums and histograms since the meter was made, per metric name and attribute set."""

    def __init__(self, scope, clock_ns=time.time_ns):
        self.scope = scope
        self._clock = clock_ns
        self._start = str(clock_ns())
        self._lock = threading.Lock()
        self._metrics = {}      # name -> {"kind", "unit", "description", "bounds", "points": {attr key: state}}

    def add(self, name, value, attrs, unit, description):
        """Add to a monotonic sum (a counter)."""
        with self._lock:
            points = self._metric(name, "sum", unit, description, None)["points"]
            key = tuple(sorted(attrs.items()))
            points[key] = points.get(key, 0) + value

    def record(self, name, value, attrs, bounds, unit, description):
        """Record one value in an explicit-bucket histogram."""
        with self._lock:
            metric = self._metric(name, "histogram", unit, description, tuple(bounds))
            key = tuple(sorted(attrs.items()))
            point = metric["points"].setdefault(key, {"count": 0, "sum": 0.0, "min": value, "max": value,
                                                      "buckets": [0] * (len(metric["bounds"]) + 1)})
            point["count"] += 1
            point["sum"] += value
            point["min"], point["max"] = min(point["min"], value), max(point["max"], value)
            point["buckets"][sum(1 for b in metric["bounds"] if value > b)] += 1   # (b[i-1], b[i]], as OTLP

    def payload(self, resource):
        """The ExportMetricsServiceRequest JSON body with everything recorded so far."""
        now = str(self._clock())
        with self._lock:
            metrics = [self._encode(name, metric, now) for name, metric in sorted(self._metrics.items())]
        return {"resourceMetrics": [{
            "resource": {"attributes": attributes(resource)},
            "scopeMetrics": [{"scope": {"name": self.scope}, "metrics": metrics}],
        }]}

    def _metric(self, name, kind, unit, description, bounds):
        metric = self._metrics.setdefault(name, {"kind": kind, "unit": unit, "description": description,
                                                 "bounds": bounds, "points": {}})
        if metric["kind"] != kind:
            raise ValueError(f"metric {name} is a {metric['kind']}, not a {kind}")
        return metric

    def _encode(self, name, metric, now):
        head = {"name": name, "unit": metric["unit"], "description": metric["description"]}
        times = {"startTimeUnixNano": self._start, "timeUnixNano": now}
        if metric["kind"] == "sum":
            points = [{"attributes": attributes(dict(key)), **times,
                       **({"asInt": str(v)} if isinstance(v, int) else {"asDouble": float(v)})}
                      for key, v in metric["points"].items()]
            return {**head, "sum": {"aggregationTemporality": CUMULATIVE, "isMonotonic": True, "dataPoints": points}}
        points = [{"attributes": attributes(dict(key)), **times, "count": str(p["count"]), "sum": p["sum"],
                   "min": p["min"], "max": p["max"], "bucketCounts": [str(c) for c in p["buckets"]],
                   "explicitBounds": list(metric["bounds"])}
                  for key, p in metric["points"].items()]
        return {**head, "histogram": {"aggregationTemporality": CUMULATIVE, "dataPoints": points}}


def post_json(url, body, timeout=POST_TIMEOUT_S):
    """POST a JSON body; raises on a network error or a non-2xx answer (urllib raises HTTPError for those)."""
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json"})
    with _opener(url).open(request, timeout=timeout) as response:
        response.read()


LOOPBACK = ("127.0.0.1", "localhost", "::1")


def _opener(url):
    """urllib's default opener, but a loopback collector is reached directly even when HTTP_PROXY is set."""
    if urllib.parse.urlsplit(url).hostname in LOOPBACK:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


class Exporter:
    """Sends bodies to one URL from a daemon thread; never blocks the caller and never raises."""

    def __init__(self, url, warn, post=None):
        self.url = url
        self._warn = warn
        self._post = post or post_json
        self._queue = queue.Queue(QUEUE_SIZE)
        self._thread = None
        self._thread_lock = threading.Lock()
        self._failing = False

    def send(self, body):
        try:
            self._queue.put_nowait(body)
        except queue.Full:
            return          # the collector is slow or gone; the next body carries the totals
        with self._thread_lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._work, name="otlp-exporter", daemon=True)
                self._thread.start()

    def flush(self, timeout=None):
        """Wait until the queued bodies are handled (tests, shutdown); True when they are."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if deadline is not None and time.monotonic() > deadline:
                return False
            time.sleep(0.01)
        return True

    def _work(self):
        while True:
            body = self._queue.get()
            try:
                self._post(self.url, body)
                self._failing = False
            except Exception as e:      # dropped: telemetry must never break a run
                if not self._failing:
                    self._failing = True
                    try:
                        self._warn(f"telemetry: could not send metrics to {self.url} ({e}); dropping them until "
                                   f"it answers again")
                    except Exception:
                        pass
            finally:
                self._queue.task_done()
