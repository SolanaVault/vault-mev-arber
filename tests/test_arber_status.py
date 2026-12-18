"""Status snapshots with synthetic Docker metadata and loopback responses."""
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import arber_status as runtime


NOW = 1735689600  # 2025-01-01 UTC
IMAGE = "sha256:" + "a" * 64
METRICS = b"""
# TYPE pools_loaded_total gauge
pools_loaded_total{validator_identity="private-value",service="arber",type="all"} 7500
pools_loaded_total{service="other",type="all"} 11111
pools_loaded_total{service="arber",type="other"} 99999
pools_updated_total{type="alpha",service="arber"} 1234
pools_updated_total{service="arber",type="beta"} 5
node_replay_lag_ms{service="arber"} 12
process_cpu_percent{service="arber"} 250.0
process_rss_bytes{service="arber"} 134217728
vault_mev_submit_result_total{service="arber",status="success"} 3
vault_mev_submit_result_total{status="other",service="arber"} 6
"""


class StatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.node = Path(tmp.name)
        (self.node / ".image-id").write_text(IMAGE + "\n")
        self.container = dict(state="running", health="healthy", image=IMAGE, version="1.2.3",
                              exit=0, oom=False, restarts=1, started="2024-12-30T21:16:23.123456789Z",
                              directory=str(self.node), cpus="1-5,10-12", oneoff="False")
        self.services = [self.container]
        self.health = dict(ok=True, current_slot=12345678, current_timestamp=NOW - 2)
        self.ready = (200, b'{"ok":true}')
        self.metrics = (200, METRICS)
        self.visited = []

    def get(self, port, endpoint, limit):
        self.visited.append((port, endpoint))
        return {"/healthz": (200, json.dumps(self.health)), "/readyz": self.ready,
                "/metrics": self.metrics}[endpoint]

    def snapshot(self):
        with patch.object(runtime, "containers", return_value=self.services), \
                patch.object(runtime.time, "time", return_value=NOW), \
                patch.object(runtime, "get", side_effect=self.get):
            rows = list(runtime.report("test", self.node))
        for row in rows:
            self.assertIn(row[0], ("OK", "WARNING", "ERROR"))
            self.assertIn(len(row), (3, 4))
            self.assertNotRegex("".join(row), r"[\r\n\t\x1b]|private-value")
        return "\n".join(" ".join(row) for row in rows)

    def test_running_report_shows_live_counts(self):
        output = self.snapshot()
        for value in ("Running for 1d 2h 43m, 1 restart", "Docker CPUs 1-5,10-12", "v1.2.3",
                      "Slot 12,345,678", "Clock 2s ago", "Ready", "7,500 loaded", "1,239 updates",
                      "CPU 2.50 cores", "RSS 128 MiB", "12 ms", "9 results, 3 successful"):
            self.assertIn(value, output)
        self.assertNotRegex(output, "ERROR|WARNING")
        self.assertEqual(self.visited, [(8787, "/healthz"), (8787, "/readyz"), (9464, "/metrics")])

    def test_stopped_or_ambiguous_never_reports_another_process(self):
        for state, code, oom, expected in (("exited", 0, False, "Stopped"),
                                           ("exited", 9, False, "exit code 9"),
                                           ("exited", 137, True, "memory limit"),
                                           ("restarting", 1, False, "Restarting"),
                                           ("created", 0, False, "never started"),
                                           ("paused", 0, False, "Paused")):
            self.container.update(state=state, exit=code, oom=oom)
            self.assertIn(expected, self.snapshot())
        self.services = []
        self.assertIn("No container", self.snapshot())
        self.services = [self.container, self.container]
        self.assertIn("Multiple service", self.snapshot())
        self.services = [dict(self.container, state="running", directory="/other")]
        self.assertIn("Different Compose checkout", self.snapshot())
        self.assertEqual(self.visited, [])

    def test_stopped_container_may_predate_an_upgrade(self):
        self.container.update(state="exited", image="sha256:" + "b" * 64)
        row = runtime.image_row(self.container, self.node)
        self.assertEqual(row[:2], ("WARNING", "Last container image"))
        self.assertIn("./arber check", row[3])

    def test_startup_is_distinct_from_an_unhealthy_service(self):
        self.container["health"] = "starting"
        self.ready = (503, b'{"ok":false}')
        self.health.update(current_slot=0, current_timestamp=0)
        output = self.snapshot()
        self.assertIn("Waiting for the first update", output)
        self.assertIn("WARNING Stream readiness", output)
        self.assertNotIn("ERROR", output)
        self.container["health"] = "unhealthy"
        output = self.snapshot()
        self.assertIn("ERROR Docker health", output)
        self.assertIn("ERROR Stream readiness", output)
        self.assertIn("HTTP 503", output)
        self.assertIn("./arber logs", output)

    def test_clock_age_and_readiness_are_checked_independently(self):
        for age in (-11, 11):
            self.health["current_timestamp"] = NOW - age
            self.assertIn("ERROR Arber slot", self.snapshot())
        self.health["current_timestamp"] = NOW - 10
        self.ready = (200, b'{"ok":false}')
        output = self.snapshot()
        self.assertIn("OK Arber slot", output)
        self.assertIn("ERROR Stream readiness", output)

    def test_metrics_and_untrusted_output(self):
        self.container.update(image="sha256:" + "b" * 64, version="private-value\n", cpus="private-value")
        self.health["current_slot"] = "private-value"
        self.ready = (302, b"private-value")
        self.metrics = (200, b'process_rss_bytes{service="arber"} NaN\nprivate-value')
        output = self.snapshot()
        self.assertIn("ERROR Installed image", output)
        self.assertIn("ERROR Arber slot", output)
        self.assertIn("ERROR Stream readiness", output)
        self.assertIn("WARNING Runtime metrics", output)
        self.assertNotIn("0 results", output)

    def test_lag_and_empty_pools_need_review(self):
        self.metrics = (200, b'pools_loaded_total{service="arber",type="all"} 0\n'
                             b'node_replay_lag_ms{service="arber"} 2000\n')
        output = self.snapshot()
        self.assertIn("WARNING Pools", output)
        self.assertIn("WARNING Last replay lag", output)
        self.assertIn("No submission results reported yet", output)

    def test_one_off_probes_are_ignored_and_docker_commands_are_read_only(self):
        ids = "a" * 64 + "\n" + "b" * 64
        items = [dict(self.container, oneoff="True"), self.container]
        with patch.object(runtime, "docker", side_effect=[ids, "\n".join(map(json.dumps, items))]) as docker:
            self.assertEqual(runtime.containers("test"), [self.container])
        first, second = [call.args for call in docker.call_args_list]
        self.assertEqual(first[:2], ("container", "ls"))
        self.assertIn("label=com.docker.compose.project=test", first)
        self.assertIn("label=com.docker.compose.service=arber", first)
        self.assertEqual(second[:3], ("container", "inspect", "--format"))
        self.assertNotIn("Env", second[3])
        self.assertNotIn("Log", second[3])

    def test_failures_hide_raw_output(self):
        output = io.StringIO()
        with patch.object(runtime, "docker", side_effect=subprocess.TimeoutExpired("private-value", 8)), \
                redirect_stdout(output):
            runtime.main("test")
        self.assertIn("ERROR", output.getvalue())
        self.assertNotIn("private-value", output.getvalue())

    @patch("arber_status.http.client.HTTPConnection")
    def test_bounded_loopback_get_without_redirects(self, http):
        conn = http.return_value
        response = conn.getresponse.return_value.__enter__.return_value
        response.status = 302
        response.read.return_value = b"private-value"
        self.assertIsNone(runtime.probe("/healthz"))
        http.assert_called_once_with("127.0.0.1", 8787, timeout=2)
        conn.request.assert_called_once_with("GET", "/healthz")
        response.read.assert_called_once_with(4097)
        response.status = 200
        response.read.return_value = b'{"ok":true}' + b' ' * 4096
        self.assertIsNone(runtime.probe("/readyz"))
        http.side_effect = TimeoutError
        self.assertIsNone(runtime.probe("/healthz"))
        self.assertEqual(list(runtime.metric_rows())[0][0], "WARNING")
