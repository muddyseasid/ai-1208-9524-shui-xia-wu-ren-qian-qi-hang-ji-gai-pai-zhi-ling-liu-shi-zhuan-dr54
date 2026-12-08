"""Public exports for the SQLite WAL sea-chart and mission watermark repository."""

from auv_mission_fsm.auv_chart_wal.contracts import (
    ChartNotFoundError,
    ChartWalError,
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
from auv_mission_fsm.auv_chart_wal.service import (
    ChartWalRepository,
    build_default_pacific_zones,
)

__all__ = [
    "ChartNotFoundError",
    "ChartWalError",
    "ChartWalRepository",
    "CommitOutcome",
    "CommittedWaypointRecord",
    "NoDiveZonePolygon",
    "OptimisticLockConflictError",
    "QuarantineLogEntry",
    "SeaChartRevision",
    "SessionCheckpointRecord",
    "StaleChartVersionError",
    "VehicleWatermark",
    "build_default_pacific_zones",
]
