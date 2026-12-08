"""Public exports for submarine no-dive polygon blocking and crush-depth guard."""

from auv_mission_fsm.no_dive_zone_guard.contracts import (
    HullSafetyProfile,
    ViolationCode,
    ZoneGuardVerdict,
    ZoneViolation,
)
from auv_mission_fsm.no_dive_zone_guard.service import (
    NoDiveZoneGuardService,
    point_in_polygon_or_clearance,
    segment_breaches_polygon,
)

__all__ = [
    "HullSafetyProfile",
    "NoDiveZoneGuardService",
    "ViolationCode",
    "ZoneGuardVerdict",
    "ZoneViolation",
    "point_in_polygon_or_clearance",
    "segment_breaches_polygon",
]
