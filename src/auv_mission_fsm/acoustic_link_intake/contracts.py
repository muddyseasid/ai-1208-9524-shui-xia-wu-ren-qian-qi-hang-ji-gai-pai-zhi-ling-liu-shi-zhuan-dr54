"""Contracts and typed errors for bounded acoustic stream session intake."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class SessionState(str, Enum):
    """Lifecycle states of an isolated AUV acoustic stream session."""

    OPEN = "open"
    CHART_STALE = "chart_stale"
    CLOSED = "closed"


class AcousticIntakeError(Exception):
    """Base error raised by acoustic link intake operations."""


class SessionNotFoundError(AcousticIntakeError):
    """Raised when an operation references an unknown session identifier."""


class SessionClosedError(AcousticIntakeError):
    """Raised when bytes are pushed into an already closed session."""


class SessionBackpressureError(AcousticIntakeError):
    """Raised when an incoming burst exceeds a session's bounded buffer quota."""

    def __init__(self, session_id: str, pending_bytes: int, incoming_bytes: int, limit_bytes: int) -> None:
        self.session_id = session_id
        self.pending_bytes = pending_bytes
        self.incoming_bytes = incoming_bytes
        self.limit_bytes = limit_bytes
        super().__init__(
            f"session {session_id} buffer backpressure: pending={pending_bytes} + "
            f"incoming={incoming_bytes} > limit={limit_bytes}"
        )


class ChartBindingStaleError(AcousticIntakeError):
    """Raised when a session attempts intake while bound to a superseded chart version."""

    def __init__(self, session_id: str, bound_version: str, active_version: str) -> None:
        self.session_id = session_id
        self.bound_version = bound_version
        self.active_version = active_version
        super().__init__(
            f"session {session_id} bound to stale chart {bound_version} (active={active_version})"
        )


@dataclass(frozen=True)
class IntakeLimits:
    """Bounded buffering and concurrency quotas for acoustic link intake."""

    max_buffer_bytes: int = 65536
    max_active_sessions: int = 64
    compact_threshold_bytes: int = 4096
    max_single_chunk_bytes: int = 32768


@dataclass(frozen=True)
class AcousticChunkReceipt:
    """Acknowledgement produced when an acoustic burst is accepted into a session."""

    session_id: str
    auv_id: str
    bound_chart_version: str
    accepted_bytes: int
    buffered_bytes: int
    total_received_bytes: int
    chunk_index: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "auv_id": self.auv_id,
            "bound_chart_version": self.bound_chart_version,
            "accepted_bytes": self.accepted_bytes,
            "buffered_bytes": self.buffered_bytes,
            "total_received_bytes": self.total_received_bytes,
            "chunk_index": self.chunk_index,
        }


@dataclass(frozen=True)
class SessionIntakeStats:
    """Snapshot of an isolated AUV acoustic stream session."""

    session_id: str
    auv_id: str
    bound_chart_version: str
    state: SessionState
    buffered_bytes: int
    high_water_bytes: int
    total_received_bytes: int
    total_drained_bytes: int
    chunk_count: int
    backpressure_rejects: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "auv_id": self.auv_id,
            "bound_chart_version": self.bound_chart_version,
            "state": self.state.value,
            "buffered_bytes": self.buffered_bytes,
            "high_water_bytes": self.high_water_bytes,
            "total_received_bytes": self.total_received_bytes,
            "total_drained_bytes": self.total_drained_bytes,
            "chunk_count": self.chunk_count,
            "backpressure_rejects": self.backpressure_rejects,
        }
