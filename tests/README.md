# Tests — Donor Management Assistant

Two suites, both runnable offline. No pytest, no httpx, no API key needed.

## Python suite — `test_phi.py` (server + PHI scrubbing)

    venv/bin/python tests/test_phi.py

Starts the app in-process on a scratch SQLite DB (temp dir) with Claude
mocked, then exercises the real HTTP endpoints with urllib. Covers:

- the PHI scrubber (MRN / DOB / phone / SSN patterns; OPTN IDs untouched)
- `/api/chat` scrubbing before text reaches Claude, plus the `phiScrubbed` flag
- `/api/photo-read` dropping identifier text from vision reads
- `/api/handoff` scrubbing the donor record before storage, one-time claim, expiry
- `/api/share-case` rejecting identifier-shaped payloads (mrn / dob / name / optn keys)
- Rule 21 present in the system prompt; the 20 prior rules and the ```rec trailer intact
- frontend static checks (photo hints, no identifier fields, no alert/Notification code,
  ECHO tank/off-pressors computed not tickable)
- regression: rec extraction, share validation, expired seats

## Frontend suite — `frontend.test.js` (jsdom, in-place logic)

    node tests/frontend.test.js

Loads `static/index.html` in jsdom with fetch stubbed and exercises the
computed frontend logic directly. Covers:

- due-list MAP tiers (<50 urgent, 50–60 attention, >60 on track;
  a single MAP >110 raises nothing — Angela has not ruled on it)
- liver card reference ranges (AST 10–40, ALT 7–56, bilirubin 0.3–1.2)
- ECHO readiness computed states (Met / Pending / Unknown; tank and
  off-pressors are NOT tickable — only Solu-Medrol / T4 / time are)
- handover payload keys (no name / MRN / DOB fields; OPTN ID + coordinator kept)
- photo hint text, chat PHI note element, To-do + BD review tabs
- zero `alert()` / Notification code

jsdom lives in `tests/node_modules/` (installed with `npm install` in
`tests/`); it is gitignored and never pushed.

## Rules for these tests

- Full suite must pass before pushing. If a test fails, fix the code,
  not the test — unless the test itself is wrong, in which case say so.
- The jsdom suite documents two behaviours Angela has NOT ruled on yet
  (single MAP >110 raises nothing; below-range LFTs are flagged). If she
  rules differently, update the code AND the test together.
