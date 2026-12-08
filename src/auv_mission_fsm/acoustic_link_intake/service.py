"""Bounded per-session acoustic stream buffers and chart-version isolation."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from auv_mission_fsm.acoustic_link_intake.contracts import (
    AcousticChunkReceipt,
    AcousticIntakeError,
    ChartBindingStaleError,
    IntakeLimits,
    SessionBackpressureError,
    SessionClosedError,
    SessionIntakeStats,
    SessionNotFoundError,
    SessionState,
)
from auv_mission_fsm.auv_chart_wal.service import ChartWalRepository


class BoundedAcousticBuffer:
    """Amortized-O(1) bytearray queue with read-head cursor and strict byte ceiling."""

    def __init__(self, max_bytes: int, compact_threshold: int = 4096) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self._max_bytes = max_bytes
        self._compact_threshold = max(256, compact_threshold)
        self._storage = bytearray()
        self._head = 0
        self._high_water = 0

    @property
    def pending_bytes(self) -> int:
        return len(self._storage) - self._head

    @property
    def capacity_bytes(self) -> int:
        return self._max_bytes

    @property
    def high_water_bytes(self) -> int:
        return self._high_water

    def append(self, session_id: str, payload: bytes | bytearray | memoryview) -> int:
        incoming = len(payload)
        pending = self.pending_bytes
        if pending + incoming > self._max_bytes:
            raise SessionBackpressureError(session_id, pending, incoming, self._max_bytes)
        if incoming == 0:
            return 0
        self._storage.extend(payload)
        new_pending = self.pending_bytes
        if new_pending > self._high_water:
            self._high_water = new_pending
        return incoming

    def drain(self, max_bytes: int | None = None) -> bytes:
        pending = self.pending_bytes
        if pending <= 0:
            return b""
        take = pending if max_bytes is None else min(pending, max(0, max_bytes))
        if take == 0:
            return b""
        start = self._head
        end = start + take
        out = bytes(self._storage[start:end])
        self._head = end
        self._maybe_compact()
        return out

    def discard_all(self) -> int:
        dropped = self.pending_bytes
        self._storage.clear()
        self._head = 0
        return dropped

    def _maybe_compact(self) -> None:
        if self._head == len(self._storage):
            self._storage.clear()
            self._head = 0
            return
        if self._head >= self._compact_threshold and self._head * 2 >= len(self._storage):
            del self._storage[: self._head]
            self._head = 0


@dataclass
class _SessionSlot:
    session_id: str
    auv_id: str
    bound_chart_version: str
    buffer: BoundedAcousticBuffer
    state: SessionState = SessionState.OPEN
    total_received_bytes: int = 0
    total_drained_bytes: int = 0
    chunk_count: int = 0
    backpressure_rejects: int = 0
    stale_reason: str = ""
    metadata: dict[str, str] = field(default_factory=dict)


class AcousticLinkIntakeService:
    """Isolates concurrent AUV acoustic streams and binds each session to a chart version."""

    def __init__(
        self,
        chart_repo: ChartWalRepository,
        limits: IntakeLimits | None = None,
    ) -> None:
        self._chart_repo = chart_repo
        self._limits = limits or IntakeLimits()
        self._lock = threading.RLock()
        self._sessions: dict[str, _SessionSlot] = {}

    @property
    def limits(self) -> IntakeLimits:
        return self._limits

    def open_session(
        self,
        session_id: str,
        auv_id: str,
        *,
        chart_version: str | None = None,
        max_buffer_bytes: int | None = None,
    ) -> SessionIntakeStats:
        clean_sid = session_id.strip()
        clean_auv = auv_id.strip()
        if not clean_sid or not clean_auv:
            raise ValueError("session_id and auv_id must be non-empty")
        with self._lock:
            if clean_sid in self._sessions:
                raise AcousticIntakeError(f"session already exists: {clean_sid}")
            open_count = sum(1 for s in self._sessions.values() if s.state is not SessionState.CLOSED)
            if open_count >= self._limits.max_active_sessions:
                raise AcousticIntakeError(
                    f"active session ceiling reached ({self._limits.max_active_sessions})"
                )
            if chart_version is not None:
                chart = self._chart_repo.get_chart(chart_version)
            else:
                chart = self._chart_repo.get_active_chart()
            cap = max_buffer_bytes or self._limits.max_buffer_bytes
            slot = _SessionSlot(
                session_id=clean_sid,
                auv_id=clean_auv,
                bound_chart_version=chart.version_id,
                buffer=BoundedAcousticBuffer(cap, self._limits.compact_threshold_bytes),
            )
            self._sessions[clean_sid] = slot
            return self._slot_stats(slot)

    def ingest_acoustic_burst(
        self,
        session_id: str,
        payload: bytes | bytearray | memoryview,
    ) -> AcousticChunkReceipt:
        with self._lock:
            slot = self._require_slot(session_id)
            if slot.state is SessionState.CLOSED:
                raise SessionClosedError(f"session {session_id} is closed")
            active_ver = self._chart_repo.get_active_chart().version_id
            if slot.state is SessionState.CHART_STALE or slot.bound_chart_version != active_ver:
                slot.state = SessionState.CHART_STALE
                slot.stale_reason = f"bound {slot.bound_chart_version} != active {active_ver}"
                raise ChartBindingStaleError(session_id, slot.bound_chart_version, active_ver)

            if len(payload) > self._limits.max_single_chunk_bytes:
                slot.backpressure_rejects += 1
                raise SessionBackpressureError(
                    session_id,
                    slot.buffer.pending_bytes,
                    len(payload),
                    self._limits.max_single_chunk_bytes,
                )

            try:
                accepted = slot.buffer.append(session_id, payload)
            except SessionBackpressureError:
                slot.backpressure_rejects += 1
                raise

            slot.total_received_bytes += accepted
            slot.chunk_count += 1
            return AcousticChunkReceipt(
                session_id=slot.session_id,
                auv_id=slot.auv_id,
                bound_chart_version=slot.bound_chart_version,
                accepted_bytes=accepted,
                buffered_bytes=slot.buffer.pending_bytes,
                total_received_bytes=slot.total_received_bytes,
                chunk_index=slot.chunk_count,
            )

    def drain_session_bytes(self, session_id: str, max_bytes: int | None = None) -> bytes:
        with self._lock:
            slot = self._require_slot(session_id)
            data = slot.buffer.drain(max_bytes=max_bytes)
            slot.total_drained_bytes += len(data)
            return data

    def invalidate_superseded_sessions(self, active_chart_version: str) -> list[tuple[str, int]]:
        """Mark sessions bound to older charts stale and purge their buffered residual bytes."""
        invalidated: list[tuple[str, int]] = []
        with self._lock:
            for slot in self._sessions.values():
                if slot.state is SessionState.CLOSED:
                    continue
                if slot.bound_chart_version != active_chart_version:
                    dropped = slot.buffer.discard_all()
                    slot.state = SessionState.CHART_STALE
                    slot.stale_reason = (
                        f"chart switched to {active_chart_version}, bound was {slot.bound_chart_version}"
                    )
                    invalidated.append((slot.session_id, dropped))
        return invalidated

    def rebind_session_chart(self, session_id: str) -> SessionIntakeStats:
        """Rebind a stale session to the active chart after dropping residual partial bytes."""
        with self._lock:
            slot = self._require_slot(session_id)
            if slot.state is SessionState.CLOSED:
                raise SessionClosedError(f"cannot rebind closed session {session_id}")
            active_ver = self._chart_repo.get_active_chart().version_id
            slot.buffer.discard_all()
            slot.bound_chart_version = active_ver
            slot.state = SessionState.OPEN
            slot.stale_reason = ""
            return self._slot_stats(slot)

    def close_session(self, session_id: str) -> SessionIntakeStats:
        with self._lock:
            slot = self._require_slot(session_id)
            slot.state = SessionState.CLOSED
            return self._slot_stats(slot)

    def get_session_stats(self, session_id: str) -> SessionIntakeStats:
        with self._lock:
            return self._slot_stats(self._require_slot(session_id))

    def list_sessions(self) -> list[SessionIntakeStats]:
        with self._lock:
            return [self._slot_stats(slot) for slot in self._sessions.values()]

    def _require_slot(self, session_id: str) -> _SessionSlot:
        slot = self._sessions.get(session_id)
        if slot is None:
            raise SessionNotFoundError(f"unknown acoustic session: {session_id}")
        return slot

    def _slot_stats(self, slot: _SessionSlot) -> SessionIntakeStats:
        return SessionIntakeStats(
            session_id=slot.session_id,
            auv_id=slot.auv_id,
            bound_chart_version=slot.bound_chart_version,
            state=slot.state,
            buffered_bytes=slot.buffer.pending_bytes,
            high_water_bytes=slot.buffer.high_water_bytes,
            total_received_bytes=slot.total_received_bytes,
            total_drained_bytes=slot.total_drained_bytes,
            chunk_count=slot.chunk_count,
            backpressure_rejects=slot.backpressure_rejects,
        )
