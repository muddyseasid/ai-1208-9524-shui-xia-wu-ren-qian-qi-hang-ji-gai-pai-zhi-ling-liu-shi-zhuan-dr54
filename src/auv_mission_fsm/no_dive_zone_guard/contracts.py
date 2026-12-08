"""Contracts for submarine cable no-dive polygon checks and hull depth limits."""

from __future__ import annotations

from dataclasses import dataclass, field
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
    leg_distance_m: float | None = None
    nearest_clearance_m: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "leg_index": self.leg_index,
            "zone_id": self.zone_id,
            "detail": self.detail,
            "lat": self.lat,
            "lon": self.lon,
            "depth_m": self.depth_m,
            "leg_distance_m": self.leg_distance_m,
            "nearest_clearance_m": self.nearest_clearance_m,
        }


@dataclass(frozen=True)
class LegAdjudication:
    """Per-leg geometric and hull-safety adjudication embedded in the frame receipt.

    A leg is approved only when it carries no violation codes. The record keeps
    enough geometric evidence (leg length, min observed metric clearance, the
    chart-accuracy buffer the system applied) for an acoustic-link receipt to be
    reconciled against the persisted commit/quarantine result.
    """

    leg_index: int
    phase: str
    start_lat: float | None
    start_lon: float | None
    start_depth_m: float | None
    end_lat: float
    end_lon: float
    end_depth_m: float
    speed_kn: float
    leg_distance_m: float
    min_clearance_m: float | None
    applied_chart_uncertainty_m: float
    violation_codes: tuple[str, ...] = field(default_factory=tuple)
    violation_zone_ids: tuple[str, ...] = field(default_factory=tuple)

    @property
    def approved(self) -> bool:
        return not self.violation_codes

    def render_dict(self) -> dict[str, Any]:
        """Build the canonical serialised leg view (invoked once per leg)."""
        return {
            "leg_index": self.leg_index,
            "approved": self.approved,
            "phase": self.phase,
            # Flat coordinate fields avoid three nested dict allocations per leg.
            "start_lat": self.start_lat,
            "start_lon": self.start_lon,
            "start_depth_m": self.start_depth_m,
            "end_lat": self.end_lat,
            "end_lon": self.end_lon,
            "end_depth_m": self.end_depth_m,
            "speed_kn": self.speed_kn,
            "leg_distance_m": round(self.leg_distance_m, 4),
            "min_clearance_m": None
            if self.min_clearance_m is None
            else round(self.min_clearance_m, 4),
            "applied_chart_uncertainty_m": round(self.applied_chart_uncertainty_m, 4),
            "violation_codes": list(self.violation_codes),
            "violation_zone_ids": list(self.violation_zone_ids),
        }

    def to_dict(self) -> dict[str, Any]:
        return self.render_dict()


@dataclass(frozen=True)
class ZoneGuardVerdict:
    """Aggregate safety verdict returned for an assembled AUV mission frame."""

    approved: bool
    chart_version: str
    chart_checksum: str
    checked_legs: int
    effective_depth_ceiling_m: float
    violations: tuple[ZoneViolation, ...]
    leg_adjudications: tuple[LegAdjudication, ...] = field(default_factory=tuple)
    chart_horizontal_uncertainty_m: float = 0.0
    chart_accuracy_policy: str = "chart_accurate"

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
            "chart_horizontal_uncertainty_m": self.chart_horizontal_uncertainty_m,
            "chart_accuracy_policy": self.chart_accuracy_policy,
            "violations": [v.to_dict() for v in self.violations],
            "leg_adjudications": [leg.to_dict() for leg in self.leg_adjudications],
        }
