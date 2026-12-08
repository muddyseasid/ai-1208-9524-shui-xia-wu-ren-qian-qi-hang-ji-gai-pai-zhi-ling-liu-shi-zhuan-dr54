"""Independent unit tests for SQLite WAL sea-chart versioning and optimistic locks."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest

from auv_mission_fsm.auv_chart_wal import (
    ChartNotFoundError,
    ChartWalRepository,
    CommittedWaypointRecord,
    NoDiveZonePolygon,
    OptimisticLockConflictError,
    SessionCheckpointRecord,
    StaleChartVersionError,
)


def _wp(auv_id: str, seq: int, depth: float, idem: str) -> CommittedWaypointRecord:
    return CommittedWaypointRecord(
        idempotency_key=idem,
        auv_id=auv_id,
        session_id="s-wal",
        chart_version="chart-v1",
        frame_seq=seq,
        leg_index=0,
        phase="DIVE",
        lat=11.35,
        lon=142.25,
        depth_m=depth,
        heading_deg=120.0,
        speed_kn=1.5,
        site_name="海岭北侧",
        site_char_start=10,
        site_char_end=14,
        metadata={"ok": True},
    )


class TestAuvChartWal(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="auv_wal_")
        self._repo = ChartWalRepository(Path(self._tmp.name) / "mission.sqlite")

    def tearDown(self) -> None:
        self._repo.close()
        self._tmp.cleanup()

    def test_wal_journal_mode_and_default_chart_seeded(self) -> None:
        self.assertEqual(self._repo.wal_mode_status(), "wal")
        active = self._repo.get_active_chart()
        self.assertEqual(active.version_id, "chart-v1")
        self.assertEqual(len(active.zones), 2)
        self.assertAlmostEqual(active.max_allowed_depth_m, 4500.0)

    def test_publish_and_rollback_chart_versions_atomically(self) -> None:
        v2 = self._repo.publish_chart_version(
            version_id="chart-v2",
            description="narrowed depth ceiling",
            max_allowed_depth_m=3800.0,
            zones=(
                NoDiveZonePolygon(
                    zone_id="Z-V2",
                    label="新光缆保护区",
                    vertices=((11.3, 142.2), (11.3, 142.3), (11.4, 142.3)),
                ),
            ),
            activate=True,
        )
        self.assertTrue(v2.is_active)
        self.assertEqual(self._repo.get_active_chart().version_id, "chart-v2")
        rolled = self._repo.rollback_chart_version("chart-v1")
        self.assertEqual(rolled.version_id, "chart-v1")
        self.assertEqual(self._repo.get_active_chart().version_id, "chart-v1")
        with self.assertRaises(ChartNotFoundError):
            self._repo.rollback_chart_version("chart-missing")

    def test_commit_waypoint_batch_advances_watermark_and_deduplicates(self) -> None:
        wp = _wp("HADAL-31", 1, 1850.0, "idem-31-1")
        o1 = self._repo.commit_waypoint_batch(
            auv_id="HADAL-31",
            session_id="s-wal",
            chart_version="chart-v1",
            frame_seq=1,
            idempotency_key="idem-31-1",
            waypoints=[wp],
            final_phase="DIVE",
        )
        self.assertEqual(o1.status, "COMMITTED")
        self.assertEqual(o1.new_lock_version, 1)
        o2 = self._repo.commit_waypoint_batch(
            auv_id="HADAL-31",
            session_id="s-wal",
            chart_version="chart-v1",
            frame_seq=1,
            idempotency_key="idem-31-1",
            waypoints=[wp],
            final_phase="DIVE",
        )
        self.assertEqual(o2.status, "DUPLICATE_IDEMPOTENT")
        self.assertEqual(o2.new_lock_version, 1)
        self.assertEqual(len(self._repo.list_committed_waypoints("HADAL-31")), 1)

    def test_optimistic_lock_rejects_stale_watermark_overwrite(self) -> None:
        self._repo.commit_waypoint_batch(
            auv_id="HADAL-32",
            session_id="s-wal",
            chart_version="chart-v1",
            frame_seq=1,
            idempotency_key="idem-32-1",
            waypoints=[_wp("HADAL-32", 1, 1500.0, "idem-32-1")],
            final_phase="DIVE",
            expected_lock_version=0,
        )
        self._repo.commit_waypoint_batch(
            auv_id="HADAL-32",
            session_id="s-wal",
            chart_version="chart-v1",
            frame_seq=2,
            idempotency_key="idem-32-2",
            waypoints=[_wp("HADAL-32", 2, 2400.0, "idem-32-2")],
            final_phase="CRUISE",
            expected_lock_version=1,
        )
        with self.assertRaises(OptimisticLockConflictError):
            self._repo.commit_waypoint_batch(
                auv_id="HADAL-32",
                session_id="s-wal",
                chart_version="chart-v1",
                frame_seq=3,
                idempotency_key="idem-32-3",
                waypoints=[_wp("HADAL-32", 3, 900.0, "idem-32-3")],
                final_phase="CRUISE",
                expected_lock_version=1,
            )
        wm = self._repo.get_vehicle_watermark("HADAL-32")
        assert wm is not None
        self.assertAlmostEqual(wm.current_depth_m, 2400.0)
        self.assertEqual(wm.lock_version, 2)

    def test_stale_chart_version_commit_raises_error_and_rolls_back(self) -> None:
        self._repo.publish_chart_version(
            version_id="chart-v2",
            description="v2",
            max_allowed_depth_m=4000.0,
            zones=(),
            activate=True,
        )
        with self.assertRaises(StaleChartVersionError):
            self._repo.commit_waypoint_batch(
                auv_id="HADAL-33",
                session_id="s-wal",
                chart_version="chart-v1",
                frame_seq=1,
                idempotency_key="idem-33-1",
                waypoints=[_wp("HADAL-33", 1, 1200.0, "idem-33-1")],
                final_phase="DIVE",
            )
        self.assertIsNone(self._repo.get_vehicle_watermark("HADAL-33"))

    def test_session_checkpoint_and_quarantine_persistence_roundtrip(self) -> None:
        cp = SessionCheckpointRecord(
            session_id="cp-1",
            auv_id="HADAL-34",
            bound_chart_version="chart-v1",
            bytes_consumed=512,
            chars_consumed=480,
            frames_committed=3,
            frames_quarantined=1,
            sonar_emitted=2,
            status="OPEN",
            updated_at="",
        )
        self._repo.save_session_checkpoint(cp)
        loaded = self._repo.get_session_checkpoint("cp-1")
        assert loaded is not None
        self.assertEqual(loaded.bytes_consumed, 512)
        self.assertEqual(loaded.frames_committed, 3)

        q = self._repo.record_quarantine(
            session_id="cp-1",
            auv_id="HADAL-34",
            chart_version="chart-v1",
            fault_code="TRUNCATED_EOF_FRAME",
            detail="missing $END",
            raw_fragment="$AUV[seq=4]",
            byte_offset=500,
            char_offset=470,
        )
        self.assertGreater(q.event_id, 0)
        self.assertEqual(len(self._repo.list_quarantine_events("cp-1")), 1)

    def test_concurrent_multi_vehicle_commits_preserve_isolation(self) -> None:
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            auv = f"HADAL-T{idx}"
            try:
                for seq in range(1, 6):
                    idem = f"{auv}-seq-{seq}"
                    self._repo.commit_waypoint_batch(
                        auv_id=auv,
                        session_id=f"s-{idx}",
                        chart_version="chart-v1",
                        frame_seq=seq,
                        idempotency_key=idem,
                        waypoints=[_wp(auv, seq, 1000.0 + seq * 100.0, idem)],
                        final_phase="CRUISE",
                    )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        for i in range(4):
            wm = self._repo.get_vehicle_watermark(f"HADAL-T{i}")
            assert wm is not None
            self.assertEqual(wm.lock_version, 5)


if __name__ == "__main__":
    unittest.main()
