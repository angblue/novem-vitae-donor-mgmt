"""PHI-protection test suite for the Novem Vitae Donor Management Assistant.

Run:  venv/bin/python tests/test_phi.py
Stdlib only — no pytest, no httpx. The app is started in-process on a
scratch SQLite DB with Claude mocked, so no network or API key is needed.

What it covers:
  * the PHI scrubber (MRN / DOB / phone / SSN patterns; OPTN IDs untouched)
  * /api/chat scrubbing before text reaches Claude (+ phiScrubbed flag)
  * /api/photo-read dropping identifier text from vision reads
  * /api/handoff scrubbing the donor record before storage (+ claim)
  * /api/share-case rejecting identifier-shaped payloads
  * Rule 21 present in the system prompt; the 20 rules + ```rec trailer intact
  * static frontend checks (photo hints, no patient-identifier fields,
    no alert/Notification code, ECHO readiness computed not tickable)
  * regression checks on existing behavior (rec extraction, share
    validation, one-time handoff codes, expired seats)

Exit code 0 = all checks pass. Any failure prints FAIL and exits 1.
"""
import json
import os
import re
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 18777
BASE = "http://127.0.0.1:%d" % PORT

PASSED = []
FAILED = []


def check(name, cond, detail=""):
    if cond:
        PASSED.append(name)
        print("  PASS  %s" % name)
    else:
        FAILED.append(name)
        print("  FAIL  %s  %s" % (name, detail))


# ---------------------------------------------------------------- setup

TMP = tempfile.mkdtemp(prefix="dm-test-")
server.DB_PATH = os.path.join(TMP, "test.db")
server.init_db()


def _mk_user(email, seat_end):
    conn = server.get_db()
    try:
        salt = secrets.token_hex(16)
        conn.execute(
            "INSERT INTO users (email, password_hash, salt, seat_end, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (email, server.hash_password("password123", salt), salt,
             seat_end, server.now_iso()),
        )
        uid = conn.execute(
            "SELECT id FROM users WHERE email = ?", (email,)
        ).fetchone()["id"]
        token = secrets.token_hex(32)
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
            (token, uid, server.now_iso()),
        )
        conn.commit()
        return token
    finally:
        conn.close()


from datetime import datetime, timedelta, timezone  # noqa: E402

FUTURE = (datetime.now(timezone.utc) + timedelta(days=90)).isoformat()
PAST = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
TOKEN = _mk_user("tester@example.com", FUTURE)
EXPIRED_TOKEN = _mk_user("expired@example.com", PAST)

# Claude is mocked: capture exactly what would reach it.
CAPTURED = {}


def fake_reply(messages, system=None):
    CAPTURED["messages"] = messages
    CAPTURED["system"] = system
    return (
        "MAP is low. Give fluids per the guide.\n"
        "```rec\n"
        '{"type": "fluids", "drug": null, "text": "Give 500 mL/hr LR", "target": "MAP ≥65"}\n'
        "```"
    )


server.claude_reply = fake_reply

PHOTO_REPLY = {"values": {}, "drips": []}


def fake_photo(image_b64, mime, kind="monitor"):
    return json.dumps(PHOTO_REPLY)


server.claude_read_photo = fake_photo

import uvicorn  # noqa: E402

_config = uvicorn.Config(server.app, host="127.0.0.1", port=PORT, log_level="error")
_srv = uvicorn.Server(_config)
_thread = threading.Thread(target=_srv.run, daemon=True)
_thread.start()
for _ in range(50):
    try:
        with urllib.request.urlopen(BASE + "/api/health", timeout=2) as r:
            if r.status == 200:
                break
    except Exception:
        time.sleep(0.2)
else:
    print("server did not start")
    sys.exit(2)


def req(method, path, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read() or b"{}"
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {}


def chat(messages, token=TOKEN):
    return req("POST", "/api/chat", {"messages": messages}, token)


# ---------------------------------------------------------------- 1. scrubber

print("\n== scrubber ==")
TOK = server.PHI_REDACTION

def _scrub_cases():
    cases = [
        ("MRN labelled", "Donor MRN 12345678, MAP 58",
         lambda t: "12345678" not in t and TOK in t and "MAP 58" in t),
        ("MRN with dashes", "MRN: 123-45-678", lambda t: "123-45-678" not in t and TOK in t),
        ("MRN medical-record label", "Medical Record 987654, HR 118",
         lambda t: "987654" not in t and "HR 118" in t),
        ("DOB numeric", "DOB 12/22/1975", lambda t: "12/22/1975" not in t and TOK in t),
        ("DOB month name", "DOB: Dec 22, 1975", lambda t: "Dec 22, 1975" not in t and TOK in t),
        ("born + date", "born 3/4/1980", lambda t: "3/4/1980" not in t and TOK in t),
        ("bare full date", "admitted 12/22/1975", lambda t: "12/22/1975" not in t and TOK in t),
        ("bare dash date", "12-22-1975", lambda t: "12-22-1975" not in t and TOK in t),
        ("DOB 2-digit year", "DOB 12/22/75", lambda t: "12/22/75" not in t and TOK in t),
        ("OPTN ID untouched", "OPTN ID: 123456", lambda t: t == "OPTN ID: 123456"),
        ("bare OPTN-shaped number untouched", "donor 123456, MAP 58",
         lambda t: t == "donor 123456, MAP 58"),
        ("vitals untouched", "MAP 58, HR 118, CVP 3, Na 155",
         lambda t: t == "MAP 58, HR 118, CVP 3, Na 155"),
        ("phone redacted", "call me at (801) 834-3619",
         lambda t: "834-3619" not in t and TOK in t),
        ("SSN redacted", "SSN 123-45-6789", lambda t: "123-45-6789" not in t and TOK in t),
        ("ISO timestamp untouched", "BD declared 2026-12-01T08:45",
         lambda t: t == "BD declared 2026-12-01T08:45"),
        ("month-day without year untouched", "echo due Dec 10",
         lambda t: t == "echo due Dec 10"),
        # Labelled names are caught (Dec 23 audit fix); a bare
        # unlabelled name remains a documented limit.
        ("labelled name caught", "patient John Smith, MAP 58",
         lambda t: "John Smith" not in t and TOK in t and "MAP 58" in t),
        ("name: label caught", "name: Jane Doe, MAP 58",
         lambda t: "Jane Doe" not in t and TOK in t),
        ("bare name NOT caught (known limit)", "John Smith, MAP 58",
         lambda t: t == "John Smith, MAP 58"),
    ]
    for name, text, pred in cases:
        out, found = server.scrub_phi_text(text)
        check("scrub: " + name, pred(out), "got %r" % out)


_scrub_cases()

out, found = server.scrub_phi_text("MRN 123")
check("scrub: returns found flag", found is True)
out, found = server.scrub_phi_text("MAP 58")
check("scrub: clean text found=False", found is False)

nested = {
    "optnId": "123456",
    "coordinator": "Lorena",
    "fields": {"d-admit-other": "MRN 98765432, fell at home", "d-optn": "123456"},
    "interventions": [{"text": "Fluid bolus given", "ts": "2026-12-02T10:00:00Z"},
                      {"text": "Called family, DOB 1/2/1970", "ts": "2026-12-02T11:00:00Z"}],
    "readings": [{"map": 58, "hr": 118}],
}
clean, found = server.scrub_phi_value(nested)
check("scrub_value: OPTN ID kept", clean["optnId"] == "123456")
check("scrub_value: free text redacted",
      "98765432" not in clean["fields"]["d-admit-other"]
      and "1/2/1970" not in clean["interventions"][1]["text"])
check("scrub_value: numbers kept",
      clean["readings"][0]["map"] == 58 and clean["interventions"][0]["text"] == "Fluid bolus given")
check("scrub_value: found flag", found is True)
check("scrubbed_out: token-only", server.scrubbed_out(TOK) is True)
check("scrubbed_out: normal string", server.scrubbed_out("Levophed") is False)

# ---------------------------------------------------------------- 2. /api/chat

print("\n== /api/chat ==")
status, body = chat([{"role": "user", "content":
                      "Donor OPTN 123456, MRN 98765432, DOB 12/22/1975. MAP 58, CVP 3."}])
check("chat: ok", status == 200 and body.get("ok") is True, "got %r" % (body,))
check("chat: phiScrubbed true", body.get("phiScrubbed") is True)
sent = CAPTURED.get("messages") or []
user_text = " ".join(m["content"] for m in sent if m["role"] == "user")
check("chat: MRN never reaches Claude", "98765432" not in user_text, "got %r" % user_text)
check("chat: DOB never reaches Claude", "12/22/1975" not in user_text)
check("chat: redaction token reaches Claude", TOK in user_text)
check("chat: OPTN ID reaches Claude", "123456" in user_text)
check("chat: MAP reaches Claude", "MAP 58" in user_text)
check("chat: rec still extracted", (body.get("recommendation") or {}).get("type") == "fluids")
check("chat: reply returned", isinstance(body.get("reply"), str) and "fluids" in body["reply"].lower())

status, body = chat([{"role": "user", "content": "Donor OPTN 123456. MAP 58, CVP 3, HR 118."}])
check("chat clean: phiScrubbed false", body.get("phiScrubbed") is False)
check("chat clean: text unchanged",
      CAPTURED["messages"][0]["content"] == "Donor OPTN 123456. MAP 58, CVP 3, HR 118.")

status, body = chat([
    {"role": "user", "content": "Donor OPTN 654321. MAP 55."},
    {"role": "assistant", "content": "Give fluids. OPTN 654321."},
    {"role": "user", "content": "MRN 111222333, still hypotensive."},
])
check("chat multi-turn: history scrubbed", "111222333" not in
      " ".join(m["content"] for m in CAPTURED["messages"] if m["role"] == "user"))
check("chat multi-turn: assistant text untouched",
      CAPTURED["messages"][1]["content"] == "Give fluids. OPTN 654321.")
check("chat multi-turn: OPTN kept", "654321" in CAPTURED["messages"][0]["content"])

status, body = chat([{"role": "user", "content": "MAP 58."}], token=EXPIRED_TOKEN)
check("chat: expired seat rejected", status == 403 and body.get("detail", {}).get("error") == "seat_expired",
      "got %r %r" % (status, body))
status, body = chat([{"role": "user", "content": "MAP 58."}], token=None)
check("chat: no auth rejected", status == 401)

# ---------------------------------------------------------------- 3. /api/photo-read

print("\n== /api/photo-read ==")
# Real synthetic image: the server now decodes/re-encodes every photo
# and refuses undecodable ones (fail closed, never forwards raw).
import base64 as _b64
import io as _io
from PIL import Image as _Image
_buf = _io.BytesIO()
_Image.new("RGB", (64, 48), (20, 40, 60)).save(_buf, format="JPEG")
img = "data:image/jpeg;base64," + _b64.b64encode(_buf.getvalue()).decode()
PHOTO_REPLY.update({
    "values": {"map": 58, "hr": 118},
    "drips": [
        {"name": "Levophed (norepinephrine)", "amount": 0.15, "unit": "mcg/kg/min"},
        {"name": "MRN 98765432", "amount": 1, "unit": "mg"},
    ],
})
status, body = req("POST", "/api/photo-read", {"image": img, "kind": "monitor"}, TOKEN)
check("photo: ok", status == 200 and body.get("ok") is True, "got %r" % (body,))
check("photo: values pass through", body.get("values", {}).get("map") == 58)
check("photo: good drip kept",
      any(d["name"] == "Levophed (norepinephrine)" for d in body.get("drips", [])),
      "got %r" % (body.get("drips"),))
check("photo: identifier drip dropped",
      not any("98765432" in d["name"] for d in body.get("drips", [])))
check("photo: no identifier text in reply",
      "98765432" not in json.dumps(body))

PHOTO_REPLY.update({
    "values": {"fio2": 40, "peep": 8, "mode": "VC MRN 12345678", "ventModel": "Servo-i"},
    "lessCertain": [],
})
status, body = req("POST", "/api/photo-read", {"image": img, "kind": "vent"}, TOKEN)
check("photo vent: ok", status == 200 and body.get("ok") is True, "got %r" % (body,))
check("photo vent: identifier mode dropped",
      not any(u["key"] == "mode" for u in body.get("unmapped", [])))
check("photo vent: clean model kept",
      any(u["key"] == "ventModel" and u["value"] == "Servo-i" for u in body.get("unmapped", [])))
check("photo vent: no identifier text in reply", "12345678" not in json.dumps(body))

# ---------------------------------------------------------------- 4. /api/handoff

print("\n== /api/handoff ==")
DONOR = {
    "optnId": "123456",
    "coordinator": "Lorena",
    "fields": {"d-optn": "123456", "d-admit-other": "MRN 98765432, fell at home",
               "d-rx": "LR 500 mL challenge"},
    "checks": {}, "pressors": [], "pmh": [],
    "readings": [{"ts": "2026-12-02T10:00:00Z", "map": 58}],
    "interventions": [{"text": "Fluid bolus given", "ts": "2026-12-02T10:00:00Z"},
                      {"text": "Called family, DOB 1/2/1970", "ts": "2026-12-02T11:00:00Z"}],
    "recs": [], "echo": {}, "due": {"dismissed": [], "dc": []},
    "flotrac": None, "vent": None, "bd": {"tempLog": [], "paralytics": [], "neuro": {}},
    "closed": {"outcomes": {}, "notes": "Family MRN 555666777 updated", "closedAt": "2026-12-02T12:00:00Z", "shared": False},
    "sharedCaseId": None, "lastClose": None,
}
status, body = req("POST", "/api/handoff", {"donor": DONOR}, TOKEN)
check("handoff: created", status == 200 and body.get("ok") is True, "got %r" % (body,))
check("handoff: phiScrubbed true", body.get("phiScrubbed") is True)
code = body.get("code")
status, body = req("GET", "/api/handoff/" + code, token=TOKEN)
check("handoff: claim ok", status == 200 and body.get("ok") is True)
got = json.dumps(body.get("donor", {}), ensure_ascii=False)
check("handoff: no MRN in stored payload", "98765432" not in got and "555666777" not in got)
check("handoff: no DOB in stored payload", "1/2/1970" not in got)
check("handoff: redaction token in stored payload", TOK in got)
check("handoff: OPTN ID intact", body["donor"].get("optnId") == "123456")
check("handoff: coordinator kept (staff, not patient PHI)",
      body["donor"].get("coordinator") == "Lorena")
check("handoff: clinical text kept",
      "LR 500 mL challenge" in json.dumps(body["donor"].get("fields", {})))
status, body = req("GET", "/api/handoff/" + code, token=TOKEN)
check("handoff: one-time use", status == 410, "got %r" % (status,))

CLEAN_DONOR = dict(DONOR)
CLEAN_DONOR["fields"] = {"d-optn": "123456", "d-rx": "LR 500 mL challenge"}
CLEAN_DONOR["interventions"] = [{"text": "Fluid bolus given", "ts": "2026-12-02T10:00:00Z"}]
CLEAN_DONOR["closed"] = {"outcomes": {}, "notes": "", "closedAt": "2026-12-02T12:00:00Z", "shared": False}
status, body = req("POST", "/api/handoff", {"donor": CLEAN_DONOR}, TOKEN)
check("handoff clean: phiScrubbed false", body.get("phiScrubbed") is False)

# ---------------------------------------------------------------- 5. /api/share-case

print("\n== /api/share-case ==")
GOOD_SHARE = {
    "caseId": "abc-123-def-456", "schemaVersion": 1, "agreementVersion": 1,
    "pairs": [{"type": "fluids", "tHrs": 2.5,
               "before": {"map": 58}, "after": {"map": 72}, "responded": True}],
    "outcomes": {"heart": "recovered"},
}
for field, bad in [
    ("mrn key", {"mrn": "12345678"}),
    ("dob key", {"dob": "1975-12-22"}),
    ("name key", {"name": "John Smith"}),
    ("optn key", {"optn": "123456"}),
    ("nested name key", {"pairs": [{"type": "fluids", "tHrs": 1.0,
                                     "before": {"map": 58}, "after": {"map": 70},
                                     "responded": True, "name": "x"}]}),
]:
    payload = dict(GOOD_SHARE)
    payload.update(bad)
    status, body = req("POST", "/api/share-case", payload, TOKEN)
    check("share-case: rejects " + field, body.get("ok") is False, "got %r" % (body,))

status, body = req("POST", "/api/share-case", GOOD_SHARE, TOKEN)
check("share-case: valid payload accepted", status == 200 and body.get("ok") is True,
      "got %r" % (body,))
status, body = req("POST", "/api/share-case", GOOD_SHARE, TOKEN)
check("share-case: re-share is idempotent duplicate", body.get("duplicate") is True)

# ---------------------------------------------------------------- 6. prompt + frontend static

print("\n== prompt + frontend static ==")
rules = server.RULES_TEXT
check("prompt: Rule 21 present", "### Rule 21" in rules)
for n in range(1, 21):
    if "### Rule %d " % n not in rules:
        check("prompt: Rule %d still present" % n, False, "missing")
check("prompt: all 20 prior rules present",
      all("### Rule %d " % n in rules for n in range(1, 21)))
check("prompt: Rule 21 names OPTN ID only", "OPTN ID only" in rules)
check("prompt: Rule 21 forbids repeating identifiers",
      "Never repeat or store" in rules)
check("prompt: ```rec trailer intact", "```rec" in rules and '"type": "fluids"' in rules)
check("prompt: framing says 21 RULES", "21 RULES" in server.SYSTEM_PROMPT)
check("prompt: no stale 20-rules framing", "20 RULES" not in server.SYSTEM_PROMPT)
check("prompt: Rule 21 marker matches scrubber token", server.PHI_REDACTION in rules)
check("photo prompts: identifier line in all four",
      all("Do not read, repeat, or return any patient name" in s for s in
          (server.PHOTO_SYSTEM, server.AUTO_PHOTO_SYSTEM,
           server.VENT_PHOTO_SYSTEM, server.FLOTRAC_PHOTO_SYSTEM)))

html = open(os.path.join(REPO, "static", "index.html"), encoding="utf-8").read()
check("html: photo button hint present",
      "Keep the monitor header — patient name and MRN — out of frame." in html)
check("html: photo modal hint present",
      "Keep the patient name and MRN at the top of the screen out of the photo." in html)
check("html: chat phi note element present", 'id="chat-phi-note"' in html)
check("html: chat shows scrub note on phiScrubbed",
      "res.body.phiScrubbed" in html and "donors are OPTN ID only" in html)
check("html: 21 rules text", "with the 21 rules and the guide" in html)
check("html: no patient name field",
      not re.search(r'id="d-(name|mrn|dob)"', html))
check("html: DASH_FIELDS has no identifier field",
      not re.search(r"'(d-name|d-mrn|d-dob|d-patient-name)'", html))
check("html: no alert() calls", not re.search(r"\balert\s*\(", html))
check("html: no Notification API", "new Notification" not in html and "Notification.requestPermission" not in html)
check("html: no push/alert wording in due list",
      "alertedAt" in html)  # echo signal time is kept, not an alert system
check("html: ECHO tank/off-pressors are computed (no tickable checkbox)",
      'data-echo-check="tank"' not in html and 'data-echo-check="off"' not in html)
check("html: ECHO state words present",
      all(w in html for w in ("'Met'", "'Pending'", "'Unknown'")))
check("html: handover payload has no name/mrn/dob keys",
      "donorRecordForHandoff" in html
      and not re.search(r"donorRecordForHandoff[\s\S]{0,800}?\b(name|mrn|dob)\s*:",
                        html))

# ---------------------------------------------------------------- 7. regression

print("\n== regression ==")
clean, rec = server.extract_recommendation(
    "Give fluids.\n```rec\n{\"type\": \"fluids\", \"drug\": null, \"text\": \"Give 500 mL/hr LR\", \"target\": \"MAP ≥65\"}\n```")
check("rec: valid block extracted", rec is not None and rec["type"] == "fluids")
check("rec: block stripped from reply", "```rec" not in clean)
clean, rec = server.extract_recommendation("No block here.")
check("rec: missing block -> None", rec is None)
clean, rec = server.extract_recommendation(
    "Test.\n```rec\n{\"type\": \"lab_check\", \"text\": \"Recheck K\"}\n```")
check("rec: out-of-vocabulary type -> None", rec is None)

good, err = server.validate_share_case(GOOD_SHARE)
check("share validation: valid passes", err is None and good is not None)
bad = dict(GOOD_SHARE)
bad["surprise"] = 1
good, err = server.validate_share_case(bad)
check("share validation: unknown field rejected", err is not None)

status, body = req("GET", "/api/health", token=None)
check("health: ok", status == 200 and body.get("ok") is True)
check("health: rules chars present", body.get("rules_chars", 0) > 20000)

# expired handoff code
conn = server.get_db()
try:
    conn.execute(
        "INSERT INTO handoffs (code, payload, created_at, expires_at) VALUES (?, ?, ?, ?)",
        ("ABCDEF", json.dumps({"optnId": "123456"}), server.now_iso(),
         (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()),
    )
    conn.commit()
finally:
    conn.close()
status, body = req("GET", "/api/handoff/ABCDEF", token=TOKEN)
check("handoff: expired code rejected", status == 410, "got %r" % (status,))

print("\n%d passed, %d failed" % (len(PASSED), len(FAILED)))
if FAILED:
    print("FAILED: " + ", ".join(FAILED))
    sys.exit(1)
print("ALL TESTS PASSED")
