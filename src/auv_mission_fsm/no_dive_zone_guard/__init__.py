"""Public exports for submarine no-dive polygon blocking and crush-depth guard."""

from auv_mission_fsm.no_dive_zone_guard.contracts import (
    HullSafetyProfile,
    LegAdjudication,
    ViolationCode,
    ZoneGuardVerdict,
    ZoneViolation,
)
from auv_mission_fsm.no_dive_zone_guard.service import (
    LocalMetricProjection,
    NoDiveZoneGuardService,
    point_in_polygon_or_clearance,
    point_polygon_metric_clearance_m,
    segment_breaches_polygon,
    segment_crosses_zone_in_depth_band,
    segment_grazes_zone_in_depth_band,
    segment_polygon_metric_clearance_m,
)

__all__ = [
    "HullSafetyProfile",
    "LegAdjudication",
    "LocalMetricProjection",
    "NoDiveZoneGuardService",
    "ViolationCode",
    "ZoneGuardVerdict",
    "ZoneViolation",
    "point_in_polygon_or_clearance",
    "point_polygon_metric_clearance_m",
    "segment_breaches_polygon",
    "segment_crosses_zone_in_depth_band",
    "segment_grazes_zone_in_depth_band",
    "segment_polygon_metric_clearance_m",
]
