"""Polygon ray-casting, 3-D corridor crossing, metric clearance, and crush-depth guard.

Geometric model
---------------
Planar containment and edge crossings still run in the native (lat, lon) degree
plane for the ray-casting topology test. Distance/clearance accounting, however,
runs in a local equirectangular *metre* projection anchored at the evaluation
latitude so that:

* longitude degrees shrink by ``cos(lat)`` toward the poles (high-latitude
  clearances stay accurate instead of being over-counted);
* each transit leg is checked as a true 3-D segment whose depth interval must
  overlap a cable zone's depth band. A shallow cruise above a deeply buried
  cable therefore passes, while a shallow side-step followed by a deep dive —
  whose 3-D segment crosses the protected volume — is rejected.
"""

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
    LegAdjudication,
    ViolationCode,
    ZoneGuardVerdict,
    ZoneViolation,
)

_EPS = 1e-10
_EARTH_RADIUS_M = 6_371_008.8
_DEG_TO_RAD = math.pi / 180.0

# When the chart's surveyed horizontal uncertainty is at least this large, the
# guard switches to system-arbitrated clearance inflation near protection belts.
LOW_ACCURACY_THRESHOLD_M = 100.0


# ---------------------------------------------------------------------------
# Planar (lat, lon) degree-plane primitives — kept for topology tests and for
# the legacy public helpers consumed by existing callers and tests.
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Latitude-aware local metric projection and 3-D geometric primitives.
# ---------------------------------------------------------------------------


class LocalMetricProjection:
    """Equirectangular metre projection centred on a reference latitude.

    ``x`` measures meridional (north-south) distance and ``y`` zonal
    (east-west) distance. The zonal scale applies the ``cos(ref_lat)``
    correction so one longitude degree is not mistaken for ~111.3 km at high
    latitude, which previously inflated polar clearances.
    """

    __slots__ = ("ref_lat_rad", "lat_scale", "lon_scale")

    def __init__(self, reference_lat: float) -> None:
        self.ref_lat_rad = reference_lat * _DEG_TO_RAD
        self.lat_scale = _EARTH_RADIUS_M * _DEG_TO_RAD
        self.lon_scale = _EARTH_RADIUS_M * _DEG_TO_RAD * max(
            math.cos(self.ref_lat_rad), 1e-9
        )

    def project(self, lat: float, lon: float) -> tuple[float, float]:
        return (lat * self.lat_scale, lon * self.lon_scale)

    def horizontal_distance_m(
        self,
        a: tuple[float, float],
        b: tuple[float, float],
    ) -> float:
        ax, ay = self.project(a[0], a[1])
        bx, by = self.project(b[0], b[1])
        return math.hypot(bx - ax, by - ay)


def _point_to_segment_distance_2d(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
) -> float:
    dx = bx - ax
    dy = by - ay
    denom = dx * dx + dy * dy
    if denom <= _EPS:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / denom
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _depth_band_overlaps(d_a: float, d_b: float, zone: NoDiveZonePolygon) -> bool:
    low_d = min(d_a, d_b)
    high_d = max(d_a, d_b)
    return high_d >= zone.min_depth_m and low_d <= zone.max_depth_m


def _segment_edge_intersection_params(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
) -> list[float]:
    """Return the t parameters in [0, 1] where segment A crosses/touches edge B."""
    r = (a2[0] - a1[0], a2[1] - a1[1])
    s = (b2[0] - b1[0], b2[1] - b1[1])
    rxs = r[0] * s[1] - r[1] * s[0]
    b_minus_a = (b1[0] - a1[0], b1[1] - a1[1])
    qmp_xs = b_minus_a[0] * s[1] - b_minus_a[1] * s[0]
    qmp_xr = b_minus_a[0] * r[1] - b_minus_a[1] * r[0]

    params: list[float] = []
    if abs(rxs) > _EPS:
        # Proper (or near-proper) line intersection; check both segments.
        t = qmp_xs / rxs
        u = qmp_xr / rxs
        if -_EPS <= t <= 1.0 + _EPS and -_EPS <= u <= 1.0 + _EPS:
            params.append(max(0.0, min(1.0, t)))
        return params

    if abs(qmp_xs) > _EPS:
        # Parallel but not collinear: no intersection.
        return params

    # Collinear segments: project B's endpoints onto A and keep those lying on A.
    r_norm = r[0] * r[0] + r[1] * r[1]
    if r_norm <= _EPS:
        if _point_on_segment(a1, b1, b2):
            params.append(0.0)
        return params
    for pt in (b1, b2):
        if _point_on_segment(pt, a1, a2):
            t = ((pt[0] - a1[0]) * r[0] + (pt[1] - a1[1]) * r[1]) / r_norm
            params.append(max(0.0, min(1.0, t)))
    return params


def segment_crosses_zone_in_depth_band(
    start_pt: tuple[float, float],
    start_depth: float,
    end_pt: tuple[float, float],
    end_depth: float,
    zone: NoDiveZonePolygon,
) -> tuple[bool, list[float]]:
    """True if the 3-D transit leg enters the protected volume of ``zone``.

    The protected volume is the polygon footprint extruded between
    ``min_depth_m`` and ``max_depth_m``. A horizontal footprint crossing only
    counts when the interpolated depth at the crossing parameter lies inside
    that band; a shallow glide over a deeply buried cable therefore does not
    breach, whereas crossing the footprint while descending through the band
    does. Endpoints inside the footprint are tested at their own depths.
    """
    vertices = zone.vertices
    n = len(vertices)
    if n < 3:
        return False, []
    contact_params: list[float] = []

    if point_in_polygon_or_clearance(start_pt[0], start_pt[1], vertices, 0.0):
        contact_params.append(0.0)
    if point_in_polygon_or_clearance(end_pt[0], end_pt[1], vertices, 0.0):
        contact_params.append(1.0)

    for idx in range(n):
        e1 = vertices[idx]
        e2 = vertices[(idx + 1) % n]
        contact_params.extend(
            _segment_edge_intersection_params(start_pt, end_pt, e1, e2)
        )

    breaches = False
    valid_params: list[float] = []
    for t in contact_params:
        depth_at_contact = start_depth + (end_depth - start_depth) * t
        valid_params.append(t)
        if zone.min_depth_m <= depth_at_contact <= zone.max_depth_m:
            breaches = True
    return breaches, valid_params


def _reference_latitude(points: Sequence[tuple[float, float]]) -> float:
    lats = [pt[0] for pt in points]
    return sum(lats) / len(lats) if lats else 0.0


def point_polygon_metric_clearance_m(
    pt: tuple[float, float],
    vertices: Sequence[tuple[float, float]],
    projection: LocalMetricProjection,
) -> float:
    """Shortest metric distance from a point to any polygon edge (0.0 inside/on)."""
    if point_in_polygon_or_clearance(pt[0], pt[1], vertices, 0.0):
        return 0.0
    px, py = projection.project(pt[0], pt[1])
    best = math.inf
    n = len(vertices)
    for idx in range(n):
        e1 = projection.project(*vertices[idx])
        e2 = projection.project(*vertices[(idx + 1) % n])
        best = min(best, _point_to_segment_distance_2d(px, py, e1[0], e1[1], e2[0], e2[1]))
    return best


def _point_projected_polygon_clearance_m(
    px: float,
    py: float,
    projected_vertices: Sequence[tuple[float, float]],
) -> float:
    """Metric clearance using already-projected polygon edges."""
    best = math.inf
    n = len(projected_vertices)
    for idx in range(n):
        e1 = projected_vertices[idx]
        e2 = projected_vertices[(idx + 1) % n]
        best = min(best, _point_to_segment_distance_2d(px, py, e1[0], e1[1], e2[0], e2[1]))
    return best


def _segment_projected_polygon_gap_m(
    a_xy: tuple[float, float],
    b_xy: tuple[float, float],
    projected_vertices: Sequence[tuple[float, float]],
) -> tuple[float, list[float]]:
    """Minimum metric gap and the per-edge closest-point parameters on segment A."""
    best = math.inf
    closest_params: list[float] = []
    n = len(projected_vertices)
    for idx in range(n):
        e1 = projected_vertices[idx]
        e2 = projected_vertices[(idx + 1) % n]
        t, _u = _segment_edge_closest_params(a_xy, b_xy, e1, e2)
        closest_params.append(t)
        cx = a_xy[0] + t * (b_xy[0] - a_xy[0])
        cy = a_xy[1] + t * (b_xy[1] - a_xy[1])
        best = min(best, _point_to_segment_distance_2d(cx, cy, e1[0], e1[1], e2[0], e2[1]))
    return best, closest_params


def segment_polygon_metric_clearance_m(
    start_pt: tuple[float, float],
    end_pt: tuple[float, float],
    vertices: Sequence[tuple[float, float]],
    projection: LocalMetricProjection,
) -> float:
    """Shortest metric distance between two 2-D segments (0.0 if they touch/cross)."""
    if segment_breaches_polygon(start_pt, end_pt, vertices, 0.0):
        return 0.0
    a = projection.project(*start_pt)
    b = projection.project(*end_pt)
    best = math.inf
    n = len(vertices)
    for idx in range(n):
        e1 = projection.project(*vertices[idx])
        e2 = projection.project(*vertices[(idx + 1) % n])
        # Endpoint-to-edge distances on both segments bound the true
        # segment-to-segment minimum; planar edges are straight in this frame.
        best = min(
            best,
            _point_to_segment_distance_2d(a[0], a[1], e1[0], e1[1], e2[0], e2[1]),
            _point_to_segment_distance_2d(b[0], b[1], e1[0], e1[1], e2[0], e2[1]),
            _point_to_segment_distance_2d(e1[0], e1[1], a[0], a[1], b[0], b[1]),
            _point_to_segment_distance_2d(e2[0], e2[1], a[0], a[1], b[0], b[1]),
        )
    return best


def _segment_edge_closest_params(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
) -> tuple[float, float]:
    """Parameters (t on A, u on B) of the closest points between two 2-D segments."""
    dx = a2[0] - a1[0]
    dy = a2[1] - a1[1]
    bx = b2[0] - b1[0]
    by = b2[1] - b1[1]
    rx = b1[0] - a1[0]
    ry = b1[1] - a1[1]
    a_dot = dx * dx + dy * dy
    b_dot = bx * bx + by * by
    r_dot_a = rx * dx + ry * dy
    r_dot_b = rx * bx + ry * by
    a_dot_b = dx * bx + dy * by
    denom = a_dot * b_dot - a_dot_b * a_dot_b
    t = (r_dot_a * b_dot - r_dot_b * a_dot_b) / denom if denom > _EPS else 0.0
    t = max(0.0, min(1.0, t))
    if b_dot > _EPS:
        u = (t * a_dot_b - r_dot_b) / b_dot
        u_clamped = max(0.0, min(1.0, u))
        if u_clamped != u:
            u = u_clamped
            if a_dot > _EPS:
                t = max(0.0, min(1.0, (u * a_dot_b + r_dot_a) / a_dot))
    else:
        u = 0.0
    return t, u


def segment_grazes_zone_in_depth_band(
    start_pt: tuple[float, float],
    start_depth: float,
    end_pt: tuple[float, float],
    end_depth: float,
    zone: NoDiveZonePolygon,
    projection: LocalMetricProjection,
    metric_margin_m: float,
    degree_margin: float,
) -> tuple[bool, float]:
    """True when the leg passes within a clearance belt while at a band depth.

    For every polygon edge the closest point on the transit segment is located
    by its segment parameter ``t``; its interpolated depth must lie inside the
    zone's depth band for the proximity to count as a graze. A shallow leg that
    merely runs near a deeply buried cable is therefore left untouched.
    """
    vertices = zone.vertices
    n = len(vertices)
    if n < 3:
        return False, math.inf
    a_xy = projection.project(*start_pt)
    b_xy = projection.project(*end_pt)
    smallest_metric_gap = math.inf
    grazed = False
    for idx in range(n):
        e1_pt = vertices[idx]
        e2_pt = vertices[(idx + 1) % n]
        e1 = projection.project(*e1_pt)
        e2 = projection.project(*e2_pt)
        t, _u = _segment_edge_closest_params(
            a_xy, b_xy, e1, e2
        )
        depth_at_closest = start_depth + (end_depth - start_depth) * t
        if not (zone.min_depth_m <= depth_at_closest <= zone.max_depth_m):
            continue
        metric_gap = _point_to_segment_distance_2d(
            a_xy[0] + t * (b_xy[0] - a_xy[0]),
            a_xy[1] + t * (b_xy[1] - a_xy[1]),
            e1[0], e1[1], e2[0], e2[1],
        )
        smallest_metric_gap = min(smallest_metric_gap, metric_gap)
        degree_gap = _point_to_segment_distance(
            (
                start_pt[0] + t * (end_pt[0] - start_pt[0]),
                start_pt[1] + t * (end_pt[1] - start_pt[1]),
            ),
            e1_pt,
            e2_pt,
        )
        if metric_margin_m > 0.0 and metric_gap <= metric_margin_m:
            grazed = True
        if degree_margin > 0.0 and degree_gap <= degree_margin:
            grazed = True
    return grazed, smallest_metric_gap


class NoDiveZoneGuardService:
    """Enforces versioned sea-chart no-dive polygons, corridor crossings, and crush depths."""

    def __init__(
        self,
        chart_repo: ChartWalRepository,
        default_hull_depth_m: float = 4200.0,
        default_max_speed_kn: float = 6.0,
        low_accuracy_threshold_m: float = LOW_ACCURACY_THRESHOLD_M,
    ) -> None:
        self._chart_repo = chart_repo
        self._default_hull_depth_m = default_hull_depth_m
        self._default_max_speed_kn = default_max_speed_kn
        self._low_accuracy_threshold_m = float(low_accuracy_threshold_m)
        self._profiles: dict[str, HullSafetyProfile] = {}
        # Cache of (reference latitude, projected edges) per chart revision so
        # repeated frames against the same sea chart skip polygon reprojection.
        self._projection_cache: dict[str, tuple[float, list[tuple[Any, Any]]]] = {}

    def _projected_zone_geometry(
        self,
        chart_version: str,
        reference_lat: float,
        zones: Sequence[NoDiveZonePolygon],
    ) -> list[tuple[NoDiveZonePolygon, list[tuple[float, float]]]]:
        cached = self._projection_cache.get(chart_version)
        if cached is not None and cached[0] == reference_lat:
            return list(cached[1])
        projection = LocalMetricProjection(reference_lat)
        rendered = [
            (zone, [projection.project(*v) for v in zone.vertices]) for zone in zones
        ]
        self._projection_cache = {
            chart_version: (reference_lat, rendered)
        }
        return rendered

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

    def _effective_metric_clearance_m(
        self,
        zone: NoDiveZonePolygon,
        chart_uncertainty_m: float,
        low_accuracy: bool,
    ) -> float:
        """System-adjudicated margin: declared belt plus chart survey uncertainty."""
        return float(zone.clearance_m) + (chart_uncertainty_m if low_accuracy else 0.0)

    def evaluate_frame(
        self,
        frame: AssembledMissionFrame,
        *,
        bound_chart_version: str,
        prior_watermark: VehicleWatermark | None = None,
        hull_profile: HullSafetyProfile | None = None,
        anchor_present: bool | None = None,
    ) -> ZoneGuardVerdict:
        active_chart = self._chart_repo.get_active_chart()
        profile = hull_profile or self.get_hull_profile(frame.header.auv_id)
        depth_ceiling = min(active_chart.max_allowed_depth_m, profile.max_hull_depth_m)
        chart_uncertainty = float(active_chart.horizontal_uncertainty_m)
        low_accuracy = chart_uncertainty >= self._low_accuracy_threshold_m
        accuracy_policy = (
            "system_arbitrated_low_accuracy" if low_accuracy else "chart_accurate"
        )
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
                chart_horizontal_uncertainty_m=chart_uncertainty,
                chart_accuracy_policy=accuracy_policy,
            )

        # An all-zero watermark is a legitimate anchor (e.g. mission origin at
        # 0°N/0°E). Only an explicit absence of a prior position disables the
        # transit-leg check for the first waypoint.
        has_anchor = (
            anchor_present
            if anchor_present is not None
            else prior_watermark is not None
        )
        prev_pt: tuple[float, float] | None = None
        prev_depth: float | None = None
        if has_anchor and prior_watermark is not None:
            prev_pt = (prior_watermark.last_lat, prior_watermark.last_lon)
            prev_depth = prior_watermark.current_depth_m

        # One latitude-anchored projection per frame: projecting the same
        # polygon vertices once per leg was the dominant hot path. The reference
        # latitude is the chart-zone centroid (stable across frames), so the
        # projected polygon edges can be cached per chart revision.
        zone_lats = [v[0] for z in active_chart.zones for v in z.vertices]
        if zone_lats:
            reference_lat = sum(zone_lats) / len(zone_lats)
        elif frame.waypoints:
            reference_lat = sum(leg.lat for leg in frame.waypoints) / len(frame.waypoints)
        else:
            reference_lat = 0.0
        projection = LocalMetricProjection(reference_lat)
        projected_zones = self._projected_zone_geometry(
            active_chart.version_id, reference_lat, active_chart.zones
        )

        leg_adjudications: list[LegAdjudication] = []

        for leg in frame.waypoints:
            leg_codes: list[str] = []
            leg_zones: list[str] = []
            cur_pt = (leg.lat, leg.lon)

            leg_distance_m = (
                projection.horizontal_distance_m(prev_pt, cur_pt)
                if prev_pt is not None
                else 0.0
            )
            min_clearance: float | None = None
            cur_xy = projection.project(*cur_pt)
            prev_xy = projection.project(*prev_pt) if prev_pt is not None else None

            if leg.depth_m < profile.min_depth_m:
                leg_codes.append(ViolationCode.NEGATIVE_DEPTH.value)
                violations.append(
                    ZoneViolation(
                        code=ViolationCode.NEGATIVE_DEPTH,
                        leg_index=leg.leg_index,
                        zone_id="DEPTH_SURFACE",
                        detail=f"depth {leg.depth_m}m below surface floor {profile.min_depth_m}m",
                        lat=leg.lat,
                        lon=leg.lon,
                        depth_m=leg.depth_m,
                        leg_distance_m=leg_distance_m,
                    )
                )
            elif leg.depth_m > depth_ceiling:
                leg_codes.append(ViolationCode.CRUSH_DEPTH_EXCEEDED.value)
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
                        leg_distance_m=leg_distance_m,
                    )
                )

            if leg.speed_kn < 0.0 or leg.speed_kn > profile.max_speed_kn:
                leg_codes.append(ViolationCode.OVERSPEED_LIMIT.value)
                violations.append(
                    ZoneViolation(
                        code=ViolationCode.OVERSPEED_LIMIT,
                        leg_index=leg.leg_index,
                        zone_id="PROPULSION",
                        detail=f"speed {leg.speed_kn}kn outside [0.0, {profile.max_speed_kn}]kn",
                        lat=leg.lat,
                        lon=leg.lon,
                        depth_m=leg.depth_m,
                        leg_distance_m=leg_distance_m,
                    )
                )

            for zone, zone_xy in projected_zones:
                effective_clearance_m = self._effective_metric_clearance_m(
                    zone, chart_uncertainty, low_accuracy
                )
                needs_metric = (
                    effective_clearance_m > 0.0 or zone.clearance_deg > 0.0
                )
                depth_hit = zone.min_depth_m <= leg.depth_m <= zone.max_depth_m
                inside_footprint = point_in_polygon_or_clearance(
                    leg.lat, leg.lon, zone.vertices, 0.0
                )

                # --- Waypoint point-in-poly / belt check (depth gated) ---
                if depth_hit:
                    planar_hit = inside_footprint or (
                        zone.clearance_deg > 0.0
                        and point_in_polygon_or_clearance(
                            leg.lat, leg.lon, zone.vertices, zone.clearance_deg
                        )
                    )
                    clearance_here = 0.0
                    metric_hit = False
                    if needs_metric and not inside_footprint:
                        clearance_here = _point_projected_polygon_clearance_m(
                            cur_xy[0], cur_xy[1], zone_xy
                        )
                        metric_hit = clearance_here <= effective_clearance_m
                    if planar_hit or metric_hit:
                        if inside_footprint:
                            clearance_here = 0.0
                        min_clearance = (
                            clearance_here
                            if min_clearance is None
                            else min(min_clearance, clearance_here)
                        )
                        leg_codes.append(ViolationCode.NO_DIVE_ZONE_BREACH.value)
                        leg_zones.append(zone.zone_id)
                        violations.append(
                            ZoneViolation(
                                code=ViolationCode.NO_DIVE_ZONE_BREACH,
                                leg_index=leg.leg_index,
                                zone_id=zone.zone_id,
                                detail=(
                                    f"waypoint ({leg.lat}, {leg.lon}) at {leg.depth_m}m breaches "
                                    f"{zone.label} [{zone.zone_id}]; metric_gap={clearance_here:.2f}m "
                                    f"clearance={effective_clearance_m:.2f}m"
                                ),
                                lat=leg.lat,
                                lon=leg.lon,
                                depth_m=leg.depth_m,
                                leg_distance_m=leg_distance_m,
                                nearest_clearance_m=clearance_here,
                            )
                        )
                        continue

                # --- 3-D transit-leg check against the protected volume ---
                if prev_pt is None or prev_depth is None or prev_xy is None:
                    continue
                if not _depth_band_overlaps(prev_depth, leg.depth_m, zone):
                    # The leg's depth profile never reaches this cable's buried
                    # depth band (e.g. shallow cruise over a deeply buried cable).
                    continue

                footprint_cross, _contacts = segment_crosses_zone_in_depth_band(
                    prev_pt, prev_depth, cur_pt, leg.depth_m, zone
                )
                grazed = False
                metric_gap = math.inf
                if needs_metric:
                    metric_gap, closest_params = _segment_projected_polygon_gap_m(
                        prev_xy, cur_xy, zone_xy
                    )
                    min_clearance = (
                        metric_gap
                        if min_clearance is None
                        else min(min_clearance, metric_gap)
                    )
                    for edge_idx, t in enumerate(closest_params):
                        depth_at_closest = prev_depth + (leg.depth_m - prev_depth) * t
                        if not (zone.min_depth_m <= depth_at_closest <= zone.max_depth_m):
                            continue
                        if effective_clearance_m > 0.0 and metric_gap <= effective_clearance_m:
                            grazed = True
                            break
                        if zone.clearance_deg > 0.0:
                            e1_pt = zone.vertices[edge_idx]
                            e2_pt = zone.vertices[(edge_idx + 1) % len(zone.vertices)]
                            closest_pt = (
                                prev_pt[0] + t * (cur_pt[0] - prev_pt[0]),
                                prev_pt[1] + t * (cur_pt[1] - prev_pt[1]),
                            )
                            if (
                                _point_to_segment_distance(closest_pt, e1_pt, e2_pt)
                                <= zone.clearance_deg
                            ):
                                grazed = True
                                break
                if footprint_cross or grazed:
                    leg_codes.append(ViolationCode.CABLE_CORRIDOR_CROSSING.value)
                    leg_zones.append(zone.zone_id)
                    violations.append(
                        ZoneViolation(
                            code=ViolationCode.CABLE_CORRIDOR_CROSSING,
                            leg_index=leg.leg_index,
                            zone_id=zone.zone_id,
                            detail=(
                                f"3-D transit leg {prev_pt}@{prev_depth}m -> {cur_pt}@{leg.depth_m}m "
                                f"crosses/grazes {zone.label} [{zone.zone_id}]; "
                                f"footprint_cross={footprint_cross} grazed_belt={grazed} "
                                f"metric_gap={metric_gap:.2f}m clearance={effective_clearance_m:.2f}m "
                                f"policy={accuracy_policy}"
                            ),
                            lat=leg.lat,
                            lon=leg.lon,
                            depth_m=leg.depth_m,
                            leg_distance_m=leg_distance_m,
                            nearest_clearance_m=None if math.isinf(metric_gap) else metric_gap,
                        )
                    )

            # Deduplicate codes while preserving first-seen order.
            seen: set[str] = set()
            ordered_codes = tuple(c for c in leg_codes if not (c in seen or seen.add(c)))
            seen_zones: set[str] = set()
            ordered_zones = tuple(z for z in leg_zones if not (z in seen_zones or seen_zones.add(z)))

            leg_adjudications.append(
                LegAdjudication(
                    leg_index=leg.leg_index,
                    phase=leg.phase.value,
                    start_lat=prev_pt[0] if prev_pt is not None else None,
                    start_lon=prev_pt[1] if prev_pt is not None else None,
                    start_depth_m=prev_depth,
                    end_lat=leg.lat,
                    end_lon=leg.lon,
                    end_depth_m=leg.depth_m,
                    speed_kn=leg.speed_kn,
                    leg_distance_m=leg_distance_m,
                    min_clearance_m=min_clearance,
                    applied_chart_uncertainty_m=(
                        chart_uncertainty if low_accuracy else 0.0
                    ),
                    violation_codes=ordered_codes,
                    violation_zone_ids=ordered_zones,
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
            leg_adjudications=tuple(leg_adjudications),
            chart_horizontal_uncertainty_m=chart_uncertainty,
            chart_accuracy_policy=accuracy_policy,
        )
