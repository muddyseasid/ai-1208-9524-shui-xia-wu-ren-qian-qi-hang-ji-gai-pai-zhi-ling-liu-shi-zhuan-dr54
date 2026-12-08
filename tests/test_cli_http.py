"""End-to-end tests for CLI subcommands (demo, bench, fuzz) and ThreadingHTTPServer API."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from auv_mission_fsm.cli import run_bench, run_demo, run_fuzz
from auv_mission_fsm.coordinator import MissionPipelineCoordinator
from auv_mission_fsm.http_api import create_http_server


def _http_json(url: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestCliAndHttpApi(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="auv_http_")
        self._coord = MissionPipelineCoordinator(Path(self._tmp.name) / "api.sqlite")
        self._server = create_http_server(self._coord, host="127.0.0.1", port=0)
        self._port = self._server.server_address[1]
        self._base = f"http://127.0.0.1:{self._port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)
        self._coord.close()
        self._tmp.cleanup()

    def test_cli_demo_runs_and_reports_split_equivalence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="auv_cli_demo_") as tmp:
            res = run_demo(Path(tmp))
            self.assertTrue(res["ok"])
            self.assertEqual(res["wal_mode"], "wal")
            self.assertTrue(res["split_equivalence"]["equivalent"])
            self.assertEqual(res["committed_waypoints_hadal07"], 3)
            self.assertGreaterEqual(res["quarantined_events"], 3)

    def test_cli_bench_completes_fast_with_latency_and_memory_stats(self) -> None:
        with tempfile.TemporaryDirectory(prefix="auv_cli_bench_") as tmp:
            res = run_bench(150, Path(tmp))
            self.assertTrue(res["ok"])
            self.assertEqual(res["items"], 150)
            self.assertGreater(res["frames_per_sec"], 50.0)
            self.assertGreaterEqual(res["p95_latency_ms"], 0.0)
            self.assertGreater(res["peak_memory_kib"], 0.0)

    def test_cli_fuzz_passes_randomized_arbitrary_split_invariants(self) -> None:
        with tempfile.TemporaryDirectory(prefix="auv_cli_fuzz_") as tmp:
            res = run_fuzz(seed=17, iterations=10, data_dir=Path(tmp))
            self.assertTrue(res["ok"])
            self.assertTrue(res["all_split_equivalent"])
            self.assertGreater(res["total_committed_waypoints"], 0)
            self.assertGreater(res["total_quarantined_events"], 0)

    def test_http_healthz_and_routes_endpoints(self) -> None:
        code, health = _http_json(f"{self._base}/healthz")
        self.assertEqual(code, 200)
        self.assertTrue(health["ok"])
        self.assertEqual(health["wal_mode"], "wal")

        code2, routes = _http_json(f"{self._base}/routes")
        self.assertEqual(code2, 200)
        paths = {r["path"] for r in routes["routes"]}
        self.assertIn("/api/v1/charts", paths)
        self.assertIn("/api/v1/sessions", paths)
        self.assertIn("/api/v1/quarantine", paths)

    def test_http_session_streaming_early_sonar_and_waypoint_commit(self) -> None:
        c1, s_res = _http_json(
            f"{self._base}/api/v1/sessions",
            method="POST",
            body={"session_id": "http-s1", "auv_id": "HADAL-HTTP1"},
        )
        self.assertEqual(c1, 201)
        self.assertEqual(s_res["session"]["bound_chart_version"], "chart-v1")

        part1 = (
            b"\xef\xbb\xbf"
            + '$AUV[seq=1] <SONAR ping=12.5kHz floor="海沟东坡" temp=1.8C clarity=0.95> '
            '<WP lat=11°21.0′N lon=142°15.0′E depth=2,100.0 phase=DIVE site="潜点🌊">'.encode("utf-8")
        )
        c2, r2 = _http_json(
            f"{self._base}/api/v1/sessions/http-s1/chunks",
            method="POST",
            body={"chunk_b64": base64.b64encode(part1).decode("ascii")},
        )
        self.assertEqual(c2, 200)
        self.assertEqual(r2["events"][0]["action"], "early_emit_sonar")

        c3, r3 = _http_json(
            f"{self._base}/api/v1/sessions/http-s1/chunks",
            method="POST",
            body={"chunk_text": " {ok=true} $END"},
        )
        self.assertEqual(c3, 200)
        self.assertEqual(r3["events"][0]["action"], "committed_waypoints")

        c4, wps = _http_json(f"{self._base}/api/v1/vehicles/HADAL-HTTP1/waypoints")
        self.assertEqual(c4, 200)
        self.assertEqual(len(wps["waypoints"]), 1)
        self.assertEqual(wps["waypoints"][0]["site_name"], "潜点🌊")

    def test_http_chart_upgrade_rollback_and_session_rebind(self) -> None:
        _http_json(
            f"{self._base}/api/v1/sessions",
            method="POST",
            body={"session_id": "http-s2", "auv_id": "HADAL-HTTP2"},
        )
        _http_json(
            f"{self._base}/api/v1/sessions/http-s2/chunks",
            method="POST",
            body={"chunk_text": "$AUV[seq=1] <WP lat=11.35 lon=142.25"},
        )
        c_up, up = _http_json(
            f"{self._base}/api/v1/charts",
            method="POST",
            body={
                "version_id": "chart-v2",
                "description": "v2",
                "max_allowed_depth_m": 3900.0,
                "zones": [],
            },
        )
        self.assertEqual(c_up, 201)
        self.assertEqual(len(up["isolated_sessions"]), 1)

        c_stale, _ = _http_json(
            f"{self._base}/api/v1/sessions/http-s2/chunks",
            method="POST",
            body={"chunk_text": " depth=1000> $END"},
        )
        self.assertEqual(c_stale, 409)

        c_rb, rb = _http_json(
            f"{self._base}/api/v1/charts/rollback",
            method="POST",
            body={"target_version_id": "chart-v1"},
        )
        self.assertEqual(c_rb, 200)
        self.assertEqual(rb["chart"]["version_id"], "chart-v1")

        c_rebind, rebind = _http_json(
            f"{self._base}/api/v1/sessions/http-s2/rebind", method="POST", body={}
        )
        self.assertEqual(c_rebind, 200)
        self.assertEqual(rebind["session"]["bound_chart_version"], "chart-v1")

    def test_http_quarantine_and_backpressure_status_codes(self) -> None:
        _http_json(
            f"{self._base}/api/v1/sessions",
            method="POST",
            body={"session_id": "http-s3", "auv_id": "HADAL-HTTP3", "max_buffer_bytes": 16},
        )
        c_bp, _ = _http_json(
            f"{self._base}/api/v1/sessions/http-s3/chunks",
            method="POST",
            body={"chunk_text": "A" * 64},
        )
        self.assertEqual(c_bp, 429)

        _http_json(
            f"{self._base}/api/v1/sessions",
            method="POST",
            body={"session_id": "http-s4", "auv_id": "HADAL-HTTP4"},
        )
        _http_json(
            f"{self._base}/api/v1/sessions/http-s4/chunks",
            method="POST",
            body={"chunk_text": "$AUV[seq=1] <WP lat=11.45 lon=142.14 depth=2000 phase=DIVE> $END"},
        )
        c_fin, _ = _http_json(f"{self._base}/api/v1/sessions/http-s4/finish", method="POST", body={})
        self.assertEqual(c_fin, 200)
        c_q, q_body = _http_json(f"{self._base}/api/v1/quarantine?session_id=http-s4")
        self.assertEqual(c_q, 200)
        self.assertEqual(q_body["count"], 1)
        self.assertEqual(q_body["events"][0]["fault_code"], "NO_DIVE_ZONE_BREACH")


if __name__ == "__main__":
    unittest.main()
