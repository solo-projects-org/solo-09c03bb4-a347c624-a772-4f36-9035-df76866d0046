"""SQLite persistence for a single-trial paper-machine analysis.

Tables
------
``trials``
    One row per trial, holding the max lag configured at creation.
``readings``
    The two raw minute series (``steam_flow`` and ``moisture``).  A reading is
    either a value or explicitly missing.
``sample_points``
    Derived state: one row per moisture minute that has a complete set of
    pairs (moisture(t) with steam(t-k) for k = 0..max_lag).  The row keeps the
    moisture value and the steam values for every lag.
``trial_summary``
    The materialized summary: shared sample count and the Pearson coefficient
    per lag.  Analysis queries read only this table.
``roll_segments``
    The one-time registered roll split of a trial: ordered rolls with
    half-open ``[start_minute, end_minute)`` UTC intervals; adjacent rolls
    share one boundary.
``roll_summary``
    Materialized per-roll QC summary of the moisture series: total minutes,
    measured/minute counts, measured sum and mean (NULL mean when no measured
    minute).  Kept in sync with reading writes and adjusted by corrections.
``roll_corrections``
    Audit trail of cut corrections, including rejected attempts.

The summary is rebuilt from ``sample_points`` inside the same transaction that
writes raw readings, so readings and summary always become visible together and
a failed write rolls everything back.  Roll summaries are refreshed in that
same transaction; a boundary correction updates the shared boundary and the
two affected roll summaries atomically.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS trials (
    trial_id   TEXT PRIMARY KEY,
    max_lag    INTEGER NOT NULL CHECK (max_lag BETWEEN 1 AND 30),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trial_summary (
    trial_id          TEXT PRIMARY KEY REFERENCES trials(trial_id) ON DELETE CASCADE,
    sample_count      INTEGER NOT NULL,
    correlations_json TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS readings (
    trial_id   TEXT NOT NULL REFERENCES trials(trial_id) ON DELETE CASCADE,
    series     TEXT NOT NULL CHECK (series IN ('steam_flow', 'moisture')),
    minute     TEXT NOT NULL,
    value      REAL,
    missing    INTEGER NOT NULL DEFAULT 0 CHECK (missing IN (0, 1)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (trial_id, series, minute)
);

CREATE INDEX IF NOT EXISTS idx_readings_trial_minute
    ON readings (trial_id, minute);

CREATE TABLE IF NOT EXISTS sample_points (
    trial_id   TEXT NOT NULL REFERENCES trials(trial_id) ON DELETE CASCADE,
    minute     TEXT NOT NULL,
    moisture   REAL NOT NULL,
    steam_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (trial_id, minute)
);

-- Roll splitting (分卷).  A session registers its continuous production once:
-- an ordered list of rolls.  Roll i covers the half-open minute interval
-- [start_minute, end_minute): the start boundary is included, the end
-- boundary belongs to the next roll.  Adjacent rolls share one boundary
-- (front.end_minute == back.start_minute).
CREATE TABLE IF NOT EXISTS roll_segments (
    trial_id      TEXT NOT NULL REFERENCES trials(trial_id) ON DELETE CASCADE,
    roll_id       TEXT NOT NULL,
    position      INTEGER NOT NULL,
    start_minute  TEXT NOT NULL,
    end_minute    TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (trial_id, roll_id),
    UNIQUE (trial_id, position)
);

-- Materialized QC roll summary.  kept in the same transaction as the raw
-- reading writes that feed it, and adjusted in place by boundary corrections.
-- missing_minutes = total_minutes - measured_minutes, so both unrecorded
-- minutes and explicitly marked-missing minutes count as missing.
CREATE TABLE IF NOT EXISTS roll_summary (
    trial_id         TEXT NOT NULL REFERENCES trials(trial_id) ON DELETE CASCADE,
    roll_id          TEXT NOT NULL,
    total_minutes    INTEGER NOT NULL CHECK (total_minutes >= 0),
    measured_minutes INTEGER NOT NULL CHECK (measured_minutes >= 0),
    missing_minutes  INTEGER NOT NULL CHECK (missing_minutes >= 0),
    measured_sum     REAL NOT NULL DEFAULT 0,
    mean_moisture    REAL,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (trial_id, roll_id),
    FOREIGN KEY (trial_id, roll_id)
        REFERENCES roll_segments (trial_id, roll_id) ON DELETE CASCADE
);

-- Audit trail for cut corrections, including rejected attempts (those are
-- written in a separate transaction after the failed apply is rolled back).
CREATE TABLE IF NOT EXISTS roll_corrections (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    trial_id          TEXT NOT NULL REFERENCES trials(trial_id) ON DELETE CASCADE,
    front_roll_id     TEXT NOT NULL,
    back_roll_id      TEXT NOT NULL,
    seen_at           TEXT NOT NULL,
    new_at            TEXT NOT NULL,
    old_boundary_at   TEXT,
    transferred_start TEXT,
    transferred_end   TEXT,
    transfer_minutes  INTEGER,
    direction         TEXT CHECK (direction IN
                        ('front_to_back', 'back_to_front', 'noop')),
    status            TEXT NOT NULL CHECK (status IN ('applied', 'rejected')),
    reason            TEXT,
    detail_json       TEXT,
    created_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_roll_corrections_trial
    ON roll_corrections (trial_id, id);
"""

SERIES = ("steam_flow", "moisture")
STEAM = "steam_flow"
MOISTURE = "moisture"


class Store:
    """Small SQLite wrapper shared by the FastAPI process.

    FastAPI runs sync endpoints in a thread pool, so a single connection is
    guarded by an RLock.  ``transaction()`` uses ``BEGIN IMMEDIATE`` to make a
    write atomic; ``snapshot()`` gives consistent reads for the analysis query.
    """

    def __init__(self, path: str, *, journal_mode: str = "WAL") -> None:
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None, timeout=30
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(f"PRAGMA journal_mode={journal_mode}")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    @contextlib.contextmanager
    def snapshot(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    # -- trials ---------------------------------------------------------
    def insert_trial(
        self, conn: sqlite3.Connection, trial_id: str, max_lag: int, now: str
    ) -> None:
        conn.execute(
            "INSERT INTO trials (trial_id, max_lag, created_at) VALUES (?, ?, ?)",
            (trial_id, max_lag, now),
        )
        conn.execute(
            "INSERT INTO trial_summary "
            "(trial_id, sample_count, correlations_json, updated_at) "
            "VALUES (?, 0, ?, ?)",
            (trial_id, json.dumps([None] * (max_lag + 1)), now),
        )

    def fetch_trial(
        self, conn: sqlite3.Connection, trial_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT trial_id, max_lag, created_at FROM trials WHERE trial_id = ?",
            (trial_id,),
        ).fetchone()

    def fetch_summary(
        self, conn: sqlite3.Connection, trial_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT sample_count, correlations_json, updated_at "
            "FROM trial_summary WHERE trial_id = ?",
            (trial_id,),
        ).fetchone()

    # -- raw readings ---------------------------------------------------
    def upsert_reading(
        self,
        conn: sqlite3.Connection,
        trial_id: str,
        series: str,
        minute: str,
        value: float | None,
        missing: bool,
        now: str,
    ) -> None:
        conn.execute(
            "INSERT INTO readings "
            "(trial_id, series, minute, value, missing, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (trial_id, series, minute) DO UPDATE SET "
            "value = excluded.value, missing = excluded.missing, "
            "updated_at = excluded.updated_at",
            (trial_id, series, minute, value, 1 if missing else 0, now),
        )

    def read_raw_window(
        self,
        conn: sqlite3.Connection,
        trial_id: str,
        start: str,
        end: str,
    ) -> dict[str, dict[str, float | None]]:
        """Return raw records in [start, end] only (inclusive).

        Missing records are mapped to ``None``; a minute that has no row at all
        is simply absent from the dict.  This is the only place that reads the
        raw ``readings`` table during mutations.
        """
        rows = conn.execute(
            "SELECT series, minute, value, missing FROM readings "
            "WHERE trial_id = ? AND minute BETWEEN ? AND ?",
            (trial_id, start, end),
        ).fetchall()
        out: dict[str, dict[str, float | None]] = {"steam_flow": {}, "moisture": {}}
        for row in rows:
            out[row["series"]][row["minute"]] = (
                None if row["missing"] else row["value"]
            )
        return out

    # -- sample points / summary ---------------------------------------
    def delete_sample_points(
        self, conn: sqlite3.Connection, trial_id: str, minutes: list[str]
    ) -> None:
        conn.executemany(
            "DELETE FROM sample_points WHERE trial_id = ? AND minute = ?",
            [(trial_id, minute) for minute in minutes],
        )

    def insert_sample_point(
        self,
        conn: sqlite3.Connection,
        trial_id: str,
        minute: str,
        moisture: float,
        steam_values: list[float],
        now: str,
    ) -> None:
        conn.execute(
            "INSERT INTO sample_points "
            "(trial_id, minute, moisture, steam_json, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (trial_id, minute, moisture, json.dumps(steam_values), now),
        )

    def list_sample_points(
        self, conn: sqlite3.Connection, trial_id: str
    ) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT minute, moisture, steam_json FROM sample_points "
            "WHERE trial_id = ? ORDER BY minute",
            (trial_id,),
        ).fetchall()

    def update_summary(
        self,
        conn: sqlite3.Connection,
        trial_id: str,
        sample_count: int,
        correlations: list[float | None],
        now: str,
    ) -> None:
        conn.execute(
            "UPDATE trial_summary SET sample_count = ?, correlations_json = ?, "
            "updated_at = ? WHERE trial_id = ?",
            (sample_count, json.dumps(correlations), now, trial_id),
        )

    # -- roll split ------------------------------------------------------
    def count_roll_segments(self, conn: sqlite3.Connection, trial_id: str) -> int:
        return int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM roll_segments WHERE trial_id = ?",
                (trial_id,),
            ).fetchone()["n"]
        )

    def insert_roll_segment(
        self,
        conn: sqlite3.Connection,
        trial_id: str,
        roll_id: str,
        position: int,
        start_minute: str,
        end_minute: str,
        now: str,
    ) -> None:
        conn.execute(
            "INSERT INTO roll_segments "
            "(trial_id, roll_id, position, start_minute, end_minute, "
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (trial_id, roll_id, position, start_minute, end_minute, now, now),
        )

    def fetch_roll_segments(
        self, conn: sqlite3.Connection, trial_id: str
    ) -> list[sqlite3.Row]:
        """All segments of a trial in production order."""
        return conn.execute(
            "SELECT roll_id, position, start_minute, end_minute "
            "FROM roll_segments WHERE trial_id = ? ORDER BY position",
            (trial_id,),
        ).fetchall()

    def fetch_roll_segment(
        self, conn: sqlite3.Connection, trial_id: str, roll_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT roll_id, position, start_minute, end_minute "
            "FROM roll_segments WHERE trial_id = ? AND roll_id = ?",
            (trial_id, roll_id),
        ).fetchone()

    def fetch_roll_summary(
        self, conn: sqlite3.Connection, trial_id: str, roll_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT roll_id, total_minutes, measured_minutes, missing_minutes, "
            "measured_sum, mean_moisture, updated_at "
            "FROM roll_summary WHERE trial_id = ? AND roll_id = ?",
            (trial_id, roll_id),
        ).fetchone()

    def upsert_roll_summary(
        self,
        conn: sqlite3.Connection,
        trial_id: str,
        roll_id: str,
        total_minutes: int,
        measured_minutes: int,
        missing_minutes: int,
        measured_sum: float,
        mean_moisture: float | None,
        now: str,
    ) -> None:
        conn.execute(
            "INSERT INTO roll_summary "
            "(trial_id, roll_id, total_minutes, measured_minutes, "
            " missing_minutes, measured_sum, mean_moisture, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (trial_id, roll_id) DO UPDATE SET "
            "total_minutes = excluded.total_minutes, "
            "measured_minutes = excluded.measured_minutes, "
            "missing_minutes = excluded.missing_minutes, "
            "measured_sum = excluded.measured_sum, "
            "mean_moisture = excluded.mean_moisture, "
            "updated_at = excluded.updated_at",
            (
                trial_id,
                roll_id,
                total_minutes,
                measured_minutes,
                missing_minutes,
                measured_sum,
                mean_moisture,
                now,
            ),
        )

    def fetch_rolls_with_summary(
        self, conn: sqlite3.Connection, trial_id: str
    ) -> list[sqlite3.Row]:
        """Segments joined to their materialized summaries, in order."""
        return conn.execute(
            "SELECT s.roll_id AS roll_id, s.position AS position, "
            "       s.start_minute AS start_minute, s.end_minute AS end_minute, "
            "       g.total_minutes AS total_minutes, "
            "       g.measured_minutes AS measured_minutes, "
            "       g.missing_minutes AS missing_minutes, "
            "       g.measured_sum AS measured_sum, "
            "       g.mean_moisture AS mean_moisture, "
            "       g.updated_at AS updated_at "
            "FROM roll_segments s "
            "LEFT JOIN roll_summary g "
            "  ON g.trial_id = s.trial_id AND g.roll_id = s.roll_id "
            "WHERE s.trial_id = ? ORDER BY s.position",
            (trial_id,),
        ).fetchall()

    def roll_moisture_stats(
        self,
        conn: sqlite3.Connection,
        trial_id: str,
        start_minute: str,
        end_minute: str,
    ) -> tuple[int, float]:
        """Aggregate measured moisture over the half-open interval [start, end).

        Only rows with ``missing = 0`` and a non-null value are measured;
        minutes without a row and rows flagged missing contribute nothing and
        are counted as missing by the caller via the interval length.
        """
        row = conn.execute(
            "SELECT COUNT(*) AS measured, "
            "       COALESCE(SUM(value), 0.0) AS measured_sum "
            "FROM readings "
            "WHERE trial_id = ? AND series = 'moisture' "
            "  AND minute >= ? AND minute < ? "
            "  AND missing = 0 AND value IS NOT NULL",
            (trial_id, start_minute, end_minute),
        ).fetchone()
        return int(row["measured"]), float(row["measured_sum"])

    def move_roll_boundary(
        self,
        conn: sqlite3.Connection,
        trial_id: str,
        front_roll_id: str,
        back_roll_id: str,
        new_boundary: str,
        now: str,
    ) -> None:
        """Move the shared boundary: front's end and back's start together."""
        conn.execute(
            "UPDATE roll_segments SET end_minute = ?, updated_at = ? "
            "WHERE trial_id = ? AND roll_id = ?",
            (new_boundary, now, trial_id, front_roll_id),
        )
        conn.execute(
            "UPDATE roll_segments SET start_minute = ?, updated_at = ? "
            "WHERE trial_id = ? AND roll_id = ?",
            (new_boundary, now, trial_id, back_roll_id),
        )

    def insert_correction(
        self, conn: sqlite3.Connection, record: dict[str, object]
    ) -> int:
        cursor = conn.execute(
            "INSERT INTO roll_corrections "
            "(trial_id, front_roll_id, back_roll_id, seen_at, new_at, "
            " old_boundary_at, transferred_start, transferred_end, "
            " transfer_minutes, direction, status, reason, detail_json, "
            " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record["trial_id"],
                record["front_roll_id"],
                record["back_roll_id"],
                record["seen_at"],
                record["new_at"],
                record.get("old_boundary_at"),
                record.get("transferred_start"),
                record.get("transferred_end"),
                record.get("transfer_minutes"),
                record.get("direction"),
                record["status"],
                record.get("reason"),
                record.get("detail_json"),
                record["created_at"],
            ),
        )
        return int(cursor.lastrowid)

    def list_corrections(
        self, conn: sqlite3.Connection, trial_id: str
    ) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT id, trial_id, front_roll_id, back_roll_id, seen_at, new_at, "
            "       old_boundary_at, transferred_start, transferred_end, "
            "       transfer_minutes, direction, status, reason, detail_json, "
            "       created_at "
            "FROM roll_corrections WHERE trial_id = ? ORDER BY id",
            (trial_id,),
        ).fetchall()
