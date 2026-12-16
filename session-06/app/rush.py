"""The rush: many requests at the same instant, over real HTTP.

`rush_move` was the one part of the lab that could be left for homework
(item 3 of the assignment), so it is here as its own named function: a burst of
reschedule requests all aiming at the same free slot, to prove the move path is
as safe under load as the booking path.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor


def _post(url: str, payload: dict, headers: dict | None = None):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read() or b"{}"
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"raw": raw.decode(errors="replace")}
        return exc.code, body


def rush_book(base_url: str, slot_id: int, count: int, patient: str = "rush-patient"):
    """count patients try to book the same slot at the same moment."""
    url = f"{base_url}/slots/{slot_id}/book"
    with ThreadPoolExecutor(max_workers=count) as pool:
        futures = [
            pool.submit(_post, url, {"patient": f"{patient}-{i}"})
            for i in range(count)
        ]
        return [f.result() for f in futures]


def rush_move(base_url: str, booking_ids, target_slot_id: int):
    """count different bookings all try to move into the same free slot at once.

    Exactly one may win. The others must keep the slot they already had.
    """
    with ThreadPoolExecutor(max_workers=len(booking_ids)) as pool:
        futures = [
            pool.submit(
                _post,
                f"{base_url}/bookings/{booking_id}/reschedule",
                {"slot_id": target_slot_id},
            )
            for booking_id in booking_ids
        ]
        return [f.result() for f in futures]
