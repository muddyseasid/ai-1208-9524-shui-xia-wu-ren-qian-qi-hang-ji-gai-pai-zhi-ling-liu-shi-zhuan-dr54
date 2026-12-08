"""Independent unit tests for no-dive polygon blocking, corridor crossings, and crush depth."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from auv_mission_fsm.auv_chart_wal import ChartWalRepository, VehicleWatermark
from auv_mission_fsm.dive_mission_fsm import (
    AssembledMissionFrame,
    MissionFrameHeader,
    MissionPhase,
    ParsedWaypointLeg,
)
from auv_mission_fsm.no_dive_zone_guard import (
    HullSafetyProfile,
    NoDiveZoneGuardService,
    ViolationCode,
    point_in_polygon_or_clearance,
    segment_breaches_polygon,
)


def _make_frame(
    legs: list[tuple[float, float, float, float]],
    *,
    chart_version: str = "chart-v1",
    auv_id: str = "HADAL-07",
) -> AssembledMissionFrame:
    parsed = tuple(
        ParsedWaypointLeg(
            leg_index=idx,
            phase=MissionPhase.CRUISE,
            lat=lat,
            lon=lon,
            depth_m=depth,
            heading_deg=90.0,
            speed_kn=speed,
            site_name=f"P-{idx}",
            site_char_start=0,
            site_char_end=3,
            site_byte_start=0,
            site_byte_end=3,
        )
        for idx, (lat, lon, depth, speed) in enumerate(legs)
    )
    return AssembledMissionFrame(
        header=MissionFrameHeader(
            seq=10,
            auv_id=auv_id,
            chart_version=chart_version,
            mode_hint=MissionPhase.CRUISE,
            idempotency_key=f"{auv_id}:10",
            expected_lock_version=None,
            byte_start=0,
            char_start=0,
        ),
        waypoints=parsed,
        sonar_summaries=(),
        final_phase=MissionPhase.CRUISE,
    )


class TestNoDiveZoneGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="auv_guard_")
        self._repo = ChartWalRepository(Path(self._tmp.name) / "guard.sqlite")
        self._guard = NoDiveZoneGuardService(self._repo, default_hull_depth_m=4200.0)

    def tearDown(self) -> None:
        self._repo.close()
        self._tmp.cleanup()

    def test_point_inside_submarine_cable_polygon_blocked(self) -> None:
        frame = _make_frame([(11.4500, 142.1400, 2200.0, 1.5)])
        verdict = self._guard.evaluate_frame(frame, bound_chart_version="chart-v1")
        self.assertFalse(verdict.approved)
        assert verdict.primary_violation is not None
        self.assertEqual(verdict.primary_violation.code, ViolationCode.NO_DIVE_ZONE_BREACH)
        self.assertEqual(verdict.primary_violation.zone_id, "CABLE-WPAC-NORTH")

    def test_polygon_boundary_and_clearance_margin_enforced(self) -> None:
        square = ((0.0, 0.0), (0.0, 1.0), (1.0, 1.0), (1.0, 0.0))
        self.assertTrue(point_in_polygon_or_clearance(0.0, 0.5, square, clearance_deg=0.0))
        self.assertTrue(point_in_polygon_or_clearance(-0.005, 0.5, square, clearance_deg=0.01))
        self.assertFalse(point_in_polygon_or_clearance(-0.05, 0.5, square, clearance_deg=0.01))

    def test_transit_leg_crossing_cable_corridor_blocked(self) -> None:
        prior = VehicleWatermark(
            auv_id="HADAL-07",
            chart_version="chart-v1",
            current_phase="CRUISE",
            current_depth_m=2000.0,
            last_lat=11.4000,
            last_lon=142.1400,
            last_seq=9,
            lock_version=1,
            updated_at="",
        )
        frame = _make_frame([(11.5000, 142.1400, 2000.0, 1.5)])
        verdict = self._guard.evaluate_frame(
            frame, bound_chart_version="chart-v1", prior_watermark=prior
        )
        self.assertFalse(verdict.approved)
        self.assertTrue(
            any(v.code is ViolationCode.CABLE_CORRIDOR_CROSSING for v in verdict.violations)
        )
        self.assertTrue(
            segment_breaches_polygon(
                (11.40, 142.14),
                (11.50, 142.14),
                ((11.42, 142.10), (11.42, 142.18), (11.48, 142.18), (11.48, 142.10)),
            )
        )

    def test_shallow_transit_above_deep_vent_sanctuary_permitted(self) -> None:
        frame = _make_frame([(11.2700, 142.0550, 350.0, 2.0)])
        verdict = self._guard.evaluate_frame(frame, bound_chart_version="chart-v1")
        self.assertTrue(verdict.approved)

    def test_hull_crush_depth_and_chart_ceiling_enforced(self) -> None:
        deep_frame = _make_frame([(11.3500, 142.2600, 4350.0, 1.5)])
        verdict = self._guard.evaluate_frame(deep_frame, bound_chart_version="chart-v1")
        self.assertFalse(verdict.approved)
        assert verdict.primary_violation is not None
        self.assertEqual(verdict.primary_violation.code, ViolationCode.CRUSH_DEPTH_EXCEEDED)

        hadal_hull = HullSafetyProfile(auv_id="HADAL-07", max_hull_depth_m=6000.0)
        verdict2 = self._guard.evaluate_frame(
            deep_frame, bound_chart_version="chart-v1", hull_profile=hadal_hull
        )
        self.assertTrue(verdict2.approved)

    def test_stale_chart_version_rejected_before_commit(self) -> None:
        self._repo.publish_chart_version(
            version_id="chart-v2",
            description="v2",
            max_allowed_depth_m=4000.0,
            zones=(),
            activate=True,
        )
        frame = _make_frame([(11.3500, 142.2600, 1500.0, 1.5)], chart_version="chart-v1")
        verdict = self._guard.evaluate_frame(frame, bound_chart_version="chart-v1")
        self.assertFalse(verdict.approved)
        assert verdict.primary_violation is not None
        self.assertEqual(verdict.primary_violation.code, ViolationCode.STALE_CHART_VERSION)

    def test_overspeed_and_negative_depth_rejected(self) -> None:
        frame = _make_frame([(11.3500, 142.2600, -10.0, 9.5)])
        verdict = self._guard.evaluate_frame(frame, bound_chart_version="chart-v1")
        self.assertFalse(verdict.approved)
        codes = {v.code for v in verdict.violations}
        self.assertIn(ViolationCode.NEGATIVE_DEPTH, codes)
        self.assertIn(ViolationCode.OVERSPEED_LIMIT, codes)


if __name__ == "__main__":
    unittest.main()
