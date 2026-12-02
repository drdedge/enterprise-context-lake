"""Durable SQLite-backed `EventLogPort` adapter (ADR-010 / SEP-3415 alignment).

Persists monotonic, restart-safe `LakeEventEnvelope` records alongside the version ledger so
opaque cursors survive restarts and runtime adapter swaps between SQLite and OKF Markdown Vault.
Tracks retention pruning (`evicted_up_to`) so `truncated=True` is exact.

Production multi-replica note: swap this `EventLogPort` for a Redis Stream or
`fastmcp-events` `DocketEventLog` adapter without modifying `SkillContextService`, REST, or MCP.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from context_core.events import LakeEventEnvelope, validate_event_payload
from context_core.models import WallSide

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lake_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    name TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    data_epoch INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL,
    wall_side TEXT NOT NULL DEFAULT 'public_side',
    read_acl_json TEXT NOT NULL DEFAULT '["firm-all"]',
    owner_user_id TEXT
);
CREATE INDEX IF NOT EXISTS ix_lake_events_name_seq ON lake_events(name, seq);
CREATE INDEX IF NOT EXISTS ix_lake_events_epoch ON lake_events(data_epoch, seq);

CREATE TABLE IF NOT EXISTS lake_event_meta (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""


def event_log_path_for(db_path: str | Path | None) -> str:
    """Return the sidecar SQLite event log path for a store path (or `:memory:`)."""
    if db_path is None or str(db_path) == ":memory:":
        return ":memory:"
    p = Path(db_path)
    return str(p.with_name(p.name + ".events.sqlite3"))


class SqliteEventLog:
    """Thread-safe, restart-safe SQLite implementation of `EventLogPort`."""

    def __init__(self, path: str | Path = ":memory:", *, max_events: int = 50_000) -> None:
        self.path = str(path)
        self._max_events = max(1, int(max_events))
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = DELETE")
        self._conn.executescript(_SCHEMA)
        self._conn.execute(
            "INSERT OR IGNORE INTO lake_event_meta(key, value) VALUES ('evicted_up_to', 0)"
        )
        self._conn.execute(
            "INSERT OR IGNORE INTO lake_event_meta(key, value) VALUES ('latest_seq', 0)"
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @staticmethod
    def _row_to_envelope(row: sqlite3.Row) -> LakeEventEnvelope:
        return LakeEventEnvelope(
            seq=int(row["seq"]),
            event_id=str(row["event_id"]),
            name=row["name"],
            timestamp=str(row["timestamp"]),
            data_epoch=int(row["data_epoch"]),
            payload=json.loads(row["payload_json"]),
            wall_side=WallSide(str(row["wall_side"])),
            read_acl_groups=list(json.loads(row["read_acl_json"])),
            owner_user_id=row["owner_user_id"],
        )

    def _get_meta(self, key: str) -> int:
        row = self._conn.execute(
            "SELECT value FROM lake_event_meta WHERE key = ?", (key,)
        ).fetchone()
        return int(row["value"]) if row else 0

    def append(self, envelope: LakeEventEnvelope) -> LakeEventEnvelope:
        validated_payload = validate_event_payload(envelope.name, envelope.payload)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "INSERT INTO lake_events("
                    "event_id, name, timestamp, data_epoch, payload_json, wall_side, read_acl_json, owner_user_id"
                    ") VALUES (?,?,?,?,?,?,?,?)",
                    (
                        envelope.event_id,
                        envelope.name,
                        envelope.timestamp,
                        int(envelope.data_epoch),
                        json.dumps(validated_payload, sort_keys=True),
                        envelope.wall_side.value,
                        json.dumps(list(envelope.read_acl_groups)),
                        envelope.owner_user_id,
                    ),
                )
                seq = int(cur.lastrowid or 0)
                self._conn.execute(
                    "UPDATE lake_event_meta SET value = MAX(value, ?) WHERE key = 'latest_seq'",
                    (seq,),
                )
                # Enforce bounded retention and record exact eviction watermark
                cnt_row = self._conn.execute("SELECT COUNT(*) AS n FROM lake_events").fetchone()
                total = int(cnt_row["n"]) if cnt_row else 0
                if total > self._max_events:
                    excess = total - self._max_events
                    cutoff_row = self._conn.execute(
                        "SELECT MAX(seq) AS max_drop FROM ("
                        "SELECT seq FROM lake_events ORDER BY seq ASC LIMIT ?"
                        ")",
                        (excess,),
                    ).fetchone()
                    if cutoff_row and cutoff_row["max_drop"] is not None:
                        drop_seq = int(cutoff_row["max_drop"])
                        self._conn.execute("DELETE FROM lake_events WHERE seq <= ?", (drop_seq,))
                        self._conn.execute(
                            "UPDATE lake_event_meta SET value = MAX(value, ?) WHERE key = 'evicted_up_to'",
                            (drop_seq,),
                        )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return envelope.model_copy(update={"seq": seq, "payload": validated_payload})

    def latest_seq(self) -> int:
        with self._lock:
            meta_latest = self._get_meta("latest_seq")
            row = self._conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM lake_events").fetchone()
            table_latest = int(row["m"]) if row else 0
            return max(meta_latest, table_latest)

    def min_seq(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT MIN(seq) AS m FROM lake_events").fetchone()
            if row and row["m"] is not None:
                return int(row["m"])
            latest = self.latest_seq()
            return latest + 1 if latest > 0 else 0

    def query_since(
        self,
        *,
        name: str | None = None,
        since_seq: int | None = None,
        since_epoch: int | None = None,
        limit: int = 200,
    ) -> tuple[list[LakeEventEnvelope], int, bool]:
        with self._lock:
            latest = self.latest_seq()
            evicted_up_to = self._get_meta("evicted_up_to")
            truncated = False
            eff_since_seq = since_seq

            if since_seq is not None:
                if since_seq > latest:
                    truncated = True
                    eff_since_seq = 0
                elif evicted_up_to > 0 and since_seq < evicted_up_to:
                    truncated = True

            clauses: list[str] = []
            params: list[Any] = []
            if name is not None:
                clauses.append("name = ?")
                params.append(name)
            if eff_since_seq is not None:
                clauses.append("seq > ?")
                params.append(int(eff_since_seq))
            if since_epoch is not None:
                clauses.append("data_epoch > ?")
                params.append(int(since_epoch))

            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = f"SELECT * FROM lake_events {where} ORDER BY seq ASC LIMIT ?"
            params.append(max(1, int(limit)))
            rows = self._conn.execute(sql, params).fetchall()
            return [self._row_to_envelope(r) for r in rows], latest, truncated
