"""
sync_api.py
Lightweight HTTP JSON sync bridge for the native Class Routine Android app.

Runs with Python's standard library + existing project dependencies (`pymongo`
via `database.py` / `mongo_sync.py`), requiring zero extra packages.

Usage:
    python sync_api.py              # listens on 0.0.0.0:8000
    python sync_api.py --port 8000
"""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import traceback

import database as db
import local_db
import mongo_sync

ALLOWED_TABLES = {
    "teachers": {"id", "name", "short_code"},
    "subjects": {"id", "program", "semester", "name", "code", "credit", "teacher_id"},
    "time_slots": {
        "id", "program", "semester", "order_index", "label",
        "start_time", "end_time", "is_break", "start_minutes", "end_minutes",
    },
    "assignments": {"id", "program", "semester", "day", "slot_id", "subject_id"},
    "counters": {"collection_name", "seq"},
}


def _build_where(table, filt):
    """Translate a Mongo-style filter dict into a safe parameterized SQL WHERE."""
    if not filt:
        return "", []
    allowed_cols = ALLOWED_TABLES[table]
    clauses = []
    params = []
    for col, val in filt.items():
        if col == "_id" and table == "counters":
            col = "collection_name"
        if col not in allowed_cols:
            raise ValueError(f"Unsupported filter column {col!r} for {table}")
        if isinstance(val, dict) and "$in" in val:
            items = list(val["$in"])
            if not items:
                clauses.append("1=0")
            else:
                placeholders = ",".join("?" * len(items))
                clauses.append(f"{col} IN ({placeholders})")
                params.extend(items)
        else:
            clauses.append(f"{col} = ?")
            params.append(val)
    return "WHERE " + " AND ".join(clauses), params


def apply_sync_operations(operations):
    """Apply queued sync operations from Android to local SQLite + Mongo queue."""
    applied = 0
    with local_db._lock:
        for entry in operations:
            op = entry.get("operation")
            table = entry.get("collection")
            if table not in ALLOWED_TABLES:
                raise ValueError(f"Unsupported collection: {table}")

            filt = entry.get("doc_filter") or {}
            data = entry.get("doc_data")

            if op == "insert_one":
                cols = [c for c in data.keys() if c in ALLOWED_TABLES[table]]
                placeholders = ",".join("?" * len(cols))
                col_list = ",".join(cols)
                local_db._conn.execute(
                    f"INSERT OR REPLACE INTO {table} ({col_list}) VALUES ({placeholders})",
                    [data[c] for c in cols],
                )
                local_db._enqueue("insert_one", table, filt, data)

            elif op == "delete_one" or op == "delete_many":
                where, params = _build_where(table, filt)
                if not where:
                    raise ValueError(f"Refusing unfiltered {op} on {table}")
                local_db._conn.execute(f"DELETE FROM {table} {where}", params)
                local_db._enqueue(op, table, filt, None)

            elif op == "update_one" or op == "update_many":
                updates = data.get("$set", {}) if isinstance(data, dict) else {}
                if not updates:
                    continue
                set_clauses = []
                set_params = []
                for col, val in updates.items():
                    if col not in ALLOWED_TABLES[table]:
                        raise ValueError(f"Unsupported update column {col!r} for {table}")
                    set_clauses.append(f"{col} = ?")
                    set_params.append(val)
                where, where_params = _build_where(table, filt)
                if not where:
                    raise ValueError(f"Refusing unfiltered {op} on {table}")
                local_db._conn.execute(
                    f"UPDATE {table} SET {', '.join(set_clauses)} {where}",
                    set_params + where_params,
                )
                local_db._enqueue(op, table, filt, data)

            elif op == "upsert_counter":
                cname = (data or {}).get("_id") or filt.get("_id")
                seq = (data or {}).get("seq", 0)
                if cname:
                    row = local_db._conn.execute(
                        "SELECT seq FROM counters WHERE collection_name = ?", (cname,)
                    ).fetchone()
                    final_seq = max(row["seq"], int(seq)) if row else int(seq)
                    local_db._conn.execute(
                        "INSERT OR REPLACE INTO counters (collection_name, seq) VALUES (?, ?)",
                        (cname, final_seq),
                    )
                    local_db._enqueue(
                        "upsert_counter", "counters",
                        {"_id": cname},
                        {"_id": cname, "seq": final_seq},
                    )
            else:
                raise ValueError(f"Unsupported operation: {op}")
            applied += 1

        local_db._conn.commit()
    return applied


def get_snapshot():
    """Return full database snapshot from local SQLite."""
    with local_db._lock:
        return {
            "teachers": local_db._dicts(
                local_db._conn.execute("SELECT id, name, short_code FROM teachers ORDER BY id")
            ),
            "subjects": local_db._dicts(
                local_db._conn.execute(
                    "SELECT id, program, semester, name, code, credit, teacher_id FROM subjects ORDER BY id"
                )
            ),
            "time_slots": local_db._dicts(
                local_db._conn.execute(
                    """SELECT id, program, semester, order_index, label,
                              start_time, end_time, is_break, start_minutes, end_minutes
                       FROM time_slots ORDER BY id"""
                )
            ),
            "assignments": local_db._dicts(
                local_db._conn.execute(
                    "SELECT id, program, semester, day, slot_id, subject_id FROM assignments ORDER BY id"
                )
            ),
            "counters": local_db._dicts(
                local_db._conn.execute("SELECT collection_name, seq FROM counters")
            ),
        }


class SyncHandler(BaseHTTPRequestHandler):
    def _send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            snap = get_snapshot()
            with local_db._lock:
                pending = local_db._conn.execute("SELECT COUNT(*) FROM sync_queue").fetchone()[0]
            self._send_json(200, {
                "ok": True,
                "pending_mongo_queue": pending,
                "counts": {
                    "teachers": len(snap["teachers"]),
                    "subjects": len(snap["subjects"]),
                    "time_slots": len(snap["time_slots"]),
                    "assignments": len(snap["assignments"]),
                },
            })
        elif self.path == "/sync/snapshot":
            self._send_json(200, get_snapshot())
        else:
            self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        if self.path != "/sync/push":
            self._send_json(404, {"error": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            operations = payload.get("operations", [])
            applied = apply_sync_operations(operations)
            self._send_json(200, {"ok": True, "applied": applied, "snapshot": get_snapshot()})
        except Exception as ex:
            traceback.print_exc()
            self._send_json(400, {"ok": False, "error": str(ex)})

    def log_message(self, format, *args):
        print(f"[sync_api] {self.address_string()} - {format % args}")


def main():
    parser = argparse.ArgumentParser(description="Class Routine Sync API")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    args = parser.parse_args()

    mongo_uri = os.environ.get("MONGO_URI")
    if mongo_uri:
        mongo_sync.MONGO_URI = mongo_uri

    db.init_db()
    server = ThreadingHTTPServer((args.host, args.port), SyncHandler)
    print(f"[sync_api] Listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[sync_api] Shutting down.")
        server.server_close()


if __name__ == "__main__":
    main()
