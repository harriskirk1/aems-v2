"""
SQLite storage for AEMS v2.

Four tables, all keyed by (date TEXT, slot INTEGER 0-47):
    agile_prices  — Octopus Agile half-hourly prices
    solcast_data  — Solcast PV generation estimates
    fox_battery   — FoxESS battery SOC readings
    schedules     — computed work-mode schedule

Idempotency: has_agile/has_solcast/has_fox return True only when a full
48-slot day is stored, so the fetch commands skip completed days.
fox_battery uses upsert (INSERT OR REPLACE) so today's live readings
accumulate across multiple runs without wiping earlier slots.
"""

import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).parent / "aems.db"

_SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS agile_prices (
    date        TEXT    NOT NULL,
    slot        INTEGER NOT NULL,
    slot_start  TEXT    NOT NULL,
    price_pence REAL    NOT NULL,
    PRIMARY KEY (date, slot)
);

CREATE TABLE IF NOT EXISTS solcast_data (
    date       TEXT    NOT NULL,
    slot       INTEGER NOT NULL,
    slot_start TEXT    NOT NULL,
    pv_kwh     REAL    NOT NULL,
    PRIMARY KEY (date, slot)
);

CREATE TABLE IF NOT EXISTS fox_battery (
    date       TEXT    NOT NULL,
    slot       INTEGER NOT NULL,
    slot_start TEXT    NOT NULL,
    soc_pct    REAL    NOT NULL,
    PRIMARY KEY (date, slot)
);

CREATE TABLE IF NOT EXISTS fox_actuals (
    date       TEXT    NOT NULL,
    slot       INTEGER NOT NULL,
    slot_start TEXT    NOT NULL,
    soc_pct    REAL,
    pv_kwh     REAL,
    export_kwh REAL,
    load_kwh   REAL,
    PRIMARY KEY (date, slot)
);

CREATE TABLE IF NOT EXISTS schedules (
    date          TEXT    NOT NULL,
    slot          INTEGER NOT NULL,
    slot_start    TEXT    NOT NULL,
    work_mode     TEXT    NOT NULL,
    reason        TEXT,
    projected_soc REAL,
    price_pence   REAL,
    pv_kwh        REAL,
    load_kwh      REAL,
    export_kwh    REAL,
    PRIMARY KEY (date, slot)
);

CREATE TABLE IF NOT EXISTS api_events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT    NOT NULL,
    api      TEXT    NOT NULL,
    action   TEXT    NOT NULL,
    status   TEXT    NOT NULL,
    detail   TEXT,
    for_date TEXT
);
"""


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _conn() as conn:
        conn.executescript(_SCHEMA)
    _migrate()


def _migrate() -> None:
    """Add columns introduced after initial schema — safe to run repeatedly."""
    with _conn() as conn:
        existing = {
            row[1]
            for row in conn.execute("PRAGMA table_info(schedules)").fetchall()
        }
        for col, typedef in (("load_kwh", "REAL"), ("export_kwh", "REAL")):
            if col not in existing:
                conn.execute(f"ALTER TABLE schedules ADD COLUMN {col} {typedef}")


def _count(table: str, date: str) -> int:
    with _conn() as conn:
        return conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE date = ?", (date,)
        ).fetchone()[0]


def has_agile(date: str) -> bool:
    return _count("agile_prices", date) >= 48


def has_solcast(date: str) -> bool:
    return _count("solcast_data", date) >= 48


def solcast_needs_refresh(date: str, max_age_hours: float = 3.0) -> bool:
    """True if Solcast data for date is missing or was last fetched > max_age_hours ago."""
    from datetime import datetime, timezone, timedelta
    with _conn() as conn:
        row = conn.execute(
            """SELECT ts FROM api_events
               WHERE api = 'solcast' AND action = 'pv_fetch' AND status = 'ok'
                 AND for_date = ?
               ORDER BY id DESC LIMIT 1""",
            (date,),
        ).fetchone()
    if not row:
        return True
    last_fetch = datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
    return datetime.now(timezone.utc) - last_fetch > timedelta(hours=max_age_hours)


def has_fox(date: str) -> bool:
    return _count("fox_battery", date) >= 48


def has_fox_actuals(date: str) -> bool:
    return _count("fox_actuals", date) >= 48


def has_schedule(date: str) -> bool:
    return _count("schedules", date) >= 48


# ---------------------------------------------------------------------------
# Save
# ---------------------------------------------------------------------------

def save_agile(date: str, slots: list[dict]) -> None:
    with _conn() as conn:
        conn.execute("DELETE FROM agile_prices WHERE date = ?", (date,))
        conn.executemany(
            "INSERT INTO agile_prices (date, slot, slot_start, price_pence) VALUES (?, ?, ?, ?)",
            [(date, s["slot"], s["slot_start"], s["price_pence"]) for s in slots],
        )


def save_solcast(date: str, slots: list[dict]) -> None:
    with _conn() as conn:
        conn.execute("DELETE FROM solcast_data WHERE date = ?", (date,))
        conn.executemany(
            "INSERT INTO solcast_data (date, slot, slot_start, pv_kwh) VALUES (?, ?, ?, ?)",
            [(date, s["slot"], s["slot_start"], s["pv_kwh"]) for s in slots],
        )


def save_solcast_from_slot(date: str, slots: list[dict], from_slot: int) -> None:
    """Upsert only slots >= from_slot, leaving past slots unchanged.

    Used for intraday refreshes so the forecast visible at decision time is
    preserved for past slots while future slots get the latest estimate.
    """
    future = [s for s in slots if s["slot"] >= from_slot]
    with _conn() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO solcast_data (date, slot, slot_start, pv_kwh) VALUES (?, ?, ?, ?)",
            [(date, s["slot"], s["slot_start"], s["pv_kwh"]) for s in future],
        )


def save_fox(date: str, slots: list[dict]) -> None:
    """Upsert fox SOC slots — safe to call repeatedly for today's live data."""
    with _conn() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO fox_battery (date, slot, slot_start, soc_pct) VALUES (?, ?, ?, ?)",
            [(date, s["slot"], s["slot_start"], s["soc_pct"]) for s in slots],
        )


def save_fox_replace(date: str, slots: list[dict]) -> None:
    """Full replacement — used for historical backfill (--force)."""
    with _conn() as conn:
        conn.execute("DELETE FROM fox_battery WHERE date = ?", (date,))
        conn.executemany(
            "INSERT INTO fox_battery (date, slot, slot_start, soc_pct) VALUES (?, ?, ?, ?)",
            [(date, s["slot"], s["slot_start"], s["soc_pct"]) for s in slots],
        )


def save_fox_actuals(date: str, slots: list[dict]) -> None:
    with _conn() as conn:
        conn.execute("DELETE FROM fox_actuals WHERE date = ?", (date,))
        conn.executemany(
            """INSERT INTO fox_actuals
               (date, slot, slot_start, soc_pct, pv_kwh, export_kwh, load_kwh)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            [(date, s["slot"], s["slot_start"],
              s.get("soc_pct"), s.get("pv_kwh"), s.get("export_kwh"), s.get("load_kwh"))
             for s in slots],
        )


def get_fox_actuals(date: str) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            """SELECT slot, slot_start, soc_pct, pv_kwh, export_kwh, load_kwh
               FROM fox_actuals WHERE date = ? ORDER BY slot""",
            (date,),
        ).fetchall()
    return [dict(r) for r in rows]


def save_schedule(date: str, slots: list[dict]) -> None:
    with _conn() as conn:
        conn.executemany(
            """INSERT OR REPLACE INTO schedules
               (date, slot, slot_start, work_mode, reason, projected_soc,
                price_pence, pv_kwh, load_kwh, export_kwh)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    date,
                    s["slot"],
                    s["slot_start"],
                    s["work_mode"],
                    s.get("reason"),
                    s.get("projected_soc"),
                    s.get("price_pence"),
                    s.get("pv_kwh"),
                    s.get("load_kwh"),
                    s.get("export_kwh"),
                )
                for s in slots
            ],
        )


# ---------------------------------------------------------------------------
# Get
# ---------------------------------------------------------------------------

def get_agile(date: str) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT slot, slot_start, price_pence FROM agile_prices WHERE date = ? ORDER BY slot",
            (date,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_solcast(date: str) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT slot, slot_start, pv_kwh FROM solcast_data WHERE date = ? ORDER BY slot",
            (date,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_fox(date: str) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT slot, slot_start, soc_pct FROM fox_battery WHERE date = ? ORDER BY slot",
            (date,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_schedule(date: str) -> list[dict]:
    with _conn() as conn:
        rows = conn.execute(
            """SELECT slot, slot_start, work_mode, reason, projected_soc,
                      price_pence, pv_kwh, load_kwh, export_kwh
               FROM schedules WHERE date = ? ORDER BY slot""",
            (date,),
        ).fetchall()
    return [dict(r) for r in rows]


def count_actuals_days() -> int:
    """Number of distinct days in fox_actuals that have load data."""
    with _conn() as conn:
        return conn.execute(
            "SELECT COUNT(DISTINCT date) FROM fox_actuals WHERE load_kwh IS NOT NULL"
        ).fetchone()[0]


def get_load_profile(
    min_days: int = 3,
    decay: float = 0.8,
    anomaly_factor: float = 1.5,
) -> tuple[list[float] | None, dict]:
    """
    Weighted load profile with exponential recency decay and anomaly exclusion.

    decay: weight multiplier per additional day back (0.8 → yesterday=1.0,
           2 days ago=0.8, 3 days ago=0.64, …).
    anomaly_factor: days whose total consumption differs from the median by more
                    than this multiple are excluded before building the profile.
                    If exclusion would leave fewer than min_days, all days are used.

    Returns (profile, stats) where profile is 48 floats or None, and stats is a
    dict with keys: days_total, days_used, days_excluded.
    """
    stats: dict = {"days_total": 0, "days_used": 0, "days_excluded": 0}

    with _conn() as conn:
        # Fetch one row per date: the date and its total load (only slots with data)
        day_rows = conn.execute(
            """SELECT date, SUM(load_kwh) AS daily_total,
                      COUNT(CASE WHEN load_kwh IS NOT NULL THEN 1 END) AS n_slots
               FROM fox_actuals
               GROUP BY date
               HAVING n_slots >= 40
               ORDER BY date DESC"""
        ).fetchall()

    stats["days_total"] = len(day_rows)
    if len(day_rows) < min_days:
        return None, stats

    # Anomaly detection: exclude days whose total is outside median ± factor
    totals = [r["daily_total"] for r in day_rows]
    totals_sorted = sorted(totals)
    median = totals_sorted[len(totals_sorted) // 2]
    lo, hi = median / anomaly_factor, median * anomaly_factor

    valid_dates = [r["date"] for r in day_rows if lo <= r["daily_total"] <= hi]

    # Don't let filtering drop us below min_days
    if len(valid_dates) < min_days:
        valid_dates = [r["date"] for r in day_rows]

    stats["days_used"]     = len(valid_dates)
    stats["days_excluded"] = stats["days_total"] - stats["days_used"]

    # Fetch per-slot data for valid dates, most-recent-first order preserved
    with _conn() as conn:
        placeholders = ",".join("?" * len(valid_dates))
        slot_rows = conn.execute(
            f"""SELECT date, slot, load_kwh
                FROM fox_actuals
                WHERE load_kwh IS NOT NULL AND date IN ({placeholders})
                ORDER BY date DESC, slot""",
            valid_dates,
        ).fetchall()

    # valid_dates is already most-recent-first; assign day index (0 = most recent)
    date_index = {d: i for i, d in enumerate(valid_dates)}

    weighted_sum = [0.0] * 48
    weight_total = [0.0] * 48
    for row in slot_rows:
        days_ago = date_index[row["date"]]
        w = decay ** days_ago
        weighted_sum[row["slot"]] += w * row["load_kwh"]
        weight_total[row["slot"]] += w

    if any(wt == 0.0 for wt in weight_total):
        return None, stats

    return [weighted_sum[i] / weight_total[i] for i in range(48)], stats


def cleanup_old_data(keep_days: int = 7) -> int:
    """Delete rows older than keep_days from all date-keyed tables. Returns total rows removed."""
    from datetime import date, timedelta
    cutoff = (date.today() - timedelta(days=keep_days)).isoformat()
    total = 0
    with _conn() as conn:
        for table in ("agile_prices", "solcast_data", "fox_battery", "fox_actuals", "schedules"):
            cur = conn.execute(f"DELETE FROM {table} WHERE date < ?", (cutoff,))
            total += cur.rowcount
    return total


def log_event(api: str, action: str, status: str, detail: str = "", for_date: str = "") -> None:
    """Record an API call result. status = 'ok' or 'error'."""
    from datetime import datetime, timezone
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _conn() as conn:
        conn.execute(
            "INSERT INTO api_events (ts, api, action, status, detail, for_date) VALUES (?,?,?,?,?,?)",
            (ts, api, action, status, detail or "", for_date or ""),
        )
        # Keep only the last 500 rows
        conn.execute(
            "DELETE FROM api_events WHERE id NOT IN (SELECT id FROM api_events ORDER BY id DESC LIMIT 500)"
        )


def get_api_summary() -> list[dict]:
    """Return the most recent ok and most recent error event per api/action pair."""
    with _conn() as conn:
        rows = conn.execute(
            """SELECT api, action, status, ts, detail, for_date
               FROM api_events
               WHERE id IN (
                   SELECT MAX(id) FROM api_events
                   WHERE status = 'ok'
                   GROUP BY api, action
                   UNION
                   SELECT MAX(id) FROM api_events
                   WHERE status = 'error'
                   GROUP BY api, action
               )
               ORDER BY api, action, status"""
        ).fetchall()
    return [dict(r) for r in rows]


def get_recent_events(limit: int = 80) -> list[dict]:
    """Return the most recent api_events rows, newest first."""
    with _conn() as conn:
        rows = conn.execute(
            "SELECT ts, api, action, status, detail, for_date FROM api_events ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def available_dates() -> dict[str, list[str]]:
    """Return dates present in each table, for diagnostics."""
    result = {}
    with _conn() as conn:
        for table in ("agile_prices", "solcast_data", "fox_battery", "schedules"):
            rows = conn.execute(
                f"SELECT DISTINCT date FROM {table} ORDER BY date"
            ).fetchall()
            result[table] = [r[0] for r in rows]
    return result
