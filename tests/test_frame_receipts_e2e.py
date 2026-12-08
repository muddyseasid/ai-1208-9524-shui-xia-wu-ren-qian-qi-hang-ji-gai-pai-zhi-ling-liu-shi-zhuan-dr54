"""End-to-end reassignment receipt reconciliation tests through the coordinator."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from auv_mission_fsm.coordinator import MissionPipelineCoordinator
from auv_mission_fsm.http_api import create_http_server


def _http_json(url: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestFrameReceiptReconciliation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="auv_rec_e2e_")
        self._coord = MissionPipelineCoordinator(Path(self._tmp.name) / "e2e.sqlite")

    def tearDown(self) -> None:
        self._coord.close()
        self._tmp.cleanup()

    def test_receipt_pairs_leg_verdict_with_commit_result(self) -> None:
        self._coord.open_mission_session("s-rec", "HADAL-R1")
        frame = (
            b"$AUV[seq=1 auv=HADAL-R1 chart=chart-v1] "
            b"<WP lat=11.3500 lon=142.2500 depth=1,500.0 phase=DIVE site='P1'> $END\n"
        )
        events = self._coord.feed_chunk("s-rec", frame)
        self.assertEqual(len(events), 1)
        receipt = events[0]["frame_receipt"]
        self.assertEqual(receipt["status"], "committed")
        self.assertEqual(receipt["commit_status"], "COMMITTED")
        self.assertEqual(receipt["waypoint_count"], 1)
        self.assertEqual(receipt["new_lock_version"], 1)
        self.assertEqual(receipt["checked_legs"], 1)
        self.assertEqual(receipt["approved_legs"], 1)
        self.assertEqual(receipt["rejected_legs"], 0)
        self.assertEqual(receipt["violation_codes"], [])
        leg = receipt["leg_adjudications"][0]
        self.assertTrue(leg["approved"])
        self.assertEqual(leg["end_depth_m"], 1500.0)
        self.assertIsNone(leg["start_lat"])
        self.assertEqual(receipt["watermark_state"]["depth_m"], 1500.0)
        # Receipt agrees with the actual SQLite persistence.
        wps = self._coord.chart_repo.list_committed_waypoints("HADAL-R1")
        self.assertEqual(len(wps), receipt["waypoint_count"])

    def test_quarantine_receipt_carries_leg_evidence_and_no_commit(self) -> None:
        self._coord.open_mission_session("s-q", "HADAL-R2")
        frame = (
            b"$AUV[seq=1 auv=HADAL-R2 chart=chart-v1] "
            b"<WP lat=11.4500 lon=142.1400 depth=2,200.0 phase=CRUISE> $END\n"
        )
        events = self._coord.feed_chunk("s-q", frame)
        receipt = events[0]["frame_receipt"]
        self.assertEqual(receipt["status"], "quarantined")
        self.assertIsNone(receipt["commit_status"])
        self.assertEqual(receipt["waypoint_count"], 0)
        self.assertEqual(receipt["rejected_legs"], 1)
        self.assertIn("NO_DIVE_ZONE_BREACH", receipt["violation_codes"])
        self.assertFalse(receipt["leg_adjudications"][0]["approved"])
        self.assertEqual(self._coord.chart_repo.list_committed_waypoints("HADAL-R2"), [])
        # The quarantine ledger matches the receipt fault code.
        quarantines = self._coord.chart_repo.list_quarantine_events("s-q")
        self.assertEqual(quarantines[0].fault_code, receipt["fault_code"])

    def test_idempotent_replay_receipt_deduplicates_persistence(self) -> None:
        self._coord.open_mission_session("s-idem", "HADAL-R3")
        frame = (
            b"$AUV[seq=7 auv=HADAL-R3 chart=chart-v1 idem=rcv-key-7] "
            b"<WP lat=11.3500 lon=142.2500 depth=1,600.0 phase=DIVE> $END\n"
        )
        ev1 = self._coord.feed_chunk("s-idem", frame)
        ev2 = self._coord.feed_chunk("s-idem", frame)
        self.assertEqual(ev1[0]["frame_receipt"]["status"], "committed")
        replay = ev2[0]["frame_receipt"]
        self.assertEqual(replay["status"], "idempotent_replay")
        self.assertEqual(replay["commit_status"], "DUPLICATE_IDEMPOTENT")
        self.assertEqual(replay["idempotency_key"], "rcv-key-7")
        self.assertEqual(len(self._coord.chart_repo.list_committed_waypoints("HADAL-R3")), 1)

    def test_receipts_queryable_per_session(self) -> None:
        self._coord.open_mission_session("s-list", "HADAL-R4")
        good = (
            b"$AUV[seq=1 auv=HADAL-R4 chart=chart-v1] "
            b"<WP lat=11.35 lon=142.25 depth=1500 phase=DIVE> $END\n"
        )
        bad = (
            b"$AUV[seq=2 auv=HADAL-R4 chart=chart-v1] "
            b"<WP lat=11.45 lon=142.14 depth=2200 phase=CRUISE> $END\n"
        )
        self._coord.feed_chunk("s-list", good + bad)
        receipts = self._coord.get_frame_receipts("s-list")
        self.assertEqual([r["frame_seq"] for r in receipts], [1, 2])
        self.assertEqual([r["status"] for r in receipts], ["committed", "quarantined"])

    def test_receipt_split_equivalence_byte_random_whole(self) -> None:
        payload = (
            b"$AUV[seq=1 auv=HADAL-R5 chart=chart-v1] "
            b"<WP lat=11.35 lon=142.25 depth=1500 phase=DIVE site='A'> $END\n"
            b"$AUV[seq=2 auv=HADAL-R5 chart=chart-v1] "
            b"<WP lat=11.45 lon=142.14 depth=2200 phase=CRUISE site='B'> $END\n"
            b"$AUV[seq=3 auv=HADAL-R5 chart=chart-v1] "
            b"<WP lat=11.37 lon=142.28 depth=2600 phase=CRUISE site='C'> $END\n"
        )
        import random

        rng = random.Random(123)
        chunks, cursor = [], 0
        while cursor < len(payload):
            step = rng.randint(1, 17)
            chunks.append(payload[cursor : cursor + step])
            cursor += step
        modes = {
            "whole": [payload],
            "byte": [payload[i : i + 1] for i in range(len(payload))],
            "random": chunks,
        }
        canonical: dict[str, list] = {}
        for name, parts in modes.items():
            with tempfile.TemporaryDirectory() as tmp:
                coord = MissionPipelineCoordinator(Path(tmp) / f"{name}.sqlite")
                try:
                    coord.open_mission_session("s", "HADAL-R5")
                    for part in parts:
                        coord.feed_chunk("s", part)
                    coord.finish_session("s")
                    receipts = coord.get_frame_receipts("s")
                    canonical[name] = [
                        (
                            r["frame_seq"],
                            r["status"],
                            r["violation_codes"],
                            r["waypoint_count"],
                            r["new_lock_version"],
                            [
                                (
                                    leg["leg_index"],
                                    leg["approved"],
                                    leg["leg_distance_m"],
                                    leg["min_clearance_m"],
                                    leg["violation_codes"],
                                )
                                for leg in r["leg_adjudications"]
                            ],
                        )
                        for r in receipts
                    ]
                finally:
                    coord.close()
        self.assertEqual(canonical["byte"], canonical["whole"])
        self.assertEqual(canonical["random"], canonical["whole"])

    def test_metric_clearance_receipts_split_equivalent(self) -> None:
        """海图换版/精度裁定下，逐字节、随机分块与整包的米制净距回执完全一致。"""
        from auv_mission_fsm.auv_chart_wal import NoDiveZonePolygon

        metric_zone = NoDiveZonePolygon(
            zone_id="METRIC-BELT",
            label="米制净距保护带",
            vertices=(
                (20.000, 60.000),
                (20.000, 60.020),
                (20.020, 60.020),
                (20.020, 60.000),
            ),
            min_depth_m=500.0,
            max_depth_m=4000.0,
            clearance_m=80.0,
        )
        payload = (
            b"$AUV[seq=1 auv=HADAL-R6 chart=chart-metric] "
            b"<WP lat=19.9900 lon=60.0100 depth=2000.0 phase=CRUISE site='far'> $END\n"
            b"$AUV[seq=2 auv=HADAL-R6 chart=chart-metric] "
            b"<WP lat=20.0100 lon=60.0100 depth=2200.0 phase=CRUISE site='near'> $END\n"
        )
        import random

        rng = random.Random(777)
        chunks, cursor = [], 0
        while cursor < len(payload):
            step = rng.randint(1, 11)
            chunks.append(payload[cursor : cursor + step])
            cursor += step
        modes = {
            "whole": [payload],
            "byte": [payload[i : i + 1] for i in range(len(payload))],
            "random": chunks,
        }
        canonical: dict[str, list] = {}
        for name, parts in modes.items():
            with tempfile.TemporaryDirectory() as tmp:
                coord = MissionPipelineCoordinator(Path(tmp) / f"{name}.sqlite")
                try:
                    coord.publish_chart_and_isolate(
                        version_id="chart-metric",
                        description="metric belt",
                        max_allowed_depth_m=5000.0,
                        zones=(metric_zone,),
                        horizontal_uncertainty_m=150.0,
                    )
                    coord.open_mission_session("s", "HADAL-R6", chart_version="chart-metric")
                    for part in parts:
                        coord.feed_chunk("s", part)
                    coord.finish_session("s")
                    receipts = coord.get_frame_receipts("s")
                    canonical[name] = [
                        (
                            r["frame_seq"],
                            r["status"],
                            r["chart_accuracy_policy"],
                            r["violation_codes"],
                            [
                                (
                                    leg["leg_index"],
                                    leg["approved"],
                                    leg["leg_distance_m"],
                                    leg["min_clearance_m"],
                                    leg["applied_chart_uncertainty_m"],
                                    leg["violation_codes"],
                                )
                                for leg in r["leg_adjudications"]
                            ],
                        )
                        for r in receipts
                    ]
                finally:
                    coord.close()
        self.assertEqual(canonical["byte"], canonical["whole"])
        self.assertEqual(canonical["random"], canonical["whole"])
        # The low-accuracy policy is recorded deterministically on every receipt.
        for run in canonical.values():
            self.assertTrue(all(row[2] == "system_arbitrated_low_accuracy" for row in run))


class TestReceiptHttpEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="auv_rec_http_")
        self._coord = MissionPipelineCoordinator(Path(self._tmp.name) / "http.sqlite")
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

    def test_receipts_route_listed_and_served(self) -> None:
        code, routes = _http_json(f"{self._base}/routes")
        self.assertEqual(code, 200)
        paths = {r["path"] for r in routes["routes"]}
        self.assertIn("/api/v1/sessions/{session_id}/receipts", paths)

        _http_json(
            f"{self._base}/api/v1/sessions",
            method="POST",
            body={"session_id": "http-rec", "auv_id": "HADAL-WEB"},
        )
        _http_json(
            f"{self._base}/api/v1/sessions/http-rec/chunks",
            method="POST",
            body={
                "chunk_text": "$AUV[seq=1] <WP lat=11.35 lon=142.25 depth=1500 phase=DIVE> $END"
            },
        )
        code, body = _http_json(f"{self._base}/api/v1/sessions/http-rec/receipts")
        self.assertEqual(code, 200)
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["receipts"][0]["status"], "committed")
        self.assertIn("leg_adjudications", body["receipts"][0])

    def test_receipts_unknown_session_404(self) -> None:
        code, body = _http_json(f"{self._base}/api/v1/sessions/missing/receipts")
        self.assertEqual(code, 404)
        self.assertFalse(body["ok"])


if __name__ == "__main__":
    unittest.main()
