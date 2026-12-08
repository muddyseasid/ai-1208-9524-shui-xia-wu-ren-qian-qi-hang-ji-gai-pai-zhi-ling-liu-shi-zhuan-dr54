"""Independent unit tests for helm early-emit vs guarded atomic waypoint commits."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from auv_mission_fsm.acoustic_link_intake import ChartBindingStaleError
from auv_mission_fsm.auv_chart_wal import NoDiveZonePolygon
from auv_mission_fsm.coordinator import MissionPipelineCoordinator
from auv_mission_fsm.helm_commit_policy import DecisionAction


class TestHelmCommitPolicy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="auv_policy_")
        self._coord = MissionPipelineCoordinator(Path(self._tmp.name) / "policy.sqlite")

    def tearDown(self) -> None:
        self._coord.close()
        self._tmp.cleanup()

    def test_sonar_summary_early_emitted_while_waypoint_buffered_until_end(self) -> None:
        self._coord.open_mission_session("s-early", "HADAL-10")
        part1 = (
            '$AUV[seq=1 auv=HADAL-10 chart=chart-v1] '
            '<SONAR ping=14.5kHz floor="东坡海山" temp=1.7C clarity=0.96> '
            '<WP lat=11.3500 lon=142.2500 depth=1,800.0 phase=DIVE site="潜点1">'
        ).encode("utf-8")
        ev1 = self._coord.feed_chunk("s-early", part1)
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1[0]["action"], DecisionAction.EARLY_EMIT_SONAR.value)
        self.assertEqual(self._coord.chart_repo.list_committed_waypoints("HADAL-10"), [])

        ev2 = self._coord.feed_chunk("s-early", b" {ok=true} $END")
        self.assertEqual(len(ev2), 1)
        self.assertEqual(ev2[0]["action"], DecisionAction.COMMITTED_WAYPOINTS.value)
        self.assertEqual(len(self._coord.chart_repo.list_committed_waypoints("HADAL-10")), 1)

    def test_unsafe_waypoint_quarantined_without_mutating_watermark(self) -> None:
        self._coord.open_mission_session("s-unsafe", "HADAL-11")
        stream = (
            b"$AUV[seq=1 auv=HADAL-11 chart=chart-v1] "
            b"<WP lat=11.3500 lon=142.2500 depth=1,500.0 phase=DIVE> $END\n"
            b"$AUV[seq=2 auv=HADAL-11 chart=chart-v1] "
            b"<WP lat=11.4500 lon=142.1400 depth=2,000.0 phase=CRUISE> $END\n"
        )
        events = self._coord.feed_chunk("s-unsafe", stream) + self._coord.finish_session("s-unsafe")
        actions = [e["action"] for e in events]
        self.assertEqual(actions, ["committed_waypoints", "quarantined"])
        wm = self._coord.chart_repo.get_vehicle_watermark("HADAL-11")
        assert wm is not None
        self.assertEqual(wm.last_seq, 1)
        self.assertAlmostEqual(wm.current_depth_m, 1500.0)

    def test_idempotency_key_deduplicates_retried_frame(self) -> None:
        self._coord.open_mission_session("s-idem", "HADAL-12")
        frame = (
            b"$AUV[seq=20 auv=HADAL-12 chart=chart-v1 idem=mission-key-20] "
            b"<WP lat=11.3500 lon=142.2500 depth=1,600.0 phase=DIVE> $END\n"
        )
        ev = self._coord.feed_chunk("s-idem", frame + frame)
        self.assertEqual([e["action"] for e in ev], ["committed_waypoints", "idempotent_replay"])
        self.assertEqual(len(self._coord.chart_repo.list_committed_waypoints("HADAL-12")), 1)

    def test_stale_optimistic_lock_version_rejected_without_overwriting(self) -> None:
        self._coord.open_mission_session("s-lock", "HADAL-13")
        f1 = (
            b"$AUV[seq=1 auv=HADAL-13 chart=chart-v1 expect_ver=0] "
            b"<WP lat=11.3500 lon=142.2500 depth=1,500.0 phase=DIVE> $END\n"
        )
        f2 = (
            b"$AUV[seq=2 auv=HADAL-13 chart=chart-v1 expect_ver=1] "
            b"<WP lat=11.3600 lon=142.2600 depth=2,200.0 phase=CRUISE> $END\n"
        )
        stale_f3 = (
            b"$AUV[seq=3 auv=HADAL-13 chart=chart-v1 expect_ver=1] "
            b"<WP lat=11.3700 lon=142.2700 depth=900.0 phase=CRUISE> $END\n"
        )
        ev = self._coord.feed_chunk("s-lock", f1 + f2 + stale_f3)
        self.assertEqual(
            [e["action"] for e in ev],
            ["committed_waypoints", "committed_waypoints", "quarantined"],
        )
        self.assertEqual(ev[2]["quarantine_ticket"]["fault_code"], "OPTIMISTIC_LOCK_CONFLICT")
        wm = self._coord.chart_repo.get_vehicle_watermark("HADAL-13")
        assert wm is not None
        self.assertEqual(wm.lock_version, 2)
        self.assertAlmostEqual(wm.current_depth_m, 2200.0)

    def test_stale_chart_version_drops_sonar_and_blocks_waypoint_commit(self) -> None:
        self._coord.open_mission_session("s-ver", "HADAL-14")
        self._coord.chart_repo.publish_chart_version(
            version_id="chart-v2",
            description="emergency cable restriction",
            max_allowed_depth_m=3800.0,
            zones=(),
            activate=True,
        )
        with self.assertRaises(ChartBindingStaleError):
            self._coord.feed_chunk(
                "s-ver",
                b"$AUV[seq=1 auv=HADAL-14 chart=chart-v1] <WP lat=11.35 lon=142.25 depth=1000 phase=DIVE> $END",
            )
        self.assertEqual(self._coord.chart_repo.list_committed_waypoints("HADAL-14"), [])

    def test_three_way_split_equivalence_end_to_end_pipeline(self) -> None:
        payload = (
            b"\xef\xbb\xbf"
            + (
                '$AUV[seq=1 auv=HADAL-EQ chart=chart-v1] '
                '<SONAR ping=12.4kHz floor="马里亚纳海沟北坡 11°21′N" temp=1.8C clarity=0.94> '
                '<WP lat=11°21.0′N lon=142°15.5′E depth=2,450.5 phase=DIVE site="东脊🌊"> '
                '{meta={sensor="ADCP", tags=["深渊","海山"]}} $END\n'
                '$AUV[seq=2 auv=HADAL-EQ chart=chart-v1] '
                '<WP lat=11.4500 lon=142.1400 depth=2,500.0 phase=CRUISE site="禁潜撞线"> $END\n'
                '$AUV[seq=3 auv=HADAL-EQ chart=chart-v1] '
                '<WP lat=11.3700 lon=142.2800 depth=2,600.0 phase=CRUISE site="合规巡航"> $END\n'
            ).encode("utf-8")
        )
        report = MissionPipelineCoordinator.verify_split_equivalence(payload, auv_id="HADAL-EQ", seed=99)
        self.assertTrue(report["equivalent"])
        self.assertEqual(report["committed_waypoints"], 2)
        self.assertEqual(report["quarantined_events"], 1)

    def test_chart_upgrade_and_rollback_isolate_uncommitted_partial_frame(self) -> None:
        self._coord.open_mission_session("s-swap", "HADAL-15")
        self._coord.feed_chunk(
            "s-swap",
            b"$AUV[seq=1 auv=HADAL-15 chart=chart-v1] <WP lat=11.33 lon=142.23 depth=1500 ",
        )
        up = self._coord.publish_chart_and_isolate(
            version_id="chart-v2",
            description="v2 upgrade",
            max_allowed_depth_m=3900.0,
            zones=(
                NoDiveZonePolygon(
                    zone_id="CABLE-V2",
                    label="新光缆",
                    vertices=((11.31, 142.21), (11.31, 142.25), (11.35, 142.25), (11.35, 142.21)),
                ),
            ),
        )
        self.assertEqual(len(up["isolated_sessions"]), 1)
        self.assertEqual(up["isolated_sessions"][0]["fault_code"], "STALE_CHART_VERSION")

        self._coord.rebind_session("s-swap")
        self._coord.feed_chunk(
            "s-swap",
            b"$AUV[seq=2 auv=HADAL-15 chart=chart-v2] <WP lat=11.33 lon=142.23 depth=1500 ",
        )
        rb = self._coord.rollback_chart_and_isolate("chart-v1")
        self.assertEqual(rb["chart"]["version_id"], "chart-v1")
        self.assertEqual(len(rb["isolated_sessions"]), 1)
        self._coord.rebind_session("s-swap")
        ev = self._coord.feed_chunk(
            "s-swap",
            b"$AUV[seq=3 auv=HADAL-15 chart=chart-v1] <WP lat=11.33 lon=142.23 depth=1500 phase=DIVE> $END",
        )
        self.assertEqual(ev[0]["action"], DecisionAction.COMMITTED_WAYPOINTS.value)


if __name__ == "__main__":
    unittest.main()
