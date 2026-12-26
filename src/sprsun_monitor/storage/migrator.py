"""Ordered transactional SQL migration runner with SHA-256 checksum verification."""

from __future__ import annotations

import hashlib
import importlib.resources as resources
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sprsun_monitor.storage.models import MigrationRecord

_MIGRATION_LOCK_KEY = 0x53505253_00020001  # Deterministic advisory lock key for sprsun migrations


class MigrationChecksumError(RuntimeError):
    """Raised when an already-applied SQL migration file has been modified on disk."""


@dataclass(frozen=True)
class MigrationFile:
    version: str
    sql: str
    checksum: str


def _compute_checksum(sql_text: str) -> str:
    normalized = sql_text.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def discover_migrations(
    package: str = "sprsun_monitor.storage.migrations",
) -> list[MigrationFile]:
    """Discover sorted ``*.sql`` migration files packaged under ``package``."""
    root = resources.files(package)
    entries = sorted(
        (entry for entry in root.iterdir() if entry.is_file() and entry.name.endswith(".sql")),
        key=lambda e: e.name,
    )
    migrations: list[MigrationFile] = []
    for entry in entries:
        sql = entry.read_text(encoding="utf-8")
        migrations.append(
            MigrationFile(
                version=entry.name,
                sql=sql,
                checksum=_compute_checksum(sql),
            )
        )
    return migrations


class MigrationRunner:
    """Applies numbered transactional SQL migrations recorded in `schema_migrations`."""

    def __init__(self, package: str = "sprsun_monitor.storage.migrations") -> None:
        self._package = package

    def discover(self) -> list[MigrationFile]:
        return discover_migrations(self._package)

    def migrate(self, conn: Any) -> list[str]:
        """Apply pending migrations in one transaction guarded by an advisory lock."""
        files = self.discover()
        applied_versions: list[str] = []

        with conn.transaction(), conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK_KEY,))
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    checksum TEXT NOT NULL,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            cur.execute("SELECT version, checksum FROM schema_migrations")
            existing: dict[str, str] = {str(row[0]): str(row[1]) for row in cur.fetchall()}

            for mig in files:
                if mig.version in existing:
                    if existing[mig.version] != mig.checksum:
                        raise MigrationChecksumError(
                            f"Checksum drift detected for migration {mig.version!r}: "
                            f"db={existing[mig.version]}, disk={mig.checksum}"
                        )
                    continue

                cur.execute(mig.sql)
                cur.execute(
                    "INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)",
                    (mig.version, mig.checksum),
                )
                applied_versions.append(mig.version)

        return applied_versions

    def status(self, conn: Any) -> list[MigrationRecord]:
        """Return applied/pending status for every discovered migration file."""
        files = self.discover()
        applied_map: dict[str, tuple[str, datetime | None]] = {}

        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.schema_migrations')")
            reg = cur.fetchone()
            if reg and reg[0] is not None:
                cur.execute("SELECT version, checksum, applied_at FROM schema_migrations")
                for row in cur.fetchall():
                    applied_map[str(row[0])] = (str(row[1]), row[2])

        records: list[MigrationRecord] = []
        for mig in files:
            if mig.version in applied_map:
                db_checksum, applied_at = applied_map[mig.version]
                if db_checksum != mig.checksum:
                    raise MigrationChecksumError(
                        f"Checksum drift detected for migration {mig.version!r}: "
                        f"db={db_checksum}, disk={mig.checksum}"
                    )
                records.append(
                    MigrationRecord(
                        version=mig.version,
                        checksum=mig.checksum,
                        applied=True,
                        applied_at=applied_at,
                    )
                )
            else:
                records.append(
                    MigrationRecord(
                        version=mig.version,
                        checksum=mig.checksum,
                        applied=False,
                        applied_at=None,
                    )
                )
        return records
