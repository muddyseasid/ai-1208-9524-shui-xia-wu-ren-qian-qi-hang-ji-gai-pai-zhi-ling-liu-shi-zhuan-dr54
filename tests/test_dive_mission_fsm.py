"""Independent unit tests for the four-phase AUV dive mission protocol FSM."""

from __future__ import annotations

import unittest

from auv_mission_fsm.dive_mission_fsm import (
    DiveMissionFsm,
    FsmEventKind,
    MissionPhase,
    parse_coordinate_deg,
    parse_depth_meters,
)
from auv_mission_fsm.utf8_seafloor_stitch import SeafloorUtf8Stitcher
from auv_mission_fsm.waypoint_token_lexer import IncrementalWaypointLexer


def _drive_fsm(
    fsm: DiveMissionFsm,
    raw: bytes,
    *,
    flush_eof: bool = True,
    step: int = 1,
):
    stitcher = SeafloorUtf8Stitcher()
    lexer = IncrementalWaypointLexer()
    events = []
    for pos in range(0, len(raw), step):
        st = stitcher.feed(raw[pos : pos + step])
        toks = lexer.feed_spans(st.spans)
        events.extend(fsm.advance_tokens(toks))
    if flush_eof:
        eof_st = stitcher.flush_eof()
        events.extend(fsm.advance_tokens(lexer.feed_spans(eof_st.spans)))
        events.extend(fsm.advance_tokens(lexer.flush_eof()))
    return events


class TestDiveMissionFsm(unittest.TestCase):
    def test_four_phase_legal_dive_mission_sequence_completes(self) -> None:
        fsm = DiveMissionFsm(default_auv_id="HADAL-07", bound_chart_version="chart-v1")
        raw = (
            b"$AUV[seq=1] "
            b"<WP lat=11.35 lon=142.25 depth=1,200.0 phase=DIVE> "
            b"<WP lat=11.36 lon=142.26 depth=2,100.0 phase=CRUISE> "
            b"<WP lat=11.37 lon=142.27 depth=2,150.0 phase=HOVER_SAMPLE> "
            b"<WP lat=11.38 lon=142.28 depth=400.0 phase=ASCENT> "
            b'{mission="traversing_ridge", ok=true} $END'
        )
        events = _drive_fsm(fsm, raw, step=1)
        ready = [e for e in events if e.kind is FsmEventKind.FRAME_READY]
        self.assertEqual(len(ready), 1)
        frame = ready[0].frame
        assert frame is not None
        self.assertEqual(len(frame.waypoints), 4)
        self.assertEqual(frame.final_phase, MissionPhase.ASCENT)
        self.assertEqual(frame.metadata["mission"], "traversing_ridge")

    def test_illegal_phase_transitions_blocked_and_resynced(self) -> None:
        fsm = DiveMissionFsm(
            default_auv_id="HADAL-07",
            bound_chart_version="chart-v1",
            initial_phase=MissionPhase.HOVER_SAMPLE,
        )
        raw = (
            b"$AUV[seq=2] <WP lat=11.35 lon=142.25 depth=2500 phase=DIVE> $END "
            b"$AUV[seq=3] <WP lat=11.36 lon=142.26 depth=2400 phase=CRUISE> $END"
        )
        events = _drive_fsm(fsm, raw, step=1)
        faults = [e.fault for e in events if e.kind is FsmEventKind.FRAME_FAULT and e.fault]
        ready = [e.frame for e in events if e.kind is FsmEventKind.FRAME_READY and e.frame]
        self.assertEqual(len(faults), 1)
        self.assertEqual(faults[0].fault_code, "ILLEGAL_PHASE_TRANSITION")
        self.assertEqual(len(ready), 1)
        self.assertEqual(ready[0].header.seq, 3)

    def test_sonar_tag_emits_draft_before_frame_end_while_waypoints_wait(self) -> None:
        fsm = DiveMissionFsm(default_auv_id="HADAL-07", bound_chart_version="chart-v1")
        partial = (
            '$AUV[seq=5] '
            '<SONAR ping=12.4kHz floor="马里亚纳东坡" temp=1.6C clarity=0.95> '
            '<WP lat=11.35 lon=142.25 depth=1,500.0 phase=DIVE>'
        ).encode("utf-8")
        events = _drive_fsm(fsm, partial, flush_eof=False, step=3)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, FsmEventKind.SONAR_DRAFT)
        assert events[0].sonar is not None
        self.assertEqual(events[0].sonar.seafloor_label, "马里亚纳东坡")
        self.assertTrue(fsm.has_in_flight_frame)

    def test_dms_coordinates_and_thousand_separated_depth_parsed(self) -> None:
        self.assertAlmostEqual(parse_coordinate_deg("11°30′00″N", "lat"), 11.5, places=5)
        self.assertAlmostEqual(parse_coordinate_deg("142°15.0′W", "lon"), -142.25, places=5)
        self.assertAlmostEqual(parse_depth_meters("3,850.25m"), 3850.25, places=3)
        with self.assertRaises(ValueError):
            parse_coordinate_deg("95°00′N", "lat")

    def test_truncated_frame_at_eof_emits_fault_without_commit(self) -> None:
        fsm = DiveMissionFsm(default_auv_id="HADAL-07", bound_chart_version="chart-v1")
        raw = b"$AUV[seq=8] <WP lat=11.35 lon=142.25 depth=1800 phase=DIVE>"
        events = _drive_fsm(fsm, raw, flush_eof=True, step=1)
        self.assertEqual([e.kind for e in events], [FsmEventKind.FRAME_FAULT])
        assert events[0].fault is not None
        self.assertEqual(events[0].fault.fault_code, "TRUNCATED_EOF_FRAME")

    def test_unclosed_prior_frame_faults_and_immediately_accepts_next_frame(self) -> None:
        fsm = DiveMissionFsm(default_auv_id="HADAL-07", bound_chart_version="chart-v1")
        raw = (
            b"$AUV[seq=10] <WP lat=11.35 lon=142.25 depth=1200 phase=DIVE> "
            b"$AUV[seq=11] <WP lat=11.36 lon=142.26 depth=1400 phase=DIVE> $END"
        )
        events = _drive_fsm(fsm, raw, step=2)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].kind, FsmEventKind.FRAME_FAULT)
        assert events[0].fault is not None
        self.assertEqual(events[0].fault.fault_code, "UNCLOSED_PRIOR_FRAME")
        self.assertEqual(events[1].kind, FsmEventKind.FRAME_READY)
        assert events[1].frame is not None
        self.assertEqual(events[1].frame.header.seq, 11)

    def test_waypoint_loop_limit_and_in_flight_chart_invalidation(self) -> None:
        fsm = DiveMissionFsm(
            default_auv_id="HADAL-07",
            bound_chart_version="chart-v1",
            max_waypoints_per_frame=2,
        )
        too_many = (
            b"$AUV[seq=12] "
            b"<WP lat=11.31 lon=142.21 depth=800 phase=DIVE> "
            b"<WP lat=11.32 lon=142.22 depth=900 phase=CRUISE> "
            b"<WP lat=11.33 lon=142.23 depth=1000 phase=CRUISE> $END"
        )
        ev_loop = _drive_fsm(fsm, too_many, step=4)
        self.assertEqual(ev_loop[0].kind, FsmEventKind.FRAME_FAULT)
        assert ev_loop[0].fault is not None
        self.assertEqual(ev_loop[0].fault.fault_code, "WAYPOINT_LOOP_LIMIT")

        _drive_fsm(fsm, b"$AUV[seq=13] <WP lat=11.31 lon=142.21 depth=800 phase=DIVE>", flush_eof=False)
        fault = fsm.invalidate_in_flight("chart updated to chart-v2", byte_offset=42, char_offset=42)
        self.assertIsNotNone(fault)
        assert fault is not None
        self.assertEqual(fault.fault_code, "STALE_CHART_VERSION")
        self.assertFalse(fsm.has_in_flight_frame)


if __name__ == "__main__":
    unittest.main()
