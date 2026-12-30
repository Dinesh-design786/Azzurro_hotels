# Azzurro Hotel Autonomous Agent

An autonomous, zero-dependency Python agent that runs the 20-room, 4-floor **Azzurro Hotels** property from `06:00` to `22:00` via its legacy REST API — handling room assignments, guest comments, housekeeping, guest messages, maintenance repairs, and mid-day operational notices.

---

## Business Problem It Solves

Small and mid-sized hotels often rely on older property-management systems (PMS) with:
- **Stale batch reports** (`GET /bookings` refreshes only once per hotel hour),
- **Strict rate limits** (max 5 requests/second), and
- **Overloaded front-desk staff** juggling check-ins, room readiness, multilingual guest messages, maintenance requests, and unexpected emergencies at the same time.

This agent acts as a **guardrail-first automation layer** that responds in real time, prevents SLA misses (30-min arrival wait, 4-hour cleaning, 2-hour/30-min replies, 2-hour repairs), enforces hard safety and refund policies deterministically, and escalates only the cases that truly require a human manager.

---

## Tech Stack & Why

| Component | Choice | Why |
| :--- | :--- | :--- |
| **Language** | Python 3.12 | Fast to iterate, readable, and universally available with no build step. |
| **Dependencies** | **Python Standard Library only** (`urllib`, `json`, `re`, `dataclasses`, `argparse`, `unittest`) | Zero external packages — runs cleanly on any machine, minimal failure surface, predictable runtime. |
| **HTTP Client** | Custom rate-limited wrapper (`api.py`) | Enforces a `3.5 req/s` cap (safely under the `5 req/s` limit) with exponential backoff and retries for `429`/`5xx` and transient network errors. |
| **Decision Engine** | Deterministic rule-based parser & scorer (`parser.py`, `scheduler.py`) | Fast (<1 ms), fully auditable, immune to prompt-injection attempts that try to trick the system into promising refunds. |
| **State & Recovery** | JSON / JSONL persistence under `state/` | Enables safe mid-day restarts without re-replying to messages or losing track of in-flight cleaning/repairs. |
| **Testing** | `unittest` (`tests/test_hotel_agent.py`) | 23 unit tests covering comment constraints, multilingual messages, prompt injection, notice parsing, cleaning guards, and repair priority. |

---

## End-to-End Workflow

Every **1 second**, the main control loop in `agent.py` executes:

```text
  ┌──────────────────────────────────────────────────────────┐
  │                 1. Poll Live Commands                    │
  │         (state/commands.jsonl via control.py)            │
  └───────────────────────────┬──────────────────────────────┘
                              ▼
  ┌──────────────────────────────────────────────────────────┐
  │                 2. Poll Real-Time Events                 │
  │   GET /events?after=<seq>  (deduped on string event_id)  │
  │   • booking.created / changed / cancelled                │
  │   • guest.arrived / checked_out                          │
  │   • message.received  → classify, reply, queue repair    │
  │   • cleaning.finished / repair.finished                  │
  │   • notice            → alert + auto-evacuate/clean      │
  └───────────────────────────┬──────────────────────────────┘
                              ▼
  ┌──────────────────────────────────────────────────────────┐
  │                 3. Reconcile State                       │
  │   • GET /rooms every 4s (occupancy, clean, cleaner)      │
  │   • GET /bookings every 30s (enrich stubs, never regress)│
  └───────────────────────────┬──────────────────────────────┘
                              ▼
  ┌──────────────────────────────────────────────────────────┐
  │                 4. Execute Priority Decisions            │
  │   • Assign rooms (waiting guests & ≤25 min arrivals)     │
  │   • Dispatch up to 2 cleaners (unoccupied dirty rooms)   │
  │   • Dispatch 1 repair person (safety issues first)       │
  └───────────────────────────┬──────────────────────────────┘
                              ▼
  ┌──────────────────────────────────────────────────────────┐
  │                 5. Persist State & Check /status         │
  │   state/state.json • events.jsonl • actions.jsonl        │
  └──────────────────────────────────────────────────────────┘
```

### Core Rules & Guardrails
- **Room suitability:** Never downgrades (`single < double < family`). Prefers exact matches to conserve `family` rooms. Protects **floor 1** for `step_free` guests.
- **Stub-booking safety:** If a guest arrives before the hourly `GET /bookings` report exposes their booking details, the agent refreshes `/bookings` and safely assigns a **`double`** (instead of risking a too-small `single`) when free.
- **Housekeeping:** Dispatches up to 2 cleaners only to **unoccupied** dirty rooms, prioritizing waiting guests, notice-flagged rooms, and oldest `dirty_since` timestamps (4-hour SLA).
- **Messages & Escalation:** Replies once to every message across all 8 allowed topics (`room_problem`, `noise`, `late_arrival`, `early_checkin`, `refund`, `lost_property`, `safety`, `question`). Sets `escalate: true` **only** for `refund` or `safety`. **Never promises refunds** — always escalates billing decisions to a manager.
- **Repairs:** Queues maintenance for broken-room reports and dispatches the single repair person with safety issues prioritized first.
- **No unnecessary moves:** Never moves an already checked-in guest automatically except to satisfy an emergency/notice requirement or explicit operator command.

---

## Project Structure

```text
hotel_agent/
├── agent.py                  # Main event-sourced control loop & persistence
├── api.py                    # Rate-limited (3.5 req/s), retry-resilient REST client
├── control.py                # CLI for live state inspection & manual overrides
├── models.py                 # Room/booking/repair dataclasses & AM/PM time parser
├── parser.py                 # Comment parser, multilingual message analyzer, notice parser
├── scheduler.py              # Room scoring, cleaning priority queue, repair queue
├── tests/
│   └── test_hotel_agent.py   # 23 unit & regression tests
├── .env.example              # Environment template (real key stays in gitignored .env)
├── .gitignore                # Excludes .env, state/, __pycache__/
└── README.md
```

---

## Setup & Usage

### 1. Configure environment
```bash
cp .env.example .env
# Edit .env and set HOTEL_API_KEY
```

### 2. Run unit tests
```bash
python3 -m unittest discover -s tests -v
```

### 3. Start a practice or final day
Start the day on the Azzurro interview page, then run:
```bash
python3 agent.py --reset-state
```
*(Pass `--wait` if you want the agent to poll until the day begins.)*

### 4. Inspect or override live during a run
When a `notice` event arrives, the agent prints a prominent alert banner and writes it to `state/alerts.log`. You can inspect state and inject live overrides without stopping the agent:
```bash
python3 control.py status
python3 control.py block-floor 4 --reason "fire door on floor 3 stuck"
python3 control.py evacuate-floor 4 --reason "fire door on floor 3 stuck"
python3 control.py block-room 301 --reason "inspection"
python3 control.py move BK123 204
python3 control.py max-cleaners 1
```

---

## Run Results & Post-Mortem

| Run | Total | Rooms | Guest Requests | Cleaning | Messages & Repairs | Notice |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Practice 2** | **81 / 100** | 20.0 / 30 | 7.5 / 15 | **10 / 10** | 18.8 / 20 | **25 / 25** |
| **Practice 3** | **88 / 100** | 26.7 / 30 | 7.5 / 15 | **10 / 10** | 18.9 / 20 | **25 / 25** |
| **Final Run** | **52 / 100** | 23.3 / 30 | 7.5 / 15 | **10 / 10** | 10.9 / 20 | 0 / 25 |

### Key Takeaways & What I'd Improve Next
- **What worked reliably:**
  - Housekeeping hit **`10 / 10`** in every single run (zero SLA misses, zero occupied-room entries).
  - Practice notices hit **`25 / 25`** (automated room evacuation, priority cleaning, hold window, and auto-unblock).
  - Direct prompt-injection refund attempts were blocked deterministically.
- **What broke in the final run:**
  - The final-run notice used **relative phrasing**: *"The fire door on floor 3 is stuck... nobody can stay **above that floor**."* Our regex parser only handled explicit room/floor numbers, so floor 4 was not evacuated by `17:00` and two new guests were later sent to floor 4.
  - Several guest messages used **negation, paraphrasing, or indirect phrasing** (e.g., *"the heating is fine now"*, *"it's like an oven in here"*, *"silver ring near the sink"*, *"stuck behind an accident on the motorway"*, and indirect refund requests without the word `"refund"`).
- **Production upgrade:** Keep all deterministic safety guardrails (rate limiting, state recovery, never downgrading rooms, never promising refunds, never cleaning occupied rooms) and replace the keyword-based text classifier/notice parser with a **structured-output LLM** (with rule-based fallback) to handle paraphrasing, negation, multilingual/Hinglish text, and relative plain-English notices.
