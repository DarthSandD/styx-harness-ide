"""OTEL export: OTLP/HTTP JSON traces/metrics/logs from the event
store, OTEL_* env config, redaction, and the styx otel CLI.

A fake collector (stdlib HTTP server on loopback) records every
request, so the wire format, headers, retries, and partial-success
handling are proven without a real collector or any dependency.
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness import cli
from styx_harness.events.store import EventStore
from styx_harness.otel import (
    OtelConfig, OtelConfigError, OtelExportError, build_logs_payload,
    build_metrics_payload, build_traces_payload, event_store_stats,
    export_events, export_from_store, read_events, send_test)

SECRET = "sk-" + "a" * 24
HEADER_SECRET = "collector-token-value-123"


class FakeCollector:
    """Records POSTs; `responses` is a queue of (status, body)."""

    def __init__(self, responses=None):
        self.requests = []
        self.responses = list(responses or [])
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                outer.requests.append({
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": body,
                    "json": json.loads(body.decode("utf-8")),
                })
                status, payload = (outer.responses.pop(0)
                                   if outer.responses else (200, b"{}"))
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # Daemon handler threads + a short poll interval: shutdown()
        # must not wait on a handler thread starved under suite load.
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.05),
            daemon=True)
        self.thread.start()
        self.endpoint = "http://127.0.0.1:%d" % self.server.server_address[1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def paths(self):
        return [request["path"] for request in self.requests]


def seed_store(path):
    store = EventStore(path)
    store.append("s1", "session_started",
                 {"task": "fix it with " + SECRET,
                  "system_prompt": "be careful"},
                 created_at="2026-12-16T00:00:00+00:00", event_id="s1-1")
    store.append("s1", "assistant_message",
                 {"text": "reading", "tool_calls": [
                     {"id": "c1", "name": "read",
                      "arguments": {"path": "a.txt"}}],
                  "usage": {"input_tokens": 10, "output_tokens": 5},
                  "cost_usd": 0.25},
                 created_at="2026-12-16T00:00:01+00:00", event_id="s1-2")
    store.append("s1", "tool_result",
                 {"tool_call_id": "c1", "name": "read",
                  "content": "hello " + SECRET},
                 created_at="2026-12-16T00:00:02+00:00", event_id="s1-3")
    store.append("s1", "approval_resolved",
                 {"tool": "edit", "approved": True,
                  "api_key": "plain-secret-value"},
                 created_at="2026-12-16T00:00:03+00:00", event_id="s1-4")
    store.append("s1", "usage",
                 {"input_tokens": 3, "output_tokens": 2,
                  "cost_usd": None},
                 created_at="2026-12-16T00:00:05+00:00", event_id="s1-5")
    store.append("s1", "session_finished", {"final_text": "done"},
                 created_at="2026-12-16T00:00:07+00:00", event_id="s1-6")
    store.append("s2", "session_started", {"task": "break"},
                 created_at="2026-12-16T01:00:00+00:00", event_id="s2-1")
    store.append("s2", "session_failed", {"error": "boom " + SECRET},
                 created_at="2026-12-16T01:00:04+00:00", event_id="s2-2")
    store.close()
    return path


def attrs_of(item):
    return {entry["key"]: entry["value"]
            for entry in item.get("attributes", [])}


class OtelConfigTests(unittest.TestCase):
    def test_unconfigured_is_disabled(self):
        config = OtelConfig.from_env({})
        self.assertFalse(config.enabled)
        self.assertFalse(config.configured)
        self.assertEqual(config.endpoint_for("traces"), "")
        with self.assertRaises(OtelConfigError):
            export_events([{"session_id": "s", "type": "x"}], config)

    def test_env_endpoints_headers_and_precedence(self):
        config = OtelConfig.from_env({
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318/",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT":
                "https://collector.example:4318/custom/traces",
            "OTEL_EXPORTER_OTLP_HEADERS":
                "Authorization=Bearer%20" + HEADER_SECRET + ",x-team=core",
            "OTEL_EXPORTER_OTLP_TRACES_HEADERS": "x-team=traces-team",
            "OTEL_EXPORTER_OTLP_TIMEOUT": "2500",
            "OTEL_EXPORTER_OTLP_LOGS_TIMEOUT": "500",
            "OTEL_SERVICE_NAME": "styx-test",
            "OTEL_RESOURCE_ATTRIBUTES":
                "service.name=ignored,deployment.environment=dev",
            "OTEL_METRICS_EXPORTER": "none",
        })
        self.assertTrue(config.enabled)
        self.assertEqual(config.endpoint_for("metrics"),
                         "http://localhost:4318/v1/metrics")
        self.assertEqual(config.endpoint_for("logs"),
                         "http://localhost:4318/v1/logs")
        # Per-signal endpoint is used exactly as given.
        self.assertEqual(config.endpoint_for("traces"),
                         "https://collector.example:4318/custom/traces")
        self.assertEqual(config.headers_for("traces")["x-team"],
                         "traces-team")
        self.assertEqual(config.headers_for("logs")["x-team"], "core")
        self.assertEqual(config.headers_for("logs")["Authorization"],
                         "Bearer " + HEADER_SECRET)
        self.assertEqual(config.timeout_for("traces"), 2.5)
        self.assertEqual(config.timeout_for("logs"), 0.5)
        self.assertEqual(config.service_name, "styx-test")
        self.assertFalse(config.signal_enabled("metrics"))
        self.assertTrue(config.signal_enabled("traces"))

    def test_status_never_prints_secrets(self):
        config = OtelConfig.from_env({
            "OTEL_EXPORTER_OTLP_ENDPOINT":
                "https://user:p4ss@collector.example:4318/base"
                "?api_key=" + HEADER_SECRET,
            "OTEL_EXPORTER_OTLP_HEADERS":
                "Authorization=Bearer%20" + HEADER_SECRET,
            "OTEL_RESOURCE_ATTRIBUTES": "api.token=" + HEADER_SECRET,
        })
        status = json.dumps(config.status())
        self.assertNotIn(HEADER_SECRET, status)
        self.assertNotIn("p4ss", status)
        self.assertIn("Authorization", status)
        self.assertIn("collector.example", status)

    def test_sdk_disabled_and_bad_config(self):
        config = OtelConfig.from_env({
            "OTEL_SDK_DISABLED": "true",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318",
        })
        self.assertFalse(config.enabled)
        with self.assertRaises(OtelConfigError):
            export_events([{"session_id": "s", "type": "x"}], config)
        for env in (
                {"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc",
                 "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4317"},
                {"OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
                 "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318"},
                {"OTEL_EXPORTER_OTLP_ENDPOINT": "localhost:4318"},
                {"OTEL_EXPORTER_OTLP_HEADERS": "no-equals-sign"},
                {"OTEL_TRACES_EXPORTER": "console",
                 "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318"},
                {"OTEL_EXPORTER_OTLP_TIMEOUT": "soon",
                 "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318"},
                {"OTEL_EXPORTER_OTLP_TIMEOUT": "0",
                 "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318"},
                {"OTEL_EXPORTER_OTLP_HEADERS": "Bad Header=value",
                 "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318"},
                {"OTEL_EXPORTER_OTLP_ENDPOINT":
                 "http://localhost:4318/#fragment"}):
            with self.assertRaises(OtelConfigError, msg=str(env)):
                OtelConfig.from_env(env)


class OtelPayloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = seed_store(os.path.join(self.tmp.name, "events.sqlite3"))
        self.events = read_events(self.db)
        self.config = OtelConfig(endpoint="http://localhost:4318")

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_events_windows_and_stats(self):
        self.assertEqual(len(self.events), 8)
        self.assertEqual(len(read_events(self.db, session_id="s1")), 6)
        after = read_events(self.db, after_seq=self.events[2]["seq"])
        self.assertEqual(len(after), 5)
        self.assertEqual(len(read_events(self.db, limit=3)), 3)
        stats = event_store_stats(self.db)
        self.assertEqual((stats["events"], stats["sessions"]), (8, 2))
        missing = os.path.join(self.tmp.name, "missing.sqlite3")
        self.assertFalse(event_store_stats(missing)["exists"])
        self.assertFalse(os.path.exists(missing))
        with self.assertRaises(FileNotFoundError):
            read_events(missing)

    def test_traces_shape_ids_and_redaction(self):
        payload = build_traces_payload(self.events, self.config)
        again = build_traces_payload(self.events, self.config)
        self.assertEqual(payload, again)  # deterministic ids
        resource = payload["resourceSpans"][0]["resource"]
        self.assertEqual(attrs_of(resource)["service.name"],
                         {"stringValue": "styx"})
        spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual(len(spans), 10)  # 8 events + 2 roots
        roots = [s for s in spans if s["name"] == "styx.session"]
        self.assertEqual(len(roots), 2)
        for root in roots:
            self.assertNotIn("parentSpanId", root)
            self.assertEqual(len(root["traceId"]), 32)
            self.assertEqual(len(root["spanId"]), 16)
        children = [s for s in spans if s["name"] != "styx.session"]
        root_ids = {root["spanId"] for root in roots}
        self.assertTrue(all(s["parentSpanId"] in root_ids
                            for s in children))
        failed = [s for s in spans if s["name"] == "styx.session_failed"]
        self.assertEqual(failed[0]["status"]["code"], 2)
        blob = json.dumps(payload)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn("plain-secret-value", blob)
        self.assertNotIn("fix it", blob)       # content off by default
        self.assertNotIn("be careful", blob)
        self.assertNotIn("a.txt", blob)        # tool arguments neither
        self.assertIn("styx.payload.task.length", blob)
        self.assertIn("styx.payload.task.sha256", blob)
        self.assertIn("[REDACTED]", blob)

    def test_include_content_still_redacts_secrets(self):
        config = OtelConfig(endpoint="http://localhost:4318",
                            include_content=True)
        blob = json.dumps(build_traces_payload(self.events, config))
        self.assertIn("fix it", blob)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn("plain-secret-value", blob)

    def test_nested_content_and_complex_list_redaction(self):
        events = [{
            "seq": 1, "session_id": "s9", "event_id": "e1",
            "type": "tool_result",
            "created_at": "2026-12-16T00:00:00+00:00",
            "payload": {
                "arguments": {"path": "private/dir/file.txt"},
                "items": [{"api_key": "plain-secret-value",
                           "note": "hi " + SECRET}],
            },
        }]
        blob = json.dumps(build_traces_payload(events, self.config))
        self.assertNotIn("private/dir/file.txt", blob)
        self.assertNotIn("plain-secret-value", blob)
        config = OtelConfig(endpoint="http://localhost:4318",
                            include_content=True)
        blob = json.dumps(build_traces_payload(events, config))
        self.assertIn("private/dir/file.txt", blob)
        self.assertNotIn("plain-secret-value", blob)
        self.assertNotIn(SECRET, blob)

    def test_logs_shape_and_severity(self):
        payload = build_logs_payload(self.events, self.config)
        records = payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
        self.assertEqual(len(records), 8)
        by_body = {r["body"]["stringValue"]: r for r in records}
        self.assertEqual(
            by_body["styx.session_failed"]["severityText"], "ERROR")
        self.assertEqual(
            by_body["styx.session_started"]["severityText"], "INFO")
        for record in records:
            self.assertEqual(len(record["traceId"]), 32)
            self.assertEqual(len(record["spanId"]), 16)
        self.assertNotIn(SECRET, json.dumps(payload))

    def test_metrics_aggregation(self):
        payload = build_metrics_payload(self.events, self.config)
        metrics = {m["name"]: m for m in
                   payload["resourceMetrics"][0]["scopeMetrics"][0]
                   ["metrics"]}

        def points(name):
            metric = metrics[name]
            body = metric.get("sum") or metric.get("gauge")
            return body["dataPoints"]

        self.assertEqual(points("styx.sessions.total")[0]["asInt"], "2")
        self.assertEqual(
            points("styx.usage.input_tokens")[0]["asInt"], "13")
        self.assertEqual(
            points("styx.usage.output_tokens")[0]["asInt"], "7")
        self.assertAlmostEqual(
            points("styx.cost.usd")[0]["asDouble"], 0.25)
        tool = points("styx.tool.calls.total")
        self.assertEqual(len(tool), 1)
        self.assertEqual(attrs_of(tool[0])["tool.name"],
                         {"stringValue": "read"})
        approvals = points("styx.approvals.total")
        self.assertEqual(attrs_of(approvals[0])["styx.outcome"],
                         {"stringValue": "approved"})
        durations = {attrs_of(p)["session.id"]["stringValue"]:
                     p["asDouble"]
                     for p in points("styx.session.duration")}
        self.assertEqual(durations, {"s1": 7.0, "s2": 4.0})
        events = {attrs_of(p)["styx.event.type"]["stringValue"]:
                  p["asInt"] for p in points("styx.events.total")}
        self.assertEqual(events["session_started"], "2")
        self.assertNotIn(SECRET, json.dumps(payload))


class OtelExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = seed_store(os.path.join(self.tmp.name, "events.sqlite3"))
        self.collector = FakeCollector()

    def tearDown(self):
        self.collector.close()
        self.tmp.cleanup()

    def config(self, **overrides):
        # Generous timeout, same rationale as the CLI test below:
        # these tests assert exactly-once delivery, but the exporter
        # is at-least-once (it retries), so under full-suite load a
        # localhost collector thread starving past the accidental
        # 10s default produced duplicate requests and flaky
        # exactly-once assertions. 60s keeps the deadline out of
        # the way of what is actually being proven.
        values = {"endpoint": self.collector.endpoint,
                  "timeout_s": 60,
                  "headers": {"Authorization": "Bearer " + HEADER_SECRET}}
        values.update(overrides)
        return OtelConfig(**values)

    def test_export_all_signals_to_fake_collector(self):
        result = export_from_store(self.db, self.config())
        self.assertTrue(result["ok"])
        self.assertEqual((result["events"], result["sessions"]), (8, 2))
        self.assertEqual(self.collector.paths(),
                         ["/v1/traces", "/v1/metrics", "/v1/logs"])
        for request in self.collector.requests:
            self.assertEqual(request["headers"].get("Content-Type"),
                             "application/json")
            self.assertEqual(request["headers"].get("Authorization"),
                             "Bearer " + HEADER_SECRET)
            self.assertNotIn(SECRET.encode(), request["body"])
        self.assertEqual(result["signals"]["traces"]["items"], 10)
        self.assertEqual(result["signals"]["logs"]["items"], 8)
        self.assertGreater(result["signals"]["metrics"]["items"], 0)

    def test_signal_subset_and_disabled_exporter(self):
        result = export_from_store(self.db, self.config(),
                                   signals=["logs"])
        self.assertEqual(self.collector.paths(), ["/v1/logs"])
        self.assertEqual(result["skipped"], ["traces", "metrics"])
        config = self.config(
            exporters={"traces": "none", "metrics": "otlp",
                       "logs": "otlp"})
        with self.assertRaises(OtelConfigError):
            export_from_store(self.db, config, signals=["traces"])

    def test_per_signal_endpoint_only_exports_that_signal(self):
        config = OtelConfig(signal_endpoints={
            "traces": self.collector.endpoint + "/v1/traces"})
        result = export_from_store(self.db, config)
        self.assertTrue(result["ok"])
        self.assertEqual(self.collector.paths(), ["/v1/traces"])
        self.assertEqual(result["skipped"], ["metrics", "logs"])
        with self.assertRaises(OtelConfigError):
            export_from_store(self.db, config, signals=["logs"])

    def test_batching(self):
        result = export_from_store(self.db, self.config(batch_size=3),
                                   signals=["logs"])
        self.assertEqual(self.collector.paths(), ["/v1/logs"] * 3)
        self.assertEqual(result["signals"]["logs"]["requests"], 3)

    def test_retry_then_success_and_hard_failure(self):
        self.collector.responses = [(503, b"busy"), (200, b"{}")]
        result = export_from_store(self.db, self.config(),
                                   signals=["traces"],
                                   sleep=lambda _s: None)
        self.assertTrue(result["ok"])
        self.assertEqual(result["signals"]["traces"]["attempts"], 2)
        self.collector.responses = [(400, b"bad " + SECRET.encode())]
        with self.assertRaises(OtelExportError) as caught:
            export_from_store(self.db, self.config(), signals=["traces"],
                              sleep=lambda _s: None)
        self.assertEqual(caught.exception.status, 400)
        self.assertNotIn(SECRET, str(caught.exception))

    def test_partial_success_is_reported_not_ok(self):
        self.collector.responses = [(
            200, json.dumps({"partialSuccess": {
                "rejectedSpans": "2"}}).encode())]
        result = export_from_store(self.db, self.config(),
                                   signals=["traces"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["signals"]["traces"]["rejected"], 2)

    def test_empty_window_sends_nothing_and_test_signal(self):
        result = export_events([], self.config())
        self.assertTrue(result["ok"])
        self.assertEqual(self.collector.requests, [])
        result = send_test(self.config())
        self.assertTrue(result["ok"])
        self.assertEqual(self.collector.paths(),
                         ["/v1/traces", "/v1/metrics", "/v1/logs"])
        self.assertIn(b"otel_test", self.collector.requests[0]["body"])


class OtelCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(self.tmp.name, "data")
        os.makedirs(self.data_dir)
        seed_store(os.path.join(self.data_dir, "events.sqlite3"))
        self.collector = FakeCollector()

    def tearDown(self):
        self.collector.close()
        self.tmp.cleanup()

    def run_cli(self, argv, extra_env=None):
        env = {"PATH": os.environ.get("PATH", ""),
               "HOME": self.tmp.name,
               "STYX_HOME": os.path.join(self.tmp.name, "home")}
        env.update(extra_env or {})
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stdout(stdout), \
                    contextlib.redirect_stderr(stderr):
                code = cli.main(argv + ["--data-dir", self.data_dir])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_status_json_and_human(self):
        code, out, err = self.run_cli(["otel", "status", "--json"], {
            "OTEL_EXPORTER_OTLP_ENDPOINT": self.collector.endpoint,
            "OTEL_EXPORTER_OTLP_HEADERS":
                "Authorization=Bearer%20" + HEADER_SECRET})
        self.assertEqual(code, 0, out + err)
        status = json.loads(out)
        self.assertTrue(status["enabled"])
        self.assertEqual(status["event_store"]["events"], 8)
        self.assertNotIn(HEADER_SECRET, out)
        code, out, err = self.run_cli(["otel", "status"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("disabled", out)
        self.assertIn("OTEL_EXPORTER_OTLP_ENDPOINT", out)

    def test_export_test_and_dry_run(self):
        # Generous timeout: under full-suite load on a small VM the
        # localhost collector thread can starve past the 10s default.
        env = {"OTEL_EXPORTER_OTLP_ENDPOINT": self.collector.endpoint,
               "OTEL_EXPORTER_OTLP_TIMEOUT": "60000"}
        code, out, err = self.run_cli(
            ["otel", "export", "--dry-run", "--json"], env)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.collector.requests, [])
        self.assertIn("resourceSpans", out)
        self.assertNotIn(SECRET, out)
        code, out, err = self.run_cli(["otel", "export", "--json"], env)
        self.assertEqual(code, 0, out + err)
        self.assertTrue(json.loads(out)["ok"])
        self.assertEqual(self.collector.paths(),
                         ["/v1/traces", "/v1/metrics", "/v1/logs"])
        code, out, err = self.run_cli(["otel", "test"], env)
        self.assertEqual(code, 0, out + err)
        self.assertIn("otel test:", out)
        self.assertEqual(len(self.collector.requests), 6)

    def test_export_without_endpoint_exits_2_and_sends_nothing(self):
        code, out, err = self.run_cli(["otel", "export"])
        self.assertEqual(code, 2)
        self.assertIn("OTEL_EXPORTER_OTLP_ENDPOINT", err)
        self.assertEqual(self.collector.requests, [])
        code, out, err = self.run_cli(["otel", "export"], {
            "OTEL_EXPORTER_OTLP_ENDPOINT": self.collector.endpoint,
            "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"})
        self.assertEqual(code, 2)
        self.assertIn("http/json", err)


if __name__ == "__main__":
    unittest.main()
