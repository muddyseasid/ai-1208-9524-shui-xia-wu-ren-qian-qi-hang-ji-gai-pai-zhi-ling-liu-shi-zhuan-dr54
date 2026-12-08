"""Independent unit tests for garbled sonar quarantine and $AUV[ resynchronization."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from auv_mission_fsm.auv_chart_wal import ChartWalRepository
from auv_mission_fsm.dive_mission_fsm import MissionFrameFault
from auv_mission_fsm.garbled_sonar_jail import (
    AcousticResyncScanner,
    FaultCategory,
    GarbledSonarJailService,
    classify_fault_code,
)


class TestGarbledSonarJail(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="auv_jail_")
        self._repo = ChartWalRepository(Path(self._tmp.name) / "jail.sqlite")
        self._jail = GarbledSonarJailService(self._repo, recent_cap=16)

    def tearDown(self) -> None:
        self._repo.close()
        self._tmp.cleanup()

    def test_resync_scanner_finds_split_auv_markers_identically(self) -> None:
        raw = b"\xff\x80noise$AUx$AUV[seq=1]bad$AUV[seq=2]$ENDtail"
        whole = self._jail.scan_resync_boundaries([raw])
        one_byte = self._jail.scan_resync_boundaries([raw[i : i + 1] for i in range(len(raw))])
        self.assertEqual(whole.to_dict(), one_byte.to_dict())
        offsets = [m.marker_byte_offset for m in whole.markers_found]
        self.assertEqual(offsets, [raw.index(b"$AUV[seq=1]"), raw.index(b"$AUV[seq=2]")])

    def test_quarantine_persists_fsm_fault_and_classifies_category(self) -> None:
        fault = MissionFrameFault(
            fault_code="ILLEGAL_PHASE_TRANSITION",
            detail="HOVER_SAMPLE -> DIVE blocked",
            auv_id="HADAL-21",
            chart_version="chart-v1",
            frame_seq=77,
            byte_offset=128,
            char_offset=96,
            raw_fragment="DIVE",
        )
        ticket = self._jail.quarantine_fsm_fault("sess-q1", fault)
        self.assertEqual(ticket.category, FaultCategory.PHASE_ILLEGAL)
        self.assertTrue(ticket.resync_required)
        persisted = self._jail.list_persisted_quarantine("sess-q1")
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0].fault_code, "ILLEGAL_PHASE_TRANSITION")

    def test_quarantine_stale_version_residual_logged_to_wal(self) -> None:
        ticket = self._jail.quarantine_stale_version_residual(
            session_id="sess-q2",
            auv_id="HADAL-22",
            old_chart_version="chart-v1",
            active_chart_version="chart-v2",
            dropped_bytes=44,
            frame_seq=5,
        )
        self.assertEqual(ticket.category, FaultCategory.VERSION_STALE)
        self.assertIn("chart-v2", ticket.detail)
        rows = self._jail.list_persisted_quarantine("sess-q2")
        self.assertEqual(len(rows), 1)

    def test_truncated_eof_fault_categorized_as_truncation(self) -> None:
        self.assertEqual(classify_fault_code("TRUNCATED_EOF_FRAME"), FaultCategory.TRUNCATION)
        self.assertEqual(classify_fault_code("NO_DIVE_ZONE_BREACH"), FaultCategory.ZONE_BREACH)
        self.assertEqual(classify_fault_code("CRUSH_DEPTH_EXCEEDED"), FaultCategory.DEPTH_LIMIT)
        self.assertEqual(classify_fault_code("OPTIMISTIC_LOCK_CONFLICT"), FaultCategory.LOCK_CONFLICT)

    def test_recent_ticket_ring_respects_bounded_capacity(self) -> None:
        for idx in range(25):
            self._jail.quarantine_policy_rejection(
                session_id="sess-ring",
                auv_id="HADAL-23",
                chart_version="chart-v1",
                fault_code="MALFORMED_HEADER",
                detail=f"fault-{idx}",
                raw_fragment="bad",
                byte_offset=idx,
                char_offset=idx,
            )
        self.assertEqual(len(self._jail.recent_tickets(limit=50)), 16)
        self.assertEqual(len(self._jail.list_persisted_quarantine("sess-ring")), 25)

    def test_fault_counts_by_code_aggregates_accurately(self) -> None:
        scanner = AcousticResyncScanner()
        hits = scanner.feed_bytes(b"$$AUV[")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].marker_byte_offset, 1)
        self.assertEqual(hits[0].skipped_garble_bytes, 1)
        self._jail.quarantine_policy_rejection(
            session_id="sess-cnt",
            auv_id="HADAL-24",
            chart_version="chart-v1",
            fault_code="CRUSH_DEPTH_EXCEEDED",
            detail="d1",
            raw_fragment="",
            byte_offset=0,
            char_offset=0,
        )
        self._jail.quarantine_policy_rejection(
            session_id="sess-cnt",
            auv_id="HADAL-24",
            chart_version="chart-v1",
            fault_code="CRUSH_DEPTH_EXCEEDED",
            detail="d2",
            raw_fragment="",
            byte_offset=10,
            char_offset=10,
        )
        counts = self._jail.fault_counts_by_code()
        self.assertEqual(counts["CRUSH_DEPTH_EXCEEDED"], 2)


if __name__ == "__main__":
    unittest.main()
