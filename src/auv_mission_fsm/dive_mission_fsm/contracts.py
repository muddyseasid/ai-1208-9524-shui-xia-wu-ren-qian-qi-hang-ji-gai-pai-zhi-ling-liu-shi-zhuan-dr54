"""Contracts for the 4-state AUV dive mission FSM and assembled protocol frames."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class MissionPhase(str, Enum):
    """Operational dive phases enforced by the AUV trajectory protocol."""

    SURFACE = "SURFACE"
    DIVE = "DIVE"
    CRUISE = "CRUISE"
    HOVER_SAMPLE = "HOVER_SAMPLE"
    ASCENT = "ASCENT"


ALLOWED_PHASE_TRANSITIONS: dict[MissionPhase, frozenset[MissionPhase]] = {
    MissionPhase.SURFACE: frozenset((MissionPhase.DIVE, MissionPhase.CRUISE)),
    MissionPhase.DIVE: frozenset(
        (MissionPhase.DIVE, MissionPhase.CRUISE, MissionPhase.HOVER_SAMPLE, MissionPhase.ASCENT)
    ),
    MissionPhase.CRUISE: frozenset(
        (MissionPhase.DIVE, MissionPhase.CRUISE, MissionPhase.HOVER_SAMPLE, MissionPhase.ASCENT)
    ),
    MissionPhase.HOVER_SAMPLE: frozenset(
        (MissionPhase.HOVER_SAMPLE, MissionPhase.CRUISE, MissionPhase.ASCENT)
    ),
    MissionPhase.ASCENT: frozenset(
        (MissionPhase.ASCENT, MissionPhase.CRUISE, MissionPhase.SURFACE)
    ),
}


class FrameAssemblyState(str, Enum):
    """Incremental parser states inside an AUV acoustic stream."""

    WAITING_FRAME = "waiting_frame"
    READING_HEADER = "reading_header"
    READING_BODY = "reading_body"
    RESYNC_WAIT = "resync_wait"


class FsmEventKind(str, Enum):
    """Output events emitted by the dive mission state machine."""

    SONAR_DRAFT = "sonar_draft"
    FRAME_READY = "frame_ready"
    FRAME_FAULT = "frame_fault"


@dataclass(frozen=True)
class MissionFrameHeader:
    """Parsed header fields from $AUV[seq=... auv=... chart=...]."""

    seq: int
    auv_id: str
    chart_version: str
    mode_hint: MissionPhase | None
    idempotency_key: str
    expected_lock_version: int | None
    byte_start: int
    char_start: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "auv_id": self.auv_id,
            "chart_version": self.chart_version,
            "mode_hint": self.mode_hint.value if self.mode_hint else None,
            "idempotency_key": self.idempotency_key,
            "expected_lock_version": self.expected_lock_version,
            "byte_start": self.byte_start,
            "char_start": self.char_start,
        }


@dataclass(frozen=True)
class SonarTelemetrySummary:
    """Read-only acoustic sonar summary eligible for early incremental emission."""

    frame_seq: int
    auv_id: str
    chart_version: str
    ping_khz: float
    seafloor_label: str
    floor_char_start: int
    floor_char_end: int
    floor_byte_start: int
    floor_byte_end: int
    water_temp_c: float
    clarity_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_seq": self.frame_seq,
            "auv_id": self.auv_id,
            "chart_version": self.chart_version,
            "ping_khz": self.ping_khz,
            "seafloor_label": self.seafloor_label,
            "floor_char_start": self.floor_char_start,
            "floor_char_end": self.floor_char_end,
            "floor_byte_start": self.floor_byte_start,
            "floor_byte_end": self.floor_byte_end,
            "water_temp_c": self.water_temp_c,
            "clarity_score": self.clarity_score,
        }


@dataclass(frozen=True)
class ParsedWaypointLeg:
    """One executable trajectory leg parsed from a <WP ...> directive."""

    leg_index: int
    phase: MissionPhase
    lat: float
    lon: float
    depth_m: float
    heading_deg: float
    speed_kn: float
    site_name: str
    site_char_start: int
    site_char_end: int
    site_byte_start: int
    site_byte_end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "leg_index": self.leg_index,
            "phase": self.phase.value,
            "lat": self.lat,
            "lon": self.lon,
            "depth_m": self.depth_m,
            "heading_deg": self.heading_deg,
            "speed_kn": self.speed_kn,
            "site_name": self.site_name,
            "site_char_start": self.site_char_start,
            "site_char_end": self.site_char_end,
            "site_byte_start": self.site_byte_start,
            "site_byte_end": self.site_byte_end,
        }


@dataclass(frozen=True)
class AssembledMissionFrame:
    """Complete $AUV[...]$END frame buffered until policy verification."""

    header: MissionFrameHeader
    waypoints: tuple[ParsedWaypointLeg, ...]
    sonar_summaries: tuple[SonarTelemetrySummary, ...]
    metadata: dict[str, Any] = field(default_factory=dict)
    final_phase: MissionPhase = MissionPhase.DIVE
    byte_end: int = 0
    char_end: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "header": self.header.to_dict(),
            "waypoints": [wp.to_dict() for wp in self.waypoints],
            "sonar_summaries": [s.to_dict() for s in self.sonar_summaries],
            "metadata": self.metadata,
            "final_phase": self.final_phase.value,
            "byte_end": self.byte_end,
            "char_end": self.char_end,
        }


@dataclass(frozen=True)
class MissionFrameFault:
    """Structured fault emitted when a frame violates syntax, nesting, or phase rules."""

    fault_code: str
    detail: str
    auv_id: str
    chart_version: str
    frame_seq: int | None
    byte_offset: int
    char_offset: int
    raw_fragment: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "fault_code": self.fault_code,
            "detail": self.detail,
            "auv_id": self.auv_id,
            "chart_version": self.chart_version,
            "frame_seq": self.frame_seq,
            "byte_offset": self.byte_offset,
            "char_offset": self.char_offset,
            "raw_fragment": self.raw_fragment,
        }


@dataclass(frozen=True)
class FsmOutputEvent:
    """Tagged union event emitted by DiveMissionFsm."""

    kind: FsmEventKind
    sonar: SonarTelemetrySummary | None = None
    frame: AssembledMissionFrame | None = None
    fault: MissionFrameFault | None = None
