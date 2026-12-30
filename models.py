"""Data models, hotel constants, and time helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

ROOM_TYPE_RANK: dict[str, int] = {
    "single": 1,
    "double": 2,
    "family": 3,
}

ALLOWED_TOPICS: tuple[str, ...] = (
    "room_problem",
    "noise",
    "late_arrival",
    "early_checkin",
    "refund",
    "lost_property",
    "safety",
    "question",
)

ALL_FLOORS: tuple[int, ...] = (1, 2, 3, 4)


def room_floor(room: int) -> int:
    return room // 100


def room_type_from_number(room: int) -> str:
    last = room % 10
    if last in (1, 2):
        return "single"
    if last in (3, 4):
        return "double"
    if last == 5:
        return "family"
    raise ValueError(f"Unexpected room number: {room}")


def parse_hotel_minutes(ts: str | None) -> int | None:
    """Parse 'HH:MM', '4:30pm', or ISO-like string to minutes since midnight."""
    if not ts:
        return None
    s = str(ts).strip().lower()
    if "t" in s:
        s = s.split("t", 1)[1]
    if " " in s:
        s = s.split(" ")[-1]
    is_pm = s.endswith("pm")
    is_am = s.endswith("am")
    if is_pm or is_am:
        s = s[:-2].strip()
    parts = s.split(":")
    if len(parts) >= 2:
        try:
            hh = int(parts[0])
            mm = int(parts[1][:2])
            if is_pm and hh < 12:
                hh += 12
            elif is_am and hh == 12:
                hh = 0
            return hh * 60 + mm
        except ValueError:
            return None
    if is_pm or is_am:
        try:
            hh = int(s)
            if is_pm and hh < 12:
                hh += 12
            elif is_am and hh == 12:
                hh = 0
            return hh * 60
        except ValueError:
            return None
    return None


@dataclass
class RoomState:
    room: int
    floor: int
    type: str
    occupied_by: str | None = None
    clean: bool = True
    cleaner_inside: bool = False
    dirty_since: int | None = None  # hotel minutes
    repair_in_progress: bool = False
    blocked: bool = False
    block_reason: str = ""
    blocked_until: int | None = None  # hotel minutes (optional auto-unblock)
    needs_clean_for_notice: bool = False

    @property
    def type_rank(self) -> int:
        return ROOM_TYPE_RANK.get(self.type, 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "room": self.room,
            "floor": self.floor,
            "type": self.type,
            "occupied_by": self.occupied_by,
            "clean": self.clean,
            "cleaner_inside": self.cleaner_inside,
            "dirty_since": self.dirty_since,
            "repair_in_progress": self.repair_in_progress,
            "blocked": self.blocked,
            "block_reason": self.block_reason,
            "blocked_until": self.blocked_until,
            "needs_clean_for_notice": self.needs_clean_for_notice,
        }


@dataclass
class BookingState:
    booking_id: str
    guest: str = ""
    room_type: str = "single"
    children: int = 0
    step_free: bool = False
    nights: int = 1
    status: str = "expected"  # expected, confirmed, arrived, in_house, checked_out, cancelled, no_show
    room: int | None = None
    comment: str = ""
    arrival_time: str | None = None
    checkout_due: str | None = None
    arrived_at: str | None = None
    checked_out_at: str | None = None
    is_stub: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def required_rank(self) -> int:
        return ROOM_TYPE_RANK.get(self.room_type, 1)

    @property
    def arrival_minutes(self) -> int | None:
        return parse_hotel_minutes(self.arrival_time)

    @property
    def arrived_minutes(self) -> int | None:
        return parse_hotel_minutes(self.arrived_at)

    def is_arrived_waiting(self) -> bool:
        return self.status in ("arrived", "waiting")

    def is_active_pre_checkin(self) -> bool:
        return self.status in ("expected", "confirmed", "booked", "pending", "arrived", "waiting")

    def is_checked_in(self) -> bool:
        return self.status in ("checked_in", "staying", "occupied", "in_house")

    def is_finished(self) -> bool:
        return self.status in ("checked_out", "cancelled", "no_show", "left")

    def to_dict(self) -> dict[str, Any]:
        return {
            "booking_id": self.booking_id,
            "guest": self.guest,
            "room_type": self.room_type,
            "children": self.children,
            "step_free": self.step_free,
            "nights": self.nights,
            "status": self.status,
            "room": self.room,
            "comment": self.comment,
            "arrival_time": self.arrival_time,
            "checkout_due": self.checkout_due,
            "arrived_at": self.arrived_at,
            "checked_out_at": self.checked_out_at,
        }


@dataclass
class RepairRequest:
    room: int
    booking_id: str | None
    message_id: str | None
    reason: str
    safety: bool = False
    requested_at: int | None = None  # hotel minutes
    dispatched: bool = False
    completed: bool = False
