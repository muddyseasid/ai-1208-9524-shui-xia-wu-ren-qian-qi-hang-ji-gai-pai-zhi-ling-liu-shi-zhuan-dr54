"""Four-state AUV dive mission protocol FSM with incremental sonar early-emit."""

from __future__ import annotations

import math
import re
from typing import Any, Sequence

from auv_mission_fsm.dive_mission_fsm.contracts import (
    ALLOWED_PHASE_TRANSITIONS,
    AssembledMissionFrame,
    FrameAssemblyState,
    FsmEventKind,
    FsmOutputEvent,
    MissionFrameFault,
    MissionFrameHeader,
    MissionPhase,
    ParsedWaypointLeg,
    SonarTelemetrySummary,
)
from auv_mission_fsm.waypoint_token_lexer.contracts import (
    WaypointLexToken,
    WaypointTokenKind,
)

_DMS_RE = re.compile(
    r"^\s*([+-]?\d+(?:\.\d+)?)\s*°"
    r"(?:\s*(\d+(?:\.\d+)?)\s*[′'])?"
    r"(?:\s*(\d+(?:\.\d+)?)\s*[″\"])?"
    r"\s*([NSEWnsew])?\s*$"
)
_NUMERIC_CLEAN_RE = re.compile(r"^[+-]?\d{1,3}(?:,\d{3})*(?:\.\d+)?$|^[+-]?\d+(?:\.\d+)?$")


def parse_coordinate_deg(raw: str, axis: str) -> float:
    """Parse decimal degrees or degree-minute-second (11°21.5′N) coordinate strings."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"empty {axis} coordinate")
    dms = _DMS_RE.match(cleaned)
    if dms:
        deg = float(dms.group(1))
        mins = float(dms.group(2) or 0.0)
        secs = float(dms.group(3) or 0.0)
        hemi = (dms.group(4) or "").upper()
        if mins >= 60.0 or secs >= 60.0:
            raise ValueError(f"out-of-range minutes/seconds in {raw}")
        sign = -1.0 if deg < 0 else 1.0
        val = sign * (abs(deg) + mins / 60.0 + secs / 3600.0)
        if hemi in ("S", "W"):
            val = -abs(val)
        elif hemi in ("N", "E"):
            val = abs(val)
    else:
        val = float(cleaned.replace(",", ""))
    if not math.isfinite(val):
        raise ValueError(f"non-finite {axis}: {raw}")
    limit = 90.0 if axis == "lat" else 180.0
    if abs(val) > limit:
        raise ValueError(f"{axis} out of range: {val}")
    return round(val, 6)


def parse_depth_meters(raw: str) -> float:
    """Parse depth meters with optional thousand separators (e.g. 3,850.5m)."""
    text = raw.strip().rstrip("mM")
    if not text or not _NUMERIC_CLEAN_RE.match(text):
        raise ValueError(f"malformed depth value: {raw}")
    val = float(text.replace(",", ""))
    if not math.isfinite(val):
        raise ValueError(f"non-finite depth: {raw}")
    return round(val, 3)


def _parse_scalar_value(tok: WaypointLexToken) -> Any:
    if tok.kind is WaypointTokenKind.STRING:
        return tok.value
    raw = tok.value.strip()
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if _NUMERIC_CLEAN_RE.match(raw):
        cleaned = raw.replace(",", "")
        return float(cleaned) if "." in cleaned else int(cleaned)
    return raw


def _parse_kv_tokens(tokens: Sequence[WaypointLexToken]) -> dict[str, WaypointLexToken]:
    attrs: dict[str, WaypointLexToken] = {}
    idx = 0
    n = len(tokens)
    while idx < n:
        key_tok = tokens[idx]
        if key_tok.kind not in (WaypointTokenKind.ATOM, WaypointTokenKind.STRING):
            raise ValueError(f"unexpected token {key_tok.kind.value} in attribute list")
        if idx + 2 >= n or tokens[idx + 1].kind is not WaypointTokenKind.EQUALS:
            raise ValueError(f"missing '=' after attribute {key_tok.value}")
        val_tok = tokens[idx + 2]
        if val_tok.kind not in (WaypointTokenKind.ATOM, WaypointTokenKind.STRING):
            raise ValueError(f"invalid attribute value for {key_tok.value}")
        attrs[key_tok.value.lower()] = val_tok
        idx += 3
    return attrs


def _parse_metadata_tokens(tokens: Sequence[WaypointLexToken]) -> dict[str, Any]:
    pos = 0
    total = len(tokens)

    def parse_value() -> Any:
        nonlocal pos
        if pos >= total:
            raise ValueError("unexpected end of metadata block")
        tok = tokens[pos]
        if tok.kind is WaypointTokenKind.BRACE_OPEN:
            return parse_object()
        if tok.kind is WaypointTokenKind.BRACKET_OPEN:
            return parse_array()
        if tok.kind in (WaypointTokenKind.ATOM, WaypointTokenKind.STRING):
            pos += 1
            return _parse_scalar_value(tok)
        raise ValueError(f"unexpected metadata value token: {tok.kind.value}")

    def parse_array() -> list[Any]:
        nonlocal pos
        pos += 1
        items: list[Any] = []
        while pos < total and tokens[pos].kind is not WaypointTokenKind.BRACKET_CLOSE:
            items.append(parse_value())
            if pos < total and tokens[pos].kind is WaypointTokenKind.COMMA:
                pos += 1
        if pos >= total or tokens[pos].kind is not WaypointTokenKind.BRACKET_CLOSE:
            raise ValueError("unclosed metadata array")
        pos += 1
        return items

    def parse_object() -> dict[str, Any]:
        nonlocal pos
        pos += 1
        obj: dict[str, Any] = {}
        while pos < total and tokens[pos].kind is not WaypointTokenKind.BRACE_CLOSE:
            key_tok = tokens[pos]
            if key_tok.kind not in (WaypointTokenKind.ATOM, WaypointTokenKind.STRING):
                raise ValueError(f"expected metadata key, got {key_tok.kind.value}")
            pos += 1
            if pos >= total or tokens[pos].kind not in (WaypointTokenKind.COLON, WaypointTokenKind.EQUALS):
                raise ValueError(f"missing separator after metadata key {key_tok.value}")
            pos += 1
            obj[key_tok.value] = parse_value()
            if pos < total and tokens[pos].kind is WaypointTokenKind.COMMA:
                pos += 1
        if pos >= total or tokens[pos].kind is not WaypointTokenKind.BRACE_CLOSE:
            raise ValueError("unclosed metadata object")
        pos += 1
        return obj

    result = parse_object()
    if pos != total:
        raise ValueError("trailing tokens after metadata object")
    return result


class DiveMissionFsm:
    """Incremental 4-phase AUV mission frame assembler and transition validator."""

    def __init__(
        self,
        *,
        default_auv_id: str,
        bound_chart_version: str,
        initial_phase: MissionPhase = MissionPhase.SURFACE,
        max_waypoints_per_frame: int = 24,
    ) -> None:
        self._default_auv_id = default_auv_id
        self._bound_chart_version = bound_chart_version
        self._committed_phase = initial_phase
        self._max_waypoints = max_waypoints_per_frame
        self._state = FrameAssemblyState.WAITING_FRAME
        self._header_tokens: list[WaypointLexToken] = []
        self._header_open_tok: WaypointLexToken | None = None
        self._current_header: MissionFrameHeader | None = None
        self._active_tag_name: str | None = None
        self._tag_tokens: list[WaypointLexToken] = []
        self._meta_tokens: list[WaypointLexToken] = []
        self._meta_depth = 0
        self._in_meta = False
        self._frame_waypoints: list[ParsedWaypointLeg] = []
        self._frame_sonars: list[SonarTelemetrySummary] = []
        self._frame_meta: dict[str, Any] = {}
        self._speculative_phase = initial_phase

    @property
    def assembly_state(self) -> FrameAssemblyState:
        return self._state

    @property
    def committed_phase(self) -> MissionPhase:
        return self._committed_phase

    @property
    def has_in_flight_frame(self) -> bool:
        return self._state in (FrameAssemblyState.READING_HEADER, FrameAssemblyState.READING_BODY)

    def sync_committed_phase(self, phase: MissionPhase) -> None:
        self._committed_phase = phase
        if not self.has_in_flight_frame:
            self._speculative_phase = phase

    def rebind_chart_version(self, new_chart_version: str) -> None:
        self._bound_chart_version = new_chart_version

    def invalidate_in_flight(
        self,
        reason: str,
        *,
        fault_code: str = "STALE_CHART_VERSION",
        byte_offset: int = 0,
        char_offset: int = 0,
    ) -> MissionFrameFault | None:
        if not self.has_in_flight_frame:
            return None
        hdr = self._current_header
        fault = MissionFrameFault(
            fault_code=fault_code,
            detail=reason,
            auv_id=hdr.auv_id if hdr else self._default_auv_id,
            chart_version=hdr.chart_version if hdr else self._bound_chart_version,
            frame_seq=hdr.seq if hdr else None,
            byte_offset=byte_offset,
            char_offset=char_offset,
            raw_fragment=f"in-flight frame seq={hdr.seq if hdr else 'pending'} invalidated",
        )
        self._reset_frame_buffers()
        self._state = FrameAssemblyState.RESYNC_WAIT
        return fault

    def advance_tokens(self, tokens: Sequence[WaypointLexToken]) -> list[FsmOutputEvent]:
        events: list[FsmOutputEvent] = []
        for tok in tokens:
            self._consume_token(tok, events)
        return events

    def _reset_frame_buffers(self) -> None:
        self._header_tokens.clear()
        self._header_open_tok = None
        self._current_header = None
        self._active_tag_name = None
        self._tag_tokens.clear()
        self._meta_tokens.clear()
        self._meta_depth = 0
        self._in_meta = False
        self._frame_waypoints.clear()
        self._frame_sonars.clear()
        self._frame_meta = {}
        self._speculative_phase = self._committed_phase

    def _emit_fault(
        self,
        code: str,
        detail: str,
        tok: WaypointLexToken,
        events: list[FsmOutputEvent],
        *,
        enter_resync: bool = True,
    ) -> None:
        hdr = self._current_header
        events.append(
            FsmOutputEvent(
                kind=FsmEventKind.FRAME_FAULT,
                fault=MissionFrameFault(
                    fault_code=code,
                    detail=detail,
                    auv_id=hdr.auv_id if hdr else self._default_auv_id,
                    chart_version=hdr.chart_version if hdr else self._bound_chart_version,
                    frame_seq=hdr.seq if hdr else None,
                    byte_offset=tok.byte_start,
                    char_offset=tok.char_start,
                    raw_fragment=tok.value[:120],
                ),
            )
        )
        self._reset_frame_buffers()
        self._state = FrameAssemblyState.RESYNC_WAIT if enter_resync else FrameAssemblyState.WAITING_FRAME

    def _consume_token(self, tok: WaypointLexToken, events: list[FsmOutputEvent]) -> None:
        kind = tok.kind

        if kind is WaypointTokenKind.EOF:
            if self.has_in_flight_frame:
                self._emit_fault(
                    "TRUNCATED_EOF_FRAME",
                    "acoustic stream ended before $END closed the active mission frame",
                    tok,
                    events,
                    enter_resync=False,
                )
            else:
                self._state = FrameAssemblyState.WAITING_FRAME
            return

        if kind is WaypointTokenKind.FRAME_OPEN:
            if self.has_in_flight_frame:
                self._emit_fault(
                    "UNCLOSED_PRIOR_FRAME",
                    "encountered new $AUV[ marker before previous frame emitted $END",
                    tok,
                    events,
                    enter_resync=False,
                )
            self._reset_frame_buffers()
            self._header_open_tok = tok
            self._state = FrameAssemblyState.READING_HEADER
            return

        if self._state in (FrameAssemblyState.WAITING_FRAME, FrameAssemblyState.RESYNC_WAIT):
            if kind is WaypointTokenKind.LEX_ERROR and self._state is FrameAssemblyState.WAITING_FRAME:
                self._emit_fault(
                    tok.error_code or "LEX_ERROR",
                    f"malformed syntax outside frame: {tok.error_code}",
                    tok,
                    events,
                    enter_resync=True,
                )
            return

        if kind is WaypointTokenKind.LEX_ERROR:
            self._emit_fault(
                tok.error_code or "LEX_ERROR",
                f"lexical fault inside frame: {tok.error_code}",
                tok,
                events,
                enter_resync=True,
            )
            return

        if self._state is FrameAssemblyState.READING_HEADER:
            if kind is WaypointTokenKind.HEADER_CLOSE:
                self._finalize_header(tok, events)
                return
            if kind is WaypointTokenKind.FRAME_END:
                self._emit_fault("UNCLOSED_HEADER", "saw $END before closing ] in header", tok, events)
                return
            self._header_tokens.append(tok)
            return

        if self._state is FrameAssemblyState.READING_BODY:
            if self._active_tag_name is not None:
                if kind is WaypointTokenKind.TAG_CLOSE:
                    self._finalize_tag(tok, events)
                    return
                if kind is WaypointTokenKind.FRAME_END:
                    self._emit_fault("UNCLOSED_TAG", f"saw $END inside open <{self._active_tag_name}> tag", tok, events)
                    return
                self._tag_tokens.append(tok)
                return

            if self._in_meta:
                if kind is WaypointTokenKind.FRAME_END:
                    self._emit_fault("UNCLOSED_META_BLOCK", "saw $END before closing metadata braces", tok, events)
                    return
                self._meta_tokens.append(tok)
                if kind is WaypointTokenKind.BRACE_OPEN:
                    self._meta_depth += 1
                elif kind is WaypointTokenKind.BRACE_CLOSE:
                    self._meta_depth -= 1
                    if self._meta_depth == 0:
                        self._finalize_metadata(tok, events)
                return

            if kind is WaypointTokenKind.TAG_OPEN:
                self._active_tag_name = tok.value.upper()
                self._tag_tokens.clear()
                return
            if kind is WaypointTokenKind.BRACE_OPEN:
                self._in_meta = True
                self._meta_depth = 1
                self._meta_tokens = [tok]
                return
            if kind is WaypointTokenKind.FRAME_END:
                self._finalize_frame(tok, events)
                return
            if kind is WaypointTokenKind.TEXT_NOISE:
                self._emit_fault("UNEXPECTED_BODY_NOISE", f"garbled token inside frame body: {tok.value[:48]}", tok, events)
                return

    def _finalize_header(self, close_tok: WaypointLexToken, events: list[FsmOutputEvent]) -> None:
        try:
            attrs = _parse_kv_tokens(self._header_tokens)
            if "seq" not in attrs:
                raise ValueError("header missing required seq attribute")
            seq = int(attrs["seq"].value.replace(",", ""))
            auv_id = attrs["auv"].value.strip() if "auv" in attrs else self._default_auv_id
            chart_ver = attrs["chart"].value.strip() if "chart" in attrs else self._bound_chart_version
            mode_hint = MissionPhase(attrs["mode"].value.upper()) if "mode" in attrs else None
            idem = attrs["idem"].value.strip() if "idem" in attrs else f"{auv_id}:{chart_ver}:seq-{seq}"
            expect_ver = int(attrs["expect_ver"].value) if "expect_ver" in attrs else None
        except (ValueError, KeyError) as exc:
            self._emit_fault("MALFORMED_HEADER", str(exc), close_tok, events)
            return

        open_tok = self._header_open_tok or close_tok
        self._current_header = MissionFrameHeader(
            seq=seq,
            auv_id=auv_id,
            chart_version=chart_ver,
            mode_hint=mode_hint,
            idempotency_key=idem,
            expected_lock_version=expect_ver,
            byte_start=open_tok.byte_start,
            char_start=open_tok.char_start,
        )
        self._speculative_phase = self._committed_phase
        self._state = FrameAssemblyState.READING_BODY

    def _finalize_tag(self, close_tok: WaypointLexToken, events: list[FsmOutputEvent]) -> None:
        tag_name = self._active_tag_name or ""
        raw_tokens = list(self._tag_tokens)
        self._active_tag_name = None
        self._tag_tokens.clear()
        hdr = self._current_header
        if hdr is None:
            self._emit_fault("MISSING_HEADER", "tag encountered without active header", close_tok, events)
            return
        try:
            attrs = _parse_kv_tokens(raw_tokens)
        except ValueError as exc:
            self._emit_fault("MALFORMED_TAG_ATTRS", f"<{tag_name}> {exc}", close_tok, events)
            return

        if tag_name == "SONAR":
            try:
                ping_raw = attrs["ping"].value.lower().replace("khz", "").strip()
                temp_raw = attrs.get("temp")
                temp_val = float(temp_raw.value.rstrip("cC")) if temp_raw else 2.0
                clarity_tok = attrs.get("clarity")
                clarity_val = float(clarity_tok.value) if clarity_tok else 1.0
                floor_tok = attrs.get("floor")
                floor_name = floor_tok.value if floor_tok else "UNKNOWN"
                summary = SonarTelemetrySummary(
                    frame_seq=hdr.seq,
                    auv_id=hdr.auv_id,
                    chart_version=hdr.chart_version,
                    ping_khz=round(float(ping_raw), 3),
                    seafloor_label=floor_name,
                    floor_char_start=floor_tok.char_start if floor_tok else close_tok.char_start,
                    floor_char_end=floor_tok.char_end if floor_tok else close_tok.char_end,
                    floor_byte_start=floor_tok.byte_start if floor_tok else close_tok.byte_start,
                    floor_byte_end=floor_tok.byte_end if floor_tok else close_tok.byte_end,
                    water_temp_c=round(temp_val, 3),
                    clarity_score=round(clarity_val, 4),
                )
            except (KeyError, ValueError) as exc:
                self._emit_fault("MALFORMED_SONAR_TAG", str(exc), close_tok, events)
                return
            self._frame_sonars.append(summary)
            events.append(FsmOutputEvent(kind=FsmEventKind.SONAR_DRAFT, sonar=summary))
            return

        if tag_name == "WP":
            if len(self._frame_waypoints) >= self._max_waypoints:
                self._emit_fault(
                    "WAYPOINT_LOOP_LIMIT",
                    f"frame exceeded maximum waypoint legs ({self._max_waypoints})",
                    close_tok,
                    events,
                )
                return
            try:
                lat = parse_coordinate_deg(attrs["lat"].value, "lat")
                lon = parse_coordinate_deg(attrs["lon"].value, "lon")
                depth_m = parse_depth_meters(attrs["depth"].value)
                phase_tok = attrs.get("phase")
                if phase_tok is not None:
                    next_phase = MissionPhase(phase_tok.value.upper())
                elif hdr.mode_hint is not None:
                    next_phase = hdr.mode_hint
                else:
                    next_phase = MissionPhase.CRUISE
                heading_deg = float(attrs["heading"].value.rstrip("°")) if "heading" in attrs else 0.0
                speed_kn = float(attrs["speed"].value.rstrip("knKN")) if "speed" in attrs else 1.5
                site_tok = attrs.get("site")
                site_name = site_tok.value if site_tok else f"WP-{hdr.seq}-{len(self._frame_waypoints)}"
            except (KeyError, ValueError) as exc:
                self._emit_fault("MALFORMED_WAYPOINT", str(exc), close_tok, events)
                return

            allowed = ALLOWED_PHASE_TRANSITIONS[self._speculative_phase]
            if next_phase not in allowed:
                self._emit_fault(
                    "ILLEGAL_PHASE_TRANSITION",
                    f"transition {self._speculative_phase.value} -> {next_phase.value} is prohibited",
                    close_tok,
                    events,
                )
                return

            leg = ParsedWaypointLeg(
                leg_index=len(self._frame_waypoints),
                phase=next_phase,
                lat=lat,
                lon=lon,
                depth_m=depth_m,
                heading_deg=round(heading_deg % 360.0, 2),
                speed_kn=round(speed_kn, 2),
                site_name=site_name,
                site_char_start=site_tok.char_start if site_tok else close_tok.char_start,
                site_char_end=site_tok.char_end if site_tok else close_tok.char_end,
                site_byte_start=site_tok.byte_start if site_tok else close_tok.byte_start,
                site_byte_end=site_tok.byte_end if site_tok else close_tok.byte_end,
            )
            self._frame_waypoints.append(leg)
            self._speculative_phase = next_phase
            return

        self._emit_fault("UNKNOWN_TAG", f"unsupported directive tag <{tag_name}>", close_tok, events)

    def _finalize_metadata(self, close_tok: WaypointLexToken, events: list[FsmOutputEvent]) -> None:
        tokens = list(self._meta_tokens)
        self._meta_tokens.clear()
        self._in_meta = False
        self._meta_depth = 0
        try:
            parsed = _parse_metadata_tokens(tokens)
        except ValueError as exc:
            self._emit_fault("MALFORMED_METADATA", str(exc), close_tok, events)
            return
        self._frame_meta.update(parsed)

    def _finalize_frame(self, end_tok: WaypointLexToken, events: list[FsmOutputEvent]) -> None:
        hdr = self._current_header
        if hdr is None:
            self._emit_fault("MISSING_HEADER", "$END without frame header", end_tok, events)
            return
        frame = AssembledMissionFrame(
            header=hdr,
            waypoints=tuple(self._frame_waypoints),
            sonar_summaries=tuple(self._frame_sonars),
            metadata=dict(self._frame_meta),
            final_phase=self._speculative_phase,
            byte_end=end_tok.byte_end,
            char_end=end_tok.char_end,
        )
        self._reset_frame_buffers()
        self._state = FrameAssemblyState.WAITING_FRAME
        events.append(FsmOutputEvent(kind=FsmEventKind.FRAME_READY, frame=frame))
