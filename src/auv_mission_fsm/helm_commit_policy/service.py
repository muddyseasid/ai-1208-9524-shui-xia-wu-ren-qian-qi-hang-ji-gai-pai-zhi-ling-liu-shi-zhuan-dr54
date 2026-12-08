"""Arbitrates read-only sonar early emission versus full-validated waypoint commits."""

from __future__ import annotations

import threading

from auv_mission_fsm.auv_chart_wal.contracts import (
    CommittedWaypointRecord,
    OptimisticLockConflictError,
    StaleChartVersionError,
)
from auv_mission_fsm.auv_chart_wal.service import ChartWalRepository
from auv_mission_fsm.dive_mission_fsm.contracts import (
    AssembledMissionFrame,
    SonarTelemetrySummary,
)
from auv_mission_fsm.garbled_sonar_jail.service import GarbledSonarJailService
from auv_mission_fsm.helm_commit_policy.contracts import (
    DecisionAction,
    HelmArbitrationPolicyConfig,
    HelmDecision,
    PolicyAuditCounters,
)
from auv_mission_fsm.no_dive_zone_guard.contracts import HullSafetyProfile
from auv_mission_fsm.no_dive_zone_guard.service import NoDiveZoneGuardService


class HelmCommitPolicyService:
    """Enforces early-emit for safe sonar summaries and atomic guarded commits for helm legs."""

    def __init__(
        self,
        chart_repo: ChartWalRepository,
        zone_guard: NoDiveZoneGuardService,
        sonar_jail: GarbledSonarJailService,
        config: HelmArbitrationPolicyConfig | None = None,
    ) -> None:
        self._chart_repo = chart_repo
        self._zone_guard = zone_guard
        self._sonar_jail = sonar_jail
        self._cfg = config or HelmArbitrationPolicyConfig()
        self._lock = threading.RLock()
        self._sonar_early_emitted = 0
        self._sonar_stale_dropped = 0
        self._frames_committed = 0
        self._idempotent_replays = 0
        self._telemetry_only_acks = 0
        self._frames_quarantined = 0

    def counters(self) -> PolicyAuditCounters:
        with self._lock:
            return PolicyAuditCounters(
                sonar_early_emitted=self._sonar_early_emitted,
                sonar_stale_dropped=self._sonar_stale_dropped,
                frames_committed=self._frames_committed,
                idempotent_replays=self._idempotent_replays,
                telemetry_only_acks=self._telemetry_only_acks,
                frames_quarantined=self._frames_quarantined,
            )

    def arbitrate_sonar_summary(
        self,
        *,
        session_id: str,
        bound_chart_version: str,
        summary: SonarTelemetrySummary,
    ) -> HelmDecision:
        active_chart = self._chart_repo.get_active_chart()
        if self._cfg.require_chart_version_match and (
            bound_chart_version != active_chart.version_id
            or summary.chart_version != active_chart.version_id
        ):
            ticket = self._sonar_jail.quarantine_policy_rejection(
                session_id=session_id,
                auv_id=summary.auv_id,
                chart_version=summary.chart_version,
                fault_code="STALE_CHART_VERSION",
                detail=(
                    f"blocked early sonar summary bound to {summary.chart_version} "
                    f"(active={active_chart.version_id})"
                ),
                raw_fragment=summary.seafloor_label[:120],
                byte_offset=summary.floor_byte_start,
                char_offset=summary.floor_char_start,
            )
            with self._lock:
                self._sonar_stale_dropped += 1
            return HelmDecision(
                action=DecisionAction.DROP_STALE_SONAR,
                session_id=session_id,
                auv_id=summary.auv_id,
                chart_version=summary.chart_version,
                frame_seq=summary.frame_seq,
                detail=ticket.detail,
                sonar=summary,
                quarantine_ticket=ticket,
            )

        if not self._cfg.allow_early_sonar_emit:
            return HelmDecision(
                action=DecisionAction.TELEMETRY_ONLY_ACK,
                session_id=session_id,
                auv_id=summary.auv_id,
                chart_version=active_chart.version_id,
                frame_seq=summary.frame_seq,
                detail="early sonar emission disabled by policy",
                sonar=summary,
            )

        with self._lock:
            self._sonar_early_emitted += 1
        return HelmDecision(
            action=DecisionAction.EARLY_EMIT_SONAR,
            session_id=session_id,
            auv_id=summary.auv_id,
            chart_version=active_chart.version_id,
            frame_seq=summary.frame_seq,
            detail="read-only sonar summary emitted incrementally before frame close",
            sonar=summary,
        )

    def arbitrate_mission_frame(
        self,
        *,
        session_id: str,
        bound_chart_version: str,
        frame: AssembledMissionFrame,
        hull_profile: HullSafetyProfile | None = None,
    ) -> HelmDecision:
        hdr = frame.header
        prior_wm = self._chart_repo.get_vehicle_watermark(hdr.auv_id)
        verdict = self._zone_guard.evaluate_frame(
            frame,
            bound_chart_version=bound_chart_version,
            prior_watermark=prior_wm,
            hull_profile=hull_profile,
        )

        if not verdict.approved:
            primary = verdict.primary_violation
            code = primary.code.value if primary else "SAFETY_REJECTED"
            detail = primary.detail if primary else "waypoint frame failed safety guard"
            ticket = self._sonar_jail.quarantine_policy_rejection(
                session_id=session_id,
                auv_id=hdr.auv_id,
                chart_version=hdr.chart_version,
                fault_code=code,
                detail=detail,
                raw_fragment=f"seq={hdr.seq} legs={len(frame.waypoints)} zone={primary.zone_id if primary else ''}",
                byte_offset=hdr.byte_start,
                char_offset=hdr.char_start,
            )
            with self._lock:
                self._frames_quarantined += 1
            return HelmDecision(
                action=DecisionAction.QUARANTINED,
                session_id=session_id,
                auv_id=hdr.auv_id,
                chart_version=hdr.chart_version,
                frame_seq=hdr.seq,
                idempotency_key=hdr.idempotency_key,
                detail=detail,
                verdict=verdict,
                quarantine_ticket=ticket,
            )

        if not frame.waypoints:
            with self._lock:
                self._telemetry_only_acks += 1
            return HelmDecision(
                action=DecisionAction.TELEMETRY_ONLY_ACK,
                session_id=session_id,
                auv_id=hdr.auv_id,
                chart_version=verdict.chart_version,
                frame_seq=hdr.seq,
                idempotency_key=hdr.idempotency_key,
                detail="frame carried no helm waypoint legs; telemetry acknowledged",
                verdict=verdict,
            )

        records = tuple(
            CommittedWaypointRecord(
                idempotency_key=hdr.idempotency_key,
                auv_id=hdr.auv_id,
                session_id=session_id,
                chart_version=verdict.chart_version,
                frame_seq=hdr.seq,
                leg_index=leg.leg_index,
                phase=leg.phase.value,
                lat=leg.lat,
                lon=leg.lon,
                depth_m=leg.depth_m,
                heading_deg=leg.heading_deg,
                speed_kn=leg.speed_kn,
                site_name=leg.site_name,
                site_char_start=leg.site_char_start,
                site_char_end=leg.site_char_end,
                metadata=dict(frame.metadata),
            )
            for leg in frame.waypoints
        )

        expected_lock = (
            hdr.expected_lock_version if self._cfg.enforce_explicit_lock_check else None
        )
        try:
            outcome = self._chart_repo.commit_waypoint_batch(
                auv_id=hdr.auv_id,
                session_id=session_id,
                chart_version=verdict.chart_version,
                frame_seq=hdr.seq,
                idempotency_key=hdr.idempotency_key,
                waypoints=records,
                final_phase=frame.final_phase.value,
                expected_lock_version=expected_lock,
            )
        except StaleChartVersionError as exc:
            ticket = self._sonar_jail.quarantine_policy_rejection(
                session_id=session_id,
                auv_id=hdr.auv_id,
                chart_version=hdr.chart_version,
                fault_code="STALE_CHART_VERSION",
                detail=str(exc),
                raw_fragment=f"seq={hdr.seq} idem={hdr.idempotency_key}",
                byte_offset=hdr.byte_start,
                char_offset=hdr.char_start,
            )
            with self._lock:
                self._frames_quarantined += 1
            return HelmDecision(
                action=DecisionAction.QUARANTINED,
                session_id=session_id,
                auv_id=hdr.auv_id,
                chart_version=hdr.chart_version,
                frame_seq=hdr.seq,
                idempotency_key=hdr.idempotency_key,
                detail=str(exc),
                verdict=verdict,
                quarantine_ticket=ticket,
            )
        except OptimisticLockConflictError as exc:
            ticket = self._sonar_jail.quarantine_policy_rejection(
                session_id=session_id,
                auv_id=hdr.auv_id,
                chart_version=verdict.chart_version,
                fault_code="OPTIMISTIC_LOCK_CONFLICT",
                detail=str(exc),
                raw_fragment=f"seq={hdr.seq} expect_ver={hdr.expected_lock_version}",
                byte_offset=hdr.byte_start,
                char_offset=hdr.char_start,
            )
            with self._lock:
                self._frames_quarantined += 1
            return HelmDecision(
                action=DecisionAction.QUARANTINED,
                session_id=session_id,
                auv_id=hdr.auv_id,
                chart_version=verdict.chart_version,
                frame_seq=hdr.seq,
                idempotency_key=hdr.idempotency_key,
                detail=str(exc),
                verdict=verdict,
                quarantine_ticket=ticket,
            )

        if outcome.status == "DUPLICATE_IDEMPOTENT":
            with self._lock:
                self._idempotent_replays += 1
            return HelmDecision(
                action=DecisionAction.IDEMPOTENT_REPLAY,
                session_id=session_id,
                auv_id=hdr.auv_id,
                chart_version=outcome.chart_version,
                frame_seq=hdr.seq,
                idempotency_key=hdr.idempotency_key,
                detail=f"deduplicated repeated frame via idempotency key {hdr.idempotency_key}",
                commit_outcome=outcome,
                verdict=verdict,
            )

        with self._lock:
            self._frames_committed += 1
        return HelmDecision(
            action=DecisionAction.COMMITTED_WAYPOINTS,
            session_id=session_id,
            auv_id=hdr.auv_id,
            chart_version=outcome.chart_version,
            frame_seq=hdr.seq,
            detail=f"atomically committed {outcome.waypoint_count} waypoint leg(s) at lock v{outcome.new_lock_version}",
            commit_outcome=outcome,
            verdict=verdict,
        )
