"""Deterministic frame-receipt reconciliation contracts.

A reassignment receipt lets the acoustic link cross-check two things after a
``$AUV[...$END`` frame is adjudicated:

1. the *leg verdicts* — every parsed ``<WP>`` leg with its 3-D geometric
   evidence (distance, nearest metric clearance, applied chart uncertainty,
   violation codes); and
2. the *persistence result* — whether the legs were atomically committed to
   SQLite WAL, deduplicated via the idempotency key, or quarantined, together
   with the resulting watermark lock version.

Receipts contain no wall-clock timestamps so replaying the same byte stream
(whole packet, random chunks, or byte-by-byte) yields byte-identical receipts.
The receipt holds the guard's immutable :class:`LegAdjudication` and
:class:`ZoneViolation` objects by reference rather than copying them, keeping
peak memory bounded even when a session accumulates a long frame history.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from auv_mission_fsm.no_dive_zone_guard.contracts import (
        LegAdjudication,
        ZoneViolation,
    )


class ReceiptStatus(str, Enum):
    """Terminal persistence disposition recorded on a reconciled receipt."""

    COMMITTED = "committed"
    IDEMPOTENT_REPLAY = "idempotent_replay"
    QUARANTINED = "quarantined"
    TELEMETRY_ONLY = "telemetry_only"


@dataclass(frozen=True)
class FrameReassignmentReceipt:
    """Reconciliation receipt pairing per-leg adjudication with the WAL outcome."""

    session_id: str
    auv_id: str
    frame_seq: int
    idempotency_key: str
    chart_version: str
    chart_checksum: str
    chart_accuracy_policy: str
    chart_horizontal_uncertainty_m: float
    status: ReceiptStatus
    action: str
    leg_adjudications: tuple["LegAdjudication", ...]
    violations: tuple["ZoneViolation", ...]
    detail: str
    commit_status: str | None
    waypoint_count: int
    new_lock_version: int | None
    watermark_state: dict[str, Any] = field(default_factory=dict)

    @property
    def checked_legs(self) -> int:
        return len(self.leg_adjudications)

    @property
    def approved_legs(self) -> int:
        return sum(1 for leg in self.leg_adjudications if leg.approved)

    @property
    def rejected_legs(self) -> int:
        return self.checked_legs - self.approved_legs

    @property
    def violation_codes(self) -> tuple[str, ...]:
        return tuple(v.code.value for v in self.violations)

    @property
    def fault_code(self) -> str | None:
        if self.status is not ReceiptStatus.QUARANTINED:
            return None
        return self.violations[0].code.value if self.violations else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "auv_id": self.auv_id,
            "frame_seq": self.frame_seq,
            "idempotency_key": self.idempotency_key,
            "chart_version": self.chart_version,
            "chart_checksum": self.chart_checksum,
            "chart_accuracy_policy": self.chart_accuracy_policy,
            "chart_horizontal_uncertainty_m": self.chart_horizontal_uncertainty_m,
            "status": self.status.value,
            "action": self.action,
            "checked_legs": self.checked_legs,
            "approved_legs": self.approved_legs,
            "rejected_legs": self.rejected_legs,
            "leg_adjudications": [leg.to_dict() for leg in self.leg_adjudications],
            "violation_codes": list(self.violation_codes),
            "fault_code": self.fault_code,
            "detail": self.detail,
            "commit_status": self.commit_status,
            "waypoint_count": self.waypoint_count,
            "new_lock_version": self.new_lock_version,
            "watermark_state": dict(self.watermark_state),
        }

    def canonical_key(self) -> tuple[Any, ...]:
        """Hashable canonical identity used for split-equivalence comparison."""
        return (
            self.session_id,
            self.auv_id,
            self.frame_seq,
            self.idempotency_key,
            self.chart_version,
            self.chart_checksum,
            self.chart_accuracy_policy,
            round(self.chart_horizontal_uncertainty_m, 6),
            self.status.value,
            self.action,
            self.checked_legs,
            self.approved_legs,
            self.rejected_legs,
            tuple(
                (
                    leg.leg_index,
                    leg.approved,
                    leg.phase,
                    round(leg.leg_distance_m, 6),
                    None if leg.min_clearance_m is None else round(leg.min_clearance_m, 6),
                    round(leg.applied_chart_uncertainty_m, 6),
                    leg.violation_codes,
                    leg.violation_zone_ids,
                )
                for leg in self.leg_adjudications
            ),
            self.violation_codes,
            self.fault_code,
            self.commit_status,
            self.waypoint_count,
            self.new_lock_version,
            (
                self.watermark_state.get("phase"),
                self.watermark_state.get("depth_m"),
                self.watermark_state.get("lat"),
                self.watermark_state.get("lon"),
                self.watermark_state.get("seq"),
            ),
        )


def build_receipt_from_decision(decision: Any) -> FrameReassignmentReceipt:
    """Project a :class:`HelmDecision` into a deterministic frame receipt.

    The guard verdict's immutable leg/violation objects are reused by reference
    so the receipt adds only a small envelope over already-retained state.
    """
    from auv_mission_fsm.helm_commit_policy.contracts import DecisionAction

    verdict = decision.verdict
    legs = verdict.leg_adjudications if verdict is not None else ()
    violations = verdict.violations if verdict is not None else ()
    chart_checksum = verdict.chart_checksum if verdict is not None else ""
    accuracy_policy = verdict.chart_accuracy_policy if verdict is not None else "chart_accurate"
    uncertainty = (
        verdict.chart_horizontal_uncertainty_m if verdict is not None else 0.0
    )

    commit_outcome = decision.commit_outcome
    commit_status = None
    waypoint_count = 0
    new_lock_version = None
    watermark_state: dict[str, Any] = {}
    if commit_outcome is not None:
        commit_status = commit_outcome.status
        waypoint_count = commit_outcome.waypoint_count
        new_lock_version = commit_outcome.new_lock_version
        wm = commit_outcome.watermark
        watermark_state = {
            "phase": wm.current_phase,
            "depth_m": wm.current_depth_m,
            "lat": wm.last_lat,
            "lon": wm.last_lon,
            "seq": wm.last_seq,
        }

    action = decision.action
    if action is DecisionAction.COMMITTED_WAYPOINTS:
        status = ReceiptStatus.COMMITTED
    elif action is DecisionAction.IDEMPOTENT_REPLAY:
        status = ReceiptStatus.IDEMPOTENT_REPLAY
    elif action is DecisionAction.QUARANTINED:
        status = ReceiptStatus.QUARANTINED
    else:
        status = ReceiptStatus.TELEMETRY_ONLY

    return FrameReassignmentReceipt(
        session_id=decision.session_id,
        auv_id=decision.auv_id,
        frame_seq=decision.frame_seq if decision.frame_seq is not None else -1,
        idempotency_key=decision.idempotency_key,
        chart_version=decision.chart_version,
        chart_checksum=chart_checksum,
        chart_accuracy_policy=accuracy_policy,
        chart_horizontal_uncertainty_m=uncertainty,
        status=status,
        action=action.value,
        leg_adjudications=legs,
        violations=violations,
        detail=decision.detail,
        commit_status=commit_status,
        waypoint_count=waypoint_count,
        new_lock_version=new_lock_version,
        watermark_state=watermark_state,
    )
