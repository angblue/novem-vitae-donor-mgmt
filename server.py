"""Novem Vitae Donor Management Assistant — standalone backend.

FastAPI app. Run with:
    venv/bin/uvicorn server:app --host 0.0.0.0 --port 8000

The Anthropic API key is NEVER in this file or any client-side file.
Claude is called server-side only, via the custom.anthropic connector
surrogate (preferred on this VM) or the ANTHROPIC_API_KEY env var
(fallback, e.g. on Render). See claude_reply() below.

The assistant's instructions (the 21 rules + the fixed 10-part output
format) live in system-prompt.md — copied verbatim from the Donor
Management Assistant design doc, Section 2. The knowledge base is
donor-management-guide.md — the approved Novem Vitae Donor Management
Guide, copied verbatim. Neither file's clinical content is edited here.
"""
import base64
import calendar
import io
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import nv_security

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "donor-mgmt.db")
PROMPT_PATH = os.path.join(BASE_DIR, "system-prompt.md")
GUIDE_PATH = os.path.join(BASE_DIR, "donor-management-guide.md")
CASES_PATH = os.path.join(BASE_DIR, "sample-cases.json")
STATIC_DIR = os.path.join(BASE_DIR, "static")
CAT_PATH = os.path.join(BASE_DIR, "novi-cat.webp")

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_MODEL = "claude-sonnet-5-5"

# ---------------------------------------------------------------- data load

with open(PROMPT_PATH, encoding="utf-8") as f:
    RULES_TEXT = f.read()
with open(GUIDE_PATH, encoding="utf-8") as f:
    GUIDE_TEXT = f.read()
with open(CASES_PATH, encoding="utf-8") as f:
    SAMPLE_CASES = json.load(f)

# Framing only — the clinical content is the rules + the guide, verbatim.
SYSTEM_PROMPT = (
    "You are the Donor Management Assistant for Novem Vitae Consulting. "
    "Your knowledge is the Donor Management Guide — Novem Vitae Consulting, "
    "included below in full. It carries every target, dose, and threshold "
    "with its public-source citation (A1–A28). When you cite a source, cite "
    "the guide section and the source number (for example, 'Guide §9, "
    "hypernatremia table (A8, A14)' or 'Guide §5, SVV validity (A22)'). "
    "The 'source library' your rules refer to IS this guide. If the guide "
    "does not cover the question, say so plainly and escalate (Rule 14). "
    "You are not a doctor, not an order writer, and you never write orders.\n\n"
    "--- YOUR INSTRUCTIONS (21 RULES + OUTPUT FORMAT) ---\n\n"
    + RULES_TEXT
    + "\n\n--- YOUR KNOWLEDGE: DONOR MANAGEMENT GUIDE — NOVEM VITAE CONSULTING ---\n\n"
    + GUIDE_TEXT
)

ASSISTANT_NOT_CONNECTED = {
    "ok": False,
    "error": "assistant_not_connected",
    "message": (
        "The assistant isn't connected right now — it needs an Anthropic "
        "API key. (Angela: add a fresh key and restart the server.)"
    ),
}

# ---------------------------------------------------------------- PHI scrubbing
# Donors are OPTN ID only. No patient name, MRN, or date of birth may
# reach Claude or be stored by this server. Free text is the leak: a
# coordinator can type an identifier into chat, a case note, or an
# intervention line, and a monitor photo can show one in its header.
# The scrubber below redacts obvious identifier patterns before any
# text is sent to Claude or stored. It is pattern-based, not perfect:
# - A LABELLED patient name ("patient John Smith", "name: Jane Doe")
#   is caught by nv_security; a bare unlabelled name cannot be
#   reliably detected and is NOT caught. Rule 21 tells Novi never
#   to ask for, repeat, or store one, and the photo buttons tell
#   coordinators to keep the monitor header out of frame.
# - A bare 6-digit number is NEVER scrubbed: that is the OPTN ID shape
#   ("OPTN ID: 123456"), and the OPTN ID must keep flowing untouched.
#   Only a number labelled as an MRN is scrubbed, whatever its length.
# - A date is scrubbed only when it is labelled as a date of birth or
#   written as a full numeric date (MM/DD/YYYY or MM-DD-YYYY). A
#   month-name date ("Dec 22, 1975") is scrubbed only when labelled.
# - The redaction token doubles as Novi's signal: Rule 21 tells Novi
#   that seeing it means an identifier was removed, so Novi flags it
#   once in plain words instead of asking what it was.
PHI_REDACTION = "[identifier removed — use OPTN ID only]"

_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?1[\s.\-]?)?(?:\(\d{3}\)\s*|\d{3}[\s.\-])\d{3}[\s.\-]\d{4}(?!\d)"
)
_MRN_RE = re.compile(
    r"(?i)\b(?:mrn|mr\s*#|medical\s+record(?:\s+no\.?|\s+number)?"
    r"|record\s*(?:no\.?|number))\s*[:#]?\s*\d[\d\s\-]*\d"
)
_DOB_MONTH_RE = re.compile(
    r"(?i)\b(?:dob|date\s+of\s+birth|birth\s*date|born)\s*[:#]?\s*"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
    r"\s+\d{1,2},?\s+\d{4}\b"
)
_DOB_NUM_RE = re.compile(
    r"(?i)\b(?:dob|date\s+of\s+birth|birth\s*date|born)\s*[:#]?\s*"
    r"\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}\b"
)
# Bare full numeric date. In a donor chat message this shape is almost
# always a date of birth; admission and echo dates in this app are
# written without a year ("Dec 10") or as ISO timestamps, which this
# does not match.
_BARE_DATE_RE = re.compile(r"\b\d{1,2}[/\-]\d{1,2}[/\-]\d{4}\b")

_PHI_PATTERNS = (_SSN_RE, _PHONE_RE, _MRN_RE, _DOB_MONTH_RE, _DOB_NUM_RE, _BARE_DATE_RE)


def scrub_phi_text(text):
    """Redact obvious patient identifiers from free text.

    Returns (scrubbed_text, found_any). OPTN IDs are never touched:
    no pattern matches a bare 6-digit number, and a labelled MRN is
    the only number scrubbed on the strength of its label.
    """
    if not isinstance(text, str) or not text:
        return text, False
    found = False
    out = text
    for pat in _PHI_PATTERNS:
        out, n = pat.subn(PHI_REDACTION, out)
        if n:
            found = True
    # Central PHI gateway (nv_security): labelled names, email, street
    # address, month-name dates. Bare unlabelled names remain a known
    # limit — not reliably detectable by patterns.
    out, nv_found = nv_security.scrub_phi(out, token=PHI_REDACTION)
    return out, found or nv_found


def scrub_phi_value(obj, _skip_keys=("optnId",)):
    """Recursively redact identifier patterns from string values in a
    payload (handover donor records, vision-read strings). Returns
    (scrubbed_obj, found_any). The value under an "optnId" key is
    never touched — it is the working donor identifier, not PHI to
    remove. Keys are never scrubbed; only values.
    """
    if isinstance(obj, dict):
        found = False
        clean = {}
        for k, v in obj.items():
            if k in _skip_keys:
                clean[k] = v
                continue
            cv, f = scrub_phi_value(v, _skip_keys)
            if f:
                found = True
            clean[k] = cv
        return clean, found
    if isinstance(obj, list):
        found = False
        clean = []
        for v in obj:
            cv, f = scrub_phi_value(v, _skip_keys)
            if f:
                found = True
            clean.append(cv)
        return clean, found
    if isinstance(obj, str):
        return scrub_phi_text(obj)
    return obj, False


def scrubbed_out(value):
    """True if a scrubbed string value is nothing but the redaction
    token — i.e. the original value WAS an identifier, not a clinical
    value that happened to contain one. Used for vision-read strings
    (drip names, vent model): those are dropped, not kept redacted."""
    return isinstance(value, str) and value.strip() == PHI_REDACTION


# ---------------------------------------------------------------- learning loop
# Novi learns from de-identified donor cases coordinators opt in to share.
# Default is NO sharing. What may be shared: therapy-response pairs
# (intervention + readings before/after it, relative timing only) and
# case-close outcomes (which organs were recovered). NEVER shared: OPTN /
# UNOS IDs, names, dates, hospital identifiers, photos, free text. The
# client strips identifiers before sending; the server validates the
# payload shape strictly (whitelist) and rejects identifier-shaped fields.
# Mined patterns are descriptive evidence only — they never override the
# guide or OPTN policy, and no guidance changes automatically.
SHARE_SCHEMA_VERSION = 1
SHARE_AGREEMENT_VERSION = 1
SHARE_PAIR_TYPES = ("fluids", "pressor_start", "pressor_titrate", "vent_change")
SHARE_READING_KEYS = ("map", "cvp", "hr", "spo2", "uo", "pf", "na", "k", "lactate")
SHARE_OUTCOME_ORGANS = ("heart", "lungs", "liver", "kidneys")
SHARE_OUTCOME_VALUES = ("recovered", "not_recovered", "not_applicable")
# Any key shaped like an identifier is rejected outright, at any depth.
SHARE_FORBIDDEN_KEYS = {
    "optn", "optnid", "optn_id", "unos", "unosid", "unos_id",
    "name", "names", "coordinator", "date", "dates", "closedat", "closed_at",
    "notes", "note", "photo", "photos", "hospital", "facility", "email",
    "mrn", "dob", "birthdate", "address", "phone",
}

# ---------------------------------------------------------------- db

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            email TEXT UNIQUE,
            password_hash TEXT,
            salt TEXT,
            seat_end TEXT,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS seat_codes (
            code TEXT PRIMARY KEY,
            note TEXT,
            used_by TEXT NULL,
            used_at TEXT NULL,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER,
            created_at TEXT
        );
        CREATE TABLE IF NOT EXISTS handoffs (
            code TEXT PRIMARY KEY,
            payload TEXT,
            created_at TEXT,
            expires_at TEXT,
            claimed_at TEXT NULL
        );
        CREATE TABLE IF NOT EXISTS shared_cases (
            case_id TEXT PRIMARY KEY,
            schema_version INTEGER,
            agreement_version INTEGER,
            payload TEXT,
            received_at TEXT
        );
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY, ts REAL, actor TEXT, action TEXT,
            referral_id TEXT, detail TEXT
        );
        CREATE TABLE IF NOT EXISTS dataset_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )
    # Dataset version: bumps when the share schema changes (v1: == schema
    # version). Only ever increases, so a downgraded deploy cannot rewind it.
    try:
        row = conn.execute(
            "SELECT value FROM dataset_meta WHERE key = 'dataset_version'"
        ).fetchone()
        cur = int(row["value"]) if row and str(row["value"]).isdigit() else 0
        if SHARE_SCHEMA_VERSION > cur:
            conn.execute(
                "INSERT OR REPLACE INTO dataset_meta (key, value) VALUES ('dataset_version', ?)",
                (str(SHARE_SCHEMA_VERSION),),
            )
    except Exception:
        pass
    # Named roles: every seat user is a 'coordinator'; 'admin' is the
    # ADMIN_KEY holder (issue-code endpoint). Column added in place so
    # existing accounts/seat codes keep working.
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(users)")]
        if "role" not in cols:
            conn.execute(
                "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'coordinator'"
            )
    except Exception:
        pass
    conn.commit()
    conn.close()


def dataset_version(conn):
    """Current version of the shared-case dataset (provenance)."""
    try:
        row = conn.execute(
            "SELECT value FROM dataset_meta WHERE key = 'dataset_version'"
        ).fetchone()
        if row and str(row["value"]).isdigit():
            return int(row["value"])
    except Exception:
        pass
    return SHARE_SCHEMA_VERSION


init_db()

# ---------------------------------------------------------------- helpers

def now_iso():
    return datetime.now(timezone.utc).isoformat()


def add_months(dt, months):
    """Add calendar months, clamping the day (e.g. Jan 31 + 1mo = Feb 28)."""
    month = dt.month - 1 + months
    year = dt.year + month // 12
    month = month % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


def seat_active(seat_end):
    if not seat_end:
        return False
    try:
        return datetime.now(timezone.utc) < datetime.fromisoformat(seat_end)
    except ValueError:
        return False


def hash_password(password, salt):
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 200000
    ).hex()


def new_seat_code():
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no I, O, 0, 1 (avoid confusion)
    return "DM-" + "".join(secrets.choice(alphabet) for _ in range(5)) + "-" + "".join(
        secrets.choice(alphabet) for _ in range(5)
    )


def issue_code(note=""):
    code = new_seat_code()
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO seat_codes (code, note, created_at) VALUES (?, ?, ?)",
            (code, note, now_iso()),
        )
        conn.commit()
    finally:
        conn.close()
    return code


SESSION_COOKIE = "dm_session"
# Auth rate limits: failed signin/signup/admin attempts per IP+identity.
AUTH_LIMITER = nv_security.RateLimiter(max_events=10, window_seconds=900)


def audit(actor, action, referral_id="", detail=""):
    """Audit log: actor/action/referral_id/ts only — never PHI payloads.
    detail carries counts/flags only (e.g. 'phi_hits=2')."""
    nv_security.AuditLog(DB_PATH).log(actor, action, referral_id, detail)


def client_ip(request):
    fwd = request.headers.get("x-forwarded-for", "") if request else ""
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request and request.client else "unknown"


def request_token(authorization=None, request=None):
    if authorization and authorization.startswith("Bearer "):
        return authorization[len("Bearer "):].strip()
    if request is not None:
        return (request.cookies.get(SESSION_COOKIE) or "").strip()
    return ""


def get_user_by_token(authorization, request=None):
    """Resolve a Bearer token or session cookie to a user row, or None."""
    token = request_token(authorization, request)
    if not token:
        return None
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT u.* FROM users u JOIN sessions s ON s.user_id = u.id "
            "WHERE s.token = ?",
            (token,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def require_auth(authorization, request=None):
    user = get_user_by_token(authorization, request)
    if not user:
        raise HTTPException(status_code=401, detail={"ok": False, "error": "unauthorized"})
    return user


def require_active_seat(user):
    if not seat_active(user["seat_end"]):
        raise HTTPException(
            status_code=403, detail={"ok": False, "error": "seat_expired"}
        )
    return user


def user_public(user):
    return {
        "ok": True,
        "email": user["email"],
        "seatEnd": user["seat_end"],
        "seatActive": seat_active(user["seat_end"]),
        "role": user.get("role") or "coordinator",
    }


# ---------------------------------------------------------------- Claude

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def _anthropic_post(messages, use_surrogate, system=None, max_tokens=4096):
    """One POST to the Anthropic Messages API. Returns the reply text.

    use_surrogate=True: the custom.anthropic connector surrogate places a
    stand-in in the x-api-key header and Muse swaps in the real credential.
    use_surrogate=False: the ANTHROPIC_API_KEY env var is used directly.
    Raises on any failure; callers decide whether to fall back.
    """
    body_dict = {
        "model": ANTHROPIC_MODEL,
        "max_tokens": max_tokens,
        # claude-sonnet-5-5 spends output tokens on thinking blocks by
        # default, which starves the visible reply (max_tokens hit with the
        # answer cut off mid-sentence). "between_tools" turns pre-response
        # thinking off for this model, so all 4096 tokens are visible text.
        "thinking": {"type": "between_tools"},
        "system": system if system is not None else SYSTEM_PROMPT,
        "messages": messages,
    }
    body = json.dumps(body_dict).encode("utf-8")
    request = urllib.request.Request(ANTHROPIC_URL, data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("anthropic-version", "2023-06-01")
    if use_surrogate:
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import add_surrogate_to_request

        add_surrogate_to_request(
            request, "custom.anthropic", allowed_hosts=["api.anthropic.com"]
        )
    else:
        request.add_header("x-api-key", os.environ["ANTHROPIC_API_KEY"])
    try:
        response = urllib.request.build_opener(NoRedirect()).open(request, timeout=120)
    except urllib.error.HTTPError as e:
        # If the API ever rejects the thinking parameter (e.g. a different
        # model), retry once without it rather than failing the chat.
        try:
            err_body = e.read().decode("utf-8", "replace")
        except Exception:
            err_body = ""
        if e.code == 400 and "thinking" in err_body:
            body_dict.pop("thinking", None)
            body = json.dumps(body_dict).encode("utf-8")
            request = urllib.request.Request(ANTHROPIC_URL, data=body, method="POST")
            request.add_header("Content-Type", "application/json")
            request.add_header("anthropic-version", "2023-06-01")
            if use_surrogate:
                add_surrogate_to_request(
                    request, "custom.anthropic", allowed_hosts=["api.anthropic.com"]
                )
            else:
                request.add_header("x-api-key", os.environ["ANTHROPIC_API_KEY"])
            response = urllib.request.build_opener(NoRedirect()).open(
                request, timeout=120
            )
        else:
            raise
    with response as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return "".join(
        block.get("text", "")
        for block in payload.get("content", [])
        if block.get("type") == "text"
    )


def claude_reply(messages, system=None):
    """Try the connector surrogate first, then the env-var key.

    Raises RuntimeError("assistant_not_connected") when neither works.
    `system` overrides the default system prompt (used to append the
    shared-case evidence block); None keeps the default.
    """
    # (1) Connector surrogate.
    try:
        return _anthropic_post(messages, use_surrogate=True, system=system)
    except ImportError:
        pass  # surrogate machinery unavailable; try the env key
    except urllib.error.HTTPError as e:
        if e.code not in (401, 403):
            raise
        # Auth rejected by the surrogate path — fall through to env key.
    except Exception:
        # Network/transport failure on the surrogate path — try the env key.
        pass

    # (2) ANTHROPIC_API_KEY env var.
    if os.environ.get("ANTHROPIC_API_KEY"):
        try:
            return _anthropic_post(messages, use_surrogate=False, system=system)
        except Exception:
            pass

    # (3) Nothing worked.
    raise RuntimeError("assistant_not_connected")


PHOTO_SYSTEM = (
    "You read a photo of a hospital bedside monitor and/or IV drip labels for a brain-dead organ donor. "
    "Do not read, repeat, or return any patient name, medical record number (MRN), or date of birth "
    "visible in the photo. Return only the clinical values and drip labels listed below. "
    "Return ONLY a JSON object of the form {\"values\": {...}, \"drips\": [...]} — no other text. "
    "values uses these exact keys when visible: artSbp, artDbp, cuffSbp, cuffDbp, map, hr, spo2, cvp, peep, tv, fio2, pao2, paco2, ph, na, k, lactate, glucose, uo, lvef, sf. "
    "Values are numbers only (FiO2 as a percent, e.g. 40, not 0.40). Omit any value you cannot read clearly — never guess. "
    "drips is a list of {\"name\": ..., \"amount\": ..., \"unit\": ...} for each IV infusion label you can read "
    "(e.g. {\"name\": \"Levophed (norepinephrine)\", \"amount\": 0.15, \"unit\": \"mcg/kg/min\"}). Omit drips you cannot read. "
    "If nothing is readable, return {\"values\": {}, \"drips\": []}."
)


# One-photo button: Novi identifies the screen first, then reads it with
# that screen's keys. kind "unknown" means the image is none of the three
# screens (or nothing is readable) — the client shows a retake message.
AUTO_PHOTO_SYSTEM = (
    "You read a photo of a hospital screen for a brain-dead organ donor. "
    "Do not read, repeat, or return any patient name, medical record number (MRN), or date of birth "
    "visible in the photo. Return only the clinical values and drip labels listed below. "
    "First identify the screen: \"monitor\" (bedside vital-signs monitor and/or IV drip labels), "
    "\"vent\" (mechanical ventilator screen), or \"flotrac\" (Edwards FloTrac / Vigileo / HemoSphere hemodynamic monitor). "
    "If the image is none of these, return {\"kind\": \"unknown\", \"values\": {}}. "
    "Return ONLY a JSON object of the form {\"kind\": ..., \"values\": {...}, \"lessCertain\": [...], \"drips\": [...]} — no other text. "
    "Read the values for the screen you identified, using these exact keys: "
    "monitor — artSbp, artDbp, cuffSbp, cuffDbp, map, hr, spo2, cvp, peep, tv, fio2, pao2, paco2, ph, na, k, lactate, glucose, uo, lvef, sf, svv; "
    "vent — fio2 (percent, e.g. 40), peep (cm H2O), tv (delivered tidal volume, mL), tvSet (set tidal volume, mL), rrSet (set rate, /min), rrTotal (total rate, /min), ppeak (peak pressure, cm H2O), pplat (plateau pressure, cm H2O), pmean (mean airway pressure, cm H2O), minuteVolume (L/min), ieRatio (string, e.g. \"1:2\"), spo2 (%), etco2 (mmHg), mode (string, e.g. \"VC\"), ventModel (string, brand/model if visible); "
    "flotrac — co (L/min), ci (L/min/m2), sv (mL), svi (mL/m2), svv (%), svr (dynes-sec/cm5), map (mmHg), hr (bpm). "
    "Values are numbers only, except mode, ieRatio and ventModel, which are short strings. "
    "Omit any value you cannot read clearly — never guess. "
    "lessCertain is a list of the keys above that you could read but are not fully sure of. "
    "drips is a list of {\"name\": ..., \"amount\": ..., \"unit\": ...} for each IV infusion label you can read — only when the screen is a monitor; otherwise []. "
    "If nothing is readable, return {\"kind\": \"unknown\", \"values\": {}}."
)


VENT_PHOTO_SYSTEM = (
    "You read a photo of a mechanical ventilator screen for a brain-dead organ donor. "
    "Do not read, repeat, or return any patient name, medical record number (MRN), or date of birth "
    "visible in the photo. Return only the clinical values listed below. "
    "Return ONLY a JSON object of the form {\"values\": {...}, \"lessCertain\": [...]} — no other text. "
    "Ventilator screens differ by brand (Servo-i/U, Puritan Bennett 980, Hamilton, Drager Evita/V500, GE Carescape) — "
    "read the numbers as displayed, with their on-screen labels. "
    "values uses these exact keys when visible: fio2 (set FiO2, as a percent, e.g. 40, not 0.40), "
    "peep (cm H2O), tv (tidal volume actually delivered — exhaled VTe if shown, otherwise the set tidal volume, in mL), "
    "tvSet (set tidal volume, mL — only when it differs from the delivered tidal volume), "
    "rrSet (set respiratory rate, /min), rrTotal (total respiratory rate, /min), "
    "ppeak (peak inspiratory pressure, cm H2O), pplat (plateau pressure, cm H2O), "
    "pmean (mean airway pressure, cm H2O), minuteVolume (minute volume, L/min), "
    "ieRatio (I:E ratio as a string, e.g. \"1:2\"), spo2 (%), etco2 (end-tidal CO2, mmHg), "
    "mode (ventilator mode as a short string, e.g. \"VC\", \"PC\", \"SIMV\"), "
    "ventModel (ventilator brand/model as a short string, if visible). "
    "Values are numbers only, except mode, ieRatio and ventModel, which are short strings. "
    "Omit any value you cannot read clearly — never guess. "
    "lessCertain is a list of the keys above that you could read but are not fully sure of "
    "(small or blurry digits, ambiguous labels) — those will be shown as less certain. "
    "If nothing is readable, return {\"values\": {}, \"lessCertain\": []}."
)

# Vent values with no matching worksheet field: shown read-only in the
# confirmation list, never filled in. key -> (label, unit).
VENT_UNMAPPED_NUMERIC = {
    "tvSet": ("Set tidal volume", "mL"),
    "rrSet": ("Set rate", "/min"),
    "rrTotal": ("Total rate", "/min"),
    "ppeak": ("Peak pressure", "cm H2O"),
    "pplat": ("Plateau pressure", "cm H2O"),
    "pmean": ("Mean airway pressure", "cm H2O"),
    "minuteVolume": ("Minute volume", "L/min"),
    "etco2": ("EtCO2", "mmHg"),
}
VENT_UNMAPPED_STR = {
    "mode": ("Ventilator mode", ""),
    "ieRatio": ("I:E ratio", ""),
    "ventModel": ("Ventilator", ""),
}


FLOTRAC_PHOTO_SYSTEM = (
    "You read a photo of an Edwards FloTrac / Vigileo (or HemoSphere) monitor screen for a brain-dead organ donor. "
    "Do not read, repeat, or return any patient name, medical record number (MRN), or date of birth "
    "visible in the photo. Return only the clinical values listed below. "
    "Return ONLY a JSON object of the form {\"values\": {...}, \"lessCertain\": [...]} — no other text. "
    "Read the numbers as displayed, with their on-screen labels. "
    "values uses these exact keys when visible: co (cardiac output, L/min), ci (cardiac index, L/min/m2), "
    "sv (stroke volume, mL), svi (stroke volume index, mL/m2), svv (stroke volume variation, %), "
    "svr (systemic vascular resistance, dynes-sec/cm5), map (mean arterial pressure, mmHg), hr (heart rate, bpm). "
    "Values are numbers only. Omit any value you cannot read clearly — never guess. "
    "lessCertain is a list of the keys above that you could read but are not fully sure of "
    "(small or blurry digits, ambiguous labels) — those will be shown as less certain. "
    "If nothing is readable, return {\"values\": {}, \"lessCertain\": []}."
)

# FloTrac values with no matching worksheet field: shown read-only in the
# confirmation list, never filled in. key -> (label, unit).
FLOTRAC_UNMAPPED_NUMERIC = {
    "co": ("Cardiac output", "L/min"),
    "ci": ("Cardiac index", "L/min/m²"),
    "sv": ("Stroke volume", "mL"),
    "svi": ("Stroke volume index", "mL/m²"),
    "svr": ("Systemic vascular resistance", "dynes·sec/cm⁵"),
}
FLOTRAC_UNMAPPED_STR = {}

# kind -> (numeric unmapped defs, string unmapped defs)
UNMAPPED_DEFS = {
    "vent": (VENT_UNMAPPED_NUMERIC, VENT_UNMAPPED_STR),
    "flotrac": (FLOTRAC_UNMAPPED_NUMERIC, FLOTRAC_UNMAPPED_STR),
}


# ---------------------------------------------------------------- photo pipeline
# Raw photos are NEVER stored, logged, or sent to the vision model.
# Server-side, in memory only: decode -> apply EXIF orientation ->
# convert RGB -> optional header-band mask -> downscale (max 1600px)
# -> re-encode as a fresh JPEG (no EXIF/ICC/comment metadata survives
# a re-encode). Only the processed image goes to the model; the raw
# bytes are dropped. FAIL CLOSED: if Pillow is unavailable or the
# image cannot be decoded, the photo is refused, never forwarded raw.
# REMAINING GAP (documented): no OCR library is available in this
# deployment (pytesseract needs a tesseract binary; easyocr is a heavy
# ML dependency), so identifier TEXT VISIBLE in the pixels (e.g. a
# patient name/MRN in a monitor header left in frame) is not
# OCR-redacted before the vision model. Mitigations: the keep-header-
# out-of-frame instruction, the optional header mask, model prompt
# forbidding identifier reads, and scrubbing/dropping identifier text
# from the model output before return/storage.
PHOTO_MAX_DIM = 1600
PHOTO_HEADER_MASK_FRACTION = 0.12


def process_photo(image_b64, mask_header=False):
    """Return (processed_b64, "image/jpeg"). Raises ValueError on any
    undecodable/unsupported image — callers must not fall back to raw."""
    try:
        raw = base64.b64decode(image_b64, validate=True)
    except Exception:
        raise ValueError("photo is not valid base64")
    if len(raw) > 6_000_000:
        raise ValueError("photo too large")
    try:
        from PIL import Image, ImageDraw, ImageOps
    except Exception:
        raise ValueError("photo processing unavailable")
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            img = ImageOps.exif_transpose(img)  # bake orientation in
            img = img.convert("RGB")  # fresh pixel buffer, no metadata
    except Exception:
        raise ValueError("photo could not be decoded")
    finally:
        del raw  # raw bytes discarded, never persisted
    if mask_header:
        band = max(1, int(img.height * PHOTO_HEADER_MASK_FRACTION))
        ImageDraw.Draw(img).rectangle([0, 0, img.width, band], fill=(0, 0, 0))
    if max(img.size) > PHOTO_MAX_DIM:
        img.thumbnail((PHOTO_MAX_DIM, PHOTO_MAX_DIM), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)  # no exif/icc/comment args
    return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"


def claude_read_photo(image_b64, mime, kind="monitor"):
    """Vision call: read monitor / drip values from a photo. Returns raw reply text."""
    system = {"vent": VENT_PHOTO_SYSTEM, "flotrac": FLOTRAC_PHOTO_SYSTEM, "auto": AUTO_PHOTO_SYSTEM}.get(kind, PHOTO_SYSTEM)
    messages = [{
        "role": "user",
        "content": [
            {"type": "image", "source": {"type": "base64", "media_type": mime, "data": image_b64}},
            {"type": "text", "text": "Read this photo. Return the JSON object described in the system prompt."},
        ],
    }]
    reply = None
    try:
        reply = _anthropic_post(messages, use_surrogate=True, system=system, max_tokens=1024)
    except ImportError:
        pass
    except urllib.error.HTTPError as e:
        if e.code not in (401, 403):
            raise
    except Exception:
        pass
    if not reply and os.environ.get("ANTHROPIC_API_KEY"):
        reply = _anthropic_post(messages, use_surrogate=False, system=system, max_tokens=1024)
    if not reply:
        raise RuntimeError("assistant_not_connected")
    return reply


def assistant_available():
    """Cheap health check: env key set, or the surrogate import works."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return True
    try:
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import add_surrogate_to_request  # noqa: F401

        return True
    except Exception:
        return False


# ---------------------------------------------------------------- app

app = FastAPI(
    title="Novem Vitae Donor Management Assistant",
    docs_url=None, redoc_url=None, openapi_url=None,
)
nv_security.add_security_headers(app)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://donormgmt.novemvitae.org",
        "https://novem-vitae-donor-mgmt.onrender.com",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "assistant": "connected" if assistant_available() else "not_connected",
        "rules_chars": len(RULES_TEXT),
        "guide_chars": len(GUIDE_TEXT),
        "sample_cases": len(SAMPLE_CASES),
    }


@app.get("/api/sample-cases")
def sample_cases():
    return {"ok": True, "cases": SAMPLE_CASES}


@app.post("/api/signup")
async def signup(request: Request):
    data = await request.json()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    seat_code = (data.get("seatCode") or "").strip().upper()
    limit_key = "signup:" + client_ip(request) + ":" + email
    if not AUTH_LIMITER.allow(limit_key):
        audit(email or "unknown", "signup_rate_limited")
        return JSONResponse(
            {"ok": False, "error": "Too many attempts. Try again in 15 minutes."},
            status_code=429,
        )

    if "@" not in email or "." not in email.split("@")[-1]:
        return JSONResponse({"ok": False, "error": "Enter a valid email address."})
    if len(password) < 8:
        return JSONResponse(
            {"ok": False, "error": "Password must be at least 8 characters."}
        )
    if not seat_code:
        return JSONResponse({"ok": False, "error": "A seat code is required."})

    conn = get_db()
    try:
        row = conn.execute(
            "SELECT * FROM seat_codes WHERE code = ?", (seat_code,)
        ).fetchone()
        if not row:
            AUTH_LIMITER.record(limit_key)
            return JSONResponse({"ok": False, "error": "Seat code not found."})
        if row["used_by"] is not None:
            AUTH_LIMITER.record(limit_key)
            return JSONResponse(
                {"ok": False, "error": "That seat code has already been used."}
            )
        if conn.execute(
            "SELECT id FROM users WHERE email = ?", (email,)
        ).fetchone():
            return JSONResponse(
                {"ok": False, "error": "That email is already registered. Try signing in."}
            )

        salt = secrets.token_hex(16)
        seat_end = add_months(datetime.now(timezone.utc), 4).isoformat()
        created = now_iso()
        cur = conn.execute(
            "INSERT INTO users (email, password_hash, salt, seat_end, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (email, hash_password(password, salt), salt, seat_end, created),
        )
        user_id = cur.lastrowid
        conn.execute(
            "UPDATE seat_codes SET used_by = ?, used_at = ? WHERE code = ?",
            (email, created, seat_code),
        )
        token = secrets.token_hex(32)
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
            (token, user_id, created),
        )
        conn.commit()
    finally:
        conn.close()
    AUTH_LIMITER.reset(limit_key)
    audit(email, "signup", detail="role=coordinator")
    resp = JSONResponse(
        {"ok": True, "token": token, "email": email, "seatEnd": seat_end,
         "role": "coordinator"}
    )
    return nv_security.set_session_cookie(resp, SESSION_COOKIE, token)


@app.post("/api/signin")
async def signin(request: Request):
    data = await request.json()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    limit_key = "signin:" + client_ip(request) + ":" + email
    if not AUTH_LIMITER.allow(limit_key):
        audit(email or "unknown", "signin_rate_limited")
        return JSONResponse(
            {"ok": False, "error": "Too many attempts. Try again in 15 minutes."},
            status_code=429,
        )
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT * FROM users WHERE email = ?", (email,)
        ).fetchone()
    finally:
        conn.close()
    if not row or not hmac.compare_digest(
        hash_password(password, row["salt"]), row["password_hash"]
    ):
        AUTH_LIMITER.record(limit_key)
        audit(email or "unknown", "signin_failed")
        return JSONResponse(
            {"ok": False, "error": "Email or password didn't match."}
        )
    token = secrets.token_hex(32)
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
            (token, row["id"], now_iso()),
        )
        conn.commit()
    finally:
        conn.close()
    AUTH_LIMITER.reset(limit_key)
    audit(row["email"], "signin")
    resp = JSONResponse({
        "ok": True,
        "token": token,
        "email": row["email"],
        "seatEnd": row["seat_end"],
        "seatActive": seat_active(row["seat_end"]),
        "role": row["role"] if "role" in row.keys() else "coordinator",
    })
    return nv_security.set_session_cookie(resp, SESSION_COOKIE, token)


@app.post("/api/signout")
def signout(request: Request, authorization: str = Header(None)):
    user = require_auth(authorization, request)
    token = request_token(authorization, request)
    conn = get_db()
    try:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        conn.commit()
    finally:
        conn.close()
    audit(user["email"], "signout")
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE, path="/", httponly=True,
                       secure=True, samesite="lax")
    return resp


@app.get("/api/me")
def me(request: Request, authorization: str = Header(None)):
    user = require_auth(authorization, request)
    resp = JSONResponse(user_public(user))
    token = request_token(authorization, request)
    if token:
        nv_security.set_session_cookie(resp, SESSION_COOKIE, token)
    return resp


def _share_forbidden_scan(obj):
    """True if any key anywhere in obj looks like an identifier."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            norm = str(k).lower().replace("_", "").replace("-", "")
            if norm in SHARE_FORBIDDEN_KEYS:
                return True
            if _share_forbidden_scan(v):
                return True
    elif isinstance(obj, list):
        for v in obj:
            if _share_forbidden_scan(v):
                return True
    return False


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v


def validate_share_case(data):
    """Strict whitelist validation of a shared-case payload.

    Returns (clean_payload, None) or (None, error_message). Anything
    identifier-shaped, any unknown field, any free text is rejected.
    """
    if not isinstance(data, dict):
        return None, "Share payload must be an object."
    allowed_top = {"caseId", "schemaVersion", "agreementVersion", "pairs", "outcomes"}
    if set(data.keys()) - allowed_top:
        return None, "Share payload has unexpected fields."
    if _share_forbidden_scan(data):
        return None, "Share payload contains identifier fields. Nothing identifiable may be shared."
    case_id = data.get("caseId")
    if (
        not isinstance(case_id, str)
        or not (8 <= len(case_id) <= 64)
        or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-" for c in case_id)
    ):
        return None, "Share payload needs a valid case ID."
    sv = data.get("schemaVersion")
    if type(sv) is not int or sv != SHARE_SCHEMA_VERSION:
        return None, "Share payload schema version is not current. Please update the app and try again."
    av = data.get("agreementVersion")
    if type(av) is not int or av != SHARE_AGREEMENT_VERSION:
        return None, "Share payload agreement version is not current. Please update the app and try again."
    pairs = data.get("pairs")
    if not isinstance(pairs, list) or len(pairs) > 50:
        return None, "Share payload pairs must be a list of at most 50."
    clean_pairs = []
    for p in pairs:
        if not isinstance(p, dict) or set(p.keys()) != {"type", "tHrs", "before", "after", "responded"}:
            return None, "Share payload pair has an unexpected shape."
        if p["type"] not in SHARE_PAIR_TYPES:
            return None, "Share payload pair has an unknown intervention type."
        th = p["tHrs"]
        if th is not None and (not _is_num(th) or th < 0 or th > 10000):
            return None, "Share payload pair has an invalid time."
        clean_before, clean_after = {}, {}
        for which, dest in (("before", clean_before), ("after", clean_after)):
            snap = p[which]
            if not isinstance(snap, dict) or set(snap.keys()) - set(SHARE_READING_KEYS):
                return None, "Share payload reading has unexpected fields."
            for k, v in snap.items():
                if not _is_num(v):
                    return None, "Share payload reading values must be numbers."
                dest[k] = v
        resp = p["responded"]
        if resp is not None and not isinstance(resp, bool):
            return None, "Share payload response flag must be true, false, or null."
        clean_pairs.append({
            "type": p["type"], "tHrs": th,
            "before": clean_before, "after": clean_after, "responded": resp,
        })
    outcomes = data.get("outcomes")
    if not isinstance(outcomes, dict) or set(outcomes.keys()) - set(SHARE_OUTCOME_ORGANS):
        return None, "Share payload outcomes have unexpected fields."
    clean_outcomes = {}
    for k, v in outcomes.items():
        if v not in SHARE_OUTCOME_VALUES:
            return None, "Share payload outcome has an unknown value."
        clean_outcomes[k] = v
    return {
        "caseId": case_id,
        "schemaVersion": SHARE_SCHEMA_VERSION,
        "agreementVersion": SHARE_AGREEMENT_VERSION,
        "pairs": clean_pairs,
        "outcomes": clean_outcomes,
    }, None


def compute_case_stats(conn):
    """Aggregates over shared cases only. Counts ride with every rate so
    small samples stay visible. Empty when nothing has been shared."""
    rows = conn.execute("SELECT case_id, payload FROM shared_cases").fetchall()
    cases = 0
    types = {
        t: {"cases": set(), "pairs": 0, "evaluable": 0, "responded": 0}
        for t in SHARE_PAIR_TYPES
    }
    outcomes = {
        o: {"recovered": 0, "not_recovered": 0, "not_applicable": 0, "answered": 0}
        for o in SHARE_OUTCOME_ORGANS
    }
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        cases += 1
        for p in payload.get("pairs") or []:
            t = p.get("type") if isinstance(p, dict) else None
            if t not in types:
                continue
            types[t]["cases"].add(row["case_id"])
            types[t]["pairs"] += 1
            if p.get("responded") is not None:
                types[t]["evaluable"] += 1
                if p.get("responded") is True:
                    types[t]["responded"] += 1
        for o, v in (payload.get("outcomes") or {}).items():
            if o in outcomes and v in SHARE_OUTCOME_VALUES:
                outcomes[o][v] += 1
                outcomes[o]["answered"] += 1
    types_out = {}
    for t, st in types.items():
        rate = (st["responded"] / st["evaluable"]) if st["evaluable"] else None
        types_out[t] = {
            "cases": len(st["cases"]),
            "pairs": st["pairs"],
            "evaluable": st["evaluable"],
            "responded": st["responded"],
            "rate": rate,
        }
    return {"cases": cases, "types": types_out, "outcomes": outcomes}


def build_case_evidence(stats, dataset_ver):
    """The one evidence rule + the aggregate patterns, for Novi's context.

    Patterns are descriptive evidence only — never guidance, never an
    override of the guide or OPTN policy.
    """
    rule = (
        "RULE — CASE EVIDENCE: The patterns below come from de-identified donor cases "
        "shared by coordinators to improve this assistant. They describe what happened in "
        "those cases. They are NOT guidance and NEVER override the guide or OPTN policy. "
        "Cite them only with their counts, and only when relevant to the question. "
        "If a pattern conflicts with the guide, follow the guide and say so."
    )
    if not stats or not stats.get("cases"):
        return rule + "\nNo cases have been shared yet, so there is no case evidence. Do not invent patterns."
    lines = [
        rule,
        "Shared cases: %d (dataset version %d)." % (stats["cases"], dataset_ver),
    ]
    labels = {
        "fluids": ("Fluid bolus", "MAP rose \u226510 mmHg within 60 min"),
        "pressor_start": ("Pressor started", "MAP rose \u226510 mmHg within 60 min"),
        "pressor_titrate": ("Pressor titrated", "MAP rose \u226510 mmHg within 60 min"),
        "vent_change": ("Vent change", "P:F improved"),
    }
    for t, (label, what) in labels.items():
        st = (stats.get("types") or {}).get(t) or {}
        if not st.get("pairs"):
            continue
        if st.get("evaluable"):
            pct = round(100 * st["responded"] / st["evaluable"])
            lines.append(
                "- %s: %s in %d of %d evaluable pairs (%d%%), from %d cases."
                % (label, what, st["responded"], st["evaluable"], pct, st["cases"])
            )
        else:
            lines.append(
                "- %s: %d pairs from %d cases, none evaluable yet."
                % (label, st["pairs"], st["cases"])
            )
    obits = []
    for o in SHARE_OUTCOME_ORGANS:
        oo = (stats.get("outcomes") or {}).get(o) or {}
        if oo.get("answered"):
            obits.append(
                "%s recovered in %d of %d answered" % (o, oo["recovered"], oo["answered"])
            )
    if obits:
        lines.append("Outcomes: " + "; ".join(obits) + ".")
    return "\n".join(lines)


REC_TYPES = ("fluids", "pressor_start", "pressor_titrate", "vent_change")


def extract_recommendation(reply):
    """Pull Novi's machine-readable recommendation out of a chat reply.

    Novi ends its reply with a fenced ```rec block when the best next
    step is fluids, starting a pressor, titrating a pressor, or a vent
    change. Returns (clean_reply, recommendation_or_None). The block is
    stripped from the text the coordinator sees; a missing, malformed,
    or out-of-vocabulary block means no tracked recommendation — the
    prose reply is unaffected.
    """
    clean = reply
    rec = None
    try:
        start = reply.rindex("```rec")
        end = reply.index("```", start + 6)
        parsed = json.loads(reply[start + 6:end].strip())
        if isinstance(parsed, dict) and parsed.get("type") in REC_TYPES:
            text = parsed.get("text")
            if isinstance(text, str) and text.strip():
                drug = parsed.get("drug")
                target = parsed.get("target")
                rec = {
                    "type": parsed["type"],
                    "drug": drug if isinstance(drug, str) and drug.strip() else None,
                    "text": text.strip(),
                    "target": target if isinstance(target, str) and target.strip() else None,
                }
                clean = (reply[:start] + reply[end + 3:]).strip()
    except Exception:
        rec = None
    return clean, rec


@app.post("/api/chat")
async def chat(request: Request, authorization: str = Header(None)):
    user = require_active_seat(require_auth(authorization, request))
    data = await request.json()
    messages = data.get("messages")

    if (
        not isinstance(messages, list)
        or not messages
        or any(
            not isinstance(m, dict)
            or m.get("role") not in ("user", "assistant")
            or not isinstance(m.get("content"), str)
            or not m.get("content").strip()
            for m in messages
        )
    ):
        return JSONResponse(
            {"ok": False, "error": "messages must be a non-empty list of {role, content}."}
        )

    # PHI: scrub identifiers out of the coordinator's messages before
    # anything reaches Claude. Donors are OPTN ID only — a bare 6-digit
    # OPTN ID is never touched by the scrubber. The redaction token is
    # left in place so Novi (Rule 21) can flag it once in plain words.
    phi_scrubbed = False
    safe_messages = []
    for m in messages:
        clean_content, found = scrub_phi_text(m["content"])
        if found:
            phi_scrubbed = True
        safe_messages.append({"role": m["role"], "content": clean_content})
    audit(user["email"], "chat",
          detail="phi_hits=%d" % nv_security.phi_hits(
              [m["content"] for m in messages]))

    try:
        # Shared-case evidence rides in the system prompt as descriptive
        # context only — it never changes the 21 rules or the guide. If
        # the stats read fails, the chat still works without evidence.
        system = None
        try:
            conn = get_db()
            try:
                stats = compute_case_stats(conn)
                dv = dataset_version(conn)
            finally:
                conn.close()
            system = (
                SYSTEM_PROMPT
                + "\n\n--- EVIDENCE FROM SHARED CASES ---\n\n"
                + build_case_evidence(stats, dv)
            )
        except Exception:
            system = None
        reply = claude_reply(safe_messages, system=system)
    except Exception:
        return JSONResponse(ASSISTANT_NOT_CONNECTED)
    if not reply or not reply.strip():
        return JSONResponse(ASSISTANT_NOT_CONNECTED)
    reply, _ = scrub_phi_text(reply)  # scrub model output before return
    clean, recommendation = extract_recommendation(reply)
    if recommendation:
        for _k in ("text", "drug", "target"):
            if recommendation.get(_k):
                recommendation[_k] = scrub_phi_text(recommendation[_k])[0]
    return {"ok": True, "reply": clean, "recommendation": recommendation,
            "phiScrubbed": phi_scrubbed}


PHOTO_VALUE_KEYS = (
    "artSbp", "artDbp", "cuffSbp", "cuffDbp", "map", "hr", "spo2", "cvp",
    "peep", "tv", "fio2", "pao2", "paco2", "ph", "na", "k", "lactate",
    "glucose", "uo", "lvef", "sf", "svv",
)


@app.post("/api/photo-read")
async def photo_read(request: Request, authorization: str = Header(None)):
    user = require_active_seat(require_auth(authorization, request))
    data = await request.json()
    image = data.get("image") or ""
    if not isinstance(image, str) or not image.startswith("data:image/"):
        return JSONResponse({"ok": False, "error": "Send a photo as a data URL image."})
    try:
        mime, b64 = image[5:].split(";", 1)
        b64 = b64.split(",", 1)[1]
    except Exception:
        return JSONResponse({"ok": False, "error": "That photo could not be read."})
    if mime not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
        return JSONResponse({"ok": False, "error": "Photo must be JPEG, PNG, WebP, or GIF."})
    if len(b64) > 8_000_000:
        return JSONResponse({"ok": False, "error": "Photo is too large. Take a closer crop instead."})
    kind = data.get("kind") or "monitor"
    if kind not in ("monitor", "vent", "flotrac", "auto"):
        kind = "monitor"
    # Process server-side; raw photo is discarded and never stored,
    # logged, or sent to the model. Fail closed if processing fails.
    try:
        processed_b64, processed_mime = process_photo(
            b64, mask_header=bool(data.get("maskHeader"))
        )
    except ValueError:
        audit(user["email"], "photo_rejected", detail="kind=" + kind)
        return JSONResponse(
            {"ok": False, "error": "That photo could not be processed safely. "
             "Try a JPEG or PNG screenshot instead."}
        )
    del b64, image
    audit(user["email"], "photo_read", detail="kind=" + kind)
    try:
        reply = claude_read_photo(processed_b64, processed_mime, kind=kind)
    except Exception:
        return JSONResponse(ASSISTANT_NOT_CONNECTED)
    try:
        start = reply.index("{")
        end = reply.rindex("}") + 1
        parsed = json.loads(reply[start:end])
    except Exception:
        return JSONResponse({"ok": False, "error": "Novi could not read that photo. Try a closer, straighter shot."})
    if not isinstance(parsed, dict):
        return JSONResponse({"ok": False, "error": "Novi could not read that photo. Try a closer, straighter shot."})
    values = parsed.get("values")
    if not isinstance(values, dict):
        values = parsed  # flat form: top-level keys are the values
    # One-photo button: Novi identifies the screen. Anything that is not
    # one of the three screens becomes "unknown" — the client shows a
    # retake message instead of filling anything in. If the model omits
    # kind, infer it from which distinctive keys are present, so a
    # readable photo is not lost as "unknown".
    if kind == "auto":
        detected = parsed.get("kind")
        if detected in ("monitor", "vent", "flotrac"):
            kind = detected
        elif any(k in values for k in ("ppeak", "pplat", "pmean", "minuteVolume", "etco2", "mode", "ieRatio", "tvSet", "rrSet", "rrTotal")):
            kind = "vent"
        elif any(k in values for k in ("co", "ci", "sv", "svi", "svr")):
            kind = "flotrac"
        elif values:
            kind = "monitor"
        else:
            kind = "unknown"
    clean_values = {}
    for key in PHOTO_VALUE_KEYS:
        v = values.get(key)
        if isinstance(v, (int, float)) and v == v:
            clean_values[key] = v
    # Vent / FloTrac photos: values with no worksheet field are shown
    # read-only in the confirmation list, never filled in. "Less certain"
    # keys start unticked.
    clean_unmapped = []
    clean_less_certain = []
    if kind in UNMAPPED_DEFS:
        num_defs, str_defs = UNMAPPED_DEFS[kind]
        for key, (label, unit) in num_defs.items():
            v = values.get(key)
            if isinstance(v, (int, float)) and v == v:
                clean_unmapped.append({"key": key, "label": label, "value": v, "unit": unit})
        for key, (label, unit) in str_defs.items():
            v = values.get(key)
            if isinstance(v, str) and v.strip():
                # PHI: a vent model / mode / I:E string never legitimately
                # contains an identifier — if one is in there, drop the
                # value instead of persisting identifier text.
                sv, found = scrub_phi_text(v.strip()[:40])
                if found:
                    continue
                clean_unmapped.append({"key": key, "label": label, "value": sv, "unit": unit})
        known_keys = set(PHOTO_VALUE_KEYS) | set(num_defs) | set(str_defs)
        less = parsed.get("lessCertain") or []
        if isinstance(less, list):
            clean_less_certain = [k for k in less if isinstance(k, str) and k in known_keys]
    drips = parsed.get("drips") or []
    if not isinstance(drips, list):
        drips = []
    clean_drips = []
    for d in drips:
        if not isinstance(d, dict) or not d.get("name"):
            continue
        # PHI: a drip label never legitimately contains an identifier.
        # If the vision read put one in the name, drop the drip rather
        # than persisting identifier text.
        dname, found = scrub_phi_text(str(d["name"])[:80])
        if found:
            continue
        amt = d.get("amount")
        clean_drips.append({
            "name": dname,
            "amount": amt if isinstance(amt, (int, float)) else None,
            "unit": (scrub_phi_text(str(d.get("unit") or "")[:20])[0] or None),
        })
    if kind != "monitor":
        clean_drips = []  # ventilator / FloTrac photos have no drip labels
    return {"ok": True, "kind": kind, "values": clean_values, "drips": clean_drips,
            "unmapped": clean_unmapped, "lessCertain": clean_less_certain}


@app.post("/api/handoff")
async def create_handoff(request: Request, authorization: str = Header(None)):
    """Create a one-time handover code for a donor record.

    The oncoming coordinator enters the code on their own signed-in
    session to import the donor. Codes expire after 24 hours and can
    only be claimed once. Codes and payloads are never logged.
    """
    user = require_active_seat(require_auth(authorization, request))
    data = await request.json()
    donor = data.get("donor")
    if not isinstance(donor, dict) or not (donor.get("optnId") or "").strip():
        return JSONResponse(
            {"ok": False, "error": "A donor record with an OPTN ID is required."}
        )
    # PHI: redact identifier patterns out of the donor record's free
    # text (intervention lines, close-case notes, admit/PMH "other"
    # fields, fluids/meds free text) before it is stored. The OPTN ID
    # is the working donor identifier and is never touched.
    donor, phi_scrubbed = scrub_phi_value(donor)
    try:
        payload = json.dumps(donor)
    except Exception:
        return JSONResponse({"ok": False, "error": "Donor record could not be saved."})
    if len(payload) > 200_000:
        return JSONResponse({"ok": False, "error": "Donor record is too large."})
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no I, O, 0, 1
    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(hours=24)).isoformat()
    conn = get_db()
    try:
        for _ in range(5):
            code = "".join(secrets.choice(alphabet) for _ in range(6))
            if not conn.execute(
                "SELECT code FROM handoffs WHERE code = ?", (code,)
            ).fetchone():
                break
        else:
            return JSONResponse(
                {"ok": False, "error": "Could not create a code. Try again."}
            )
        conn.execute(
            "INSERT INTO handoffs (code, payload, created_at, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (code, payload, now.isoformat(), expires_at),
        )
        conn.commit()
    finally:
        conn.close()
    audit(user["email"], "handoff_create",
          referral_id=str(donor.get("optnId") or "")[:40],
          detail="phi_scrubbed=%s" % phi_scrubbed)
    return {"ok": True, "code": code, "expiresAt": expires_at,
            "phiScrubbed": phi_scrubbed}


@app.get("/api/handoff/{code}")
def claim_handoff(code: str, request: Request, authorization: str = Header(None)):
    """Claim a handover code once and receive the donor record."""
    user = require_active_seat(require_auth(authorization, request))
    code = (code or "").strip().upper()
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT * FROM handoffs WHERE code = ?", (code,)
        ).fetchone()
        if not row:
            return JSONResponse(
                {"ok": False, "error": "Handover code not found."}, status_code=404
            )
        if row["claimed_at"] is not None:
            return JSONResponse(
                {"ok": False, "error": "That code has already been used."},
                status_code=410,
            )
        try:
            exp = datetime.fromisoformat(row["expires_at"])
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            expired = datetime.now(timezone.utc) > exp
        except (ValueError, TypeError):
            expired = True
        if expired:
            return JSONResponse(
                {"ok": False, "error": "That code has expired (24 hours)."},
                status_code=410,
            )
        try:
            donor = json.loads(row["payload"])
        except Exception:
            return JSONResponse(
                {"ok": False, "error": "That handover record is unreadable."},
                status_code=410,
            )
        conn.execute(
            "UPDATE handoffs SET claimed_at = ? WHERE code = ?",
            (now_iso(), code),
        )
        conn.commit()
    finally:
        conn.close()
    # Re-scrub on claim in case a pre-fix payload was stored.
    donor, _ = scrub_phi_value(donor)
    audit(user["email"], "handoff_claim",
          referral_id=str(donor.get("optnId") or "")[:40])
    return {"ok": True, "donor": donor}


@app.post("/api/share-case")
async def share_case(request: Request, authorization: str = Header(None)):
    """Store one de-identified shared case (opt-in only).

    The client strips all identifiers before sending; this endpoint
    validates the payload shape strictly and rejects anything
    identifier-shaped. Re-sharing the same case ID is idempotent.
    """
    user = require_active_seat(require_auth(authorization, request))
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Share payload must be JSON."})
    try:
        if len(json.dumps(data)) > 50_000:
            return JSONResponse({"ok": False, "error": "Share payload is too large."})
    except Exception:
        return JSONResponse({"ok": False, "error": "Share payload could not be read."})
    clean, err = validate_share_case(data)
    if err:
        return JSONResponse({"ok": False, "error": err})
    if nv_security.reject_phi(clean):
        audit(user["email"], "share_case_rejected", detail="phi_gateway")
        return JSONResponse(
            {"ok": False, "error": "Share payload contains identifier-shaped "
             "text. Nothing identifiable may be shared."}
        )
    conn = get_db()
    try:
        existing = conn.execute(
            "SELECT case_id FROM shared_cases WHERE case_id = ?",
            (clean["caseId"],),
        ).fetchone()
        if existing:
            return {"ok": True, "caseId": clean["caseId"], "duplicate": True}
        conn.execute(
            "INSERT INTO shared_cases (case_id, schema_version, agreement_version, payload, received_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                clean["caseId"],
                clean["schemaVersion"],
                clean["agreementVersion"],
                json.dumps(clean),
                now_iso(),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    audit(user["email"], "share_case")
    return {"ok": True, "caseId": clean["caseId"], "duplicate": False}


@app.get("/api/case-stats")
def case_stats(request: Request, authorization: str = Header(None)):
    """Aggregates over shared cases only — counts ride with every rate.
    Empty aggregates (not errors) when nothing has been shared yet."""
    user = require_active_seat(require_auth(authorization, request))
    conn = get_db()
    try:
        stats = compute_case_stats(conn)
        dv = dataset_version(conn)
    finally:
        conn.close()
    return {
        "ok": True,
        "datasetVersion": dv,
        "schemaVersion": SHARE_SCHEMA_VERSION,
        "agreementVersion": SHARE_AGREEMENT_VERSION,
        **stats,
    }


@app.post("/api/admin/issue-code")
async def admin_issue_code(request: Request):
    data = await request.json()
    limit_key = "admin:" + client_ip(request)
    if not AUTH_LIMITER.allow(limit_key):
        audit("admin", "admin_rate_limited")
        return JSONResponse({"ok": False, "error": "too many attempts"},
                            status_code=429)
    if not nv_security.code_ok(str(data.get("adminKey") or ""), "ADMIN_KEY"):
        AUTH_LIMITER.record(limit_key)
        audit("admin", "admin_issue_code_failed")
        return JSONResponse(
            {"ok": False, "error": "admin disabled"}, status_code=403
        )
    AUTH_LIMITER.reset(limit_key)
    note = scrub_phi_text(str(data.get("note") or ""))[0][:200]
    code = issue_code(note)
    audit("admin", "admin_issue_code", detail="role=admin")
    return {"ok": True, "code": code}


# ---------------------------------------------------------------- frontend

@app.get("/novi-cat.webp")
def novi_cat():
    if not os.path.exists(CAT_PATH):
        raise HTTPException(status_code=404, detail="novi-cat.webp not found")
    return FileResponse(CAT_PATH, media_type="image/webp")


@app.get("/")
def index():
    index_path = os.path.join(STATIC_DIR, "index.html")
    if not os.path.exists(index_path):
        return JSONResponse(
            {
                "ok": True,
                "message": "Novem Vitae Donor Management Assistant API is running. "
                "Frontend (static/index.html) not built yet.",
            }
        )
    return FileResponse(index_path, media_type="text/html")


if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
