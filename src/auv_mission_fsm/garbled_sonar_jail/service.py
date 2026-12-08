"""Quarantine registry and byte-invariant $AUV[ resynchronization DFA scanner."""

from __future__ import annotations

from collections import deque
import threading
from typing import Iterable

from auv_mission_fsm.auv_chart_wal.contracts import QuarantineLogEntry
from auv_mission_fsm.auv_chart_wal.service import ChartWalRepository
from auv_mission_fsm.dive_mission_fsm.contracts import MissionFrameFault
from auv_mission_fsm.garbled_sonar_jail.contracts import (
    FaultCategory,
    QuarantinedFrameTicket,
    ResyncMarkerHit,
    ResyncScanSummary,
)

_SYNC_MARKER = b"$AUV["


def classify_fault_code(fault_code: str) -> FaultCategory:
    """Map low-level parser/guard fault codes into operational fault categories."""
    upper = fault_code.upper()
    if "TRUNCATED" in upper or "EOF" in upper or "UNCLOSED" in upper:
        return FaultCategory.TRUNCATION
    if "PHASE" in upper or "LOOP" in upper:
        return FaultCategory.PHASE_ILLEGAL
    if "ZONE" in upper or "CORRIDOR" in upper:
        return FaultCategory.ZONE_BREACH
    if "DEPTH" in upper or "SPEED" in upper:
        return FaultCategory.DEPTH_LIMIT
    if "CHART" in upper or "VERSION" in upper or "STALE" in upper:
        return FaultCategory.VERSION_STALE
    if "LOCK" in upper:
        return FaultCategory.LOCK_CONFLICT
    return FaultCategory.SYNTAX_GARBLE


class AcousticResyncScanner:
    """Chunk-boundary-invariant DFA scanning raw byte streams for $AUV[ markers."""

    def __init__(self, preview_limit: int = 48) -> None:
        self._preview_limit = max(8, preview_limit)
        self._match_len = 0
        self._total_bytes = 0
        self._garble_since_sync = 0
        self._preview = bytearray()

    def reset(self) -> None:
        self._match_len = 0
        self._total_bytes = 0
        self._garble_since_sync = 0
        self._preview.clear()

    def feed_bytes(self, chunk: bytes | bytearray | memoryview) -> list[ResyncMarkerHit]:
        hits: list[ResyncMarkerHit] = []
        raw = bytes(chunk)
        for idx, bval in enumerate(raw):
            abs_pos = self._total_bytes + idx
            self._step_byte(bval, abs_pos, hits)
        self._total_bytes += len(raw)
        return hits

    def finish(self) -> ResyncScanSummary:
        trailing = self._garble_since_sync + self._match_len
        return ResyncScanSummary(
            total_bytes_scanned=self._total_bytes,
            markers_found=(),
            trailing_discarded_bytes=trailing,
        )

    def _record_garble_byte(self, bval: int) -> None:
        self._garble_since_sync += 1
        if len(self._preview) < self._preview_limit:
            self._preview.append(bval)

    def _step_byte(self, bval: int, abs_pos: int, hits: list[ResyncMarkerHit]) -> None:
        if bval == _SYNC_MARKER[self._match_len]:
            self._match_len += 1
            if self._match_len == len(_SYNC_MARKER):
                marker_start = abs_pos - len(_SYNC_MARKER) + 1
                preview_text = self._preview.decode("utf-8", errors="replace")
                hits.append(
                    ResyncMarkerHit(
                        marker_byte_offset=marker_start,
                        skipped_garble_bytes=self._garble_since_sync,
                        discarded_preview=preview_text,
                    )
                )
                self._match_len = 0
                self._garble_since_sync = 0
                self._preview.clear()
            return

        if self._match_len > 0:
            for prev_byte in _SYNC_MARKER[: self._match_len]:
                self._record_garble_byte(prev_byte)
            self._match_len = 0
            if bval == _SYNC_MARKER[0]:
                self._match_len = 1
                return
        self._record_garble_byte(bval)


class GarbledSonarJailService:
    """Isolates malformed/unsafe acoustic frames in WAL and tracks resync telemetry."""

    def __init__(self, chart_repo: ChartWalRepository, recent_cap: int = 256) -> None:
        self._chart_repo = chart_repo
        self._recent_cap = max(16, recent_cap)
        self._lock = threading.RLock()
        self._recent: deque[QuarantinedFrameTicket] = deque(maxlen=self._recent_cap)
        self._counts: dict[str, int] = {}

    def quarantine_fsm_fault(
        self,
        session_id: str,
        fault: MissionFrameFault,
    ) -> QuarantinedFrameTicket:
        return self.quarantine_policy_rejection(
            session_id=session_id,
            auv_id=fault.auv_id,
            chart_version=fault.chart_version,
            fault_code=fault.fault_code,
            detail=fault.detail,
            raw_fragment=fault.raw_fragment,
            byte_offset=fault.byte_offset,
            char_offset=fault.char_offset,
            resync_required=True,
        )

    def quarantine_policy_rejection(
        self,
        *,
        session_id: str,
        auv_id: str,
        chart_version: str,
        fault_code: str,
        detail: str,
        raw_fragment: str,
        byte_offset: int,
        char_offset: int,
        resync_required: bool = False,
    ) -> QuarantinedFrameTicket:
        entry = self._chart_repo.record_quarantine(
            session_id=session_id,
            auv_id=auv_id,
            chart_version=chart_version,
            fault_code=fault_code,
            detail=detail,
            raw_fragment=raw_fragment,
            byte_offset=byte_offset,
            char_offset=char_offset,
        )
        ticket = QuarantinedFrameTicket(
            event_id=entry.event_id,
            session_id=entry.session_id,
            auv_id=entry.auv_id,
            chart_version=entry.chart_version,
            category=classify_fault_code(fault_code),
            fault_code=entry.fault_code,
            detail=entry.detail,
            raw_fragment=entry.raw_fragment,
            byte_offset=entry.byte_offset,
            char_offset=entry.char_offset,
            resync_required=resync_required,
        )
        with self._lock:
            self._recent.append(ticket)
            self._counts[fault_code] = self._counts.get(fault_code, 0) + 1
        return ticket

    def quarantine_stale_version_residual(
        self,
        *,
        session_id: str,
        auv_id: str,
        old_chart_version: str,
        active_chart_version: str,
        dropped_bytes: int,
        frame_seq: int | None = None,
    ) -> QuarantinedFrameTicket:
        seq_note = f"seq={frame_seq}" if frame_seq is not None else "in-flight buffer"
        return self.quarantine_policy_rejection(
            session_id=session_id,
            auv_id=auv_id,
            chart_version=old_chart_version,
            fault_code="STALE_CHART_VERSION",
            detail=(
                f"isolated residual {seq_note} ({dropped_bytes}B) bound to {old_chart_version} "
                f"after chart switched to {active_chart_version}"
            ),
            raw_fragment=f"superseded:{old_chart_version}->{active_chart_version}:{dropped_bytes}B",
            byte_offset=0,
            char_offset=0,
            resync_required=True,
        )

    def scan_resync_boundaries(self, chunks: Iterable[bytes]) -> ResyncScanSummary:
        scanner = AcousticResyncScanner()
        all_hits: list[ResyncMarkerHit] = []
        for chunk in chunks:
            all_hits.extend(scanner.feed_bytes(chunk))
        tail = scanner.finish()
        return ResyncScanSummary(
            total_bytes_scanned=tail.total_bytes_scanned,
            markers_found=tuple(all_hits),
            trailing_discarded_bytes=tail.trailing_discarded_bytes,
        )

    def recent_tickets(self, limit: int = 50) -> list[QuarantinedFrameTicket]:
        with self._lock:
            items = list(self._recent)
        return items[-limit:]

    def list_persisted_quarantine(
        self, session_id: str | None = None, limit: int = 200
    ) -> list[QuarantineLogEntry]:
        return self._chart_repo.list_quarantine_events(session_id=session_id, limit=limit)

    def fault_counts_by_code(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)
