"""Contracts for submarine cable no-dive polygon checks and hull depth limits."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class ViolationCode(str, Enum):
    """Safety rejection codes issued by the sea-chart polygon and pressure guard."""

    STALE_CHART_VERSION = "STALE_CHART_VERSION"
    NO_DIVE_ZONE_BREACH = "NO_DIVE_ZONE_BREACH"
    CABLE_CORRIDOR_CROSSING = "CABLE_CORRIDOR_CROSSING"
    CRUSH_DEPTH_EXCEEDED = "CRUSH_DEPTH_EXCEEDED"
    NEGATIVE_DEPTH = "NEGATIVE_DEPTH"
    OVERSPEED_LIMIT = "OVERSPEED_LIMIT"


@dataclass(frozen=True)
class HullSafetyProfile:
    """Pressure hull and propulsion operating limits for an AUV class."""

    auv_id: str
    max_hull_depth_m: float = 4200.0
    max_speed_kn: float = 6.0
    min_depth_m: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "auv_id": self.auv_id,
            "max_hull_depth_m": self.max_hull_depth_m,
            "max_speed_kn": self.max_speed_kn,
            "min_depth_m": self.min_depth_m,
        }


@dataclass(frozen=True)
class ZoneViolation:
    """Detailed explanation for a blocked waypoint leg or stale sea chart."""

    code: ViolationCode
    leg_index: int
    zone_id: str
    detail: str
    lat: float
    lon: float
    depth_m: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "leg_index": self.leg_index,
            "zone_id": self.zone_id,
            "detail": self.detail,
            "lat": self.lat,
            "lon": self.lon,
            "depth_m": self.depth_m,
        }


@dataclass(frozen=True)
class ZoneGuardVerdict:
    """Aggregate safety verdict returned for an assembled AUV mission frame."""

    approved: bool
    chart_version: str
    chart_checksum: str
    checked_legs: int
    effective_depth_ceiling_m: float
    violations: tuple[ZoneViolation, ...]

    @property
    def primary_violation(self) -> ZoneViolation | None:
        return self.violations[0] if self.violations else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "chart_version": self.chart_version,
            "chart_checksum": self.chart_checksum,
            "checked_legs": self.checked_legs,
            "effective_depth_ceiling_m": self.effective_depth_ceiling_m,
            "violations": [v.to_dict() for v in self.violations],
        }
