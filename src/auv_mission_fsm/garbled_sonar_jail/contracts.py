"""Contracts for acoustic fault quarantine and $AUV[ frame marker resynchronization."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class FaultCategory(str, Enum):
    """Normalized root-cause buckets for quarantined acoustic frames."""

    TRUNCATION = "truncation"
    SYNTAX_GARBLE = "syntax_garble"
    PHASE_ILLEGAL = "phase_illegal"
    ZONE_BREACH = "zone_breach"
    DEPTH_LIMIT = "depth_limit"
    VERSION_STALE = "version_stale"
    LOCK_CONFLICT = "lock_conflict"


@dataclass(frozen=True)
class QuarantinedFrameTicket:
    """Quarantine audit ticket emitted without halting subsequent frames."""

    event_id: int
    session_id: str
    auv_id: str
    chart_version: str
    category: FaultCategory
    fault_code: str
    detail: str
    raw_fragment: str
    byte_offset: int
    char_offset: int
    resync_required: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "session_id": self.session_id,
            "auv_id": self.auv_id,
            "chart_version": self.chart_version,
            "category": self.category.value,
            "fault_code": self.fault_code,
            "detail": self.detail,
            "raw_fragment": self.raw_fragment,
            "byte_offset": self.byte_offset,
            "char_offset": self.char_offset,
            "resync_required": self.resync_required,
        }


@dataclass(frozen=True)
class ResyncMarkerHit:
    """Byte offset where a $AUV[ synchronization marker was recovered."""

    marker_byte_offset: int
    skipped_garble_bytes: int
    discarded_preview: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "marker_byte_offset": self.marker_byte_offset,
            "skipped_garble_bytes": self.skipped_garble_bytes,
            "discarded_preview": self.discarded_preview,
        }


@dataclass(frozen=True)
class ResyncScanSummary:
    """Summary returned after scanning raw chunks for $AUV[ synchronization boundaries."""

    total_bytes_scanned: int
    markers_found: tuple[ResyncMarkerHit, ...]
    trailing_discarded_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_bytes_scanned": self.total_bytes_scanned,
            "markers_found": [m.to_dict() for m in self.markers_found],
            "trailing_discarded_bytes": self.trailing_discarded_bytes,
        }
