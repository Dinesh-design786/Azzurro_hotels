"""Decision engine for room assignment, cleaning dispatch, and repair scheduling."""

from __future__ import annotations

from models import ROOM_TYPE_RANK, BookingState, RepairRequest, RoomState
from parser import CommentPreferences, parse_comment


def _reserved_room_map(bookings: dict[str, BookingState]) -> dict[int, str]:
    """Map room number -> booking_id for active pre-checkin bookings holding a room."""
    reserved: dict[int, str] = {}
    for b in bookings.values():
        if b.room is not None and (b.is_active_pre_checkin() or b.is_checked_in()):
            reserved[b.room] = b.booking_id
    return reserved


def _room_is_free_for_booking(
    room: RoomState,
    booking: BookingState,
    reserved: dict[int, str],
) -> bool:
    if room.blocked:
        return False
    if room.occupied_by is not None and room.occupied_by != booking.booking_id:
        return False
    holder = reserved.get(room.room)
    if holder is not None and holder != booking.booking_id:
        return False
    return True


def _is_adjacent_to_kids(
    room: RoomState,
    rooms: dict[int, RoomState],
    bookings: dict[str, BookingState],
) -> bool:
    for delta in (-1, 1):
        nbr = rooms.get(room.room + delta)
        if not nbr:
            continue
        if nbr.type == "family":
            return True
        if nbr.occupied_by and nbr.occupied_by in bookings:
            if bookings[nbr.occupied_by].children > 0:
                return True
    return False


def _booking_meets_hard_constraints(
    room: RoomState,
    booking: BookingState,
    prefs: CommentPreferences,
    allow_dirty: bool = False,
) -> bool:
    if room.blocked:
        return False
    if room.type_rank < booking.required_rank:
        return False
    if (booking.step_free or prefs.require_floor_1) and room.floor != 1:
        return False
    if not allow_dirty and not room.clean:
        return False
    return True


def score_room_for_booking(
    room: RoomState,
    booking: BookingState,
    prefs: CommentPreferences,
    rooms: dict[int, RoomState],
    bookings: dict[str, BookingState],
) -> float:
    score = 0.0

    # Clean rooms strongly preferred
    if room.clean:
        score += 1000.0
    else:
        score -= 500.0
        if room.cleaner_inside:
            score += 50.0  # already being cleaned

    # Explicit room request
    if prefs.exact_room is not None:
        if room.room == prefs.exact_room:
            score += 500.0
        else:
            score -= 50.0

    # Avoid explicit rooms/floors
    if room.room in prefs.avoid_rooms:
        score -= 400.0
    if room.floor in prefs.avoid_floors:
        score -= 300.0

    # Preferred floors
    if prefs.preferred_floors:
        if room.floor in prefs.preferred_floors:
            score += 200.0
        else:
            score -= 80.0

    # High / low floor preferences
    if prefs.prefer_high_floor:
        score += room.floor * 25.0
    if prefs.prefer_low_floor and not (booking.step_free or prefs.require_floor_1):
        # Prefer floor 2 to save precious floor 1 accessible rooms, then 1, 3, 4
        low_map = {2: 60.0, 1: 45.0, 3: 10.0, 4: -10.0}
        score += low_map.get(room.floor, 0.0)

    # Quiet preference: higher floor, away from lobby/floor 1, away from family/kids
    if prefs.prefer_quiet:
        if room.floor >= 3:
            score += 60.0
        elif room.floor == 1:
            score -= 40.0
        if _is_adjacent_to_kids(room, rooms, bookings):
            score -= 45.0
        # Prefer end rooms away from center/lift if possible
        if room.room % 10 in (1, 2):
            score += 10.0

    # Room type fit: prefer exact match to preserve larger rooms (especially family)
    desired_rank = booking.required_rank
    if booking.is_stub:
        # Unknown booking details (hourly GET /bookings hasn't listed them yet):
        # NEVER risk giving a too-small single room when a double/family is available!
        if room.type_rank >= 2:
            score += 220.0
            desired_rank = 2  # prefer double over family to conserve family rooms
        else:
            score -= 220.0
    elif prefs.min_room_type or prefs.prefer_larger_room:
        min_rank = ROOM_TYPE_RANK.get(prefs.min_room_type, desired_rank) if prefs.min_room_type else desired_rank
        if prefs.prefer_larger_room:
            min_rank = max(min_rank, min(3, booking.required_rank + 1))
        if room.type_rank >= min_rank:
            score += 180.0
        else:
            score -= 180.0
        desired_rank = max(desired_rank, min_rank)

    if room.type_rank == desired_rank:
        score += 90.0
    elif room.type_rank > desired_rank:
        diff = room.type_rank - desired_rank
        if prefs.prefer_larger_room:
            score += 40.0
        else:
            # Mild penalty for upgrading so we keep family/double rooms available
            score -= 35.0 * diff

    # Protect Floor 1 for step_free guests!
    if not (booking.step_free or prefs.require_floor_1) and 1 not in prefs.preferred_floors:
        if room.floor == 1:
            score -= 70.0

    # Group / adjacent preference
    if prefs.wants_near_group:
        target = None
        if prefs.wants_adjacent_booking_id and prefs.wants_adjacent_booking_id in bookings:
            target = bookings[prefs.wants_adjacent_booking_id]
        if target and target.room:
            if target.room // 100 == room.floor:
                score += 80.0
                if abs(target.room - room.room) == 1:
                    score += 60.0
        else:
            # Check any active guest who also asked for near group or same surname
            surname = booking.guest.split()[-1].lower() if booking.guest.split() else ""
            for other in bookings.values():
                if other.booking_id == booking.booking_id or not other.room or other.is_finished():
                    continue
                other_surname = other.guest.split()[-1].lower() if other.guest.split() else ""
                if surname and other_surname == surname:
                    if other.room // 100 == room.floor:
                        score += 60.0
                    if abs(other.room - room.room) == 1:
                        score += 40.0

    # Slight preference for lower room number for determinism
    score -= (room.room % 100) * 0.01
    return score


def choose_best_room(
    booking: BookingState,
    rooms: dict[int, RoomState],
    bookings: dict[str, BookingState],
    allow_dirty: bool = False,
) -> RoomState | None:
    prefs = parse_comment(booking.comment)
    reserved = _reserved_room_map(bookings)

    candidates: list[tuple[float, RoomState]] = []
    for room in rooms.values():
        if not _room_is_free_for_booking(room, booking, reserved):
            continue
        if not _booking_meets_hard_constraints(room, booking, prefs, allow_dirty=allow_dirty):
            continue
        sc = score_room_for_booking(room, booking, prefs, rooms, bookings)
        candidates.append((sc, room))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[0], item[1].room))
    return candidates[0][1]


def room_needs_reassignment(
    booking: BookingState,
    rooms: dict[int, RoomState],
) -> bool:
    """Return True if a pre-checkin booking's assigned room is now invalid or blocked."""
    if booking.room is None:
        return True
    room = rooms.get(booking.room)
    if room is None or room.blocked:
        return True
    if room.occupied_by is not None and room.occupied_by != booking.booking_id:
        return True
    prefs = parse_comment(booking.comment)
    if room.type_rank < booking.required_rank:
        return True
    if (booking.step_free or prefs.require_floor_1) and room.floor != 1:
        return True
    if room.floor in prefs.avoid_floors or room.room in prefs.avoid_rooms:
        return True
    return False


def booking_priority_key(booking: BookingState, current_minutes: int | None) -> tuple:
    """Lower tuple = higher priority for room assignment."""
    prefs = parse_comment(booking.comment)
    is_waiting = 0 if booking.status in ("arrived", "waiting") else 1
    is_constrained = 0 if (booking.step_free or prefs.require_floor_1 or booking.room_type == "family") else 1
    arr_min = booking.arrived_minutes if booking.arrived_minutes is not None else booking.arrival_minutes
    if arr_min is None:
        arr_min = 9999
    # If already waiting, sort by earliest arrived_at (most urgent before 30-min timeout!)
    return (is_waiting, is_constrained, arr_min, booking.booking_id)


def choose_rooms_to_clean(
    rooms: dict[int, RoomState],
    bookings: dict[str, BookingState],
    current_minutes: int | None,
    max_to_dispatch: int,
) -> list[RoomState]:
    if max_to_dispatch <= 0:
        return []

    dirty_candidates = [
        r for r in rooms.values()
        if (not r.clean)
        and (r.occupied_by is None)
        and (not r.cleaner_inside)
        and ((not r.blocked) or r.needs_clean_for_notice)
    ]
    if not dirty_candidates:
        return []

    # Check unassigned waiting/arrived guests to prioritize rooms they can use
    waiting_guests = [
        b for b in bookings.values()
        if b.status in ("arrived", "waiting") and b.room is None
    ]
    assigned_room_to_booking = {
        b.room: b for b in bookings.values()
        if b.room is not None and b.is_active_pre_checkin()
    }

    def clean_priority(r: RoomState) -> tuple:
        # 0. Needed clean for a mid-day notice deadline?
        notice_urgent = 0 if r.needs_clean_for_notice else 1

        # 1. Urgently needed by a waiting guest?
        needed_by_waiting = 1
        for wb in waiting_guests:
            prefs = parse_comment(wb.comment)
            if _booking_meets_hard_constraints(r, wb, prefs, allow_dirty=True):
                needed_by_waiting = 0
                break

        # 2. Assigned to a booking arriving soon?
        assigned_b = assigned_room_to_booking.get(r.room)
        if assigned_b:
            arr_min = assigned_b.arrived_minutes or assigned_b.arrival_minutes or 9999
            soon_assigned = 0 if (assigned_b.status in ("arrived", "waiting")) else 1
        else:
            arr_min = 9999
            soon_assigned = 2

        # 3. Oldest dirty_since (guarantee <= 240 min SLA)
        dirty_age = r.dirty_since if r.dirty_since is not None else 0
        if current_minutes is not None and r.dirty_since is not None:
            age_minutes = current_minutes - r.dirty_since
            sla_urgent = 0 if age_minutes >= 150 else 1
        else:
            sla_urgent = 1

        # 4. Scarce capacity tie-breaker (floor 1 and family rooms)
        scarce = 0 if (r.floor == 1 or r.type == "family") else 1

        return (needed_by_waiting, notice_urgent, sla_urgent, soon_assigned, arr_min, dirty_age, scarce, r.room)

    dirty_candidates.sort(key=clean_priority)
    return dirty_candidates[:max_to_dispatch]


def choose_next_repair(
    repairs: list[RepairRequest],
    rooms: dict[int, RoomState],
) -> RepairRequest | None:
    pending = [
        req for req in repairs
        if (not req.dispatched) and (not req.completed) and req.room in rooms and (not rooms[req.room].blocked)
    ]
    if not pending:
        return None
    pending.sort(key=lambda req: (0 if req.safety else 1, req.requested_at or 0, req.room))
    return pending[0]
