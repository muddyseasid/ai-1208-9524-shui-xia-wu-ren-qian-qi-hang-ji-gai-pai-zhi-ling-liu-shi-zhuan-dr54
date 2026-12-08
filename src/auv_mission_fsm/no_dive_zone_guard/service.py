"""Polygon ray-casting, corridor crossing, crush-depth, and chart-version safety guard."""

from __future__ import annotations

import math
from typing import Sequence

from auv_mission_fsm.auv_chart_wal.contracts import (
    NoDiveZonePolygon,
    VehicleWatermark,
)
from auv_mission_fsm.auv_chart_wal.service import ChartWalRepository
from auv_mission_fsm.dive_mission_fsm.contracts import AssembledMissionFrame
from auv_mission_fsm.no_dive_zone_guard.contracts import (
    HullSafetyProfile,
    ViolationCode,
    ZoneGuardVerdict,
    ZoneViolation,
)

_EPS = 1e-10


def _cross(
    o: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
) -> float:
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _point_on_segment(
    pt: tuple[float, float],
    seg_a: tuple[float, float],
    seg_b: tuple[float, float],
) -> bool:
    if abs(_cross(seg_a, seg_b, pt)) > _EPS:
        return False
    min_x, max_x = min(seg_a[0], seg_b[0]) - _EPS, max(seg_a[0], seg_b[0]) + _EPS
    min_y, max_y = min(seg_a[1], seg_b[1]) - _EPS, max(seg_a[1], seg_b[1]) + _EPS
    return min_x <= pt[0] <= max_x and min_y <= pt[1] <= max_y


def _point_to_segment_distance(
    pt: tuple[float, float],
    seg_a: tuple[float, float],
    seg_b: tuple[float, float],
) -> float:
    dx = seg_b[0] - seg_a[0]
    dy = seg_b[1] - seg_a[1]
    denom = dx * dx + dy * dy
    if denom <= _EPS:
        return math.hypot(pt[0] - seg_a[0], pt[1] - seg_a[1])
    t = ((pt[0] - seg_a[0]) * dx + (pt[1] - seg_a[1]) * dy) / denom
    t = max(0.0, min(1.0, t))
    proj_x = seg_a[0] + t * dx
    proj_y = seg_a[1] + t * dy
    return math.hypot(pt[0] - proj_x, pt[1] - proj_y)


def _segments_intersect(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
) -> bool:
    c1 = _cross(a1, a2, b1)
    c2 = _cross(a1, a2, b2)
    c3 = _cross(b1, b2, a1)
    c4 = _cross(b1, b2, a2)
    if ((c1 > _EPS and c2 < -_EPS) or (c1 < -_EPS and c2 > _EPS)) and (
        (c3 > _EPS and c4 < -_EPS) or (c3 < -_EPS and c4 > _EPS)
    ):
        return True
    return (
        _point_on_segment(b1, a1, a2)
        or _point_on_segment(b2, a1, a2)
        or _point_on_segment(a1, b1, b2)
        or _point_on_segment(a2, b1, b2)
    )


def point_in_polygon_or_clearance(
    lat: float,
    lon: float,
    vertices: Sequence[tuple[float, float]],
    clearance_deg: float = 0.0,
) -> bool:
    """Return True if (lat, lon) lies inside, on the edge of, or within clearance of polygon."""
    n = len(vertices)
    if n < 3:
        return False
    pt = (lat, lon)
    inside = False
    for idx in range(n):
        v1 = vertices[idx]
        v2 = vertices[(idx + 1) % n]
        if _point_on_segment(pt, v1, v2):
            return True
        if clearance_deg > 0.0 and _point_to_segment_distance(pt, v1, v2) <= clearance_deg:
            return True
        y1, y2 = v1[1], v2[1]
        if (y1 > lon) != (y2 > lon):
            x_intersect = v1[0] + (lon - y1) * (v2[0] - v1[0]) / (y2 - y1)
            if lat < x_intersect:
                inside = not inside
    return inside


def segment_breaches_polygon(
    start_pt: tuple[float, float],
    end_pt: tuple[float, float],
    vertices: Sequence[tuple[float, float]],
    clearance_deg: float = 0.0,
) -> bool:
    """Return True if the straight transit leg crosses or grazes a no-dive polygon."""
    n = len(vertices)
    if n < 3:
        return False
    if point_in_polygon_or_clearance(start_pt[0], start_pt[1], vertices, clearance_deg):
        return True
    if point_in_polygon_or_clearance(end_pt[0], end_pt[1], vertices, clearance_deg):
        return True
    for idx in range(n):
        e1 = vertices[idx]
        e2 = vertices[(idx + 1) % n]
        if _segments_intersect(start_pt, end_pt, e1, e2):
            return True
        if clearance_deg > 0.0:
            if (
                _point_to_segment_distance(e1, start_pt, end_pt) <= clearance_deg
                or _point_to_segment_distance(start_pt, e1, e2) <= clearance_deg
                or _point_to_segment_distance(end_pt, e1, e2) <= clearance_deg
            ):
                return True
    return False


def _depth_band_overlaps(d_a: float, d_b: float, zone: NoDiveZonePolygon) -> bool:
    low_d = min(d_a, d_b)
    high_d = max(d_a, d_b)
    return high_d >= zone.min_depth_m and low_d <= zone.max_depth_m


class NoDiveZoneGuardService:
    """Enforces versioned sea-chart no-dive polygons, corridor crossings, and crush depths."""

    def __init__(
        self,
        chart_repo: ChartWalRepository,
        default_hull_depth_m: float = 4200.0,
        default_max_speed_kn: float = 6.0,
    ) -> None:
        self._chart_repo = chart_repo
        self._default_hull_depth_m = default_hull_depth_m
        self._default_max_speed_kn = default_max_speed_kn
        self._profiles: dict[str, HullSafetyProfile] = {}

    def register_hull_profile(self, profile: HullSafetyProfile) -> None:
        self._profiles[profile.auv_id] = profile

    def get_hull_profile(self, auv_id: str) -> HullSafetyProfile:
        return self._profiles.get(
            auv_id,
            HullSafetyProfile(
                auv_id=auv_id,
                max_hull_depth_m=self._default_hull_depth_m,
                max_speed_kn=self._default_max_speed_kn,
            ),
        )

    def evaluate_frame(
        self,
        frame: AssembledMissionFrame,
        *,
        bound_chart_version: str,
        prior_watermark: VehicleWatermark | None = None,
        hull_profile: HullSafetyProfile | None = None,
    ) -> ZoneGuardVerdict:
        active_chart = self._chart_repo.get_active_chart()
        profile = hull_profile or self.get_hull_profile(frame.header.auv_id)
        depth_ceiling = min(active_chart.max_allowed_depth_m, profile.max_hull_depth_m)
        violations: list[ZoneViolation] = []

        if bound_chart_version != active_chart.version_id or frame.header.chart_version != active_chart.version_id:
            first_leg = frame.waypoints[0] if frame.waypoints else None
            violations.append(
                ZoneViolation(
                    code=ViolationCode.STALE_CHART_VERSION,
                    leg_index=0,
                    zone_id="CHART_VERSION",
                    detail=(
                        f"chart mismatch: session={bound_chart_version}, "
                        f"frame={frame.header.chart_version}, active={active_chart.version_id}"
                    ),
                    lat=first_leg.lat if first_leg else 0.0,
                    lon=first_leg.lon if first_leg else 0.0,
                    depth_m=first_leg.depth_m if first_leg else 0.0,
                )
            )
            return ZoneGuardVerdict(
                approved=False,
                chart_version=active_chart.version_id,
                chart_checksum=active_chart.checksum,
                checked_legs=len(frame.waypoints),
                effective_depth_ceiling_m=depth_ceiling,
                violations=tuple(violations),
            )

        prev_pt: tuple[float, float] | None = None
        prev_depth: float | None = None
        if prior_watermark is not None and (prior_watermark.last_lat != 0.0 or prior_watermark.last_lon != 0.0):
            prev_pt = (prior_watermark.last_lat, prior_watermark.last_lon)
            prev_depth = prior_watermark.current_depth_m

        for leg in frame.waypoints:
            if leg.depth_m < profile.min_depth_m:
                violations.append(
                    ZoneViolation(
                        code=ViolationCode.NEGATIVE_DEPTH,
                        leg_index=leg.leg_index,
                        zone_id="DEPTH_SURFACE",
                        detail=f"depth {leg.depth_m}m below surface floor {profile.min_depth_m}m",
                        lat=leg.lat,
                        lon=leg.lon,
                        depth_m=leg.depth_m,
                    )
                )
            elif leg.depth_m > depth_ceiling:
                violations.append(
                    ZoneViolation(
                        code=ViolationCode.CRUSH_DEPTH_EXCEEDED,
                        leg_index=leg.leg_index,
                        zone_id="HULL_PRESSURE",
                        detail=(
                            f"depth {leg.depth_m}m exceeds ceiling {depth_ceiling}m "
                            f"(chart={active_chart.max_allowed_depth_m}m, hull={profile.max_hull_depth_m}m)"
                        ),
                        lat=leg.lat,
                        lon=leg.lon,
                        depth_m=leg.depth_m,
                    )
                )

            if leg.speed_kn < 0.0 or leg.speed_kn > profile.max_speed_kn:
                violations.append(
                    ZoneViolation(
                        code=ViolationCode.OVERSPEED_LIMIT,
                        leg_index=leg.leg_index,
                        zone_id="PROPULSION",
                        detail=f"speed {leg.speed_kn}kn outside [0.0, {profile.max_speed_kn}]kn",
                        lat=leg.lat,
                        lon=leg.lon,
                        depth_m=leg.depth_m,
                    )
                )

            cur_pt = (leg.lat, leg.lon)
            for zone in active_chart.zones:
                if zone.min_depth_m <= leg.depth_m <= zone.max_depth_m:
                    if point_in_polygon_or_clearance(leg.lat, leg.lon, zone.vertices, zone.clearance_deg):
                        violations.append(
                            ZoneViolation(
                                code=ViolationCode.NO_DIVE_ZONE_BREACH,
                                leg_index=leg.leg_index,
                                zone_id=zone.zone_id,
                                detail=(
                                    f"waypoint ({leg.lat}, {leg.lon}) at {leg.depth_m}m breaches "
                                    f"{zone.label} [{zone.zone_id}]"
                                ),
                                lat=leg.lat,
                                lon=leg.lon,
                                depth_m=leg.depth_m,
                            )
                        )
                        continue
                if prev_pt is not None and prev_depth is not None:
                    if _depth_band_overlaps(prev_depth, leg.depth_m, zone):
                        if segment_breaches_polygon(prev_pt, cur_pt, zone.vertices, zone.clearance_deg):
                            violations.append(
                                ZoneViolation(
                                    code=ViolationCode.CABLE_CORRIDOR_CROSSING,
                                    leg_index=leg.leg_index,
                                    zone_id=zone.zone_id,
                                    detail=(
                                        f"transit leg {prev_pt} -> {cur_pt} crosses "
                                        f"{zone.label} [{zone.zone_id}]"
                                    ),
                                    lat=leg.lat,
                                    lon=leg.lon,
                                    depth_m=leg.depth_m,
                                )
                            )
            prev_pt = cur_pt
            prev_depth = leg.depth_m

        return ZoneGuardVerdict(
            approved=len(violations) == 0,
            chart_version=active_chart.version_id,
            chart_checksum=active_chart.checksum,
            checked_legs=len(frame.waypoints),
            effective_depth_ceiling_m=depth_ceiling,
            violations=tuple(violations),
        )
