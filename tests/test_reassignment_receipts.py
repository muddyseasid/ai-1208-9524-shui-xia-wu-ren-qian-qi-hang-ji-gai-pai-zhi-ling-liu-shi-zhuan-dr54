"""Scenario tests for acoustic reassignment receipts, 3-D corridor geometry,
high-latitude metric clearances, zero-origin anchors, and chart-accuracy arbitration."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from auv_mission_fsm.auv_chart_wal import (
    ChartWalRepository,
    NoDiveZonePolygon,
    VehicleWatermark,
)
from auv_mission_fsm.dive_mission_fsm import (
    AssembledMissionFrame,
    MissionFrameHeader,
    MissionPhase,
    ParsedWaypointLeg,
)
from auv_mission_fsm.no_dive_zone_guard import (
    LocalMetricProjection,
    NoDiveZoneGuardService,
    ViolationCode,
    segment_crosses_zone_in_depth_band,
    segment_grazes_zone_in_depth_band,
)


def _make_leg(
    idx: int,
    lat: float,
    lon: float,
    depth: float,
    *,
    phase: MissionPhase = MissionPhase.CRUISE,
    speed: float = 1.5,
) -> ParsedWaypointLeg:
    return ParsedWaypointLeg(
        leg_index=idx,
        phase=phase,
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


def _make_frame(
    legs: list[ParsedWaypointLeg],
    *,
    chart_version: str = "chart-v1",
    auv_id: str = "HADAL-RC",
    seq: int = 1,
) -> AssembledMissionFrame:
    return AssembledMissionFrame(
        header=MissionFrameHeader(
            seq=seq,
            auv_id=auv_id,
            chart_version=chart_version,
            mode_hint=MissionPhase.CRUISE,
            idempotency_key=f"{auv_id}:{seq}",
            expected_lock_version=None,
            byte_start=0,
            char_start=0,
        ),
        waypoints=tuple(legs),
        sonar_summaries=(),
        final_phase=legs[-1].phase if legs else MissionPhase.CRUISE,
    )


def _deep_cable_zone() -> NoDiveZonePolygon:
    # A cable buried below 1500 m; the AUV may glide over it near the surface.
    return NoDiveZonePolygon(
        zone_id="CABLE-DEEP",
        label="深埋光缆保护带",
        vertices=(
            (10.000, 140.000),
            (10.000, 140.020),
            (10.020, 140.020),
            (10.020, 140.000),
        ),
        min_depth_m=1500.0,
        max_depth_m=6000.0,
        clearance_m=100.0,
    )


class TestThreeDimensionalCorridorGeometry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="auv_rc_")
        self._repo = ChartWalRepository(Path(self._tmp.name) / "rc.sqlite")
        self._guard = NoDiveZoneGuardService(self._repo)

    def tearDown(self) -> None:
        self._repo.close()
        self._tmp.cleanup()

    def test_shallow_cruise_over_deep_buried_cable_then_dive_not_blocked(self) -> None:
        """浅航越过深埋光缆后再下潜不该误拦。"""
        self._repo.publish_chart_version(
            version_id="chart-deep",
            description="deep cable chart",
            max_allowed_depth_m=6000.0,
            zones=(_deep_cable_zone(),),
            activate=True,
        )
        prior = VehicleWatermark(
            auv_id="HADAL-RC",
            chart_version="chart-deep",
            current_phase="CRUISE",
            current_depth_m=200.0,
            last_lat=9.990,
            last_lon=140.010,
            last_seq=1,
            lock_version=1,
            updated_at="",
        )
        # Leg 1: shallow 200 m glide straight over the cable footprint.
        # Leg 2: dive to 3000 m only after exiting the footprint laterally.
        frame = _make_frame(
            [
                _make_leg(0, 10.030, 140.010, 200.0),
                _make_leg(1, 10.040, 140.010, 3000.0, phase=MissionPhase.DIVE),
            ],
            chart_version="chart-deep",
        )
        verdict = self._guard.evaluate_frame(
            frame, bound_chart_version="chart-deep", prior_watermark=prior
        )
        self.assertTrue(
            verdict.approved,
            msg=[v.to_dict() for v in verdict.violations],
        )
        self.assertEqual(verdict.leg_adjudications[0].violation_codes, ())
        self.assertEqual(verdict.leg_adjudications[1].violation_codes, ())

    def test_shallow_sidestep_then_deep_dive_through_belt_is_blocked(self) -> None:
        """巡航横移五米就下潜三千米应拦截（3-D 段穿过保护带）。"""
        # Belt large enough that both the shallow start and the point 5 m away
        # lie inside the footprint; the dive happens entirely over the cable.
        zone = NoDiveZonePolygon(
            zone_id="CABLE-DEEP",
            label="深埋光缆保护带",
            vertices=(
                (10.0000, 140.0000),
                (10.0000, 140.0200),
                (10.0200, 140.0200),
                (10.0200, 140.0000),
            ),
            min_depth_m=1500.0,
            max_depth_m=6000.0,
            clearance_m=100.0,
        )
        five_m_deg = 5.0 / 111_319.49
        start_lat = 10.0190
        # Start inside the footprint but shallow. The 5 m side-step ends just
        # beyond the north edge (10.0200), so neither waypoint alone is a
        # point-in-poly breach at depth; only the 3-D segment crossing the edge
        # while descending through the buried band catches it.
        prior = VehicleWatermark(
            auv_id="HADAL-RC",
            chart_version="chart-deep",
            current_phase="CRUISE",
            current_depth_m=200.0,
            last_lat=start_lat,
            last_lon=140.0100,
            last_seq=1,
            lock_version=1,
            updated_at="",
        )
        self._repo.publish_chart_version(
            version_id="chart-deep",
            description="deep cable chart",
            max_allowed_depth_m=6000.0,
            zones=(zone,),
            activate=True,
        )
        frame = _make_frame(
            [
                _make_leg(
                    0,
                    start_lat + five_m_deg,
                    140.0100,
                    3000.0,
                    phase=MissionPhase.DIVE,
                ),
            ],
            chart_version="chart-deep",
        )
        verdict = self._guard.evaluate_frame(
            frame, bound_chart_version="chart-deep", prior_watermark=prior
        )
        self.assertFalse(verdict.approved)
        # The 3-D segment crosses the belt edge inside the buried depth band;
        # the endpoint also sits inside the declared 100 m metric belt, so either
        # geometric rejection code is a valid system intercept.
        self.assertTrue(
            any(
                v.code
                in (
                    ViolationCode.CABLE_CORRIDOR_CROSSING,
                    ViolationCode.NO_DIVE_ZONE_BREACH,
                )
                for v in verdict.violations
            )
        )
        adj = verdict.leg_adjudications[0]
        # Horizontal side-step is ~5 m; the breach is the vertical dive.
        self.assertAlmostEqual(adj.leg_distance_m, 5.0, delta=0.5)
        self.assertEqual(adj.end_depth_m, 3000.0)
        self.assertEqual(adj.start_depth_m, 200.0)

    def test_diagonal_cut_through_protection_belt_rejected(self) -> None:
        """斜穿保护带要拒收。"""
        zone = _deep_cable_zone()
        cross, contacts = segment_crosses_zone_in_depth_band(
            (9.990, 139.990),
            2500.0,
            (10.030, 140.030),
            2500.0,
            zone,
        )
        self.assertTrue(cross)
        self.assertTrue(contacts)

    def test_grazing_clearance_belt_at_band_depth_rejected(self) -> None:
        """擦碰保护带（米制净距内）要拒收。"""
        zone = _deep_cable_zone()
        proj = LocalMetricProjection(10.01)
        # Run parallel ~50 m outside the west edge (lat 10.000), inside the
        # 100 m metric clearance, at a depth inside the buried band.
        grazed, gap = segment_grazes_zone_in_depth_band(
            (9.9995, 140.005),
            2500.0,
            (9.9995, 140.015),
            2500.0,
            zone,
            proj,
            metric_margin_m=100.0,
            degree_margin=0.0,
        )
        self.assertTrue(grazed)
        self.assertLess(gap, 100.0)

    def test_shallow_graze_above_buried_belt_permitted(self) -> None:
        """贴近但深度未进入深埋带时不触发擦碰。"""
        zone = _deep_cable_zone()
        proj = LocalMetricProjection(10.01)
        grazed, _gap = segment_grazes_zone_in_depth_band(
            (9.9995, 140.005),
            300.0,
            (9.9995, 140.015),
            300.0,
            zone,
            proj,
            metric_margin_m=100.0,
            degree_margin=0.0,
        )
        self.assertFalse(grazed)


class TestHighLatitudeMetricClearance(unittest.TestCase):
    def test_longitude_degree_shrinks_with_cosine_of_latitude(self) -> None:
        """高纬净距按 cos(lat) 修正，不把一经度误算成 111 km。"""
        eq = LocalMetricProjection(0.0)
        polar = LocalMetricProjection(75.0)
        # One degree longitude at the equator ≈ 111.32 km.
        _, y_eq = eq.project(0.0, 1.0)
        self.assertAlmostEqual(y_eq, 111_319.49, delta=200.0)
        # At 75°N one longitude degree is only ~28.8 km.
        _, y_polar = polar.project(75.0, 1.0)
        self.assertAlmostEqual(y_polar, 111_319.49 * 0.258819, delta=200.0)
        # Latitude scale stays ~111.32 km per degree regardless of latitude.
        x0, _ = polar.project(75.0, 0.0)
        x1, _ = polar.project(76.0, 0.0)
        self.assertAlmostEqual(x1 - x0, 111_319.49, delta=200.0)

    def test_high_latitude_clearance_enforced_in_metres(self) -> None:
        # A narrow belt at 75°N with an 80 m metric clearance.
        zone = NoDiveZonePolygon(
            zone_id="ARCTIC-CABLE",
            label="高纬光缆",
            vertices=(
                (75.0000, 30.0000),
                (75.0000, 30.0100),
                (75.0020, 30.0100),
                (75.0020, 30.0000),
            ),
            min_depth_m=500.0,
            max_depth_m=4000.0,
            clearance_m=80.0,
        )
        self.assertEqual(zone.clearance_deg, 0.0)
        proj = LocalMetricProjection(75.001)
        # Transit at constant lat ~50 m south of the south edge (75.0000).
        lat_50m_south = 75.0 - (50.0 / 111_319.49)
        grazed, gap = segment_grazes_zone_in_depth_band(
            (lat_50m_south, 30.002),
            2000.0,
            (lat_50m_south, 30.008),
            2000.0,
            zone,
            proj,
            metric_margin_m=80.0,
            degree_margin=0.0,
        )
        self.assertTrue(grazed)
        self.assertAlmostEqual(gap, 50.0, delta=2.0)
        # 200 m away must be left alone.
        lat_200m_south = 75.0 - (200.0 / 111_319.49)
        grazed2, gap2 = segment_grazes_zone_in_depth_band(
            (lat_200m_south, 30.002),
            2000.0,
            (lat_200m_south, 30.008),
            2000.0,
            zone,
            proj,
            metric_margin_m=80.0,
            degree_margin=0.0,
        )
        self.assertFalse(grazed2)
        self.assertAlmostEqual(gap2, 200.0, delta=2.0)


class TestZeroOriginAnchor(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="auv_zero_")
        self._repo = ChartWalRepository(Path(self._tmp.name) / "zero.sqlite")
        self._guard = NoDiveZoneGuardService(self._repo)

    def tearDown(self) -> None:
        self._repo.close()
        self._tmp.cleanup()

    def test_zero_lat_lon_watermark_is_valid_anchor_and_blocks_corridor(self) -> None:
        """零经纬度起步也一样拦截（(0,0) 是合法锚点，不能被当作无锚点跳过）。"""
        zone = NoDiveZonePolygon(
            zone_id="EQUATOR-CABLE",
            label="赤道光缆",
            vertices=(
                (-0.010, -0.010),
                (-0.010, 0.010),
                (0.010, 0.010),
                (0.010, -0.010),
            ),
            min_depth_m=500.0,
            max_depth_m=4000.0,
        )
        self._repo.publish_chart_version(
            version_id="chart-eq",
            description="equator chart",
            max_allowed_depth_m=5000.0,
            zones=(zone,),
            activate=True,
        )
        origin = VehicleWatermark(
            auv_id="HADAL-0",
            chart_version="chart-eq",
            current_phase="CRUISE",
            current_depth_m=1000.0,
            last_lat=0.0,
            last_lon=0.0,
            last_seq=0,
            lock_version=1,
            updated_at="",
        )
        frame = _make_frame(
            [_make_leg(0, 0.020, 0.020, 1000.0)],
            chart_version="chart-eq",
            auv_id="HADAL-0",
        )
        verdict = self._guard.evaluate_frame(
            frame,
            bound_chart_version="chart-eq",
            prior_watermark=origin,
        )
        self.assertFalse(verdict.approved)
        self.assertEqual(
            verdict.leg_adjudications[0].start_lat, 0.0
        )
        self.assertEqual(
            verdict.leg_adjudications[0].start_lon, 0.0
        )
        self.assertIn(
            ViolationCode.CABLE_CORRIDOR_CROSSING,
            [v.code for v in verdict.violations],
        )

    def test_missing_anchor_skips_transit_check_but_still_checks_waypoint(self) -> None:
        frame = _make_frame([_make_leg(0, 11.35, 142.25, 1500.0)])
        verdict = self._guard.evaluate_frame(
            frame, bound_chart_version="chart-v1", prior_watermark=None
        )
        self.assertIsNone(verdict.leg_adjudications[0].start_lat)


class TestChartAccuracyArbitration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="auv_acc_")
        self._repo = ChartWalRepository(Path(self._tmp.name) / "acc.sqlite")
        self._guard = NoDiveZoneGuardService(self._repo)

    def tearDown(self) -> None:
        self._repo.close()
        self._tmp.cleanup()

    def _near_belt_frame(self, chart_version: str, auv_id: str) -> AssembledMissionFrame:
        # Waypoint ~60 m outside a square belt whose own clearance is 20 m.
        lat_60m = 10.0 - 60.0 / 111_319.49
        return _make_frame(
            [_make_leg(0, lat_60m, 140.010, 2500.0)],
            chart_version=chart_version,
            auv_id=auv_id,
        )

    def _belt_zone(self) -> NoDiveZonePolygon:
        return NoDiveZonePolygon(
            zone_id="BELT",
            label="保护带",
            vertices=(
                (10.000, 140.000),
                (10.000, 140.020),
                (10.020, 140.020),
                (10.020, 140.000),
            ),
            min_depth_m=1500.0,
            max_depth_m=6000.0,
            clearance_m=20.0,
        )

    def test_accurate_chart_allows_leg_outside_declared_belt(self) -> None:
        self._repo.publish_chart_version(
            version_id="chart-ok",
            description="survey-grade",
            max_allowed_depth_m=6000.0,
            zones=(self._belt_zone(),),
            horizontal_uncertainty_m=10.0,
            activate=True,
        )
        verdict = self._guard.evaluate_frame(
            self._near_belt_frame("chart-ok", "HADAL-A"),
            bound_chart_version="chart-ok",
        )
        self.assertTrue(verdict.approved, msg=[v.to_dict() for v in verdict.violations])
        self.assertEqual(verdict.chart_accuracy_policy, "chart_accurate")
        self.assertEqual(verdict.leg_adjudications[0].applied_chart_uncertainty_m, 0.0)

    def test_low_accuracy_chart_system_inflates_belt_and_rejects_near_leg(self) -> None:
        """海图精度不足又贴近保护带：由系统裁定叠加不确定度缓冲并拒收。"""
        self._repo.publish_chart_version(
            version_id="chart-loose",
            description="coarse survey",
            max_allowed_depth_m=6000.0,
            zones=(self._belt_zone(),),
            horizontal_uncertainty_m=150.0,
            activate=True,
        )
        prior = VehicleWatermark(
            auv_id="HADAL-B",
            chart_version="chart-loose",
            current_phase="CRUISE",
            current_depth_m=2500.0,
            last_lat=9.990,
            last_lon=140.010,
            last_seq=1,
            lock_version=1,
            updated_at="",
        )
        frame = self._near_belt_frame("chart-loose", "HADAL-B")
        verdict = self._guard.evaluate_frame(
            frame, bound_chart_version="chart-loose", prior_watermark=prior
        )
        self.assertFalse(verdict.approved)
        self.assertEqual(
            verdict.chart_accuracy_policy, "system_arbitrated_low_accuracy"
        )
        self.assertEqual(
            verdict.leg_adjudications[0].applied_chart_uncertainty_m, 150.0
        )
        # The system-inflated 170 m belt turns this ~60 m near-miss into a
        # geometric rejection (point belt breach or transit-leg graze).
        self.assertTrue(
            any(
                v.code
                in (
                    ViolationCode.CABLE_CORRIDOR_CROSSING,
                    ViolationCode.NO_DIVE_ZONE_BREACH,
                )
                for v in verdict.violations
            )
        )

    def test_low_accuracy_far_leg_still_allowed(self) -> None:
        """放宽有界：离带足够远的腿即使在低精度海图下也不被误拦。"""
        self._repo.publish_chart_version(
            version_id="chart-loose2",
            description="coarse survey",
            max_allowed_depth_m=6000.0,
            zones=(self._belt_zone(),),
            horizontal_uncertainty_m=150.0,
            activate=True,
        )
        frame = _make_frame(
            [_make_leg(0, 9.900, 140.010, 2500.0)],
            chart_version="chart-loose2",
            auv_id="HADAL-C",
        )
        verdict = self._guard.evaluate_frame(
            frame, bound_chart_version="chart-loose2"
        )
        self.assertTrue(verdict.approved, msg=[v.to_dict() for v in verdict.violations])


class TestReceiptStructure(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="auv_receipt_")
        self._repo = ChartWalRepository(Path(self._tmp.name) / "receipt.sqlite")
        self._guard = NoDiveZoneGuardService(self._repo)

    def tearDown(self) -> None:
        self._repo.close()
        self._tmp.cleanup()

    def test_verdict_carries_per_leg_receipt_with_geometric_evidence(self) -> None:
        frame = _make_frame(
            [
                _make_leg(0, 11.3500, 142.2500, 1800.0),
                _make_leg(1, 11.3600, 142.2600, 2200.0),
            ]
        )
        verdict = self._guard.evaluate_frame(
            frame, bound_chart_version="chart-v1"
        )
        payload = verdict.to_dict()
        self.assertEqual(payload["checked_legs"], 2)
        self.assertEqual(len(payload["leg_adjudications"]), 2)
        for leg in payload["leg_adjudications"]:
            self.assertIn("approved", leg)
            self.assertIn("leg_distance_m", leg)
            self.assertIn("min_clearance_m", leg)
            self.assertIn("applied_chart_uncertainty_m", leg)
            self.assertIn("violation_codes", leg)
            self.assertIn("violation_zone_ids", leg)
        self.assertTrue(payload["leg_adjudications"][0]["approved"])


if __name__ == "__main__":
    unittest.main()
