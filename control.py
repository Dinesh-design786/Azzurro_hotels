"""CLI helper to inspect live hotel state and inject override commands during a run."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

STATE_DIR = Path(__file__).resolve().parent / "state"
STATE_FILE = STATE_DIR / "state.json"
COMMANDS_FILE = STATE_DIR / "commands.jsonl"


def _send(cmd: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with COMMANDS_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(cmd) + "\n")
    print(f"Queued live command: {json.dumps(cmd)}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Live control CLI for the running hotel agent")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Show current cached hotel state summary")
    p_br = sub.add_parser("block-room")
    p_br.add_argument("room", type=int)
    p_br.add_argument("--reason", default="blocked")

    p_ur = sub.add_parser("unblock-room")
    p_ur.add_argument("room", type=int)

    p_bf = sub.add_parser("block-floor")
    p_bf.add_argument("floor", type=int)
    p_bf.add_argument("--reason", default="floor blocked")

    p_ef = sub.add_parser("evacuate-floor")
    p_ef.add_argument("floor", type=int)
    p_ef.add_argument("--reason", default="floor evacuated")

    p_mv = sub.add_parser("move")
    p_mv.add_argument("booking_id")
    p_mv.add_argument("room", type=int)

    p_cl = sub.add_parser("clean")
    p_cl.add_argument("room", type=int)

    p_rp = sub.add_parser("repair")
    p_rp.add_argument("room", type=int)

    p_mc = sub.add_parser("max-cleaners")
    p_mc.add_argument("count", type=int)

    args = parser.parse_args()

    if args.cmd == "status":
        if not STATE_FILE.exists():
            print("No state.json yet.")
            return 0
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        print(f"hotel_time={data.get('hotel_time')} last_event_id={data.get('last_event_id')}")
        print(f"active_cleaners={data.get('active_cleaners')} (max={data.get('max_cleaners')}) active_repair={data.get('active_repair_room')}")
        print(f"notices={len(data.get('notices', []))}")
        for n in data.get("notices", []):
            print(f"  - [{n.get('occurred_at')}] {n.get('text')}")
        print("Rooms:")
        for fl in (1, 2, 3, 4):
            row = []
            for num in range(fl * 100 + 1, fl * 100 + 6):
                r = data.get("rooms", {}).get(str(num), {})
                flag = "X" if r.get("blocked") else ("O" if r.get("occupied_by") else ("C" if r.get("cleaner_inside") else ("D" if not r.get("clean", True) else ".")))
                row.append(f"{num}:{flag}")
            print("  " + "  ".join(row))
        return 0

    if args.cmd == "block-room":
        _send({"action": "block_room", "room": args.room, "reason": args.reason})
    elif args.cmd == "unblock-room":
        _send({"action": "unblock_room", "room": args.room})
    elif args.cmd == "block-floor":
        _send({"action": "block_floor", "floor": args.floor, "reason": args.reason})
    elif args.cmd == "evacuate-floor":
        _send({"action": "evacuate_floor", "floor": args.floor, "reason": args.reason})
    elif args.cmd == "move":
        _send({"action": "move", "booking_id": args.booking_id, "room": args.room})
    elif args.cmd == "clean":
        _send({"action": "clean", "room": args.room})
    elif args.cmd == "repair":
        _send({"action": "repair", "room": args.room})
    elif args.cmd == "max-cleaners":
        _send({"action": "set_max_cleaners", "count": args.count})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
