"""
mongo_sync.py
Background daemon thread that replicates local SQLite changes to MongoDB Atlas.

Responsibilities:
  1. **Initial pull** — on first launch (empty SQLite), bulk-import from MongoDB.
  2. **Queue drain** — continuously process ``sync_queue`` rows, executing each
     as a MongoDB operation and deleting it on success.
"""

import atexit
import json
import threading
import time
import traceback

from pymongo import MongoClient

import local_db

# ---------------------------------------------------------------------------
# MongoDB connection (only used by the sync worker — never on the hot path)
# ---------------------------------------------------------------------------

MONGO_URI = (
    "mongodb+srv://MongoDB:S5eEJADM1mh5zUzt@cluster0.sy74t.mongodb.net/"
    "?retryWrites=true&w=majority&appName=Cluster0"
)
DB_NAME = "Routine"

_mongo_client = None
_mongo_db = None

_started = False
_thread = None


def _get_mongo():
    """Lazy-connect to MongoDB (called only by the sync thread)."""
    global _mongo_client, _mongo_db
    if _mongo_client is None:
        _mongo_client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
        _mongo_db = _mongo_client[DB_NAME]
    return _mongo_db


# ---------------------------------------------------------------------------
# Initial pull: MongoDB → SQLite  (runs once if local is empty)
# ---------------------------------------------------------------------------

def _is_local_empty():
    with local_db._lock:
        for table in ("teachers", "subjects", "time_slots", "assignments"):
            if local_db._conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                return False
    return True


def _initial_pull():
    """Bulk-import all MongoDB data into the empty local SQLite database."""
    db = _get_mongo()
    print("[sync] Local DB is empty — pulling data from MongoDB …")

    with local_db._lock:
        # Counters
        for doc in db["counters"].find():
            local_db._conn.execute(
                "INSERT OR REPLACE INTO counters (collection_name, seq) VALUES (?, ?)",
                (doc["_id"], doc["seq"]),
            )

        # Teachers
        for doc in db["teachers"].find({}, {"_id": 0}):
            local_db._conn.execute(
                "INSERT OR IGNORE INTO teachers (id, name, short_code) VALUES (?, ?, ?)",
                (doc["id"], doc.get("name", ""), doc.get("short_code", "")),
            )

        # Subjects
        for doc in db["subjects"].find({}, {"_id": 0}):
            local_db._conn.execute(
                """INSERT OR IGNORE INTO subjects
                   (id, program, semester, name, code, credit, teacher_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (doc["id"], doc["program"], doc["semester"],
                 doc.get("name", ""), doc.get("code", ""),
                 doc.get("credit", 0), doc.get("teacher_id")),
            )

        # Time slots
        for doc in db["time_slots"].find({}, {"_id": 0}):
            # Skip legacy global slots that lack program field.
            if "program" not in doc:
                continue
            local_db._conn.execute(
                """INSERT OR IGNORE INTO time_slots
                   (id, program, semester, order_index, label, start_time, end_time,
                    is_break, start_minutes, end_minutes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (doc["id"], doc["program"], doc["semester"],
                 doc.get("order_index", 0), doc.get("label", ""),
                 doc.get("start_time", ""), doc.get("end_time", ""),
                 doc.get("is_break", 0),
                 doc.get("start_minutes", 0), doc.get("end_minutes", 0)),
            )

        # Assignments
        for doc in db["assignments"].find({}, {"_id": 0}):
            local_db._conn.execute(
                """INSERT OR IGNORE INTO assignments
                   (id, program, semester, day, slot_id, subject_id)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (doc["id"], doc["program"], doc["semester"],
                 doc["day"], doc["slot_id"], doc["subject_id"]),
            )

        local_db._conn.commit()

    print("[sync] Initial pull complete.")


# ---------------------------------------------------------------------------
# Queue processing: SQLite sync_queue → MongoDB
# ---------------------------------------------------------------------------

def _process_entry(db, entry):
    """Execute one sync_queue row against MongoDB."""
    op = entry["operation"]
    coll_name = entry["collection"]
    filt = json.loads(entry["doc_filter_json"]) if entry["doc_filter_json"] else {}
    data = json.loads(entry["doc_data_json"]) if entry["doc_data_json"] else None
    coll = db[coll_name]

    if op == "insert_one":
        # Upsert to be idempotent on retries.
        coll.update_one({"id": data["id"]}, {"$set": data}, upsert=True)
    elif op == "delete_one":
        coll.delete_one(filt)
    elif op == "delete_many":
        coll.delete_many(filt)
    elif op == "update_one":
        coll.update_one(filt, data)
    elif op == "update_many":
        coll.update_many(filt, data)
    elif op == "upsert_counter":
        db["counters"].update_one(filt, {"$set": data}, upsert=True)


def _sync_loop():
    """Daemon loop: drain the sync queue forever."""
    backoff = 0.5
    while True:
        try:
            # Read a batch of pending entries (no lock needed — WAL allows
            # concurrent reads).
            with local_db._lock:
                rows = [
                    dict(r)
                    for r in local_db._conn.execute(
                        "SELECT * FROM sync_queue ORDER BY id LIMIT 20"
                    ).fetchall()
                ]

            if not rows:
                time.sleep(0.5)
                backoff = 0.5
                continue

            db = _get_mongo()

            for entry in rows:
                _process_entry(db, entry)
                # Remove the processed entry.
                with local_db._lock:
                    local_db._conn.execute(
                        "DELETE FROM sync_queue WHERE id = ?", (entry["id"],)
                    )
                    local_db._conn.commit()

            backoff = 0.5  # reset on success

        except Exception:
            traceback.print_exc()
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)  # exponential backoff, cap 30s


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def _flush_queue():
    """Drain every remaining sync_queue entry synchronously (called at exit)."""
    try:
        with local_db._lock:
            rows = [
                dict(r)
                for r in local_db._conn.execute(
                    "SELECT * FROM sync_queue ORDER BY id"
                ).fetchall()
            ]
        if not rows:
            return
        print(f"[sync] Flushing {len(rows)} pending entries to MongoDB …")
        db = _get_mongo()
        for entry in rows:
            try:
                _process_entry(db, entry)
                with local_db._lock:
                    local_db._conn.execute(
                        "DELETE FROM sync_queue WHERE id = ?", (entry["id"],)
                    )
                    local_db._conn.commit()
            except Exception:
                traceback.print_exc()
                break  # stop on first error — remaining entries stay queued
        print("[sync] Flush complete.")
    except Exception:
        traceback.print_exc()


def start_sync_worker():
    """Start the background sync (called once from ``database.init_db``)."""
    global _started, _thread
    if _started:
        return
    _started = True

    # Initial pull (synchronous — only runs when local SQLite is empty).
    if _is_local_empty():
        try:
            _initial_pull()
        except Exception:
            traceback.print_exc()
            print("[sync] Initial pull failed — continuing with empty local DB.")

    # Register shutdown hook — flush remaining queue before process exits.
    atexit.register(_flush_queue)

    # Background daemon thread for queue draining.
    _thread = threading.Thread(target=_sync_loop, daemon=True, name="mongo-sync")
    _thread.start()
    print("[sync] Background MongoDB sync worker started.")
