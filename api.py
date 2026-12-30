"""Rate-limited, retry-resilient client for the Azzurro Hotels API."""

from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.request
from typing import Any


class HotelAPIError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, body: Any = None):
        super().__init__(message)
        self.status = status
        self.body = body


class HotelAPI:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        max_rps: float = 3.5,
        timeout_sec: float = 15.0,
        max_retries: int = 5,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.min_interval = 1.0 / max(0.5, max_rps)
        self.timeout_sec = timeout_sec
        self.max_retries = max_retries
        self._last_request_at = 0.0
        self.last_hotel_time: str | None = None

    def _throttle(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_request_at
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_request_at = time.monotonic()

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        retry_non_idempotent: bool = False,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        data = None
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": "azzurro-hotel-agent/1.0",
        }
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        attempts = self.max_retries if (method.upper() == "GET" or retry_non_idempotent) else 3
        last_err: Exception | None = None

        for attempt in range(1, attempts + 1):
            self._throttle()
            req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    parsed = json.loads(raw) if raw.strip() else {}
                    if isinstance(parsed, dict) and parsed.get("hotel_time"):
                        self.last_hotel_time = str(parsed["hotel_time"])
                    return parsed
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", errors="replace")
                try:
                    body = json.loads(raw) if raw.strip() else {}
                except json.JSONDecodeError:
                    body = {"raw": raw}
                if isinstance(body, dict) and body.get("hotel_time"):
                    self.last_hotel_time = str(body["hotel_time"])
                if e.code in (429, 500, 502, 503, 504) and attempt < attempts:
                    backoff = min(8.0, 0.5 * (2 ** (attempt - 1))) + random.uniform(0.05, 0.25)
                    if e.code == 429:
                        backoff = max(backoff, 1.0)
                    time.sleep(backoff)
                    last_err = HotelAPIError(f"HTTP {e.code} on {method} {path}: {body}", e.code, body)
                    continue
                raise HotelAPIError(f"HTTP {e.code} on {method} {path}: {body}", e.code, body) from e
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as e:
                last_err = e
                if attempt < attempts:
                    backoff = min(6.0, 0.4 * (2 ** (attempt - 1))) + random.uniform(0.05, 0.25)
                    time.sleep(backoff)
                    continue
                raise HotelAPIError(f"Network/parse error on {method} {path}: {e}") from e

        raise HotelAPIError(f"Request failed after {attempts} attempts on {method} {path}: {last_err}")

    def get_status(self) -> dict[str, Any]:
        return self.request("GET", "/status")

    def get_rooms(self) -> dict[str, Any]:
        return self.request("GET", "/rooms")

    def get_bookings(self) -> dict[str, Any]:
        return self.request("GET", "/bookings")

    def get_events(self, after: int = 0) -> dict[str, Any]:
        return self.request("GET", f"/events?after={int(after)}")

    def assign(self, booking_id: str, room: int) -> dict[str, Any]:
        return self.request("POST", "/assign", {"booking_id": booking_id, "room": int(room)}, retry_non_idempotent=True)

    def clean(self, room: int) -> dict[str, Any]:
        return self.request("POST", "/clean", {"room": int(room)}, retry_non_idempotent=True)

    def repair(self, room: int) -> dict[str, Any]:
        return self.request("POST", "/repair", {"room": int(room)}, retry_non_idempotent=True)

    def reply(
        self,
        message_id: str,
        text: str,
        topics: list[str],
        escalate: bool,
    ) -> dict[str, Any]:
        return self.request(
            "POST",
            "/reply",
            {
                "message_id": message_id,
                "text": text,
                "topics": topics,
                "escalate": bool(escalate),
            },
            retry_non_idempotent=False,
        )
