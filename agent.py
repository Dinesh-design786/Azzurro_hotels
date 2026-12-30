"""Main autonomous hotel manager loop with persistence and live override commands."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from api import HotelAPI, HotelAPIError
from models import (
    BookingState,
    RepairRequest,
    RoomState,
    parse_hotel_minutes,
    room_floor,
    room_type_from_number,
)
from parser import analyze_message, parse_comment, parse_notice
from scheduler import (
    booking_priority_key,
    choose_best_room,
    choose_next_repair,
    choose_rooms_to_clean,
    room_needs_reassignment,
)


def load_dotenv_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def _extract_list(payload: Any, key: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        val = payload.get(key)
        if isinstance(val, list):
            return val
        for fallback in ("items", "data", "results"):
            v = payload.get(fallback)
            if isinstance(v, list):
                return v
    return []


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class HotelAgent:
    def __init__(
        self,
        api: HotelAPI,
        state_dir: Path,
        poll_interval_sec: float = 1.0,
        max_cleaners: int = 2,
    ):
        self.api = api
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.poll_interval_sec = poll_interval_sec
        self.max_cleaners = max_cleaners

        self.state_file = state_dir / "state.json"
        self.events_file = state_dir / "events.jsonl"
        self.actions_file = state_dir / "actions.jsonl"
        self.alerts_file = state_dir / "alerts.log"
        self.commands_file = state_dir / "commands.jsonl"
        self._cmd_offset = 0

        self.rooms: dict[int, RoomState] = {}
        self.bookings: dict[str, BookingState] = {}
        self.last_event_id: int = 0
        self.replied_message_ids: set[str] = set()
        self.seen_event_ids: set[str] = set()
        self.repairs: list[RepairRequest] = []
        self.notices: list[dict[str, Any]] = []
        self.active_cleaners: set[int] = set()
        self.active_repair_room: int | None = None
        self.auto_assign_enabled: bool = True
        self.auto_clean_enabled: bool = True
        self.auto_repair_enabled: bool = True

        self._last_rooms_sync = 0.0
        self._last_bookings_sync = 0.0
        self._last_status_check = 0.0
        self._load_state()

    def _log_action(self, action: str, details: dict[str, Any]) -> None:
        entry = {
            "ts_utc": _utc_now(),
            "hotel_time": self.api.last_hotel_time,
            "action": action,
            **details,
        }
        with self.actions_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
        print(f"[{self.api.last_hotel_time or '--:--'}] {action}: {json.dumps(details)}", flush=True)

    def _log_alert(self, title: str, text: str) -> None:
        banner = (
            "\n" + "=" * 72 + "\n"
            f"!!! {title} @ hotel_time={self.api.last_hotel_time} (utc={_utc_now()}) !!!\n"
            f"{text}\n"
            + "=" * 72 + "\n"
        )
        print(banner, flush=True)
        with self.alerts_file.open("a", encoding="utf-8") as f:
            f.write(banner)

    def _save_state(self) -> None:
        payload = {
            "hotel_time": self.api.last_hotel_time,
            "last_event_id": self.last_event_id,
            "replied_message_ids": sorted(self.replied_message_ids),
            "seen_event_ids": sorted(self.seen_event_ids)[-500:],
            "active_cleaners": sorted(self.active_cleaners),
            "active_repair_room": self.active_repair_room,
            "max_cleaners": self.max_cleaners,
            "auto_assign_enabled": self.auto_assign_enabled,
            "auto_clean_enabled": self.auto_clean_enabled,
            "auto_repair_enabled": self.auto_repair_enabled,
            "notices": self.notices,
            "rooms": {str(k): v.to_dict() for k, v in sorted(self.rooms.items())},
            "bookings": {k: v.to_dict() for k, v in sorted(self.bookings.items())},
            "repairs": [r.__dict__ for r in self.repairs],
        }
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self.state_file)

    def _load_state(self) -> None:
        if not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"Warning: could not load state.json: {e}", flush=True)
            return

        self.last_event_id = int(data.get("last_event_id", 0))
        self.replied_message_ids = set(data.get("replied_message_ids", []))
        self.seen_event_ids = set(str(x) for x in data.get("seen_event_ids", []))
        self.active_cleaners = set(int(x) for x in data.get("active_cleaners", []))
        self.active_repair_room = data.get("active_repair_room")
        self.max_cleaners = int(data.get("max_cleaners", self.max_cleaners))
        self.auto_assign_enabled = bool(data.get("auto_assign_enabled", True))
        self.auto_clean_enabled = bool(data.get("auto_clean_enabled", True))
        self.auto_repair_enabled = bool(data.get("auto_repair_enabled", True))
        self.notices = list(data.get("notices", []))

        for k, rd in data.get("rooms", {}).items():
            rnum = int(k)
            self.rooms[rnum] = RoomState(
                room=rnum,
                floor=int(rd.get("floor", room_floor(rnum))),
                type=str(rd.get("type", room_type_from_number(rnum))),
                occupied_by=rd.get("occupied_by"),
                clean=bool(rd.get("clean", True)),
                cleaner_inside=bool(rd.get("cleaner_inside", False)),
                dirty_since=rd.get("dirty_since"),
                repair_in_progress=bool(rd.get("repair_in_progress", False)),
                blocked=bool(rd.get("blocked", False)),
                block_reason=str(rd.get("block_reason", "")),
            )
        for bid, bd in data.get("bookings", {}).items():
            self.bookings[bid] = BookingState(
                booking_id=bid,
                guest=str(bd.get("guest", "")),
                room_type=str(bd.get("room_type", "single")),
                children=int(bd.get("children", 0)),
                step_free=bool(bd.get("step_free", False)),
                nights=int(bd.get("nights", 1)),
                status=str(bd.get("status", "confirmed")),
                room=int(bd["room"]) if bd.get("room") is not None else None,
                comment=str(bd.get("comment", "")),
                arrival_time=bd.get("arrival_time"),
                checkout_due=bd.get("checkout_due"),
                arrived_at=bd.get("arrived_at"),
                checked_out_at=bd.get("checked_out_at"),
            )
        for rep in data.get("repairs", []):
            self.repairs.append(RepairRequest(**rep))

        if self.commands_file.exists():
            self._cmd_offset = len(self.commands_file.read_text(encoding="utf-8").splitlines())

    def current_minutes(self) -> int | None:
        return parse_hotel_minutes(self.api.last_hotel_time)

    def sync_rooms(self) -> None:
        resp = self.api.get_rooms()
        now_min = self.current_minutes()
        for item in _extract_list(resp, "rooms"):
            rnum = int(item["room"])
            existing = self.rooms.get(rnum)
            is_clean = bool(item.get("clean", True))
            cleaner_inside = bool(item.get("cleaner_inside", False))
            occ = item.get("occupied_by")
            occ_str = str(occ) if occ not in (None, "", False) else None

            if existing is None:
                self.rooms[rnum] = RoomState(
                    room=rnum,
                    floor=int(item.get("floor", room_floor(rnum))),
                    type=str(item.get("type", room_type_from_number(rnum))),
                    occupied_by=occ_str,
                    clean=is_clean,
                    cleaner_inside=cleaner_inside,
                    dirty_since=None if is_clean else now_min,
                )
            else:
                was_clean = existing.clean
                existing.floor = int(item.get("floor", existing.floor))
                existing.type = str(item.get("type", existing.type))
                existing.occupied_by = occ_str
                existing.clean = is_clean
                existing.cleaner_inside = cleaner_inside
                if was_clean and not is_clean and existing.dirty_since is None:
                    existing.dirty_since = now_min
                if is_clean:
                    existing.dirty_since = None
                    self.active_cleaners.discard(rnum)
                if cleaner_inside:
                    self.active_cleaners.add(rnum)
                elif rnum in self.active_cleaners and is_clean:
                    self.active_cleaners.discard(rnum)

            # Sync booking checked_in status from room occupancy
            if occ_str and occ_str in self.bookings:
                b = self.bookings[occ_str]
                b.room = rnum
                if not b.is_checked_in() and not b.is_finished():
                    b.status = "checked_in"

        self._last_rooms_sync = time.monotonic()

    def sync_bookings(self, authoritative: bool = False) -> None:
        resp = self.api.get_bookings()
        for item in _extract_list(resp, "bookings"):
            bid = str(item["booking_id"])
            if bid in self.bookings and not authoritative:
                # Remember: GET /bookings can be stale by up to 1 hotel hour.
                # Enrich stub/missing static fields, never regress real-time status/room from events.
                b = self.bookings[bid]
                if b.is_stub:
                    b.room_type = str(item.get("room_type", b.room_type))
                    b.step_free = bool(item.get("step_free", b.step_free))
                    b.children = int(item.get("children", b.children))
                    b.nights = int(item.get("nights", b.nights))
                    b.is_stub = False
                if not b.guest and item.get("guest"):
                    b.guest = str(item["guest"])
                if not b.comment and item.get("comment"):
                    b.comment = str(item["comment"])
                if not b.arrival_time and item.get("arrival_time"):
                    b.arrival_time = str(item["arrival_time"])
                if not b.checkout_due and item.get("checkout_due"):
                    b.checkout_due = str(item["checkout_due"])
                continue

            self.bookings[bid] = BookingState(
                booking_id=bid,
                guest=str(item.get("guest", "")),
                room_type=str(item.get("room_type", "single")),
                children=int(item.get("children", 0)),
                step_free=bool(item.get("step_free", False)),
                nights=int(item.get("nights", 1)),
                status=str(item.get("status", "expected")),
                room=int(item["room"]) if item.get("room") is not None else None,
                comment=str(item.get("comment") or ""),
                arrival_time=item.get("arrival_time"),
                checkout_due=item.get("checkout_due"),
                is_stub=False,
                raw=dict(item),
            )
        self._last_bookings_sync = time.monotonic()

    def poll_events(self) -> int:
        total = 0
        while True:
            resp = self.api.get_events(after=self.last_event_id)
            events = _extract_list(resp, "events")
            next_cursor = resp.get("next")
            if not events:
                if isinstance(next_cursor, int) and next_cursor > self.last_event_id:
                    self.last_event_id = next_cursor
                break

            for ev in events:
                total += 1
                with self.events_file.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(ev) + "\n")
                ev_id = str(ev.get("event_id", ""))
                seq = ev.get("seq")
                if ev_id and ev_id in self.seen_event_ids:
                    continue
                if ev_id:
                    self.seen_event_ids.add(ev_id)
                if seq is not None:
                    try:
                        seq_int = int(seq)
                        if seq_int > self.last_event_id:
                            self.last_event_id = seq_int
                    except (ValueError, TypeError):
                        pass
                self._handle_event(ev)

            if isinstance(next_cursor, int) and next_cursor > self.last_event_id:
                self.last_event_id = next_cursor
            if len(events) < 50:
                break
        return total

    def _upsert_booking_from_event(self, data: dict[str, Any], is_full: bool = False) -> BookingState | None:
        bid = data.get("booking_id")
        if not bid:
            return None
        bid = str(bid)
        b = self.bookings.get(bid)
        if b is None:
            has_room_type = "room_type" in data and data["room_type"] is not None
            b = BookingState(
                booking_id=bid,
                guest=str(data.get("guest", "")),
                room_type=str(data.get("room_type", "single")),
                children=int(data.get("children", 0)),
                step_free=bool(data.get("step_free", False)),
                nights=int(data.get("nights", 1)),
                status=str(data.get("status", "expected")),
                room=int(data["room"]) if data.get("room") is not None else None,
                comment=str(data.get("comment") or ""),
                arrival_time=data.get("arrival_time"),
                checkout_due=data.get("checkout_due"),
                is_stub=(not is_full and not has_room_type),
                raw=dict(data),
            )
            self.bookings[bid] = b
        else:
            # Apply changed fields flexibly (supports flat dict or nested "changes")
            changes = data.get("changes") if isinstance(data.get("changes"), dict) else data
            for field_name in ("guest", "room_type", "comment", "arrival_time", "checkout_due", "status"):
                if field_name in changes and changes[field_name] is not None:
                    setattr(b, field_name, str(changes[field_name]))
            if "children" in changes and changes["children"] is not None:
                b.children = int(changes["children"])
            if "step_free" in changes and changes["step_free"] is not None:
                b.step_free = bool(changes["step_free"])
            if "nights" in changes and changes["nights"] is not None:
                b.nights = int(changes["nights"])
            if "room" in changes:
                b.room = int(changes["room"]) if changes["room"] is not None else None
        return b

    def _handle_event(self, ev: dict[str, Any]) -> None:
        etype = str(ev.get("type", ""))
        occurred_at = str(ev.get("occurred_at") or self.api.last_hotel_time or "")
        occ_min = parse_hotel_minutes(occurred_at)
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}

        print(f"[{occurred_at}] EVENT #{ev.get('event_id')} {etype}: {json.dumps(data)}", flush=True)

        if etype == "booking.created":
            b = self._upsert_booking_from_event(data, is_full=True)
            if b:
                prefs = parse_comment(b.comment)
                if prefs.notes:
                    self._log_action("comment_parsed", {"booking_id": b.booking_id, "notes": prefs.notes, "comment": b.comment})

        elif etype == "booking.changed":
            bid = str(data.get("booking_id", ""))
            if bid and bid not in self.bookings:
                try:
                    self.sync_bookings(authoritative=False)
                except HotelAPIError:
                    pass
            b = self._upsert_booking_from_event(data)
            if b and b.comment:
                prefs = parse_comment(b.comment)
                self._log_action("booking_changed_parsed", {"booking_id": b.booking_id, "notes": prefs.notes, "comment": b.comment})
            # If pre-checkin and current room no longer valid, clear it so scheduler reassigns
            if b and b.is_active_pre_checkin() and b.room is not None and room_needs_reassignment(b, self.rooms):
                self._log_action("release_invalid_room", {"booking_id": b.booking_id, "old_room": b.room})
                b.room = None

        elif etype == "booking.cancelled":
            bid = str(data.get("booking_id", ""))
            if bid in self.bookings:
                b = self.bookings[bid]
                b.status = "cancelled"
                if b.room is not None and b.room in self.rooms and self.rooms[b.room].occupied_by == bid:
                    self.rooms[b.room].occupied_by = None
                b.room = None

        elif etype == "guest.arrived":
            bid = str(data.get("booking_id", ""))
            if bid and bid not in self.bookings:
                try:
                    self.sync_bookings(authoritative=False)
                except HotelAPIError:
                    pass
            b = self.bookings.get(bid) or self._upsert_booking_from_event(data)
            if b:
                b.arrived_at = occurred_at
                if not b.is_checked_in():
                    b.status = "arrived"

        elif etype == "guest.checked_out":
            bid = str(data.get("booking_id", ""))
            rnum = int(data["room"]) if data.get("room") is not None else None
            if bid in self.bookings:
                b = self.bookings[bid]
                b.status = "checked_out"
                b.checked_out_at = occurred_at
                if rnum is None:
                    rnum = b.room
                b.room = None
            if rnum is not None and rnum in self.rooms:
                r = self.rooms[rnum]
                r.occupied_by = None
                r.clean = False
                if r.dirty_since is None:
                    r.dirty_since = occ_min if occ_min is not None else self.current_minutes()

        elif etype == "cleaning.finished":
            rnum = int(data["room"]) if data.get("room") is not None else None
            if rnum is not None and rnum in self.rooms:
                r = self.rooms[rnum]
                r.clean = True
                r.cleaner_inside = False
                r.dirty_since = None
                r.needs_clean_for_notice = False
                self.active_cleaners.discard(rnum)

        elif etype == "repair.finished":
            rnum = int(data["room"]) if data.get("room") is not None else None
            if rnum is not None:
                if rnum in self.rooms:
                    self.rooms[rnum].repair_in_progress = False
                if self.active_repair_room == rnum:
                    self.active_repair_room = None
                for req in self.repairs:
                    if req.room == rnum and req.dispatched and not req.completed:
                        req.completed = True

        elif etype == "message.received":
            self._handle_message_event(data, occ_min)

        elif etype == "notice":
            text = str(data.get("text") or data)
            self.notices.append({"event_id": ev.get("event_id"), "occurred_at": occurred_at, "text": text})
            self._log_alert("HOTEL NOTICE RECEIVED — ACTION REQUIRED", text)
            self._auto_handle_notice(text)

    def _auto_handle_notice(self, text: str) -> None:
        act = parse_notice(text)
        target_rooms: list[int] = list(act.rooms_to_block)
        for fl in act.floors_to_block:
            for r in self.rooms.values():
                if r.floor == fl and r.room not in target_rooms:
                    target_rooms.append(r.room)
        target_rooms.sort()

        if not act.must_be_empty or not target_rooms:
            return

        self._log_action(
            "notice_parsed",
            {
                "rooms": target_rooms,
                "must_be_empty": act.must_be_empty,
                "must_be_clean": act.must_be_clean,
                "deadline_minutes": act.deadline_minutes,
                "hold_until_minutes": act.hold_until_minutes,
            },
        )

        # 1. Block all target rooms first so we never move one guest into another target room
        for rnum in target_rooms:
            r = self.rooms.get(rnum)
            if not r:
                continue
            r.blocked = True
            r.block_reason = f"notice: {text[:80]}"
            r.blocked_until = act.hold_until_minutes
            if act.must_be_clean and not r.clean:
                r.needs_clean_for_notice = True
            # Release any pre-checkin reservation pointing to this room
            for b in self.bookings.values():
                if b.is_active_pre_checkin() and b.room == rnum:
                    b.room = None

        # 2. Move any currently occupying guests out to suitable clean rooms
        for rnum in target_rooms:
            r = self.rooms.get(rnum)
            if not r or not r.occupied_by:
                continue
            bid = r.occupied_by
            b = self.bookings.get(bid)
            if b is None:
                # Try syncing bookings to get accurate guest room_type/step_free/comment
                try:
                    self.sync_bookings(authoritative=False)
                except HotelAPIError:
                    pass
                b = self.bookings.get(bid) or BookingState(booking_id=bid, room_type=r.type, status="in_house", room=rnum, is_stub=True)
                self.bookings[bid] = b

            new_r = choose_best_room(b, self.rooms, self.bookings, allow_dirty=False)
            if new_r is None:
                self._log_alert(
                    "NOTICE EVACUATION WAITING FOR CLEAN ROOM",
                    f"booking_id={bid} still in room {rnum}; will retry automatically.",
                )
                continue

            try:
                self.api.assign(bid, new_r.room)
                r.occupied_by = None
                r.clean = False  # vacated room needs cleaning after guest leaves
                if r.dirty_since is None:
                    r.dirty_since = self.current_minutes()
                if act.must_be_clean:
                    r.needs_clean_for_notice = True
                b.room = new_r.room
                b.status = "in_house"
                new_r.occupied_by = bid
                self._log_action(
                    "notice_guest_moved",
                    {"booking_id": bid, "from_room": rnum, "to_room": new_r.room},
                )
            except HotelAPIError as e:
                self._log_action("notice_move_error", {"booking_id": bid, "from": rnum, "to": new_r.room, "error": str(e)})

    def _handle_message_event(self, data: dict[str, Any], occ_min: int | None) -> None:
        msg_id = str(data.get("message_id", ""))
        if not msg_id or msg_id in self.replied_message_ids:
            return
        bid = str(data.get("booking_id", "")) if data.get("booking_id") else None
        text = str(data.get("text", ""))
        booking = self.bookings.get(bid) if bid else None
        guest_name = booking.guest.split()[0] if (booking and booking.guest) else ""

        analysis = analyze_message(text, guest_name=guest_name)

        try:
            self.api.reply(
                message_id=msg_id,
                text=analysis.reply_text,
                topics=analysis.topics,
                escalate=analysis.escalate,
            )
            self.replied_message_ids.add(msg_id)
            self._log_action(
                "reply_sent",
                {
                    "message_id": msg_id,
                    "booking_id": bid,
                    "topics": analysis.topics,
                    "escalate": analysis.escalate,
                    "needs_repair": analysis.needs_repair,
                },
            )
        except HotelAPIError as e:
            self._log_action("reply_error", {"message_id": msg_id, "error": str(e)})
            # If API says already replied, mark it so we don't loop
            if e.status in (400, 409) and "already" in str(e).lower():
                self.replied_message_ids.add(msg_id)

        if analysis.needs_repair:
            target_room = analysis.mentioned_room or (booking.room if booking else None)
            if target_room is not None:
                # Avoid duplicate pending repair for the same room
                already_queued = any(
                    r.room == target_room and not r.completed for r in self.repairs
                )
                if not already_queued:
                    req = RepairRequest(
                        room=target_room,
                        booking_id=bid,
                        message_id=msg_id,
                        reason=text[:200],
                        safety=analysis.repair_safety,
                        requested_at=occ_min if occ_min is not None else self.current_minutes(),
                    )
                    self.repairs.append(req)
                    self._log_action(
                        "repair_queued",
                        {"room": target_room, "safety": req.safety, "message_id": msg_id},
                    )
            else:
                self._log_alert(
                    "REPAIR NEEDED BUT ROOM UNKNOWN",
                    f"booking_id={bid} message_id={msg_id}\n{text}",
                )

    def _run_room_assignments(self) -> None:
        if not self.auto_assign_enabled:
            return
        now_min = self.current_minutes()

        # 0. Auto-unblock rooms whose notice hold window has expired
        if now_min is not None:
            for r in self.rooms.values():
                if r.blocked and r.blocked_until is not None and now_min >= r.blocked_until:
                    r.blocked = False
                    r.blocked_until = None
                    r.block_reason = ""
                    r.needs_clean_for_notice = False
                    self._log_action("notice_room_unblocked", {"room": r.room})

        # 1. Retry moving any guest still inside a blocked room (notice evacuation)
        for r in sorted(self.rooms.values(), key=lambda x: x.room):
            if not (r.blocked and r.occupied_by):
                continue
            bid = r.occupied_by
            b = self.bookings.get(bid)
            if not b:
                continue
            new_r = choose_best_room(b, self.rooms, self.bookings, allow_dirty=False)
            if new_r is None:
                continue
            try:
                self.api.assign(bid, new_r.room)
                r.occupied_by = None
                r.clean = False
                if r.dirty_since is None:
                    r.dirty_since = now_min
                b.room = new_r.room
                b.status = "in_house"
                new_r.occupied_by = bid
                self._log_action("notice_guest_moved_retry", {"booking_id": bid, "from_room": r.room, "to_room": new_r.room})
            except HotelAPIError as e:
                self._log_action("notice_move_error", {"booking_id": bid, "from": r.room, "to": new_r.room, "error": str(e)})

        # 2. Release invalid pre-checkin assignments (e.g. room got blocked by a notice)
        for b in self.bookings.values():
            if b.is_active_pre_checkin() and b.room is not None:
                if room_needs_reassignment(b, self.rooms):
                    self._log_action("precheckin_room_invalidated", {"booking_id": b.booking_id, "room": b.room})
                    b.room = None

        # 3. Assign rooms to waiting guests or those arriving within 25 hotel minutes
        pending = []
        for b in self.bookings.values():
            if not b.is_active_pre_checkin() or b.room is not None:
                continue
            if b.is_arrived_waiting():
                pending.append(b)
            elif now_min is not None and b.arrival_minutes is not None and (b.arrival_minutes - now_min) <= 25:
                pending.append(b)

        if not pending:
            return

        pending.sort(key=lambda b: booking_priority_key(b, now_min))

        for b in pending:
            if b.is_stub:
                try:
                    self.sync_bookings(authoritative=False)
                except HotelAPIError:
                    pass
            room = choose_best_room(b, self.rooms, self.bookings, allow_dirty=False)
            if room is None:
                continue
            try:
                self.api.assign(b.booking_id, room.room)
                b.room = room.room
                if b.status in ("arrived", "waiting"):
                    b.status = "checked_in"
                    room.occupied_by = b.booking_id
                self._log_action(
                    "room_assigned",
                    {
                        "booking_id": b.booking_id,
                        "guest": b.guest,
                        "room": room.room,
                        "room_type": room.type,
                        "booked_type": b.room_type,
                        "step_free": b.step_free,
                        "is_stub": b.is_stub,
                        "comment": b.comment,
                    },
                )
            except HotelAPIError as e:
                self._log_action(
                    "assign_error",
                    {"booking_id": b.booking_id, "room": room.room, "error": str(e)},
                )

    def _run_cleaning(self) -> None:
        if not self.auto_clean_enabled:
            return
        # Recompute active cleaners conservatively from room state
        current_cleaning = {
            r.room for r in self.rooms.values() if r.cleaner_inside
        } | {
            rn for rn in self.active_cleaners if rn in self.rooms and not self.rooms[rn].clean
        }
        self.active_cleaners = current_cleaning
        free_slots = self.max_cleaners - len(self.active_cleaners)
        if free_slots <= 0:
            return

        to_clean = choose_rooms_to_clean(self.rooms, self.bookings, self.current_minutes(), free_slots)
        for room in to_clean:
            # Safety guard: never clean an occupied room!
            if room.occupied_by is not None:
                continue
            try:
                self.api.clean(room.room)
                room.cleaner_inside = True
                self.active_cleaners.add(room.room)
                self._log_action("cleaning_dispatched", {"room": room.room, "dirty_since": room.dirty_since})
            except HotelAPIError as e:
                self._log_action("clean_error", {"room": room.room, "error": str(e)})
                if "no cleaner" in str(e).lower() or "busy" in str(e).lower():
                    break

    def _run_repairs(self) -> None:
        if not self.auto_repair_enabled:
            return
        if self.active_repair_room is not None:
            return
        req = choose_next_repair(self.repairs, self.rooms)
        if req is None:
            return
        try:
            self.api.repair(req.room)
            req.dispatched = True
            self.active_repair_room = req.room
            self.rooms[req.room].repair_in_progress = True
            self._log_action(
                "repair_dispatched",
                {"room": req.room, "safety": req.safety, "reason": req.reason},
            )
        except HotelAPIError as e:
            self._log_action("repair_error", {"room": req.room, "error": str(e)})

    def _process_live_commands(self) -> None:
        if not self.commands_file.exists():
            return
        lines = self.commands_file.read_text(encoding="utf-8").splitlines()
        if len(lines) <= self._cmd_offset:
            return
        new_lines = lines[self._cmd_offset :]
        self._cmd_offset = len(lines)
        for line in new_lines:
            line = line.strip()
            if not line:
                continue
            try:
                cmd = json.loads(line)
                self._execute_command(cmd)
            except Exception as e:
                self._log_action("command_error", {"line": line, "error": str(e)})

    def _execute_command(self, cmd: dict[str, Any]) -> None:
        action = str(cmd.get("action", ""))
        self._log_action("live_command", cmd)

        if action == "block_room":
            rnum = int(cmd["room"])
            if rnum in self.rooms:
                self.rooms[rnum].blocked = True
                self.rooms[rnum].block_reason = str(cmd.get("reason", "blocked by operator"))
                for b in self.bookings.values():
                    if b.is_active_pre_checkin() and b.room == rnum:
                        b.room = None

        elif action == "unblock_room":
            rnum = int(cmd["room"])
            if rnum in self.rooms:
                self.rooms[rnum].blocked = False
                self.rooms[rnum].block_reason = ""

        elif action == "block_floor":
            fl = int(cmd["floor"])
            reason = str(cmd.get("reason", f"floor {fl} blocked"))
            for r in self.rooms.values():
                if r.floor == fl:
                    r.blocked = True
                    r.block_reason = reason
                    for b in self.bookings.values():
                        if b.is_active_pre_checkin() and b.room == r.room:
                            b.room = None

        elif action == "evacuate_floor":
            fl = int(cmd["floor"])
            for r in sorted(self.rooms.values(), key=lambda x: x.room):
                if r.floor == fl:
                    r.blocked = True
                    r.block_reason = str(cmd.get("reason", f"floor {fl} evacuated"))
                    if r.occupied_by and r.occupied_by in self.bookings:
                        b = self.bookings[r.occupied_by]
                        new_r = choose_best_room(b, self.rooms, self.bookings, allow_dirty=False)
                        if new_r:
                            self.api.assign(b.booking_id, new_r.room)
                            r.occupied_by = None
                            b.room = new_r.room
                            new_r.occupied_by = b.booking_id
                            self._log_action("evacuated_guest", {"booking_id": b.booking_id, "from": r.room, "to": new_r.room})
                        else:
                            self._log_alert("EVACUATION FAILED — NO CLEAN ROOM", f"booking_id={b.booking_id} stuck in room {r.room}")

        elif action == "move" or action == "assign":
            bid = str(cmd["booking_id"])
            rnum = int(cmd["room"])
            self.api.assign(bid, rnum)
            if bid in self.bookings:
                old = self.bookings[bid].room
                if old and old in self.rooms and self.rooms[old].occupied_by == bid:
                    self.rooms[old].occupied_by = None
                self.bookings[bid].room = rnum
            if rnum in self.rooms:
                self.rooms[rnum].occupied_by = bid

        elif action == "clean":
            rnum = int(cmd["room"])
            self.api.clean(rnum)
            if rnum in self.rooms:
                self.rooms[rnum].cleaner_inside = True
            self.active_cleaners.add(rnum)

        elif action == "repair":
            rnum = int(cmd["room"])
            self.api.repair(rnum)
            if rnum in self.rooms:
                self.rooms[rnum].repair_in_progress = True
            self.active_repair_room = rnum

        elif action == "reply":
            self.api.reply(
                message_id=str(cmd["message_id"]),
                text=str(cmd["text"]),
                topics=list(cmd["topics"]),
                escalate=bool(cmd["escalate"]),
            )
            self.replied_message_ids.add(str(cmd["message_id"]))

        elif action == "set_max_cleaners":
            self.max_cleaners = int(cmd["count"])

        elif action == "set_flags":
            if "auto_assign" in cmd:
                self.auto_assign_enabled = bool(cmd["auto_assign"])
            if "auto_clean" in cmd:
                self.auto_clean_enabled = bool(cmd["auto_clean"])
            if "auto_repair" in cmd:
                self.auto_repair_enabled = bool(cmd["auto_repair"])

    def _is_day_finished(self) -> bool:
        status = self.api.get_status()
        self._last_status_check = time.monotonic()
        if isinstance(status, dict):
            if status.get("finished") is True or status.get("done") is True:
                return True
            if str(status.get("status", "")).lower() in ("finished", "completed", "ended", "closed"):
                return True
            if status.get("running") is False:
                return True
        return False

    def run(self, wait_for_start: bool = False) -> None:
        print("Starting Azzurro Hotel Agent...", flush=True)
        while True:
            try:
                st = self.api.get_status()
                print(f"Status: {json.dumps(st)}", flush=True)
                break
            except HotelAPIError as e:
                if wait_for_start and "no hotel day" in str(e).lower():
                    print("No hotel day running yet. Waiting 3s...", flush=True)
                    time.sleep(3.0)
                    continue
                raise

        # Initial snapshot
        self.sync_rooms()
        self.sync_bookings(authoritative=(self.last_event_id == 0))
        self.poll_events()
        self._save_state()
        print(
            f"Initialized: {len(self.rooms)} rooms, {len(self.bookings)} bookings, last_event_id={self.last_event_id}",
            flush=True,
        )

        while True:
            try:
                self._process_live_commands()
                self.poll_events()

                now = time.monotonic()
                if now - self._last_rooms_sync >= 4.0:
                    self.sync_rooms()
                if now - self._last_bookings_sync >= 30.0:
                    self.sync_bookings(authoritative=False)

                self._run_room_assignments()
                self._run_cleaning()
                self._run_repairs()
                self._save_state()

                if now - self._last_status_check >= 10.0:
                    if self._is_day_finished():
                        print("\nHotel day has finished! Exiting cleanly.", flush=True)
                        self._save_state()
                        break

            except HotelAPIError as e:
                if "no hotel day" in str(e).lower() or "finished" in str(e).lower():
                    print(f"\nHotel day ended/unavailable: {e}", flush=True)
                    self._save_state()
                    break
                print(f"API error in loop (will retry): {e}", flush=True)
            except KeyboardInterrupt:
                print("\nInterrupted by user; state saved.", flush=True)
                self._save_state()
                break
            except Exception as e:
                print(f"Unexpected error in loop (continuing): {e}", flush=True)

            time.sleep(self.poll_interval_sec)


def main() -> int:
    base_dir = Path(__file__).resolve().parent
    load_dotenv_file(base_dir / ".env")

    parser = argparse.ArgumentParser(description="Autonomous Azzurro Hotels manager")
    parser.add_argument("--base-url", default=os.environ.get("HOTEL_API_BASE", "https://ai-interview.azzurrohotels.com/api/hotel/v1"))
    parser.add_argument("--api-key", default=os.environ.get("HOTEL_API_KEY", ""))
    parser.add_argument("--state-dir", default=str(base_dir / "state"))
    parser.add_argument("--max-rps", type=float, default=float(os.environ.get("MAX_RPS", "3.5")))
    parser.add_argument("--poll-interval", type=float, default=float(os.environ.get("POLL_INTERVAL_SEC", "1.0")))
    parser.add_argument("--reset-state", action="store_true", help="Clear previous state before starting a new practice/final day")
    parser.add_argument("--wait", action="store_true", help="Wait until a hotel day is started on the interview page")
    args = parser.parse_args()

    if not args.api_key:
        print("Error: set HOTEL_API_KEY in environment or .env, or pass --api-key.", file=sys.stderr)
        return 2

    state_dir = Path(args.state_dir)
    if args.reset_state and state_dir.exists():
        for fname in ("state.json", "events.jsonl", "actions.jsonl", "alerts.log", "commands.jsonl"):
            p = state_dir / fname
            if p.exists():
                p.unlink()

    api = HotelAPI(args.base_url, args.api_key, max_rps=args.max_rps)
    agent = HotelAgent(api, state_dir=state_dir, poll_interval_sec=args.poll_interval)
    agent.run(wait_for_start=args.wait)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
