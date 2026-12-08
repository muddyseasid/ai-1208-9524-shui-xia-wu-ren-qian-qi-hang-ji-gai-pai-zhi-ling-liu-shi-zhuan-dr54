"""Data contracts and typed errors for sea-chart WAL storage."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class ChartWalError(Exception):
    """Base error raised by the sea-chart WAL store."""


class ChartNotFoundError(ChartWalError):
    """Raised when a requested sea-chart version does not exist."""


class StaleChartVersionError(ChartWalError):
    """Raised when a mission commit references an inactive chart version."""

    def __init__(self, expected_version: str, active_version: str) -> None:
        self.expected_version = expected_version
        self.active_version = active_version
        super().__init__(
            f"chart version mismatch: frame bound to {expected_version}, active is {active_version}"
        )


class OptimisticLockConflictError(ChartWalError):
    """Raised when a stale vehicle watermark version attempts to overwrite newer state."""

    def __init__(self, auv_id: str, expected_lock: int, current_lock: int) -> None:
        self.auv_id = auv_id
        self.expected_lock = expected_lock
        self.current_lock = current_lock
        super().__init__(
            f"watermark lock conflict for {auv_id}: expected v{expected_lock}, current v{current_lock}"
        )


@dataclass(frozen=True)
class NoDiveZonePolygon:
    """Submarine cable corridor or benthic protected no-dive polygon.

    Clearance can be declared in metres (``clearance_m``, latitude-aware metric
    projection) and/or in raw degrees (``clearance_deg``). The guard rejects a
    trajectory whenever either margin is violated.
    """

    zone_id: str
    label: str
    vertices: tuple[tuple[float, float], ...]
    min_depth_m: float = 0.0
    max_depth_m: float = 11000.0
    clearance_deg: float = 0.0
    clearance_m: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "label": self.label,
            "vertices": [[lat, lon] for lat, lon in self.vertices],
            "min_depth_m": self.min_depth_m,
            "max_depth_m": self.max_depth_m,
            "clearance_deg": self.clearance_deg,
            "clearance_m": self.clearance_m,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> NoDiveZonePolygon:
        raw_vertices = payload.get("vertices") or ()
        verts = tuple((float(pt[0]), float(pt[1])) for pt in raw_vertices)
        if len(verts) < 3:
            raise ValueError(f"zone {payload.get('zone_id')} requires at least 3 vertices")
        return cls(
            zone_id=str(payload["zone_id"]),
            label=str(payload.get("label", payload["zone_id"])),
            vertices=verts,
            min_depth_m=float(payload.get("min_depth_m", 0.0)),
            max_depth_m=float(payload.get("max_depth_m", 11000.0)),
            clearance_deg=float(payload.get("clearance_deg", 0.0)),
            clearance_m=float(payload.get("clearance_m", 0.0)),
        )


@dataclass(frozen=True)
class SeaChartRevision:
    """Versioned bathymetric chart carrying no-dive polygons and pressure ceiling.

    ``horizontal_uncertainty_m`` states the chart's surveyed horizontal
    accuracy. When the chart precision is too low relative to a protection
    belt, the guard system-arbitrates by inflating every zone's metric
    clearance with this uncertainty so a near-belt leg cannot clip a cable.
    """

    version_id: str
    description: str
    max_allowed_depth_m: float
    zones: tuple[NoDiveZonePolygon, ...]
    is_active: bool
    created_at: str
    checksum: str
    horizontal_uncertainty_m: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "description": self.description,
            "max_allowed_depth_m": self.max_allowed_depth_m,
            "zones": [zone.to_dict() for zone in self.zones],
            "is_active": self.is_active,
            "created_at": self.created_at,
            "checksum": self.checksum,
            "horizontal_uncertainty_m": self.horizontal_uncertainty_m,
        }


@dataclass(frozen=True)
class VehicleWatermark:
    """Persisted mission depth watermark and optimistic lock version for an AUV."""

    auv_id: str
    chart_version: str
    current_phase: str
    current_depth_m: float
    last_lat: float
    last_lon: float
    last_seq: int
    lock_version: int
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "auv_id": self.auv_id,
            "chart_version": self.chart_version,
            "current_phase": self.current_phase,
            "current_depth_m": self.current_depth_m,
            "last_lat": self.last_lat,
            "last_lon": self.last_lon,
            "last_seq": self.last_seq,
            "lock_version": self.lock_version,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class CommittedWaypointRecord:
    """Persisted executable waypoint leg after full safety verification."""

    idempotency_key: str
    auv_id: str
    session_id: str
    chart_version: str
    frame_seq: int
    leg_index: int
    phase: str
    lat: float
    lon: float
    depth_m: float
    heading_deg: float
    speed_kn: float
    site_name: str
    site_char_start: int
    site_char_end: int
    metadata: dict[str, Any] = field(default_factory=dict)
    committed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "idempotency_key": self.idempotency_key,
            "auv_id": self.auv_id,
            "session_id": self.session_id,
            "chart_version": self.chart_version,
            "frame_seq": self.frame_seq,
            "leg_index": self.leg_index,
            "phase": self.phase,
            "lat": self.lat,
            "lon": self.lon,
            "depth_m": self.depth_m,
            "heading_deg": self.heading_deg,
            "speed_kn": self.speed_kn,
            "site_name": self.site_name,
            "site_char_start": self.site_char_start,
            "site_char_end": self.site_char_end,
            "metadata": self.metadata,
            "committed_at": self.committed_at,
        }


@dataclass(frozen=True)
class QuarantineLogEntry:
    """Persisted audit record for a quarantined acoustic frame or violation."""

    event_id: int
    session_id: str
    auv_id: str
    chart_version: str
    fault_code: str
    detail: str
    raw_fragment: str
    byte_offset: int
    char_offset: int
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "session_id": self.session_id,
            "auv_id": self.auv_id,
            "chart_version": self.chart_version,
            "fault_code": self.fault_code,
            "detail": self.detail,
            "raw_fragment": self.raw_fragment,
            "byte_offset": self.byte_offset,
            "char_offset": self.char_offset,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class SessionCheckpointRecord:
    """Persisted checkpoint metrics for an acoustic stream session."""

    session_id: str
    auv_id: str
    bound_chart_version: str
    bytes_consumed: int
    chars_consumed: int
    frames_committed: int
    frames_quarantined: int
    sonar_emitted: int
    status: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "auv_id": self.auv_id,
            "bound_chart_version": self.bound_chart_version,
            "bytes_consumed": self.bytes_consumed,
            "chars_consumed": self.chars_consumed,
            "frames_committed": self.frames_committed,
            "frames_quarantined": self.frames_quarantined,
            "sonar_emitted": self.sonar_emitted,
            "status": self.status,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class CommitOutcome:
    """Result of an atomic waypoint batch commit transaction."""

    status: str
    idempotency_key: str
    auv_id: str
    chart_version: str
    new_lock_version: int
    waypoint_count: int
    watermark: VehicleWatermark

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "idempotency_key": self.idempotency_key,
            "auv_id": self.auv_id,
            "chart_version": self.chart_version,
            "new_lock_version": self.new_lock_version,
            "waypoint_count": self.waypoint_count,
            "watermark": self.watermark.to_dict(),
        }
