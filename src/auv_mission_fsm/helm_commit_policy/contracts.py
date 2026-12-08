"""Contracts for incremental sonar early-emit vs buffered waypoint commit arbitration."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from auv_mission_fsm.auv_chart_wal.contracts import CommitOutcome
from auv_mission_fsm.dive_mission_fsm.contracts import SonarTelemetrySummary
from auv_mission_fsm.garbled_sonar_jail.contracts import QuarantinedFrameTicket
from auv_mission_fsm.no_dive_zone_guard.contracts import ZoneGuardVerdict


class DecisionAction(str, Enum):
    """Arbitration outcomes emitted by the helm commit policy."""

    EARLY_EMIT_SONAR = "early_emit_sonar"
    DROP_STALE_SONAR = "drop_stale_sonar"
    COMMITTED_WAYPOINTS = "committed_waypoints"
    IDEMPOTENT_REPLAY = "idempotent_replay"
    TELEMETRY_ONLY_ACK = "telemetry_only_ack"
    QUARANTINED = "quarantined"


@dataclass(frozen=True)
class HelmArbitrationPolicyConfig:
    """Runtime policy switches controlling early sonar output and strict locking."""

    allow_early_sonar_emit: bool = True
    require_chart_version_match: bool = True
    enforce_explicit_lock_check: bool = True


@dataclass(frozen=True)
class HelmDecision:
    """Immutable arbitration result for either an incremental sonar draft or complete frame."""

    action: DecisionAction
    session_id: str
    auv_id: str
    chart_version: str
    frame_seq: int | None
    detail: str
    sonar: SonarTelemetrySummary | None = None
    commit_outcome: CommitOutcome | None = None
    verdict: ZoneGuardVerdict | None = None
    quarantine_ticket: QuarantinedFrameTicket | None = None
    idempotency_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "action": self.action.value,
            "session_id": self.session_id,
            "auv_id": self.auv_id,
            "chart_version": self.chart_version,
            "frame_seq": self.frame_seq,
            "detail": self.detail,
            "idempotency_key": self.idempotency_key,
        }
        if self.sonar is not None:
            payload["sonar"] = self.sonar.to_dict()
        if self.commit_outcome is not None:
            payload["commit_outcome"] = self.commit_outcome.to_dict()
        if self.verdict is not None:
            payload["verdict"] = self.verdict.to_dict()
        if self.quarantine_ticket is not None:
            payload["quarantine_ticket"] = self.quarantine_ticket.to_dict()
        return payload


@dataclass(frozen=True)
class PolicyAuditCounters:
    """Aggregate counters summarizing helm commit arbitration activity."""

    sonar_early_emitted: int
    sonar_stale_dropped: int
    frames_committed: int
    idempotent_replays: int
    telemetry_only_acks: int
    frames_quarantined: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "sonar_early_emitted": self.sonar_early_emitted,
            "sonar_stale_dropped": self.sonar_stale_dropped,
            "frames_committed": self.frames_committed,
            "idempotent_replays": self.idempotent_replays,
            "telemetry_only_acks": self.telemetry_only_acks,
            "frames_quarantined": self.frames_quarantined,
        }
