from __future__ import annotations

import sqlite3
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.logs import data_dir


def _default_db_path() -> Path:
    """Put the database in a writable location (not inside the frozen bundle)."""
    if getattr(sys, "frozen", False):
        # Bundled app: the platform's app data folder (see logs.data_dir)
        app_data = data_dir()
        app_data.mkdir(parents=True, exist_ok=True)
        return app_data / "octaris_log.db"
    # Dev: store in backend/
    return Path(__file__).resolve().parent.parent / "octaris_log.db"


DB_PATH = _default_db_path()

_CREATE_TABLES = """
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    filename TEXT NOT NULL,
    syringe_config TEXT NOT NULL,
    total_lines INTEGER NOT NULL,
    completed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS extrusion_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES sessions(id),
    timestamp TEXT NOT NULL,
    extrusion_rate INTEGER NOT NULL,
    lines_sent INTEGER NOT NULL
);

-- One row per sensor per temperature report. timestamp is Unix seconds
-- (UTC): compact, and range queries and charts need numbers anyway.
CREATE TABLE IF NOT EXISTS temperature_readings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp REAL NOT NULL,
    sensor TEXT NOT NULL,
    actual REAL NOT NULL,
    target REAL,
    session_id INTEGER REFERENCES sessions(id),
    -- The sensor's name when it was read: what a lab firmware channel heats
    -- changes between prints
    name TEXT
);
CREATE INDEX IF NOT EXISTS temperature_readings_timestamp ON temperature_readings (timestamp);
CREATE INDEX IF NOT EXISTS temperature_readings_session ON temperature_readings (session_id);
"""


# Columns added to sessions after the first release. init_db() adds any that
# are missing, so existing databases are migrated in place.
_SESSION_COLUMNS = {
    "nozzle_diameter": "REAL",
    "syringe_diameter": "REAL",
    "layer_height": "REAL",
    "pressurize_mm": "REAL",
    "flow_multiplier": "REAL",
    "travel_retract_multiplier": "REAL",
    "print_speed": "REAL",  # mm/s
    "source": "TEXT CHECK (source IN ('stl', 'gcode'))",
    "end_reason": "TEXT CHECK (end_reason IN ('completed', 'stopped', 'estop', 'error'))",
    "resume_line": "INTEGER",
    # Path of the file holding the print's serial traffic
    "serial_log": "TEXT",
    # 1 if the program was changed in the G-code editor before printing
    "edited": "INTEGER NOT NULL DEFAULT 0",
    # 1 if it was printed with "Print anyway": it left the bed limits
    "bed_limits_ignored": "INTEGER NOT NULL DEFAULT 0",
}

PRINT_SETTING_KEYS = (
    "nozzle_diameter",
    "syringe_diameter",
    "layer_height",
    "pressurize_mm",
    "flow_multiplier",
    "travel_retract_multiplier",
    "print_speed",
)

END_REASONS = ("completed", "stopped", "estop", "error")


# The same for temperature_readings
_TEMPERATURE_COLUMNS = {"name": "TEXT"}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, columns in (("sessions", _SESSION_COLUMNS), ("temperature_readings", _TEMPERATURE_COLUMNS)):
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def init_db(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    conn = sqlite3.connect(str(path))
    conn.executescript(_CREATE_TABLES)
    _migrate(conn)
    conn.commit()
    return conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_session(
    conn: sqlite3.Connection,
    filename: str,
    syringe_config: str,
    total_lines: int,
    source: str | None = None,
    settings: Mapping[str, object] | None = None,
    edited: bool = False,
    bed_limits_ignored: bool = False,
) -> int:
    settings = settings or {}
    columns = [
        "started_at",
        "filename",
        "syringe_config",
        "total_lines",
        "source",
        "edited",
        "bed_limits_ignored",
    ]
    values: list[Any] = [
        _now(),
        filename,
        syringe_config,
        total_lines,
        source,
        int(edited),
        int(bed_limits_ignored),
    ]
    for key in PRINT_SETTING_KEYS:
        columns.append(key)
        values.append(settings.get(key))
    placeholders = ", ".join("?" for _ in columns)
    cursor = conn.execute(
        f"INSERT INTO sessions ({', '.join(columns)}) VALUES ({placeholders})",
        values,
    )
    conn.commit()
    return cursor.lastrowid  # type: ignore


def end_session(
    conn: sqlite3.Connection,
    session_id: int,
    end_reason: str,
    resume_line: int | None = None,
) -> None:
    """End a session. `resume_line` is the line a resumable stop halted on."""
    if end_reason not in END_REASONS:
        raise ValueError(f"Invalid end_reason: {end_reason}")
    conn.execute(
        "UPDATE sessions SET ended_at = ?, completed = ?, end_reason = ?, resume_line = ? WHERE id = ?",
        (_now(), int(end_reason == "completed"), end_reason, resume_line, session_id),
    )
    conn.commit()


def set_serial_log(conn: sqlite3.Connection, session_id: int, path: str) -> None:
    conn.execute("UPDATE sessions SET serial_log = ? WHERE id = ?", (path, session_id))
    conn.commit()


def reopen_session(conn: sqlite3.Connection, session_id: int) -> None:
    """Mark an ended session as running again (a stopped print was resumed)."""
    conn.execute(
        "UPDATE sessions SET ended_at = NULL, completed = 0, end_reason = NULL, "
        "resume_line = NULL WHERE id = ?",
        (session_id,),
    )
    conn.commit()


def log_extrusion_event(
    conn: sqlite3.Connection,
    session_id: int,
    extrusion_rate: int,
    lines_sent: int,
) -> None:
    conn.execute(
        "INSERT INTO extrusion_events (session_id, timestamp, extrusion_rate, lines_sent) "
        "VALUES (?, ?, ?, ?)",
        (session_id, _now(), extrusion_rate, lines_sent),
    )
    conn.commit()


def list_sessions(conn: sqlite3.Connection, limit: int = 50) -> list[dict[str, Any]]:
    """Most recent sessions first, each with its extrusion events (oldest first)."""
    conn_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        sessions = [
            dict(row) for row in conn.execute("SELECT * FROM sessions ORDER BY id DESC LIMIT ?", (limit,))
        ]
        by_id = {s["id"]: s for s in sessions}
        for s in sessions:
            s["completed"] = bool(s["completed"])
            s["edited"] = bool(s["edited"])
            s["bed_limits_ignored"] = bool(s["bed_limits_ignored"])
            s["extrusion_events"] = []
        if by_id:
            placeholders = ", ".join("?" for _ in by_id)
            for row in conn.execute(
                "SELECT id, session_id, timestamp, extrusion_rate, lines_sent "
                f"FROM extrusion_events WHERE session_id IN ({placeholders}) ORDER BY id",
                list(by_id),
            ):
                by_id[row["session_id"]]["extrusion_events"].append(dict(row))
    finally:
        conn.row_factory = conn_factory
    return sessions


# (timestamp, sensor, actual, target, session_id, name); name is None for
# readings logged before it was kept
TemperatureRow = tuple[float, str, float, float | None, int | None, str | None]


def insert_temperature_readings(conn: sqlite3.Connection, rows: list[TemperatureRow]) -> None:
    conn.executemany(
        "INSERT INTO temperature_readings (timestamp, sensor, actual, target, session_id, name) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()


def delete_temperature_readings_before(conn: sqlite3.Connection, timestamp: float) -> int:
    """Delete readings older than `timestamp`; returns how many."""
    cursor = conn.execute("DELETE FROM temperature_readings WHERE timestamp < ?", (timestamp,))
    conn.commit()
    return cursor.rowcount


def temperature_readings(
    conn: sqlite3.Connection,
    *,
    session_id: int | None = None,
    start: float | None = None,
    end: float | None = None,
) -> list[TemperatureRow]:
    """Readings of one print session, or between two times, oldest first."""
    clauses: list[str] = []
    params: list[Any] = []
    if session_id is not None:
        clauses.append("session_id = ?")
        params.append(session_id)
    if start is not None:
        clauses.append("timestamp >= ?")
        params.append(start)
    if end is not None:
        clauses.append("timestamp <= ?")
        params.append(end)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return conn.execute(
        "SELECT timestamp, sensor, actual, target, session_id, name FROM temperature_readings "
        f"{where} ORDER BY timestamp, id",
        params,
    ).fetchall()
