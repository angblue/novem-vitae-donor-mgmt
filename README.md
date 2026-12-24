# Novem Vitae Donor Management Assistant — standalone web app

Backend: FastAPI (`server.py`), SQLite (`donor-mgmt.db`). The frontend lives
in `static/` and is served at `/`; the Novi cat image is served at
`/novi-cat.webp`.

This is the Claude recreation of the Microsoft Copilot Studio **Donor
Management Assistant** (built and published Nov 23, 2026). Same product,
different engine: a coordinator pastes a donor's vitals, labs, and
hemodynamics — or describes a scenario — and gets the best next step using
the preload / afterload / contractility framework, in the fixed 10-part
output format (case snapshot, DMG scorecard, physiology read, best next
step with dose + math, why + source, recheck, time note, questions,
escalation, sources).

## Source files (do not edit the clinical content)

- `system-prompt.md` — the 21 rules + output format, copied verbatim from
  the design doc (`donor-management-assistant-design.md`, Section 2).
- `donor-management-guide.md` — the approved Novem Vitae Donor Management
  Guide (Nov 23, 2026), copied verbatim. This is the single source of truth
  the assistant answers from. Every number carries its public-source
  citation (A1–A28).
- `sample-cases.json` — the 5 worked examples from the design doc,
  Section 3 (inputs only), served as clickable starters in the UI.

## Status (Nov 30, 2026)

Built and tested end-to-end on this VM, including live replies from Claude
via the stored Anthropic connector key, tested against all 5 worked
examples. **Not yet publicly hosted** — see "Deploy" below. On this VM the
assistant works through the `custom.anthropic` connector surrogate (no raw
key needed). On any other host it needs a real key (see below).

## Deploy (public hosting)

The app is a standard Python web app (FastAPI + SQLite). Deploy it to any
host that runs Python. Fastest path — Render:

1. Push this folder to the GitHub repo `angblue/novem-vitae-donor-mgmt`.
2. In Render: New > Blueprint, point it at the repo (`render.yaml`
   creates the web service **plus a 1 GB persistent disk**). The disk
   keeps `donor-mgmt.db` (accounts + seat codes) across restarts and
   redeploys; the start command symlinks it into place.
   Plan: Starter $7/month + 1 GB disk $0.25/month = ~$7.25/month total.
   Or New > Web Service manually, build command
   `pip install -r requirements.txt`, start command
   `ln -sf /var/data/donor-mgmt.db donor-mgmt.db && uvicorn server:app --host 0.0.0.0 --port $PORT`.
3. Set the env var `ANTHROPIC_API_KEY` in the Render dashboard to a
   **fresh Anthropic API key** (create one at console.anthropic.com, or
   reuse the never-expiring "CPTC Tutor" key Angela saved when she created
   it — the raw value is NOT retrievable from the Muse connector, so it
   must come from her own saved copy). Until a real key is set, the chat
   will show "The assistant isn't connected right now". No key is ever in
   client-side code or in this repo.
4. Optionally set `ADMIN_KEY` (any secret) to enable
   `POST /api/admin/issue-code` for issuing more seat codes.
5. Render gives a public URL (e.g. https://novem-vitae-donor-mgmt.onrender.com).
   Angela, Jack, and John sign up there with seat codes (issue with
   `issue_code.py` — see below).

A `Dockerfile` is included for Railway / Fly.io / Docker-based hosts
(same env vars: `ANTHROPIC_API_KEY`, `ADMIN_KEY`).

## Run (local / this VM)

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/uvicorn server:app --host 0.0.0.0 --port 8000
```

Then open http://localhost:8000/ (or the server's LAN address on port 8000).

## Environment variables

- `ANTHROPIC_API_KEY` — fallback key for Claude. The assistant first
  tries the `custom.anthropic` connector surrogate; if that fails (or
  isn't available) it falls back to this env var. The key is never in
  any client-side file.
- `ADMIN_KEY` — enables `POST /api/admin/issue-code`. If unset, the
  admin endpoint returns 403 `admin disabled`.

## Seat codes

A seat code (`DM-XXXXX-XXXXX`) is single-use and buys a 4-calendar-month
seat from the signup date. Issue one with:

```bash
venv/bin/python issue_code.py --note "Name email@example.com"
```

It prints the code. (Or `POST /api/admin/issue-code` with
`{"adminKey": "...", "note": "..."}` when `ADMIN_KEY` is set.)

## API (all JSON)

- `GET /api/health` → `{ok, assistant: "connected"|"not_connected", rules_chars, guide_chars, sample_cases}`
- `GET /api/sample-cases` → the 5 worked-example inputs
- `POST /api/signup {email, password, seatCode}` → `{ok, token, email, seatEnd}`
- `POST /api/signin {email, password}` → `{ok, token, email, seatEnd, seatActive}`
- `POST /api/signout` (Bearer token) → `{ok}`
- `GET /api/me` (Bearer) → `{ok, email, seatEnd, seatActive}`
- `POST /api/chat {messages}` (Bearer, active seat) → `{ok, reply}` — Claude
  answering in the fixed 10-part format, from the guide only. Never writes
  orders; every calculated dose ends with the verification line.
- `POST /api/admin/issue-code` (adminKey) → `{ok, code}`

## Safety notes

- Training and decision support only. Not an order set, not a substitute
  for the AOC or the medical director. The UI carries that disclaimer.
- DBD donors only. DCD, pre-brain-death care, OR-phase anesthesia, and
  recipient management are out of scope — the assistant says so and
  redirects (Rule 16).
- If the guide does not cover a question, the assistant says so and
  escalates instead of guessing (Rule 14).

## Security / privacy (Dec 23, 2026 audit fixes)

Shared controls live in `nv_security.py` (canonical Novem module, plus
`scrub_phi` and `RateLimiter` additions):

- Security headers on every response (HSTS, CSP, frame deny, nosniff,
  referrer, permissions); `/docs`, `/redoc`, `/openapi.json` disabled.
- PHI gateway before model/storage: chat, handoff, share-case, admin
  note and model output are scrubbed/rejected for SSN, labelled MRN,
  DOB (numeric + month-name), phone, email, street address, and
  **labelled names** ("patient John Smith", "name: Jane Doe"). A bare
  unlabelled name is still not reliably detectable — OPTN ID only.
- Photos: raw photo is never stored, logged, or sent to the vision
  model. Server-side in memory: EXIF orientation baked in, metadata
  stripped by re-encoding to a fresh JPEG, downscaled to max 1600px,
  optional top-header-band mask (`maskHeader`), raw discarded, fail
  closed if undecodable. Identifier text in model output is
  scrubbed/dropped before return.
  **Remaining gap:** no OCR library is available in this deployment,
  so identifier text *visible in the pixels* (name/MRN in a monitor
  header left in frame) is not OCR-redacted before the vision model.
  Keep the header out of frame or use the mask. Do not claim "photos
  scrub PHI" until OCR redaction lands.
- Audit log (`audit_log` table): actor/action/referral_id/ts + counts
  only, never PHI payloads.
- Auth: failed signin/signup/admin attempts rate-limited (10/15 min
  per IP+identity, then 429). Session cookie `dm_session` is HttpOnly
  Secure SameSite=Lax; Bearer tokens still accepted so existing
  seat-code accounts keep working, and the frontend migrates legacy
  localStorage tokens to the cookie then deletes them.
- Named roles: seat users are `coordinator` (`users.role`); `admin`
  is the ADMIN_KEY holder. No MFA/SSO yet.
- Tests: `venv/bin/python tests/test_phi.py`,
  `venv/bin/python tests/test_security.py` (synthetic EXIF photo,
  headers, cookie, rate limit), `node tests/frontend.test.js`.
