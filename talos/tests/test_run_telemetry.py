"""Agent run telemetry (adt-5614): the OTLP/HTTP JSON body, the endpoint (off by default), a sender that never
blocks or raises, and the JSON log lines of runs.start/finish with a workflow step's correlation id."""

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lib import config, otlp, run_telemetry, runs, workflow_steps  # noqa: E402
from test_policy import make_agent, make_issue  # noqa: E402
from test_workflow_steps import StepTracker  # noqa: E402

TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
STATS = {"input_tokens": 1200, "output_tokens": 340, "turns": 7}


def clock(*values):
    values = iter(values)
    return lambda: next(values)


def values(kvs):
    """{key: python value} of an OTLP KeyValue list."""
    out = {}
    for kv in kvs:
        (kind, value), = kv["value"].items()
        out[kv["key"]] = int(value) if kind == "intValue" else value
    return out


def log_lines():
    """The JSON lines of talos.log."""
    text = (config.STATE_DIR / "talos.log").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.startswith("{")]


class PayloadTest(unittest.TestCase):
    def payload(self):
        meter = otlp.Meter("talos", clock_ns=clock(1000, 2000))
        run_telemetry.record(meter, "odysseus", "opus", "done", 400.0, 1.25, STATS)
        run_telemetry.record(meter, "odysseus", "opus", "done", 20.0, 0.5, STATS)
        run_telemetry.record(meter, "odysseus", "sonnet", "timeout", 9000.0, None, {})
        return meter.payload(run_telemetry.resource({"DEPLOYMENT_ENVIRONMENT": "dev-laptop"}))

    def metrics(self):
        body = self.payload()
        self.assertEqual(list(body), ["resourceMetrics"])
        scope = body["resourceMetrics"][0]["scopeMetrics"][0]
        self.assertEqual(scope["scope"], {"name": "talos"})
        return {m["name"]: m for m in scope["metrics"]}

    def test_resource_names_the_service_and_the_machine_environment(self):
        resource = self.payload()["resourceMetrics"][0]["resource"]
        self.assertEqual(values(resource["attributes"]),
                         {"service.name": "talos", "deployment.environment": "dev-laptop"})
        self.assertEqual(run_telemetry.resource({})["deployment.environment"], "development")

    def test_runs_are_a_cumulative_monotonic_sum_per_agent_model_and_outcome(self):
        runs_metric = self.metrics()[run_telemetry.RUNS]
        self.assertEqual(runs_metric["sum"]["aggregationTemporality"], 2)
        self.assertIs(runs_metric["sum"]["isMonotonic"], True)
        points = {(a["gen_ai.request.model"], a["outcome"]): p for p in runs_metric["sum"]["dataPoints"]
                  for a in [values(p["attributes"])]}
        self.assertEqual(points[("opus", "done")]["asInt"], "2")      # int64 is a string in OTLP JSON
        self.assertEqual(points[("sonnet", "timeout")]["asInt"], "1")
        attrs = values(runs_metric["sum"]["dataPoints"][0]["attributes"])
        self.assertEqual(attrs["gen_ai.agent.name"], "odysseus")
        self.assertEqual(attrs["gen_ai.provider.name"], "anthropic")
        point = points[("opus", "done")]
        self.assertEqual((point["startTimeUnixNano"], point["timeUnixNano"]), ("1000", "2000"))

    def test_duration_is_an_explicit_bucket_histogram_in_seconds(self):
        metric = self.metrics()[run_telemetry.DURATION]
        self.assertEqual(metric["unit"], "s")
        self.assertEqual(metric["histogram"]["aggregationTemporality"], 2)
        point = next(p for p in metric["histogram"]["dataPoints"]
                     if values(p["attributes"])["gen_ai.request.model"] == "opus")
        self.assertEqual(point["explicitBounds"], list(run_telemetry.DURATION_BOUNDS))
        self.assertEqual(len(point["bucketCounts"]), len(point["explicitBounds"]) + 1)
        self.assertEqual((point["count"], point["sum"], point["min"], point["max"]), ("2", 420.0, 20.0, 400.0))
        counts = [int(c) for c in point["bucketCounts"]]
        self.assertEqual((counts[0], counts[4], sum(counts)), (1, 1, 2))   # 20 <= 30; 300 < 400 <= 600
        slow = next(p for p in metric["histogram"]["dataPoints"]
                    if values(p["attributes"])["gen_ai.request.model"] == "sonnet")
        self.assertEqual(slow["bucketCounts"][-1], "1")                    # past the last bound

    def test_tokens_per_type_and_cost_only_where_recorded(self):
        metrics = self.metrics()
        tokens = {values(p["attributes"])["gen_ai.token.type"]: p["asInt"]
                  for p in metrics[run_telemetry.TOKENS]["sum"]["dataPoints"]}
        self.assertEqual(tokens, {"input": "2400", "output": "680"})       # the sonnet run had none
        cost = metrics[run_telemetry.COST]["sum"]["dataPoints"]
        self.assertEqual([(values(p["attributes"])["gen_ai.request.model"], p["asDouble"]) for p in cost],
                         [("opus", 1.75)])

    def test_a_malformed_value_is_skipped_not_the_whole_run(self):
        meter = otlp.Meter("talos")
        run_telemetry.record(meter, "odysseus", "opus", "done", "n/a", float("nan"),
                             {"input_tokens": "lots", "output_tokens": 5})
        metrics = {m["name"]: m for m in meter.payload([])["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]}
        self.assertEqual(sorted(metrics), sorted([run_telemetry.RUNS, run_telemetry.TOKENS]))
        tokens = {values(p["attributes"])["gen_ai.token.type"]: p["asInt"]
                  for p in metrics[run_telemetry.TOKENS]["sum"]["dataPoints"]}
        self.assertEqual(tokens, {"output": "5"})

    def test_the_body_is_json(self):
        self.assertEqual(json.loads(json.dumps(self.payload())), self.payload())


class EndpointTest(unittest.TestCase):
    def setUp(self):
        self.local = Path(tempfile.mkdtemp())

    def test_the_env_setting_wins_and_gets_the_metrics_path(self):
        env = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318/"}
        self.assertEqual(run_telemetry.endpoint(env, self.local), "http://collector:4318/v1/metrics")

    def test_unset_is_off_unless_the_local_stack_is_up(self):
        self.assertIsNone(run_telemetry.endpoint({}, self.local))
        marker = self.local.joinpath(".p4m", "obs", "enabled")
        marker.parent.mkdir(parents=True)
        marker.touch()
        self.assertEqual(run_telemetry.endpoint({}, self.local), "http://127.0.0.1:4318/v1/metrics")

    def test_set_but_empty_is_off_even_with_the_stack_up(self):
        self.local.joinpath(".p4m", "obs").mkdir(parents=True)
        self.local.joinpath(".p4m", "obs", "enabled").touch()
        self.assertIsNone(run_telemetry.endpoint({"OTEL_EXPORTER_OTLP_ENDPOINT": " "}, self.local))


class ExporterTest(unittest.TestCase):
    def test_send_returns_at_once_and_posts_in_the_background(self):
        gate, posted = threading.Event(), []

        def post(url, body):
            gate.wait(5)
            posted.append((url, body, threading.current_thread().name))

        exporter = otlp.Exporter("http://x/v1/metrics", mock.Mock(), post=post)
        exporter.send({"n": 1})             # the post is blocked: send() must not wait for it
        self.assertEqual(posted, [])
        gate.set()
        self.assertTrue(exporter.flush(5))
        self.assertEqual(posted, [("http://x/v1/metrics", {"n": 1}, "otlp-exporter")])

    def test_failures_are_dropped_with_one_warning_until_a_send_works(self):
        warn, outcomes = mock.Mock(), [OSError("refused"), OSError("refused"), None, OSError("down")]

        def post(url, body):
            outcome = outcomes.pop(0)
            if outcome:
                raise outcome

        exporter = otlp.Exporter("http://x/v1/metrics", warn, post=post)
        for n in range(4):
            exporter.send({"n": n})
            self.assertTrue(exporter.flush(5))
        self.assertEqual(warn.call_count, 2)
        self.assertIn("refused", warn.call_args_list[0].args[0])

    def test_a_full_queue_drops_instead_of_blocking(self):
        gate = threading.Event()
        exporter = otlp.Exporter("http://x/v1/metrics", mock.Mock(), post=lambda url, body: gate.wait(5))
        for n in range(otlp.QUEUE_SIZE + 5):
            exporter.send({"n": n})
        gate.set()
        self.assertTrue(exporter.flush(5))

    def test_the_real_post_to_a_closed_port_raises_for_the_worker_to_drop(self):
        with self.assertRaises(OSError):
            otlp.post_json("http://127.0.0.1:9/v1/metrics", {}, timeout=1)


    def test_a_loopback_collector_bypasses_the_proxy(self):
        def proxies(url):
            handlers = [h for h in otlp._opener(url).handlers if isinstance(h, otlp.urllib.request.ProxyHandler)]
            return [h.proxies for h in handlers]
        with mock.patch.dict("os.environ", {"HTTP_PROXY": "http://proxy:3128", "http_proxy": "http://proxy:3128"}):
            self.assertEqual([p.get("http") for p in proxies("http://127.0.0.1:4318/v1/metrics")], [])
            self.assertEqual([p.get("http") for p in proxies("http://collector:4318/v1/metrics")],
                             ["http://proxy:3128"])


class RunHooksTest(unittest.TestCase):
    """runs.start/finish: JSON lines always, metrics only with an endpoint, never an exception."""

    def setUp(self):
        sink = mock.patch.object(run_telemetry, "_sink", None)
        sink.start()
        self.addCleanup(sink.stop)
        self.agent = f"odysseus-{self._testMethodName}"     # the suite's talos.log is shared: find this test's lines

    def mine(self, run_id):
        return [e for e in log_lines() if e.get("run_id") == run_id and e.get("agent") == self.agent]

    def run_once(self, outcome="done"):
        run_id = runs.start(self.agent, "5614", 1, "opus", "sess", False, "in_progress", "2026-12-13T10:00:00")
        runs.finish(run_id, "2026-12-13T10:05:00", 300.0, outcome, "ok", 0.75, 0.75, STATS, None)
        return run_id

    def test_start_and_finish_log_json_lines(self):
        run_id = self.run_once()
        mine = self.mine(run_id)
        self.assertEqual([e["event"] for e in mine], ["agent_run_started", "agent_run_finished"])
        started, finished = mine
        self.assertEqual((started["service"], started["level"], started["agent"], started["subject"],
                          started["model"], started["iteration"]), ("talos", "info", self.agent, "5614", "opus", 1))
        self.assertEqual(finished["subject"], "5614")
        self.assertEqual((finished["outcome"], finished["duration_s"], finished["cost_usd"],
                          finished["input_tokens"], finished["output_tokens"]), ("done", 300.0, 0.75, 1200, 340))
        self.assertNotIn("correlation_id", finished)

    def test_no_endpoint_means_no_network(self):
        with mock.patch.object(otlp, "post_json") as post, mock.patch.object(otlp, "Exporter") as exporter:
            self.run_once()                 # the suite sets OTEL_EXPORTER_OTLP_ENDPOINT="" (test_00)
        post.assert_not_called()
        exporter.assert_not_called()

    def test_with_an_endpoint_a_finished_run_is_sent(self):
        sent = []
        with mock.patch.dict("os.environ", {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"}), \
                mock.patch.object(otlp, "post_json", lambda url, body: sent.append((url, body))):
            self.run_once()
            run_telemetry._sink[1].flush(5)
        self.assertEqual(len(sent), 1)
        url, body = sent[0]
        self.assertEqual(url, "http://collector:4318/v1/metrics")
        names = [m["name"] for m in body["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]]
        self.assertIn(run_telemetry.RUNS, names)

    def test_a_run_finished_twice_is_reported_once(self):
        run_id = self.run_once()
        with mock.patch.object(run_telemetry, "_record") as record:
            runs.finish(run_id, "2026-12-13T10:06:00", 360.0, "done", "again", 0.75, 0.75, STATS, None)
        record.assert_not_called()
        self.assertEqual([e["event"] for e in self.mine(run_id)], ["agent_run_started", "agent_run_finished"])

    def test_a_failing_telemetry_does_not_break_the_run(self):
        with mock.patch.object(run_telemetry, "log_json", side_effect=OSError("disk full")), \
                mock.patch.object(run_telemetry, "_record", side_effect=ValueError("bad")), \
                mock.patch.object(run_telemetry, "log") as log:
            run_id = self.run_once()
        self.assertTrue(run_id)
        self.assertEqual(log.call_count, 3)    # start's line, finish's line, finish's metrics

    def test_a_correlated_run_logs_the_trace_id(self):
        with run_telemetry.correlated(TRACEPARENT):
            run_id = self.run_once()
        self.assertEqual({e.get("correlation_id") for e in self.mine(run_id)}, {TRACE_ID})

    def test_a_malformed_traceparent_gives_no_correlation_id(self):
        for bad in ("nope", "ff-" + TRACEPARENT[3:], TRACEPARENT + "-extra", "00-" + "0" * 32 + TRACEPARENT[35:],
                    None, 42):
            self.assertIsNone(run_telemetry.correlation_id(bad), bad)
        self.assertEqual(run_telemetry.correlation_id(" " + TRACEPARENT.upper().lower() + " "), TRACE_ID)


class StepCorrelationTest(unittest.TestCase):
    def test_a_step_runs_inside_the_traceparent_of_its_run_request(self):
        with mock.patch.object(workflow_steps, "log", lambda *a, **k: None):
            steps = workflow_steps.StepRunner(make_agent(), StepTracker(make_issue()), mock.Mock())
            seen = []
            steps.handle = lambda sid: seen.append((sid, getattr(run_telemetry._local, "correlation_id", None)))
            steps._workers = mock.Mock(retire=mock.Mock(side_effect=[False, True]))
            steps.on_event({"eventName": workflow_steps.STEP_EVENT,
                            "meta": {"stepId": "s-1", "traceparent": TRACEPARENT}})
            steps.on_event({"eventName": workflow_steps.STEP_EVENT,     # a repeat keeps the first trace
                            "meta": {"stepId": "s-1",
                                     "traceparent": "00-" + "1" * 32 + "-00f067aa0ba902b7-01"}})
            steps._loop()
        self.assertEqual(seen, [("s-1", TRACE_ID)])
        self.assertIsNone(getattr(run_telemetry._local, "correlation_id", None))
        self.assertEqual(steps._traceparents, {})


if __name__ == "__main__":
    unittest.main()
