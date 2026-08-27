"""
database.py
Thin wrapper — re-exports the local SQLite API and starts the background
MongoDB sync worker.

All reads and writes go to local SQLite (instant).  A background daemon
thread silently replicates every change to MongoDB Atlas so data is backed
up in the cloud without blocking the UI.
"""

from local_db import (                   # noqa: F401  — re-export
    PROGRAMS,
    DAYS,
    seed_default_slots,
    regenerate_slots,
    add_teacher,
    list_teachers,
    delete_teacher,
    add_subject,
    list_subjects,
    delete_subject,
    assigned_count,
    update_subject_teacher,
    list_time_slots,
    add_time_slot,
    delete_time_slot,
    toggle_break,
    move_time_slot,
    get_assignments,
    assign_slot,
    clear_slot,
    clear_all_assignments,
    list_program_semesters,
    init_local_db,
    _parse_time_to_minutes,
    _minutes_to_time_str,
)
from mongo_sync import start_sync_worker


def init_db():
    """Create local tables, pull from MongoDB if needed, start sync worker."""
    init_local_db()
    start_sync_worker()
