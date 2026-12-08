"""SQLite WAL repository for versioned sea charts, watermarks, and idempotent waypoints."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from auv_mission_fsm.auv_chart_wal.contracts import (
    ChartNotFoundError,
    CommitOutcome,
    CommittedWaypointRecord,
    NoDiveZonePolygon,
    OptimisticLockConflictError,
    QuarantineLogEntry,
    SeaChartRevision,
    SessionCheckpointRecord,
    StaleChartVersionError,
    VehicleWatermark,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def build_default_pacific_zones() -> tuple[NoDiveZonePolygon, ...]:
    """Default West-Pacific submarine fiber corridor and hydrothermal sanctuary polygons."""
    return (
        NoDiveZonePolygon(
            zone_id="CABLE-WPAC-NORTH",
            label="西太海底主干光缆北段禁潜区",
            vertices=(
                (11.4200, 142.1000),
                (11.4200, 142.1800),
                (11.4800, 142.1800),
                (11.4800, 142.1000),
            ),
            min_depth_m=200.0,
            max_depth_m=6500.0,
            clearance_deg=0.002,
        ),
        NoDiveZonePolygon(
            zone_id="VENT-MARIANA-WEST",
            label="马里亚纳西坡热液喷口保护带",
            vertices=(
                (11.2400, 142.0200),
                (11.2400, 142.0900),
                (11.3000, 142.0900),
                (11.3000, 142.0200),
            ),
            min_depth_m=1500.0,
            max_depth_m=7000.0,
            clearance_deg=0.001,
        ),
    )


def _compute_chart_checksum(
    version_id: str,
    max_allowed_depth_m: float,
    zones: Sequence[NoDiveZonePolygon],
    horizontal_uncertainty_m: float = 0.0,
) -> str:
    canonical = json.dumps(
        {
            "version_id": version_id,
            "max_allowed_depth_m": round(float(max_allowed_depth_m), 4),
            "horizontal_uncertainty_m": round(float(horizontal_uncertainty_m), 4),
            "zones": [z.to_dict() for z in zones],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


class ChartWalRepository:
    """Thread-safe SQLite WAL persistence backend for AUV sea charts and mission commits."""

    def __init__(self, db_path: str | Path, auto_seed: bool = True) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._active_chart_cache: SeaChartRevision | None = None
        self._configure_pragmas()
        self._init_schema()
        if auto_seed:
            self.seed_default_chart()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _configure_pragmas(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS chart_versions (
                    version_id TEXT PRIMARY KEY,
                    description TEXT NOT NULL,
                    max_allowed_depth_m REAL NOT NULL,
                    zones_json TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    checksum TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS vehicle_watermarks (
                    auv_id TEXT PRIMARY KEY,
                    chart_version TEXT NOT NULL,
                    current_phase TEXT NOT NULL,
                    current_depth_m REAL NOT NULL,
                    last_lat REAL NOT NULL,
                    last_lon REAL NOT NULL,
                    last_seq INTEGER NOT NULL,
                    lock_version INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS frame_commit_ledger (
                    idempotency_key TEXT PRIMARY KEY,
                    auv_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    chart_version TEXT NOT NULL,
                    frame_seq INTEGER NOT NULL,
                    waypoint_count INTEGER NOT NULL,
                    resulting_lock_version INTEGER NOT NULL,
                    committed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS committed_waypoints (
                    leg_key TEXT PRIMARY KEY,
                    idempotency_key TEXT NOT NULL,
                    auv_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    chart_version TEXT NOT NULL,
                    frame_seq INTEGER NOT NULL,
                    leg_index INTEGER NOT NULL,
                    phase TEXT NOT NULL,
                    lat REAL NOT NULL,
                    lon REAL NOT NULL,
                    depth_m REAL NOT NULL,
                    heading_deg REAL NOT NULL,
                    speed_kn REAL NOT NULL,
                    site_name TEXT NOT NULL,
                    site_char_start INTEGER NOT NULL,
                    site_char_end INTEGER NOT NULL,
                    metadata_json TEXT NOT NULL,
                    committed_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_waypoints_auv_seq
                    ON committed_waypoints(auv_id, frame_seq, leg_index);
                CREATE TABLE IF NOT EXISTS quarantine_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    auv_id TEXT NOT NULL,
                    chart_version TEXT NOT NULL,
                    fault_code TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    raw_fragment TEXT NOT NULL,
                    byte_offset INTEGER NOT NULL,
                    char_offset INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS session_checkpoints (
                    session_id TEXT PRIMARY KEY,
                    auv_id TEXT NOT NULL,
                    bound_chart_version TEXT NOT NULL,
                    bytes_consumed INTEGER NOT NULL,
                    chars_consumed INTEGER NOT NULL,
                    frames_committed INTEGER NOT NULL,
                    frames_quarantined INTEGER NOT NULL,
                    sonar_emitted INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

    def seed_default_chart(self) -> SeaChartRevision:
        with self._lock:
            row = self._conn.execute(
                "SELECT version_id FROM chart_versions WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            if row is not None:
                return self.get_chart(str(row["version_id"]))
            return self.publish_chart_version(
                version_id="chart-v1",
                description="西太平洋深海光缆与热液区基准海图 v1",
                max_allowed_depth_m=4500.0,
                zones=build_default_pacific_zones(),
                activate=True,
            )

    def publish_chart_version(
        self,
        version_id: str,
        description: str,
        max_allowed_depth_m: float,
        zones: Sequence[NoDiveZonePolygon],
        activate: bool = True,
        horizontal_uncertainty_m: float = 0.0,
    ) -> SeaChartRevision:
        if max_allowed_depth_m <= 0.0:
            raise ValueError("max_allowed_depth_m must be positive")
        if horizontal_uncertainty_m < 0.0:
            raise ValueError("horizontal_uncertainty_m must be non-negative")
        zone_tuple = tuple(zones)
        uncertainty = float(horizontal_uncertainty_m)
        checksum = _compute_chart_checksum(
            version_id, max_allowed_depth_m, zone_tuple, uncertainty
        )
        chart_payload = {
            "horizontal_uncertainty_m": uncertainty,
            "zones": [z.to_dict() for z in zone_tuple],
        }
        zones_json = json.dumps(chart_payload, ensure_ascii=False)
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if activate:
                    self._conn.execute("UPDATE chart_versions SET is_active = 0 WHERE is_active = 1")
                self._conn.execute(
                    """
                    INSERT INTO chart_versions(
                        version_id, description, max_allowed_depth_m,
                        zones_json, is_active, checksum, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(version_id) DO UPDATE SET
                        description = excluded.description,
                        max_allowed_depth_m = excluded.max_allowed_depth_m,
                        zones_json = excluded.zones_json,
                        is_active = excluded.is_active,
                        checksum = excluded.checksum,
                        created_at = excluded.created_at
                    """,
                    (
                        version_id,
                        description,
                        float(max_allowed_depth_m),
                        zones_json,
                        1 if activate else 0,
                        checksum,
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
                self._active_chart_cache = None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return self.get_chart(version_id)

    def rollback_chart_version(self, target_version_id: str) -> SeaChartRevision:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                exists = self._conn.execute(
                    "SELECT version_id FROM chart_versions WHERE version_id = ?",
                    (target_version_id,),
                ).fetchone()
                if exists is None:
                    raise ChartNotFoundError(f"chart version not found: {target_version_id}")
                self._conn.execute("UPDATE chart_versions SET is_active = 0 WHERE is_active = 1")
                self._conn.execute(
                    "UPDATE chart_versions SET is_active = 1 WHERE version_id = ?",
                    (target_version_id,),
                )
                self._conn.execute("COMMIT")
                self._active_chart_cache = None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return self.get_chart(target_version_id)

    def _row_to_chart(self, row: sqlite3.Row) -> SeaChartRevision:
        raw_payload = json.loads(str(row["zones_json"]))
        # Backward compatibility: rows created before chart-accuracy support
        # stored a bare JSON array of zone objects rather than an envelope.
        if isinstance(raw_payload, list):
            raw_zones = raw_payload
            uncertainty = 0.0
        else:
            raw_zones = raw_payload.get("zones", ())
            uncertainty = float(raw_payload.get("horizontal_uncertainty_m", 0.0))
        zones = tuple(NoDiveZonePolygon.from_dict(item) for item in raw_zones)
        return SeaChartRevision(
            version_id=str(row["version_id"]),
            description=str(row["description"]),
            max_allowed_depth_m=float(row["max_allowed_depth_m"]),
            zones=zones,
            is_active=bool(row["is_active"]),
            created_at=str(row["created_at"]),
            checksum=str(row["checksum"]),
            horizontal_uncertainty_m=uncertainty,
        )

    def get_active_chart(self) -> SeaChartRevision:
        with self._lock:
            if self._active_chart_cache is not None:
                return self._active_chart_cache
            row = self._conn.execute(
                "SELECT * FROM chart_versions WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            if row is None:
                raise ChartNotFoundError("no active sea chart configured")
            chart = self._row_to_chart(row)
            self._active_chart_cache = chart
            return chart

    def get_chart(self, version_id: str) -> SeaChartRevision:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM chart_versions WHERE version_id = ?",
                (version_id,),
            ).fetchone()
            if row is None:
                raise ChartNotFoundError(f"chart version not found: {version_id}")
            return self._row_to_chart(row)

    def list_charts(self) -> list[SeaChartRevision]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM chart_versions ORDER BY created_at ASC, version_id ASC"
            ).fetchall()
            return [self._row_to_chart(row) for row in rows]

    def _row_to_watermark(self, row: sqlite3.Row) -> VehicleWatermark:
        return VehicleWatermark(
            auv_id=str(row["auv_id"]),
            chart_version=str(row["chart_version"]),
            current_phase=str(row["current_phase"]),
            current_depth_m=float(row["current_depth_m"]),
            last_lat=float(row["last_lat"]),
            last_lon=float(row["last_lon"]),
            last_seq=int(row["last_seq"]),
            lock_version=int(row["lock_version"]),
            updated_at=str(row["updated_at"]),
        )

    def get_vehicle_watermark(self, auv_id: str) -> VehicleWatermark | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM vehicle_watermarks WHERE auv_id = ?",
                (auv_id,),
            ).fetchone()
            return None if row is None else self._row_to_watermark(row)

    def commit_waypoint_batch(
        self,
        *,
        auv_id: str,
        session_id: str,
        chart_version: str,
        frame_seq: int,
        idempotency_key: str,
        waypoints: Sequence[CommittedWaypointRecord],
        final_phase: str,
        expected_lock_version: int | None = None,
    ) -> CommitOutcome:
        if not waypoints:
            raise ValueError("cannot commit empty waypoint batch")
        now = _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                active_row = self._conn.execute(
                    "SELECT version_id FROM chart_versions WHERE is_active = 1 LIMIT 1"
                ).fetchone()
                if active_row is None:
                    raise ChartNotFoundError("no active chart available during commit")
                active_ver = str(active_row["version_id"])
                if active_ver != chart_version:
                    raise StaleChartVersionError(chart_version, active_ver)

                existing_ledger = self._conn.execute(
                    "SELECT * FROM frame_commit_ledger WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing_ledger is not None:
                    wm_row = self._conn.execute(
                        "SELECT * FROM vehicle_watermarks WHERE auv_id = ?",
                        (auv_id,),
                    ).fetchone()
                    self._conn.execute("COMMIT")
                    watermark = self._row_to_watermark(wm_row)
                    return CommitOutcome(
                        status="DUPLICATE_IDEMPOTENT",
                        idempotency_key=idempotency_key,
                        auv_id=auv_id,
                        chart_version=str(existing_ledger["chart_version"]),
                        new_lock_version=int(existing_ledger["resulting_lock_version"]),
                        waypoint_count=int(existing_ledger["waypoint_count"]),
                        watermark=watermark,
                    )

                wm_row = self._conn.execute(
                    "SELECT * FROM vehicle_watermarks WHERE auv_id = ?",
                    (auv_id,),
                ).fetchone()
                last_wp = waypoints[-1]
                if wm_row is None:
                    if expected_lock_version is not None and expected_lock_version != 0:
                        raise OptimisticLockConflictError(auv_id, expected_lock_version, 0)
                    new_lock = 1
                    self._conn.execute(
                        """
                        INSERT INTO vehicle_watermarks(
                            auv_id, chart_version, current_phase, current_depth_m,
                            last_lat, last_lon, last_seq, lock_version, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            auv_id,
                            chart_version,
                            final_phase,
                            last_wp.depth_m,
                            last_wp.lat,
                            last_wp.lon,
                            frame_seq,
                            new_lock,
                            now,
                        ),
                    )
                else:
                    current_lock = int(wm_row["lock_version"])
                    if expected_lock_version is not None and expected_lock_version != current_lock:
                        raise OptimisticLockConflictError(auv_id, expected_lock_version, current_lock)
                    new_lock = current_lock + 1
                    cur = self._conn.execute(
                        """
                        UPDATE vehicle_watermarks
                        SET chart_version = ?, current_phase = ?, current_depth_m = ?,
                            last_lat = ?, last_lon = ?, last_seq = ?,
                            lock_version = lock_version + 1, updated_at = ?
                        WHERE auv_id = ? AND lock_version = ?
                        """,
                        (
                            chart_version,
                            final_phase,
                            last_wp.depth_m,
                            last_wp.lat,
                            last_wp.lon,
                            frame_seq,
                            now,
                            auv_id,
                            current_lock,
                        ),
                    )
                    if cur.rowcount != 1:
                        raise OptimisticLockConflictError(auv_id, current_lock, current_lock + 1)

                for wp in waypoints:
                    leg_key = f"{idempotency_key}#{wp.leg_index}"
                    self._conn.execute(
                        """
                        INSERT INTO committed_waypoints(
                            leg_key, idempotency_key, auv_id, session_id, chart_version,
                            frame_seq, leg_index, phase, lat, lon, depth_m, heading_deg,
                            speed_kn, site_name, site_char_start, site_char_end,
                            metadata_json, committed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            leg_key,
                            idempotency_key,
                            auv_id,
                            session_id,
                            chart_version,
                            frame_seq,
                            wp.leg_index,
                            wp.phase,
                            wp.lat,
                            wp.lon,
                            wp.depth_m,
                            wp.heading_deg,
                            wp.speed_kn,
                            wp.site_name,
                            wp.site_char_start,
                            wp.site_char_end,
                            json.dumps(wp.metadata, ensure_ascii=False, sort_keys=True),
                            now,
                        ),
                    )
                self._conn.execute(
                    """
                    INSERT INTO frame_commit_ledger(
                        idempotency_key, auv_id, session_id, chart_version,
                        frame_seq, waypoint_count, resulting_lock_version, committed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        idempotency_key,
                        auv_id,
                        session_id,
                        chart_version,
                        frame_seq,
                        len(waypoints),
                        new_lock,
                        now,
                    ),
                )
                updated_row = self._conn.execute(
                    "SELECT * FROM vehicle_watermarks WHERE auv_id = ?",
                    (auv_id,),
                ).fetchone()
                self._conn.execute("COMMIT")
                self._active_chart_cache = None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        return CommitOutcome(
            status="COMMITTED",
            idempotency_key=idempotency_key,
            auv_id=auv_id,
            chart_version=chart_version,
            new_lock_version=new_lock,
            waypoint_count=len(waypoints),
            watermark=self._row_to_watermark(updated_row),
        )

    def record_quarantine(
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
    ) -> QuarantineLogEntry:
        now = _utc_now()
        fragment = raw_fragment[:320]
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO quarantine_events(
                        session_id, auv_id, chart_version, fault_code,
                        detail, raw_fragment, byte_offset, char_offset, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        auv_id,
                        chart_version,
                        fault_code,
                        detail,
                        fragment,
                        int(byte_offset),
                        int(char_offset),
                        now,
                    ),
                )
                event_id = int(cur.lastrowid)
                self._conn.execute("COMMIT")
                self._active_chart_cache = None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return QuarantineLogEntry(
            event_id=event_id,
            session_id=session_id,
            auv_id=auv_id,
            chart_version=chart_version,
            fault_code=fault_code,
            detail=detail,
            raw_fragment=fragment,
            byte_offset=int(byte_offset),
            char_offset=int(char_offset),
            created_at=now,
        )

    def save_session_checkpoint(self, record: SessionCheckpointRecord) -> None:
        now = record.updated_at or _utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO session_checkpoints(
                        session_id, auv_id, bound_chart_version, bytes_consumed,
                        chars_consumed, frames_committed, frames_quarantined,
                        sonar_emitted, status, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        bound_chart_version = excluded.bound_chart_version,
                        bytes_consumed = excluded.bytes_consumed,
                        chars_consumed = excluded.chars_consumed,
                        frames_committed = excluded.frames_committed,
                        frames_quarantined = excluded.frames_quarantined,
                        sonar_emitted = excluded.sonar_emitted,
                        status = excluded.status,
                        updated_at = excluded.updated_at
                    """,
                    (
                        record.session_id,
                        record.auv_id,
                        record.bound_chart_version,
                        record.bytes_consumed,
                        record.chars_consumed,
                        record.frames_committed,
                        record.frames_quarantined,
                        record.sonar_emitted,
                        record.status,
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
                self._active_chart_cache = None
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def get_session_checkpoint(self, session_id: str) -> SessionCheckpointRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM session_checkpoints WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            return SessionCheckpointRecord(
                session_id=str(row["session_id"]),
                auv_id=str(row["auv_id"]),
                bound_chart_version=str(row["bound_chart_version"]),
                bytes_consumed=int(row["bytes_consumed"]),
                chars_consumed=int(row["chars_consumed"]),
                frames_committed=int(row["frames_committed"]),
                frames_quarantined=int(row["frames_quarantined"]),
                sonar_emitted=int(row["sonar_emitted"]),
                status=str(row["status"]),
                updated_at=str(row["updated_at"]),
            )

    def list_committed_waypoints(
        self, auv_id: str | None = None, limit: int = 200
    ) -> list[CommittedWaypointRecord]:
        with self._lock:
            if auv_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM committed_waypoints
                    WHERE auv_id = ?
                    ORDER BY frame_seq ASC, leg_index ASC
                    LIMIT ?
                    """,
                    (auv_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM committed_waypoints
                    ORDER BY committed_at ASC, frame_seq ASC, leg_index ASC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()
            return [
                CommittedWaypointRecord(
                    idempotency_key=str(r["idempotency_key"]),
                    auv_id=str(r["auv_id"]),
                    session_id=str(r["session_id"]),
                    chart_version=str(r["chart_version"]),
                    frame_seq=int(r["frame_seq"]),
                    leg_index=int(r["leg_index"]),
                    phase=str(r["phase"]),
                    lat=float(r["lat"]),
                    lon=float(r["lon"]),
                    depth_m=float(r["depth_m"]),
                    heading_deg=float(r["heading_deg"]),
                    speed_kn=float(r["speed_kn"]),
                    site_name=str(r["site_name"]),
                    site_char_start=int(r["site_char_start"]),
                    site_char_end=int(r["site_char_end"]),
                    metadata=json.loads(str(r["metadata_json"])),
                    committed_at=str(r["committed_at"]),
                )
                for r in rows
            ]

    def list_quarantine_events(
        self, session_id: str | None = None, limit: int = 200
    ) -> list[QuarantineLogEntry]:
        with self._lock:
            if session_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM quarantine_events
                    WHERE session_id = ?
                    ORDER BY event_id ASC
                    LIMIT ?
                    """,
                    (session_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM quarantine_events ORDER BY event_id ASC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [
                QuarantineLogEntry(
                    event_id=int(r["event_id"]),
                    session_id=str(r["session_id"]),
                    auv_id=str(r["auv_id"]),
                    chart_version=str(r["chart_version"]),
                    fault_code=str(r["fault_code"]),
                    detail=str(r["detail"]),
                    raw_fragment=str(r["raw_fragment"]),
                    byte_offset=int(r["byte_offset"]),
                    char_offset=int(r["char_offset"]),
                    created_at=str(r["created_at"]),
                )
                for r in rows
            ]

    def wal_mode_status(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def close(self) -> None:
        with self._lock:
            self._conn.close()
