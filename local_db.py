"""
local_db.py
Local SQLite data layer for the Class Routine Builder.

All reads and writes go to a local SQLite file (instant).  Every write also
enqueues the equivalent MongoDB operation into a ``sync_queue`` table which
is drained by a background thread in ``mongo_sync.py``.

The public API is **identical** to the previous MongoDB-only ``database.py``
so ``app.py`` and ``export_excel.py`` need zero changes.
"""

import json
import os
import sqlite3
import threading

# ---------------------------------------------------------------------------
# Constants (same as before)
# ---------------------------------------------------------------------------

PROGRAMS = ["B.Tech Computer Science", "BSc Data Science", "BCA"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]

_DEFAULT_SLOTS = [
    (1, "Period 1",     "9:00 AM",  "9:50 AM",  0),
    (2, "Period 2",     "9:50 AM",  "10:40 AM", 0),
    (3, "Period 3",     "10:40 AM", "11:30 AM", 0),
    (4, "Period 4",     "11:30 AM", "12:20 PM", 0),
    (5, "Period 5",     "12:20 PM", "1:10 PM",  0),
    (6, "Lunch Break",  "1:10 PM",  "2:00 PM",  1),
    (7, "Period 6",     "2:00 PM",  "2:50 PM",  0),
    (8, "Period 7",     "2:50 PM",  "3:40 PM",  0),
    (9, "Period 8",     "3:40 PM",  "4:30 PM",  0),
]

# ---------------------------------------------------------------------------
# SQLite connection (single pooled connection, WAL mode, thread-safe)
# ---------------------------------------------------------------------------

_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "routine.db")
_conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row
_conn.execute("PRAGMA journal_mode=WAL")
_conn.execute("PRAGMA foreign_keys=ON")
_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_time_to_minutes(time_str):
    """Parse '9:00 AM' or '1:30 PM' into minutes from midnight."""
    s = time_str.strip().upper()
    is_pm = s.endswith("PM")
    s = s.replace("AM", "").replace("PM", "").strip()
    parts = s.split(":")
    hours = int(parts[0])
    minutes = int(parts[1]) if len(parts) > 1 else 0
    if is_pm and hours != 12:
        hours += 12
    elif not is_pm and hours == 12:
        hours = 0
    return hours * 60 + minutes


def _minutes_to_time_str(total_minutes):
    """Convert minutes from midnight to '9:00 AM' style string."""
    h = total_minutes // 60
    m = total_minutes % 60
    period = "AM" if h < 12 else "PM"
    display_h = h % 12
    if display_h == 0:
        display_h = 12
    return f"{display_h}:{m:02d} {period}"


def _next_id(collection_name):
    """Increment and return the next integer ID. Must be called inside _lock."""
    row = _conn.execute(
        "SELECT seq FROM counters WHERE collection_name = ?", (collection_name,)
    ).fetchone()
    if row:
        new_seq = row["seq"] + 1
        _conn.execute(
            "UPDATE counters SET seq = ? WHERE collection_name = ?",
            (new_seq, collection_name),
        )
    else:
        new_seq = 1
        _conn.execute(
            "INSERT INTO counters (collection_name, seq) VALUES (?, ?)",
            (collection_name, new_seq),
        )
    # Enqueue counter sync
    _enqueue(
        "upsert_counter", "counters",
        {"_id": collection_name},
        {"_id": collection_name, "seq": new_seq},
    )
    return new_seq


def _enqueue(operation, collection, doc_filter=None, doc_data=None):
    """Enqueue a MongoDB operation for background sync.
    Must be called while ``_lock`` is held (no commit — caller commits)."""
    _conn.execute(
        """INSERT INTO sync_queue
           (operation, collection, doc_filter_json, doc_data_json, created_at)
           VALUES (?, ?, ?, ?, datetime('now'))""",
        (
            operation,
            collection,
            json.dumps(doc_filter) if doc_filter else "{}",
            json.dumps(doc_data) if doc_data is not None else None,
        ),
    )


def _dict(row):
    """Convert a sqlite3.Row to a plain dict (or None)."""
    return dict(row) if row else None


def _dicts(cursor):
    """Fetch all rows as a list of dicts."""
    return [dict(r) for r in cursor.fetchall()]


# ---------------------------------------------------------------------------
# Initialisation
# ---------------------------------------------------------------------------

def init_local_db():
    """Create tables if they don't exist."""
    with _lock:
        _conn.executescript("""
            CREATE TABLE IF NOT EXISTS teachers (
                id          INTEGER PRIMARY KEY,
                name        TEXT NOT NULL,
                short_code  TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS subjects (
                id          INTEGER PRIMARY KEY,
                program     TEXT NOT NULL,
                semester    INTEGER NOT NULL,
                name        TEXT NOT NULL,
                code        TEXT NOT NULL,
                credit      INTEGER NOT NULL DEFAULT 0,
                teacher_id  INTEGER
            );
            CREATE TABLE IF NOT EXISTS time_slots (
                id              INTEGER PRIMARY KEY,
                program         TEXT NOT NULL,
                semester        INTEGER NOT NULL,
                order_index     INTEGER NOT NULL,
                label           TEXT NOT NULL,
                start_time      TEXT NOT NULL,
                end_time        TEXT NOT NULL,
                is_break        INTEGER NOT NULL DEFAULT 0,
                start_minutes   INTEGER NOT NULL DEFAULT 0,
                end_minutes     INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS assignments (
                id          INTEGER PRIMARY KEY,
                program     TEXT NOT NULL,
                semester    INTEGER NOT NULL,
                day         TEXT NOT NULL,
                slot_id     INTEGER NOT NULL,
                subject_id  INTEGER NOT NULL,
                UNIQUE(program, semester, day, slot_id)
            );
            CREATE TABLE IF NOT EXISTS counters (
                collection_name TEXT PRIMARY KEY,
                seq             INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS sync_queue (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                operation       TEXT NOT NULL,
                collection      TEXT NOT NULL,
                doc_filter_json TEXT,
                doc_data_json   TEXT,
                created_at      TEXT
            );
        """)
        _conn.commit()


# ---------------------------------------------------------------------------
# Default slot seeding
# ---------------------------------------------------------------------------

def seed_default_slots(program, semester):
    """Create default periods if none exist for this program+semester."""
    with _lock:
        count = _conn.execute(
            "SELECT COUNT(*) FROM time_slots WHERE program = ? AND semester = ?",
            (program, semester),
        ).fetchone()[0]
        if count > 0:
            return
        for order_index, label, start, end, is_break in _DEFAULT_SLOTS:
            sid = _next_id("time_slots")
            doc = {
                "id": sid, "program": program, "semester": semester,
                "order_index": order_index, "label": label,
                "start_time": start, "end_time": end,
                "is_break": is_break,
                "start_minutes": _parse_time_to_minutes(start),
                "end_minutes": _parse_time_to_minutes(end),
            }
            _conn.execute(
                """INSERT INTO time_slots
                   (id, program, semester, order_index, label, start_time, end_time,
                    is_break, start_minutes, end_minutes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (sid, program, semester, order_index, label, start, end,
                 is_break, doc["start_minutes"], doc["end_minutes"]),
            )
            _enqueue("insert_one", "time_slots", {}, doc)
        _conn.commit()


def regenerate_slots(program, semester, class_duration):
    """Rebuild all time slots with *class_duration* minute periods."""
    with _lock:
        _conn.execute(
            "DELETE FROM time_slots WHERE program = ? AND semester = ?",
            (program, semester),
        )
        _conn.execute(
            "DELETE FROM assignments WHERE program = ? AND semester = ?",
            (program, semester),
        )
        _enqueue("delete_many", "time_slots", {"program": program, "semester": semester})
        _enqueue("delete_many", "assignments", {"program": program, "semester": semester})

        start_of_day, lunch_start, lunch_end, end_of_day = 540, 790, 840, 990
        slots = []
        period_num, order = 1, 1

        t = start_of_day
        while t + class_duration <= lunch_start:
            slots.append((order, f"Period {period_num}", t, t + class_duration, 0))
            t += class_duration; period_num += 1; order += 1
        slots.append((order, "Lunch Break", lunch_start, lunch_end, 1)); order += 1
        t = lunch_end
        while t + class_duration <= end_of_day:
            slots.append((order, f"Period {period_num}", t, t + class_duration, 0))
            t += class_duration; period_num += 1; order += 1

        for o, label, s_min, e_min, is_brk in slots:
            sid = _next_id("time_slots")
            st_str = _minutes_to_time_str(s_min)
            et_str = _minutes_to_time_str(e_min)
            doc = {
                "id": sid, "program": program, "semester": semester,
                "order_index": o, "label": label,
                "start_time": st_str, "end_time": et_str,
                "is_break": is_brk,
                "start_minutes": s_min, "end_minutes": e_min,
            }
            _conn.execute(
                """INSERT INTO time_slots
                   (id, program, semester, order_index, label, start_time, end_time,
                    is_break, start_minutes, end_minutes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (sid, program, semester, o, label, st_str, et_str, is_brk, s_min, e_min),
            )
            _enqueue("insert_one", "time_slots", {}, doc)
        _conn.commit()


# ---------------------------------------------------------------------------
# Teachers
# ---------------------------------------------------------------------------

def add_teacher(name, short_code=""):
    with _lock:
        tid = _next_id("teachers")
        doc = {"id": tid, "name": name.strip(), "short_code": short_code.strip()}
        _conn.execute(
            "INSERT INTO teachers (id, name, short_code) VALUES (?, ?, ?)",
            (tid, doc["name"], doc["short_code"]),
        )
        _enqueue("insert_one", "teachers", {}, doc)
        _conn.commit()


def list_teachers():
    with _lock:
        return _dicts(
            _conn.execute("SELECT id, name, short_code FROM teachers ORDER BY name")
        )


def delete_teacher(teacher_id):
    with _lock:
        _conn.execute("DELETE FROM teachers WHERE id = ?", (teacher_id,))
        _conn.execute(
            "UPDATE subjects SET teacher_id = NULL WHERE teacher_id = ?",
            (teacher_id,),
        )
        _enqueue("delete_one", "teachers", {"id": teacher_id})
        _enqueue("update_many", "subjects",
                 {"teacher_id": teacher_id}, {"$set": {"teacher_id": None}})
        _conn.commit()


# ---------------------------------------------------------------------------
# Subjects
# ---------------------------------------------------------------------------

def add_subject(program, semester, name, code, credit, teacher_id):
    with _lock:
        sid = _next_id("subjects")
        doc = {
            "id": sid, "program": program, "semester": semester,
            "name": name.strip(), "code": code.strip(),
            "credit": credit, "teacher_id": teacher_id,
        }
        _conn.execute(
            """INSERT INTO subjects (id, program, semester, name, code, credit, teacher_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (sid, program, semester, doc["name"], doc["code"], credit, teacher_id),
        )
        _enqueue("insert_one", "subjects", {}, doc)
        _conn.commit()


def list_subjects(program=None, semester=None):
    with _lock:
        clauses, params = [], []
        if program is not None:
            clauses.append("s.program = ?"); params.append(program)
        if semester is not None:
            clauses.append("s.semester = ?"); params.append(semester)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        return _dicts(_conn.execute(
            f"""SELECT s.id, s.program, s.semester, s.name, s.code,
                       s.credit, s.teacher_id, t.name AS teacher_name
                FROM subjects s
                LEFT JOIN teachers t ON s.teacher_id = t.id
                {where}
                ORDER BY s.code""",
            params,
        ))


def delete_subject(subject_id):
    with _lock:
        _conn.execute("DELETE FROM subjects WHERE id = ?", (subject_id,))
        _conn.execute("DELETE FROM assignments WHERE subject_id = ?", (subject_id,))
        _enqueue("delete_one", "subjects", {"id": subject_id})
        _enqueue("delete_many", "assignments", {"subject_id": subject_id})
        _conn.commit()


def assigned_count(subject_id):
    with _lock:
        return _conn.execute(
            "SELECT COUNT(*) FROM assignments WHERE subject_id = ?", (subject_id,)
        ).fetchone()[0]


def update_subject_teacher(subject_id, teacher_id):
    with _lock:
        _conn.execute(
            "UPDATE subjects SET teacher_id = ? WHERE id = ?",
            (teacher_id, subject_id),
        )
        _enqueue("update_one", "subjects",
                 {"id": subject_id}, {"$set": {"teacher_id": teacher_id}})
        _conn.commit()


# ---------------------------------------------------------------------------
# Time slots (per program + semester)
# ---------------------------------------------------------------------------

def list_time_slots(program, semester):
    with _lock:
        return _dicts(_conn.execute(
            """SELECT id, program, semester, order_index, label,
                      start_time, end_time, is_break, start_minutes, end_minutes
               FROM time_slots
               WHERE program = ? AND semester = ?
               ORDER BY order_index""",
            (program, semester),
        ))


def add_time_slot(program, semester, label, start_time, end_time, is_break):
    with _lock:
        row = _conn.execute(
            "SELECT MAX(order_index) FROM time_slots WHERE program = ? AND semester = ?",
            (program, semester),
        ).fetchone()
        max_order = row[0] if row[0] is not None else 0
        sid = _next_id("time_slots")
        s_min = _parse_time_to_minutes(start_time)
        e_min = _parse_time_to_minutes(end_time)
        doc = {
            "id": sid, "program": program, "semester": semester,
            "order_index": max_order + 1, "label": label.strip(),
            "start_time": start_time, "end_time": end_time,
            "is_break": int(is_break),
            "start_minutes": s_min, "end_minutes": e_min,
        }
        _conn.execute(
            """INSERT INTO time_slots
               (id, program, semester, order_index, label, start_time, end_time,
                is_break, start_minutes, end_minutes)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (sid, program, semester, max_order + 1, doc["label"],
             start_time, end_time, int(is_break), s_min, e_min),
        )
        _enqueue("insert_one", "time_slots", {}, doc)
        _conn.commit()


def delete_time_slot(slot_id):
    with _lock:
        _conn.execute("DELETE FROM time_slots WHERE id = ?", (slot_id,))
        _conn.execute("DELETE FROM assignments WHERE slot_id = ?", (slot_id,))
        _enqueue("delete_one", "time_slots", {"id": slot_id})
        _enqueue("delete_many", "assignments", {"slot_id": slot_id})
        _conn.commit()


def toggle_break(slot_id):
    with _lock:
        row = _conn.execute(
            "SELECT is_break FROM time_slots WHERE id = ?", (slot_id,)
        ).fetchone()
        if row:
            new_val = 0 if row["is_break"] else 1
            _conn.execute(
                "UPDATE time_slots SET is_break = ? WHERE id = ?", (new_val, slot_id)
            )
            _enqueue("update_one", "time_slots",
                     {"id": slot_id}, {"$set": {"is_break": new_val}})
            _conn.commit()


def move_time_slot(slot_id, direction):
    with _lock:
        slot = _dict(_conn.execute(
            "SELECT * FROM time_slots WHERE id = ?", (slot_id,)
        ).fetchone())
        if not slot:
            return
        slots = _dicts(_conn.execute(
            """SELECT id, order_index FROM time_slots
               WHERE program = ? AND semester = ?
               ORDER BY order_index""",
            (slot["program"], slot["semester"]),
        ))
        ids = [s["id"] for s in slots]
        idx = ids.index(slot_id)
        swap_idx = idx + direction
        if 0 <= swap_idx < len(ids):
            a, b = slots[idx], slots[swap_idx]
            _conn.execute(
                "UPDATE time_slots SET order_index = ? WHERE id = ?",
                (b["order_index"], a["id"]),
            )
            _conn.execute(
                "UPDATE time_slots SET order_index = ? WHERE id = ?",
                (a["order_index"], b["id"]),
            )
            _enqueue("update_one", "time_slots",
                     {"id": a["id"]}, {"$set": {"order_index": b["order_index"]}})
            _enqueue("update_one", "time_slots",
                     {"id": b["id"]}, {"$set": {"order_index": a["order_index"]}})
            _conn.commit()


# ---------------------------------------------------------------------------
# Assignments / routine building
# ---------------------------------------------------------------------------

def get_assignments(program, semester):
    """Return dict keyed ``'day|slot_id'`` -> row with subject + teacher info."""
    with _lock:
        rows = _dicts(_conn.execute(
            """SELECT a.id, a.program, a.semester, a.day, a.slot_id, a.subject_id,
                      s.name  AS subject_name,
                      s.code  AS subject_code,
                      t.name  AS teacher_name
               FROM assignments a
               JOIN subjects s ON a.subject_id = s.id
               LEFT JOIN teachers t ON s.teacher_id = t.id
               WHERE a.program = ? AND a.semester = ?""",
            (program, semester),
        ))
    return {f"{r['day']}|{r['slot_id']}": r for r in rows}


def assign_slot(program, semester, day, slot_id, subject_id, span=1):
    """Assign a subject to *span* consecutive slots.

    Returns ``(ok: bool, message: str)``.
    """
    with _lock:
        subject = _dict(_conn.execute(
            "SELECT * FROM subjects WHERE id = ?", (subject_id,)
        ).fetchone())
        if subject is None:
            return False, "Subject not found."

        all_slots = _dicts(_conn.execute(
            """SELECT * FROM time_slots
               WHERE program = ? AND semester = ?
               ORDER BY order_index""",
            (program, semester),
        ))
        slot_ids = [s["id"] for s in all_slots]
        try:
            start_idx = slot_ids.index(slot_id)
        except ValueError:
            return False, "Time slot not found."
        if start_idx + span > len(all_slots):
            return False, f"Not enough slots to span {span} periods."

        target_slots = all_slots[start_idx : start_idx + span]

        # Check all target slots are empty.
        for ts in target_slots:
            filled = _conn.execute(
                """SELECT 1 FROM assignments
                   WHERE program = ? AND semester = ? AND day = ? AND slot_id = ?""",
                (program, semester, day, ts["id"]),
            ).fetchone()
            if filled:
                return False, f"Slot '{ts['label']}' is already filled."

        # Teacher-conflict check via time overlap.
        if subject.get("teacher_id") is not None:
            target_start = min(ts["start_minutes"] for ts in target_slots)
            target_end = max(ts["end_minutes"] for ts in target_slots)

            conflicts = _dicts(_conn.execute(
                """SELECT a.program, a.semester, s.code AS subject_code,
                          ts.start_minutes, ts.end_minutes
                   FROM assignments a
                   JOIN subjects s ON a.subject_id = s.id
                   JOIN time_slots ts ON a.slot_id = ts.id
                   WHERE a.day = ? AND s.teacher_id = ?""",
                (day, subject["teacher_id"]),
            ))
            for r in conflicts:
                if r["program"] == program and r["semester"] == semester:
                    continue
                if target_start < r["end_minutes"] and r["start_minutes"] < target_end:
                    return (
                        False,
                        f"Teacher conflict: already assigned to {r['subject_code']} "
                        f"({r['program']}, Sem {r['semester']}) at an overlapping time.",
                    )

        # Insert assignments.
        for ts in target_slots:
            aid = _next_id("assignments")
            doc = {
                "id": aid, "program": program, "semester": semester,
                "day": day, "slot_id": ts["id"], "subject_id": subject_id,
            }
            _conn.execute(
                """INSERT OR IGNORE INTO assignments
                   (id, program, semester, day, slot_id, subject_id)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (aid, program, semester, day, ts["id"], subject_id),
            )
            _enqueue("insert_one", "assignments", {}, doc)
        _conn.commit()
    return True, "Assigned."


def clear_slot(program, semester, day, slot_id, span=1):
    with _lock:
        if span <= 1:
            _conn.execute(
                """DELETE FROM assignments
                   WHERE program = ? AND semester = ? AND day = ? AND slot_id = ?""",
                (program, semester, day, slot_id),
            )
            _enqueue("delete_one", "assignments",
                     {"program": program, "semester": semester,
                      "day": day, "slot_id": slot_id})
        else:
            all_slots = _dicts(_conn.execute(
                """SELECT id FROM time_slots
                   WHERE program = ? AND semester = ?
                   ORDER BY order_index""",
                (program, semester),
            ))
            ids = [s["id"] for s in all_slots]
            try:
                start_idx = ids.index(slot_id)
            except ValueError:
                return
            target_ids = ids[start_idx : start_idx + span]
            placeholders = ",".join("?" * len(target_ids))
            _conn.execute(
                f"""DELETE FROM assignments
                    WHERE program = ? AND semester = ? AND day = ?
                    AND slot_id IN ({placeholders})""",
                [program, semester, day] + target_ids,
            )
            _enqueue("delete_many", "assignments",
                     {"program": program, "semester": semester,
                      "day": day, "slot_id": {"$in": target_ids}})
        _conn.commit()


def clear_all_assignments(program, semester):
    with _lock:
        _conn.execute(
            "DELETE FROM assignments WHERE program = ? AND semester = ?",
            (program, semester),
        )
        _enqueue("delete_many", "assignments",
                 {"program": program, "semester": semester})
        _conn.commit()


def list_program_semesters():
    with _lock:
        rows = _dicts(_conn.execute(
            "SELECT DISTINCT program, semester FROM subjects ORDER BY program, semester"
        ))
    return [(r["program"], r["semester"]) for r in rows]
