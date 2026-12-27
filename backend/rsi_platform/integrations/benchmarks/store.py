"""Persist immutable canonical snapshots in the local platform Benchmark registry."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from rsi_platform.integrations.benchmarks.snapshot import RegisteredBenchmark, validate_identity
from rsi_platform.protocols.model import canonical


class MissingBenchmark(ValueError):
    """Only an absent version can be populated from a source."""


class BenchmarkRegistry:
    def __init__(self, path: Path | None = None):
        if path is None:
            configured = os.environ.get("RSI_BENCHMARK_REGISTRY")
            default = Path.home() / ".local" / "share" / "rsi" / "benchmarks.sqlite3"
            path = Path(configured).expanduser() if configured else default
        self.path = path.resolve()

    @contextmanager
    def _connect(self, *, create=False):
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
        mode = "rw" if create else "ro"
        try:
            with closing(sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=15)) as db:
                yield db
        except sqlite3.Error as exc:
            raise ValueError(f"Cannot access Benchmark registry {self.path}: {exc}") from exc

    def _read(self, query, params):
        if not self.path.is_file():
            return []
        with self._connect() as db:
            db.execute("BEGIN")  # Keep the table name stable during a concurrent upgrade.
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "benchmark_snapshots" not in tables:
                if "benchmark_versions" not in tables:
                    return []
                # Historical read-only registries can still be replayed without mutation.
                query = query.replace("benchmark_snapshots", "benchmark_versions")
            return db.execute(query, params).fetchall()

    def register(self, snapshot: RegisteredBenchmark) -> dict:
        identity = snapshot.identity
        key = (identity["benchmark_id"], identity["version"])
        manifest, cases = canonical(snapshot.manifest), canonical(snapshot.cases)
        with self._connect(create=True) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='benchmark_versions'").fetchone():
                db.execute("ALTER TABLE benchmark_versions RENAME TO benchmark_snapshots")
            db.execute("""CREATE TABLE IF NOT EXISTS benchmark_snapshots (
                benchmark_id TEXT NOT NULL,
                version TEXT NOT NULL,
                package_digest TEXT NOT NULL,
                manifest BLOB NOT NULL,
                cases BLOB NOT NULL,
                PRIMARY KEY (benchmark_id, version)
            )""")
            inserted = db.execute("""
                INSERT INTO benchmark_snapshots (benchmark_id, version, package_digest, manifest, cases)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT (benchmark_id, version) DO NOTHING
            """, (*key, identity["package_digest"], manifest, cases)).rowcount
            if not inserted:
                previous = db.execute("""SELECT package_digest, manifest, cases FROM benchmark_snapshots
                                         WHERE benchmark_id = ? AND version = ?""", key).fetchone()
                if previous != (identity["package_digest"], manifest, cases):
                    raise ValueError(f"Benchmark {key[0]}@{key[1]} is already locked to different content; publish a new version")
        return {"state": "registered" if inserted else "existing", **identity,
                "splits": snapshot.search_snapshot().split_counts}

    def load(self, benchmark_id: str, version: str) -> RegisteredBenchmark:
        validate_identity(benchmark_id, version)
        rows = self._read("""SELECT package_digest, manifest, cases FROM benchmark_snapshots
                             WHERE benchmark_id = ? AND version = ?""", (benchmark_id, version))
        if not rows:
            raise MissingBenchmark(f"Unknown Benchmark {benchmark_id}@{version}; import that version first")
        (package_digest, manifest, cases), = rows
        snapshot = RegisteredBenchmark.from_source(json.loads(manifest), json.loads(cases))
        if (snapshot.manifest["benchmark_id"], snapshot.version, snapshot.package_digest) != (benchmark_id, version, package_digest):
            raise ValueError(f"Benchmark registry integrity check failed for {benchmark_id}@{version}")
        return snapshot

    def list(self, benchmark_id: str | None = None) -> list[dict]:
        if benchmark_id is not None:
            validate_identity(benchmark_id, "1")
        rows = self._read("""SELECT benchmark_id, version, package_digest FROM benchmark_snapshots
                             WHERE (? IS NULL OR benchmark_id = ?) ORDER BY benchmark_id, version""",
                          (benchmark_id, benchmark_id))
        return [{"benchmark_id": name, "version": version, "package_digest": package}
                for name, version, package in rows]
