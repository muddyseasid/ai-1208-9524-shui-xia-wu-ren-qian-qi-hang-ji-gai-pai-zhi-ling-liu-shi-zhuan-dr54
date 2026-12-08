"""Stdlib ThreadingHTTPServer API for AUV acoustic mission sessions and sea charts."""

from __future__ import annotations

import base64
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from typing import Any
from urllib.parse import parse_qs, urlparse

from auv_mission_fsm.acoustic_link_intake import (
    AcousticIntakeError,
    ChartBindingStaleError,
    SessionBackpressureError,
    SessionClosedError,
    SessionNotFoundError,
)
from auv_mission_fsm.auv_chart_wal import ChartNotFoundError, NoDiveZonePolygon
from auv_mission_fsm.coordinator import MissionPipelineCoordinator
from auv_mission_fsm.utf8_seafloor_stitch import FallbackMode

ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness probe and WAL status"},
    {"method": "GET", "path": "/routes", "summary": "Registered HTTP API endpoints"},
    {"method": "GET", "path": "/api/v1/charts", "summary": "List versioned bathymetric sea charts"},
    {"method": "POST", "path": "/api/v1/charts", "summary": "Publish a new sea-chart version and isolate stale sessions"},
    {"method": "POST", "path": "/api/v1/charts/rollback", "summary": "Roll back active sea chart and isolate stale sessions"},
    {"method": "GET", "path": "/api/v1/sessions", "summary": "List acoustic stream sessions and buffer metrics"},
    {"method": "POST", "path": "/api/v1/sessions", "summary": "Open an isolated AUV acoustic stream session"},
    {"method": "POST", "path": "/api/v1/sessions/{session_id}/chunks", "summary": "Ingest a raw acoustic chunk and return incremental events"},
    {"method": "POST", "path": "/api/v1/sessions/{session_id}/finish", "summary": "Flush EOF, quarantine incomplete frames, and close session"},
    {"method": "POST", "path": "/api/v1/sessions/{session_id}/rebind", "summary": "Rebind a chart-stale session to the active sea chart"},
    {"method": "GET", "path": "/api/v1/sessions/{session_id}/receipts", "summary": "Reconcile per-leg verdicts with atomic WAL persistence receipts"},
    {"method": "GET", "path": "/api/v1/vehicles/{auv_id}/waypoints", "summary": "Query committed waypoints and watermark for an AUV"},
    {"method": "GET", "path": "/api/v1/quarantine", "summary": "Query quarantined acoustic frames and fault breakdown"},
]


class AuvMissionHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound to a MissionPipelineCoordinator instance."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        coordinator: MissionPipelineCoordinator,
    ) -> None:
        self.coordinator = coordinator
        super().__init__(server_address, AuvMissionRequestHandler)


class AuvMissionRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP handler exposing stream intake, chart versioning, and waypoint audits."""

    server: AuvMissionHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        if length > 2 * 1024 * 1024:
            raise ValueError("request body exceeds 2 MiB limit")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        coord = self.server.coordinator

        try:
            if path == "/healthz":
                active = coord.chart_repo.get_active_chart()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "service": "auv_mission_fsm",
                        "active_chart": active.version_id,
                        "wal_mode": coord.chart_repo.wal_mode_status(),
                        "policy_counters": coord.helm_policy.counters().to_dict(),
                    },
                )
                return

            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"ok": True, "routes": ROUTE_CATALOG})
                return

            if path == "/api/v1/charts":
                charts = [c.to_dict() for c in coord.chart_repo.list_charts()]
                active = coord.chart_repo.get_active_chart()
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, "active_version": active.version_id, "charts": charts},
                )
                return

            if path == "/api/v1/sessions":
                sessions = [s.to_dict() for s in coord.intake.list_sessions()]
                self._send_json(HTTPStatus.OK, {"ok": True, "sessions": sessions})
                return

            if path == "/api/v1/quarantine":
                sid = query.get("session_id", [None])[0]
                limit = int(query.get("limit", ["100"])[0])
                items = [
                    q.to_dict()
                    for q in coord.sonar_jail.list_persisted_quarantine(session_id=sid, limit=limit)
                ]
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "count": len(items),
                        "fault_counts": coord.sonar_jail.fault_counts_by_code(),
                        "events": items,
                    },
                )
                return

            parts = [seg for seg in path.split("/") if seg]
            if (
                len(parts) == 5
                and parts[:3] == ["api", "v1", "sessions"]
                and parts[4] == "receipts"
            ):
                session_id = parts[3]
                receipts = coord.get_frame_receipts(session_id)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "session_id": session_id,
                        "count": len(receipts),
                        "receipts": receipts,
                    },
                )
                return

            if len(parts) == 5 and parts[:3] == ["api", "v1", "vehicles"] and parts[4] == "waypoints":
                auv_id = parts[3]
                wm = coord.chart_repo.get_vehicle_watermark(auv_id)
                wps = [w.to_dict() for w in coord.chart_repo.list_committed_waypoints(auv_id)]
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "auv_id": auv_id,
                        "watermark": wm.to_dict() if wm else None,
                        "waypoints": wps,
                    },
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"route not found: {path}"})
        except (SessionNotFoundError, ChartNotFoundError) as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
        except (KeyError, ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        coord = self.server.coordinator

        try:
            body = self._read_json_body()
            if path == "/api/v1/charts":
                version_id = str(body["version_id"]).strip()
                description = str(body.get("description", version_id))
                max_depth = float(body["max_allowed_depth_m"])
                zones = [NoDiveZonePolygon.from_dict(z) for z in body.get("zones", ())]
                uncertainty = float(body.get("horizontal_uncertainty_m", 0.0))
                result = coord.publish_chart_and_isolate(
                    version_id=version_id,
                    description=description,
                    max_allowed_depth_m=max_depth,
                    zones=zones,
                    horizontal_uncertainty_m=uncertainty,
                )
                self._send_json(HTTPStatus.CREATED, {"ok": True, **result})
                return

            if path == "/api/v1/charts/rollback":
                target = str(body["target_version_id"]).strip()
                result = coord.rollback_chart_and_isolate(target)
                self._send_json(HTTPStatus.OK, {"ok": True, **result})
                return

            if path == "/api/v1/sessions":
                session_id = str(body["session_id"]).strip()
                auv_id = str(body["auv_id"]).strip()
                chart_ver = body.get("chart_version")
                fb = FallbackMode(str(body.get("fallback_mode", "replace")).lower())
                max_buf = int(body["max_buffer_bytes"]) if "max_buffer_bytes" in body else None
                stats = coord.open_mission_session(
                    session_id,
                    auv_id,
                    chart_version=str(chart_ver) if chart_ver is not None else None,
                    fallback_mode=fb,
                    max_buffer_bytes=max_buf,
                )
                self._send_json(HTTPStatus.CREATED, {"ok": True, "session": stats.to_dict()})
                return

            parts = [seg for seg in path.split("/") if seg]
            if len(parts) == 5 and parts[:3] == ["api", "v1", "sessions"]:
                session_id = parts[3]
                action = parts[4]
                if action == "chunks":
                    if "chunk_b64" in body:
                        raw = base64.b64decode(str(body["chunk_b64"]))
                    elif "chunk_text" in body:
                        raw = str(body["chunk_text"]).encode("utf-8")
                    else:
                        raise ValueError("must provide 'chunk_b64' or 'chunk_text'")
                    events = coord.feed_chunk(session_id, raw)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "session_id": session_id,
                            "bytes_accepted": len(raw),
                            "events": events,
                        },
                    )
                    return

                if action == "finish":
                    events = coord.finish_session(session_id)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "session_id": session_id, "events": events},
                    )
                    return

                if action == "rebind":
                    stats = coord.rebind_session(session_id)
                    self._send_json(HTTPStatus.OK, {"ok": True, "session": stats.to_dict()})
                    return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"route not found: {path}"})
        except (KeyError, ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
        except (SessionNotFoundError, ChartNotFoundError) as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": str(exc)})
        except SessionBackpressureError as exc:
            self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": str(exc)})
        except (ChartBindingStaleError, SessionClosedError, AcousticIntakeError) as exc:
            self._send_json(HTTPStatus.CONFLICT, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})


def create_http_server(
    coordinator: MissionPipelineCoordinator,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
) -> AuvMissionHttpServer:
    """Create a configured ThreadingHTTPServer listening on host:port."""
    return AuvMissionHttpServer((host, port), coordinator)
