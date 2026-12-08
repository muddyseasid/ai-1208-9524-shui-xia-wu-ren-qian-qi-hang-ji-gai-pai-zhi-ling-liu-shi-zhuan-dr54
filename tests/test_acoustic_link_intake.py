"""Independent unit tests for bounded acoustic link intake and session isolation."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from auv_mission_fsm.acoustic_link_intake import (
    AcousticIntakeError,
    AcousticLinkIntakeService,
    BoundedAcousticBuffer,
    ChartBindingStaleError,
    IntakeLimits,
    SessionBackpressureError,
    SessionClosedError,
    SessionNotFoundError,
    SessionState,
)
from auv_mission_fsm.auv_chart_wal import ChartWalRepository, NoDiveZonePolygon


class TestAcousticLinkIntake(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="auv_intake_")
        self._repo = ChartWalRepository(Path(self._tmp.name) / "charts.sqlite")
        self._svc = AcousticLinkIntakeService(
            self._repo,
            limits=IntakeLimits(
                max_buffer_bytes=128,
                max_active_sessions=3,
                compact_threshold_bytes=32,
                max_single_chunk_bytes=96,
            ),
        )

    def tearDown(self) -> None:
        self._repo.close()
        self._tmp.cleanup()

    def test_open_session_binds_active_chart_and_isolates_auvs(self) -> None:
        s1 = self._svc.open_session("sess-a", "HADAL-01")
        s2 = self._svc.open_session("sess-b", "HADAL-02")
        self.assertEqual(s1.bound_chart_version, "chart-v1")
        self.assertEqual(s2.bound_chart_version, "chart-v1")
        self._svc.ingest_acoustic_burst("sess-a", b"$AUV[seq=1]")
        self._svc.ingest_acoustic_burst("sess-b", b"$AUV[seq=9]")
        self.assertEqual(self._svc.drain_session_bytes("sess-a"), b"$AUV[seq=1]")
        self.assertEqual(self._svc.drain_session_bytes("sess-b"), b"$AUV[seq=9]")

    def test_bounded_buffer_backpressure_rejects_oversized_burst(self) -> None:
        self._svc.open_session("sess-bp", "HADAL-03", max_buffer_bytes=64)
        self._svc.ingest_acoustic_burst("sess-bp", b"A" * 40)
        with self.assertRaises(SessionBackpressureError):
            self._svc.ingest_acoustic_burst("sess-bp", b"B" * 30)
        stats = self._svc.get_session_stats("sess-bp")
        self.assertEqual(stats.buffered_bytes, 40)
        self.assertEqual(stats.backpressure_rejects, 1)

    def test_ring_compaction_avoids_unbounded_growth(self) -> None:
        buf = BoundedAcousticBuffer(max_bytes=1024, compact_threshold=256)
        chunk = b"0123456789abcdef" * 4
        for _ in range(100):
            buf.append("sess-ring", chunk)
            drained = buf.drain(48)
            self.assertEqual(len(drained), 48)
            drained_rest = buf.drain()
            self.assertEqual(len(drained_rest), 16)
        self.assertEqual(buf.pending_bytes, 0)
        self.assertLessEqual(buf.high_water_bytes, 64)

    def test_chart_upgrade_invalidates_stale_sessions_and_drops_residual(self) -> None:
        self._svc.open_session("sess-stale", "HADAL-04")
        self._svc.ingest_acoustic_burst("sess-stale", b"$AUV[seq=10] <WP lat=11.3")
        self._repo.publish_chart_version(
            version_id="chart-v2",
            description="updated cable exclusion zone",
            max_allowed_depth_m=4000.0,
            zones=(
                NoDiveZonePolygon(
                    zone_id="Z-NEW",
                    label="new zone",
                    vertices=((11.1, 142.1), (11.1, 142.2), (11.2, 142.2)),
                ),
            ),
            activate=True,
        )
        invalidated = self._svc.invalidate_superseded_sessions("chart-v2")
        self.assertEqual(invalidated, [("sess-stale", 25)])
        stats = self._svc.get_session_stats("sess-stale")
        self.assertEqual(stats.state, SessionState.CHART_STALE)
        self.assertEqual(stats.buffered_bytes, 0)
        with self.assertRaises(ChartBindingStaleError):
            self._svc.ingest_acoustic_burst("sess-stale", b" lon=142.2> $END")

    def test_rebind_session_restores_intake_on_new_chart(self) -> None:
        self._svc.open_session("sess-rebind", "HADAL-05")
        self._repo.publish_chart_version(
            version_id="chart-v2",
            description="v2",
            max_allowed_depth_m=4100.0,
            zones=(),
            activate=True,
        )
        self._svc.invalidate_superseded_sessions("chart-v2")
        rebound = self._svc.rebind_session_chart("sess-rebind")
        self.assertEqual(rebound.bound_chart_version, "chart-v2")
        self.assertEqual(rebound.state, SessionState.OPEN)
        receipt = self._svc.ingest_acoustic_burst("sess-rebind", b"$AUV[seq=2]")
        self.assertEqual(receipt.bound_chart_version, "chart-v2")

    def test_closed_session_and_unknown_session_raise_typed_errors(self) -> None:
        self._svc.open_session("sess-close", "HADAL-06")
        self._svc.close_session("sess-close")
        with self.assertRaises(SessionClosedError):
            self._svc.ingest_acoustic_burst("sess-close", b"$AUV[seq=1]")
        with self.assertRaises(SessionNotFoundError):
            self._svc.get_session_stats("missing-sess")

    def test_active_session_quota_enforced(self) -> None:
        self._svc.open_session("s1", "A1")
        self._svc.open_session("s2", "A2")
        self._svc.open_session("s3", "A3")
        with self.assertRaises(AcousticIntakeError):
            self._svc.open_session("s4", "A4")
        self._svc.close_session("s1")
        stats = self._svc.open_session("s4", "A4")
        self.assertEqual(stats.auv_id, "A4")


if __name__ == "__main__":
    unittest.main()
