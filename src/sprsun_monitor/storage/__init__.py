"""TimescaleDB storage contracts, migrations, and repository."""

from sprsun_monitor.storage.migrator import MigrationChecksumError, MigrationRunner
from sprsun_monitor.storage.models import (
    VERIFIED_BOOL_FIELDS,
    VERIFIED_FLOAT_FIELDS,
    VERIFIED_INT_FIELDS,
    ConfigSnapshotRow,
    DiagnosticsBucketRow,
    DiagnosticsReport,
    DiagnosticsSummary,
    DiagnosticsTierSummary,
    FoulingBandStat,
    FoulingDayRow,
    LiveSnapshotData,
    MigrationRecord,
    PollDiagnosticRow,
    RelayBitStats,
    StorageTimeoutError,
    StorageUnavailableError,
    TelemetryBucketRow,
    TelemetryFastRow,
    WeatherHourlyRow,
    WeatherQueryResult,
)
from sprsun_monitor.storage.read_repository import ReadOnlyStorageRepository
from sprsun_monitor.storage.repository import StorageRepository

__all__ = [
    "ConfigSnapshotRow",
    "DiagnosticsBucketRow",
    "DiagnosticsReport",
    "DiagnosticsSummary",
    "DiagnosticsTierSummary",
    "FoulingBandStat",
    "FoulingDayRow",
    "LiveSnapshotData",
    "MigrationChecksumError",
    "MigrationRecord",
    "MigrationRunner",
    "PollDiagnosticRow",
    "ReadOnlyStorageRepository",
    "RelayBitStats",
    "StorageRepository",
    "StorageTimeoutError",
    "StorageUnavailableError",
    "TelemetryBucketRow",
    "TelemetryFastRow",
    "WeatherHourlyRow",
    "WeatherQueryResult",
    "VERIFIED_BOOL_FIELDS",
    "VERIFIED_FLOAT_FIELDS",
    "VERIFIED_INT_FIELDS",
]
