"""End-to-end orchestrator uniting acoustic intake, UTF-8 stitch, lex, FSM, guard, and WAL."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
from pathlib import Path
import random
import tempfile
import threading
from typing import Any, Sequence

from auv_mission_fsm.acoustic_link_intake import (
    AcousticLinkIntakeService,
    IntakeLimits,
    SessionIntakeStats,
    SessionNotFoundError,
)
from auv_mission_fsm.auv_chart_wal import (
    ChartWalRepository,
    NoDiveZonePolygon,
    SeaChartRevision,
    SessionCheckpointRecord,
)
from auv_mission_fsm.dive_mission_fsm import (
    DiveMissionFsm,
    FsmEventKind,
    MissionPhase,
)
from auv_mission_fsm.garbled_sonar_jail import GarbledSonarJailService
from auv_mission_fsm.helm_commit_policy import (
    DecisionAction,
    HelmArbitrationPolicyConfig,
    HelmCommitPolicyService,
    build_receipt_from_decision,
)
from auv_mission_fsm.no_dive_zone_guard import (
    HullSafetyProfile,
    NoDiveZoneGuardService,
)
from auv_mission_fsm.utf8_seafloor_stitch import FallbackMode, SeafloorUtf8Stitcher
from auv_mission_fsm.waypoint_token_lexer import IncrementalWaypointLexer, LexerConfig


@dataclass(frozen=True)
class PipelineConfig:
    """Configuration envelope loaded from config/defaults.json or runtime overrides."""

    max_buffer_bytes: int = 65536
    max_active_sessions: int = 64
    max_single_chunk_bytes: int = 32768
    max_nesting_depth: int = 8
    max_token_chars: int = 2048
    max_waypoints_per_frame: int = 24
    default_hull_depth_m: float = 4200.0
    default_max_speed_kn: float = 6.0
    allow_early_sonar_emit: bool = True

    @classmethod
    def from_json_file(cls, path: str | Path) -> PipelineConfig:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            max_buffer_bytes=int(raw.get("max_buffer_bytes", 65536)),
            max_active_sessions=int(raw.get("max_active_sessions", 64)),
            max_single_chunk_bytes=int(raw.get("max_single_chunk_bytes", 32768)),
            max_nesting_depth=int(raw.get("max_nesting_depth", 8)),
            max_token_chars=int(raw.get("max_token_chars", 2048)),
            max_waypoints_per_frame=int(raw.get("max_waypoints_per_frame", 24)),
            default_hull_depth_m=float(raw.get("default_hull_depth_m", 4200.0)),
            default_max_speed_kn=float(raw.get("default_max_speed_kn", 6.0)),
            allow_early_sonar_emit=bool(raw.get("allow_early_sonar_emit", True)),
        )


@dataclass
class _SessionPipeline:
    session_id: str
    auv_id: str
    bound_chart_version: str
    stitcher: SeafloorUtf8Stitcher
    lexer: IncrementalWaypointLexer
    fsm: DiveMissionFsm
    fallback_mode: FallbackMode
    frames_committed: int = 0
    frames_quarantined: int = 0
    sonar_emitted: int = 0
    history: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=256))


def _strip_volatile_fields(event: dict[str, Any]) -> dict[str, Any]:
    """Produce deterministic canonical view of an emitted event for split-equivalence checks."""
    out = {
        "kind": event.get("kind"),
        "action": event.get("action"),
        "auv_id": event.get("auv_id"),
        "chart_version": event.get("chart_version"),
        "frame_seq": event.get("frame_seq"),
        "fault_code": event.get("fault_code"),
        "byte_offset": event.get("byte_offset"),
        "char_offset": event.get("char_offset"),
    }
    if "sonar" in event and event["sonar"] is not None:
        out["sonar"] = event["sonar"]
    if "commit_outcome" in event and event["commit_outcome"] is not None:
        co = event["commit_outcome"]
        out["commit_status"] = co.get("status")
        out["waypoint_count"] = co.get("waypoint_count")
        out["new_lock_version"] = co.get("new_lock_version")
        wm = co.get("watermark") or {}
        out["watermark_state"] = {
            "phase": wm.get("current_phase"),
            "depth_m": wm.get("current_depth_m"),
            "lat": wm.get("last_lat"),
            "lon": wm.get("last_lon"),
            "seq": wm.get("last_seq"),
        }
    if "verdict" in event and event["verdict"] is not None:
        v = event["verdict"]
        out["approved"] = v.get("approved")
        out["violation_codes"] = [item.get("code") for item in v.get("violations", ())]
        out["chart_accuracy_policy"] = v.get("chart_accuracy_policy")
        out["chart_horizontal_uncertainty_m"] = v.get("chart_horizontal_uncertainty_m")
        out["leg_adjudications"] = [
            {
                "leg_index": leg.get("leg_index"),
                "approved": leg.get("approved"),
                "phase": leg.get("phase"),
                "start_lat": leg.get("start_lat"),
                "start_lon": leg.get("start_lon"),
                "start_depth_m": leg.get("start_depth_m"),
                "end_lat": leg.get("end_lat"),
                "end_lon": leg.get("end_lon"),
                "end_depth_m": leg.get("end_depth_m"),
                "leg_distance_m": leg.get("leg_distance_m"),
                "min_clearance_m": leg.get("min_clearance_m"),
                "applied_chart_uncertainty_m": leg.get("applied_chart_uncertainty_m"),
                "violation_codes": leg.get("violation_codes"),
                "violation_zone_ids": leg.get("violation_zone_ids"),
            }
            for leg in v.get("leg_adjudications", ())
        ]
    return out


class MissionPipelineCoordinator:
    """Thread-safe coordinator connecting all eight AUV mission parsing and guard modules."""

    def __init__(
        self,
        db_path: str | Path,
        config: PipelineConfig | None = None,
    ) -> None:
        self._cfg = config or PipelineConfig()
        self._chart_repo = ChartWalRepository(db_path, auto_seed=True)
        self._intake = AcousticLinkIntakeService(
            self._chart_repo,
            limits=IntakeLimits(
                max_buffer_bytes=self._cfg.max_buffer_bytes,
                max_active_sessions=self._cfg.max_active_sessions,
                max_single_chunk_bytes=self._cfg.max_single_chunk_bytes,
            ),
        )
        self._zone_guard = NoDiveZoneGuardService(
            self._chart_repo,
            default_hull_depth_m=self._cfg.default_hull_depth_m,
            default_max_speed_kn=self._cfg.default_max_speed_kn,
        )
        self._sonar_jail = GarbledSonarJailService(self._chart_repo)
        self._helm_policy = HelmCommitPolicyService(
            self._chart_repo,
            self._zone_guard,
            self._sonar_jail,
            config=HelmArbitrationPolicyConfig(
                allow_early_sonar_emit=self._cfg.allow_early_sonar_emit,
            ),
        )
        self._lock = threading.RLock()
        self._pipelines: dict[str, _SessionPipeline] = {}

    @property
    def chart_repo(self) -> ChartWalRepository:
        return self._chart_repo

    @property
    def intake(self) -> AcousticLinkIntakeService:
        return self._intake

    @property
    def zone_guard(self) -> NoDiveZoneGuardService:
        return self._zone_guard

    @property
    def sonar_jail(self) -> GarbledSonarJailService:
        return self._sonar_jail

    @property
    def helm_policy(self) -> HelmCommitPolicyService:
        return self._helm_policy

    def close(self) -> None:
        self._chart_repo.close()

    def register_hull_profile(self, profile: HullSafetyProfile) -> None:
        self._zone_guard.register_hull_profile(profile)

    def open_mission_session(
        self,
        session_id: str,
        auv_id: str,
        *,
        chart_version: str | None = None,
        fallback_mode: FallbackMode = FallbackMode.REPLACE,
        max_buffer_bytes: int | None = None,
    ) -> SessionIntakeStats:
        with self._lock:
            stats = self._intake.open_session(
                session_id,
                auv_id,
                chart_version=chart_version,
                max_buffer_bytes=max_buffer_bytes,
            )
            wm = self._chart_repo.get_vehicle_watermark(auv_id)
            start_phase = MissionPhase(wm.current_phase) if wm else MissionPhase.SURFACE
            pipe = _SessionPipeline(
                session_id=stats.session_id,
                auv_id=stats.auv_id,
                bound_chart_version=stats.bound_chart_version,
                stitcher=SeafloorUtf8Stitcher(fallback_mode=fallback_mode),
                lexer=IncrementalWaypointLexer(
                    LexerConfig(
                        max_nesting_depth=self._cfg.max_nesting_depth,
                        max_token_chars=self._cfg.max_token_chars,
                    )
                ),
                fsm=DiveMissionFsm(
                    default_auv_id=stats.auv_id,
                    bound_chart_version=stats.bound_chart_version,
                    initial_phase=start_phase,
                    max_waypoints_per_frame=self._cfg.max_waypoints_per_frame,
                ),
                fallback_mode=fallback_mode,
            )
            self._pipelines[stats.session_id] = pipe
            self._persist_checkpoint(pipe, status="OPEN")
            return stats

    def feed_chunk(self, session_id: str, raw_chunk: bytes | bytearray) -> list[dict[str, Any]]:
        with self._lock:
            pipe = self._require_pipeline(session_id)
            self._intake.ingest_acoustic_burst(session_id, raw_chunk)
            drained = self._intake.drain_session_bytes(session_id)
            stitched = pipe.stitcher.feed(drained)
            tokens = pipe.lexer.feed_spans(stitched.spans)
            emitted = self._dispatch_fsm_tokens(pipe, tokens)
            if any(ev.get("action") in ("committed_waypoints", "quarantined") for ev in emitted):
                self._persist_checkpoint(pipe, status="OPEN")
            return emitted

    def finish_session(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            pipe = self._require_pipeline(session_id)
            drained = self._intake.drain_session_bytes(session_id)
            emitted: list[dict[str, Any]] = []
            if drained:
                stitched_tail = pipe.stitcher.feed(drained)
                emitted.extend(
                    self._dispatch_fsm_tokens(pipe, pipe.lexer.feed_spans(stitched_tail.spans))
                )
            eof_stitch = pipe.stitcher.flush_eof()
            if eof_stitch.spans:
                emitted.extend(
                    self._dispatch_fsm_tokens(pipe, pipe.lexer.feed_spans(eof_stitch.spans))
                )
            eof_tokens = pipe.lexer.flush_eof()
            emitted.extend(self._dispatch_fsm_tokens(pipe, eof_tokens))
            self._intake.close_session(session_id)
            self._persist_checkpoint(pipe, status="CLOSED")
            return emitted

    def publish_chart_and_isolate(
        self,
        *,
        version_id: str,
        description: str,
        max_allowed_depth_m: float,
        zones: Sequence[NoDiveZonePolygon],
        horizontal_uncertainty_m: float = 0.0,
    ) -> dict[str, Any]:
        with self._lock:
            chart = self._chart_repo.publish_chart_version(
                version_id=version_id,
                description=description,
                max_allowed_depth_m=max_allowed_depth_m,
                zones=zones,
                activate=True,
                horizontal_uncertainty_m=horizontal_uncertainty_m,
            )
            isolated = self._isolate_stale_pipelines(chart)
            return {
                "chart": chart.to_dict(),
                "isolated_sessions": isolated,
            }

    def rollback_chart_and_isolate(self, target_version_id: str) -> dict[str, Any]:
        with self._lock:
            chart = self._chart_repo.rollback_chart_version(target_version_id)
            isolated = self._isolate_stale_pipelines(chart)
            return {
                "chart": chart.to_dict(),
                "isolated_sessions": isolated,
            }

    def rebind_session(self, session_id: str) -> SessionIntakeStats:
        with self._lock:
            pipe = self._require_pipeline(session_id)
            stats = self._intake.rebind_session_chart(session_id)
            wm = self._chart_repo.get_vehicle_watermark(pipe.auv_id)
            synced_phase = MissionPhase(wm.current_phase) if wm else MissionPhase.SURFACE
            pipe.bound_chart_version = stats.bound_chart_version
            pipe.stitcher = SeafloorUtf8Stitcher(fallback_mode=pipe.fallback_mode)
            pipe.lexer = IncrementalWaypointLexer(
                LexerConfig(
                    max_nesting_depth=self._cfg.max_nesting_depth,
                    max_token_chars=self._cfg.max_token_chars,
                )
            )
            pipe.fsm = DiveMissionFsm(
                default_auv_id=pipe.auv_id,
                bound_chart_version=stats.bound_chart_version,
                initial_phase=synced_phase,
                max_waypoints_per_frame=self._cfg.max_waypoints_per_frame,
            )
            self._persist_checkpoint(pipe, status="OPEN")
            return stats

    def get_session_history(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._require_pipeline(session_id).history)

    def get_frame_receipts(self, session_id: str) -> list[dict[str, Any]]:
        """Return deterministic reassignment receipts (leg verdicts + WAL result)."""
        with self._lock:
            pipe = self._pipelines.get(session_id)
            if pipe is None:
                raise SessionNotFoundError(f"mission pipeline not found: {session_id}")
            return [
                dict(event["frame_receipt"])
                for event in pipe.history
                if event.get("frame_receipt") is not None
            ]

    def _isolate_stale_pipelines(self, active_chart: SeaChartRevision) -> list[dict[str, Any]]:
        invalidated = self._intake.invalidate_superseded_sessions(active_chart.version_id)
        records: list[dict[str, Any]] = []
        for sid, dropped_bytes in invalidated:
            pipe = self._pipelines.get(sid)
            if pipe is None:
                continue
            snap = pipe.stitcher.snapshot()
            fault = pipe.fsm.invalidate_in_flight(
                reason=f"chart switched to {active_chart.version_id} while frame bound to {pipe.bound_chart_version}",
                byte_offset=snap.total_bytes_in,
                char_offset=snap.total_chars_out,
            )
            ticket = self._sonar_jail.quarantine_stale_version_residual(
                session_id=sid,
                auv_id=pipe.auv_id,
                old_chart_version=pipe.bound_chart_version,
                active_chart_version=active_chart.version_id,
                dropped_bytes=dropped_bytes + snap.pending_bytes,
                frame_seq=fault.frame_seq if fault else None,
            )
            pipe.frames_quarantined += 1
            pipe.stitcher.reset()
            pipe.lexer.reset()
            self._persist_checkpoint(pipe, status="CHART_STALE")
            records.append(ticket.to_dict())
        return records

    def _dispatch_fsm_tokens(self, pipe: _SessionPipeline, tokens: Sequence[Any]) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for tok in tokens:
            fsm_events = pipe.fsm.advance_tokens((tok,))
            for ev in fsm_events:
                if ev.kind is FsmEventKind.SONAR_DRAFT and ev.sonar is not None:
                    decision = self._helm_policy.arbitrate_sonar_summary(
                        session_id=pipe.session_id,
                        bound_chart_version=pipe.bound_chart_version,
                        summary=ev.sonar,
                    )
                    if decision.action is DecisionAction.EARLY_EMIT_SONAR:
                        pipe.sonar_emitted += 1
                    else:
                        pipe.frames_quarantined += 1
                    payload = {"kind": "decision", **decision.to_dict()}
                    pipe.history.append(payload)
                    events.append(payload)
                elif ev.kind is FsmEventKind.FRAME_READY and ev.frame is not None:
                    decision = self._helm_policy.arbitrate_mission_frame(
                        session_id=pipe.session_id,
                        bound_chart_version=pipe.bound_chart_version,
                        frame=ev.frame,
                    )
                    if decision.action is DecisionAction.COMMITTED_WAYPOINTS:
                        pipe.frames_committed += 1
                        pipe.fsm.sync_committed_phase(ev.frame.final_phase)
                    elif decision.action is DecisionAction.QUARANTINED:
                        pipe.frames_quarantined += 1
                    payload = self._build_frame_event(decision)
                    pipe.history.append(payload)
                    events.append(payload)
                elif ev.kind is FsmEventKind.FRAME_FAULT and ev.fault is not None:
                    ticket = self._sonar_jail.quarantine_fsm_fault(pipe.session_id, ev.fault)
                    pipe.frames_quarantined += 1
                    payload = {"kind": "fault", "action": "quarantined", **ticket.to_dict()}
                    pipe.history.append(payload)
                    events.append(payload)
        return events

    def _build_frame_event(self, decision: Any) -> dict[str, Any]:
        """Render a frame decision and its reconciliation receipt once.

        The per-leg geometry dictionaries are the dominant per-frame allocation;
        they are built a single time and shared by reference between the nested
        ``verdict`` view and the ``frame_receipt`` view, keeping the bounded
        session history free of duplicate deep copies.
        """
        receipt = build_receipt_from_decision(decision)
        receipt_dict = receipt.to_dict()
        leg_views = receipt_dict["leg_adjudications"]
        violation_views = [v.to_dict() for v in receipt.violations]
        verdict = decision.verdict
        if verdict is not None:
            verdict_view = {
                "approved": verdict.approved,
                "chart_version": verdict.chart_version,
                "chart_checksum": verdict.chart_checksum,
                "checked_legs": verdict.checked_legs,
                "effective_depth_ceiling_m": verdict.effective_depth_ceiling_m,
                "chart_horizontal_uncertainty_m": verdict.chart_horizontal_uncertainty_m,
                "chart_accuracy_policy": verdict.chart_accuracy_policy,
                # Shared list instances: no second per-leg/per-violation render.
                "violations": violation_views,
                "leg_adjudications": leg_views,
            }
        else:
            verdict_view = None

        event: dict[str, Any] = {
            "kind": "decision",
            "action": decision.action.value,
            "session_id": decision.session_id,
            "auv_id": decision.auv_id,
            "chart_version": decision.chart_version,
            "frame_seq": decision.frame_seq,
            "detail": decision.detail,
            "idempotency_key": decision.idempotency_key,
        }
        if decision.sonar is not None:
            event["sonar"] = decision.sonar.to_dict()
        if decision.commit_outcome is not None:
            event["commit_outcome"] = decision.commit_outcome.to_dict()
        if verdict_view is not None:
            event["verdict"] = verdict_view
        if decision.quarantine_ticket is not None:
            event["quarantine_ticket"] = decision.quarantine_ticket.to_dict()

        # Compact reconciliation view retained in bounded history. Scalars that
        # already exist on the enclosing event are referenced rather than
        # re-copied; the leg list is the single rendered geometry structure.
        compact_receipt = {
            "frame_seq": event["frame_seq"],
            "idempotency_key": decision.idempotency_key,
            "chart_version": event["chart_version"],
            "chart_checksum": verdict.chart_checksum if verdict is not None else "",
            "chart_accuracy_policy": (
                verdict.chart_accuracy_policy if verdict is not None else "chart_accurate"
            ),
            "chart_horizontal_uncertainty_m": (
                verdict.chart_horizontal_uncertainty_m if verdict is not None else 0.0
            ),
            "status": receipt.status.value,
            "action": event["action"],
            "checked_legs": receipt.checked_legs,
            "approved_legs": receipt.approved_legs,
            "rejected_legs": receipt.rejected_legs,
            "leg_adjudications": leg_views,
            "violation_codes": list(receipt.violation_codes),
            "fault_code": receipt.fault_code,
            "commit_status": receipt.commit_status,
            "waypoint_count": receipt.waypoint_count,
            "new_lock_version": receipt.new_lock_version,
            "watermark_state": dict(receipt.watermark_state),
            "session_id": decision.session_id,
            "auv_id": decision.auv_id,
        }
        event["frame_receipt"] = compact_receipt
        return event

    def _persist_checkpoint(self, pipe: _SessionPipeline, *, status: str) -> None:
        snap = pipe.stitcher.snapshot()
        self._chart_repo.save_session_checkpoint(
            SessionCheckpointRecord(
                session_id=pipe.session_id,
                auv_id=pipe.auv_id,
                bound_chart_version=pipe.bound_chart_version,
                bytes_consumed=snap.total_bytes_in,
                chars_consumed=snap.total_chars_out,
                frames_committed=pipe.frames_committed,
                frames_quarantined=pipe.frames_quarantined,
                sonar_emitted=pipe.sonar_emitted,
                status=status,
                updated_at="",
            )
        )

    def _require_pipeline(self, session_id: str) -> _SessionPipeline:
        pipe = self._pipelines.get(session_id)
        if pipe is None:
            raise KeyError(f"mission pipeline not found: {session_id}")
        return pipe

    @classmethod
    def verify_split_equivalence(
        cls,
        raw_payload: bytes,
        *,
        auv_id: str = "HADAL-EQ-01",
        seed: int = 42,
        fallback_mode: FallbackMode = FallbackMode.REPLACE,
        config: PipelineConfig | None = None,
    ) -> dict[str, Any]:
        """Run one payload under 1-byte, random 1..17B, and whole-buffer splits and verify exact equality."""
        rng = random.Random(seed)
        rand_chunks: list[bytes] = []
        cursor = 0
        while cursor < len(raw_payload):
            step = rng.randint(1, 17)
            rand_chunks.append(raw_payload[cursor : cursor + step])
            cursor += step

        modes: dict[str, list[bytes]] = {
            "whole": [raw_payload],
            "single_byte": [raw_payload[i : i + 1] for i in range(len(raw_payload))],
            "random_1_17": rand_chunks,
        }
        canonical_runs: dict[str, dict[str, Any]] = {}
        with tempfile.TemporaryDirectory(prefix="auv_eq_") as tmpdir:
            for mode_name, chunks in modes.items():
                coord = cls(Path(tmpdir) / f"{mode_name}.sqlite", config=config)
                try:
                    sid = f"eq-{mode_name}"
                    coord.open_mission_session(sid, auv_id, fallback_mode=fallback_mode)
                    collected: list[dict[str, Any]] = []
                    for chunk in chunks:
                        collected.extend(coord.feed_chunk(sid, chunk))
                    collected.extend(coord.finish_session(sid))
                    wps = [
                        {
                            "seq": w.frame_seq,
                            "leg": w.leg_index,
                            "phase": w.phase,
                            "lat": w.lat,
                            "lon": w.lon,
                            "depth_m": w.depth_m,
                            "site_name": w.site_name,
                            "site_char_start": w.site_char_start,
                            "site_char_end": w.site_char_end,
                            "metadata": w.metadata,
                        }
                        for w in coord.chart_repo.list_committed_waypoints(limit=10000)
                    ]
                    quarantines = [
                        {
                            "fault_code": q.fault_code,
                            "byte_offset": q.byte_offset,
                            "char_offset": q.char_offset,
                        }
                        for q in coord.chart_repo.list_quarantine_events(sid)
                    ]
                    canonical_runs[mode_name] = {
                        "events": [_strip_volatile_fields(ev) for ev in collected],
                        "waypoints": wps,
                        "quarantines": quarantines,
                    }
                finally:
                    coord.close()

        ref = canonical_runs["whole"]
        byte_eq = canonical_runs["single_byte"] == ref
        rand_eq = canonical_runs["random_1_17"] == ref
        return {
            "equivalent": byte_eq and rand_eq,
            "byte_by_byte_match": byte_eq,
            "random_chunk_match": rand_eq,
            "event_count": len(ref["events"]),
            "committed_waypoints": len(ref["waypoints"]),
            "quarantined_events": len(ref["quarantines"]),
            "payload_bytes": len(raw_payload),
        }
