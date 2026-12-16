"""HTTP layer: the same routes the lab's API has, on the standard library only.

Why not FastAPI? It is not installed here and the assignment has to run on any
laptop with Python. The routes, the JSON and the status codes are the FastAPI
ones; only the plumbing is different. app/service.py has no idea HTTP exists, so
a FastAPI version is a ten-line router that calls the same functions.

Routes
    POST /slots/<slot_id>/book          {"patient": "...", "idempotency_key": "..."}
                                        (the key may also come as Idempotency-Key header)
    POST /bookings/<booking_id>/reschedule   {"slot_id": 7}
    GET  /slots      GET /bookings      GET /health
"""

from __future__ import annotations

import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from .db import Database
from . import service


def make_server(db: Database, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    """port=0 -> the OS picks a free port; read it back from server.server_address[1]."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # keep the test output clean
            pass

        # -- helpers ---------------------------------------------------
        def _send(self, status: int, body: dict):
            raw = json.dumps(body, sort_keys=True).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length) or b"{}")

        # -- routes ----------------------------------------------------
        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/health":
                return self._send(200, {"ok": True, "lock": db.lock})
            if path == "/slots":
                return self._send(200, {"slots": db.rows("SELECT * FROM slots ORDER BY id")})
            if path == "/bookings":
                return self._send(200, {"bookings": db.rows("SELECT * FROM bookings ORDER BY id")})
            return self._send(404, {"error": "NOT_FOUND"})

        def do_POST(self):
            path = urlparse(self.path).path
            parts = [p for p in path.split("/") if p]
            try:
                if len(parts) == 3 and parts[0] == "slots" and parts[2] == "book":
                    body = self._read_json()
                    key = self.headers.get("Idempotency-Key") or body.get("idempotency_key")
                    status, payload = service.book_slot(
                        db, int(parts[1]), body.get("patient", ""), key
                    )
                    return self._send(status, payload)

                if len(parts) == 3 and parts[0] == "bookings" and parts[2] == "reschedule":
                    body = self._read_json()
                    status, payload = service.reschedule(db, int(parts[1]), int(body["slot_id"]))
                    return self._send(status, payload)

                return self._send(404, {"error": "NOT_FOUND"})
            except service.ApiError as exc:
                return self._send(exc.status, exc.body())
            except (ValueError, KeyError, TypeError) as exc:
                return self._send(400, {"error": "BAD_REQUEST", "message": str(exc)})
            except sqlite3.Error as exc:
                return self._send(500, {"error": "DB_ERROR", "message": str(exc)})

    return ThreadingHTTPServer((host, port), Handler)


def build_demo_db(path: str, lock: bool = True, unique_index: bool = True,
                  race_delay: float = 0.0) -> Database:
    """Fresh database with six slots, so the project runs with one command."""
    db = Database(path, lock=lock, race_delay=race_delay)
    db.create_schema(drop=True, unique_index=unique_index)
    db.seed([(i, "Dr. Nadia", f"2026-12-2{i}T09:00:00+02:00") for i in range(1, 7)])
    return db


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Nile Family Clinic booking API")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default="clinic.db")
    parser.add_argument(
        "--no-lock",
        action="store_true",
        help="assignment item 4: run without the lock (the database still says no)",
    )
    args = parser.parse_args()

    database = build_demo_db(args.db, lock=not args.no_lock)
    server = make_server(database, port=args.port)
    print(f"listening on http://127.0.0.1:{server.server_address[1]}  (lock={database.lock})")
    print("try:  curl -X POST localhost:%d/slots/1/book -H 'Content-Type: application/json' "
          "-d '{\"patient\":\"Mona\"}'" % server.server_address[1])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
