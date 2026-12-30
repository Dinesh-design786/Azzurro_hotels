# Azzurro Hotel Autonomous Agent

A zero-dependency Python agent that runs the Azzurro Hotels simulated property via its REST API.

## Architecture

- **`api.py`** — Rate-limited (default 3.5 req/s, below the 5 req/s cap), retry-resilient HTTP client built on Python stdlib (`urllib`).
- **`models.py`** — Room, booking, and repair state models plus hotel layout helpers (`single` / `double` / `family`, floor mapping, time parsing).
- **`parser.py`** — Deterministic parser for:
  - Guest booking comments (mobility/floor 1, high/low/specific floor, avoid floor/room, quiet/noise sensitivity, room-type/crib needs, group/adjacent requests).
  - Guest messages (multi-label `topics`, `escalate` strictly `true` for `refund` or `safety`, repair detection, safe reply generation that never promises refunds).
- **`scheduler.py`** — Scoring and priority queues for room assignments (protects floor 1 for `step_free` guests, avoids unnecessary upgrades, never downgrades), cleaning dispatch (prioritizes waiting guests and 4-hour SLA, never enters occupied rooms), and repairs (safety first).
- **`agent.py`** — Main event-sourced control loop using `GET /events?after=N` as the real-time source of truth, persisting state to `state/` so it can safely restart mid-day, and watching `state/commands.jsonl` for live operator overrides when a `notice` arrives.
- **`control.py`** — CLI helper to inspect live hotel state and inject manual overrides (e.g., `block-floor`, `evacuate-floor`, `move`, `clean`, `repair`) during a run.

## Setup

```bash
cp .env.example .env
# Edit .env and set HOTEL_API_KEY
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## Running a Practice or Final Day

1. Start the day on the interview page.
2. Start the agent right away (use `--reset-state` for a brand-new day):

```bash
python3 agent.py --reset-state
```

If you want to start it before clicking "Start" on the page:

```bash
python3 agent.py --reset-state --wait
```

## Handling Mid-Day Notices

When a `notice` event arrives, the agent prints a prominent banner and writes it to `state/alerts.log`. You can inspect state and issue live commands without stopping the agent:

```bash
python3 control.py status
python3 control.py block-floor 3 --reason "fumigation"
python3 control.py evacuate-floor 3 --reason "fumigation"
python3 control.py move BK123 204
python3 control.py max-cleaners 1
```
