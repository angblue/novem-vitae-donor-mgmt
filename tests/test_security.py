"""Synthetic security tests (Dec 23, 2026 audit fixes). No real PHI.

Run: venv/bin/python tests/test_security.py
Covers: security headers, /docs+/redoc+/openapi.json disabled, PHI
gateway labelled-name reject/scrub, photo pipeline (EXIF stripped,
downscaled, re-encoded, header mask, raw never persisted/sent),
model-output scrub, audit log shape, auth rate limit, session cookie
flags, named role. Claude is mocked; scratch DB in a temp dir.
"""
import base64
import io
import json
import os
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
import nv_security  # noqa: E402
from PIL import Image  # noqa: E402

PORT = 18778
BASE = "http://127.0.0.1:%d" % PORT
PASSED, FAILED = [], []


def check(name, cond, detail=""):
    (PASSED if cond else FAILED).append(name)
    print(("  PASS  " if cond else "  FAIL  ") + name + ("" if cond else "  " + str(detail)))


TMP = tempfile.mkdtemp(prefix="dm-sec-test-")
server.DB_PATH = os.path.join(TMP, "test.db")
server.init_db()

conn = server.get_db()
salt = secrets.token_hex(16)
conn.execute(
    "INSERT INTO users (email, password_hash, salt, seat_end, created_at)"
    " VALUES (?, ?, ?, ?, ?)",
    ("tester@example.com", server.hash_password("password123", salt), salt,
     (datetime.now(timezone.utc) + timedelta(days=90)).isoformat(), server.now_iso()),
)
uid = conn.execute("SELECT id FROM users").fetchone()["id"]
TOKEN = secrets.token_hex(32)
conn.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
             (TOKEN, uid, server.now_iso()))
conn.commit(); conn.close()

CAPTURED = {}
server.claude_reply = lambda messages, system=None: (
    CAPTURED.update(messages=messages) or "Patient: John Smith, MRN 98765432. MAP 58.")
server.claude_read_photo = lambda b64, mime, kind="monitor": (
    CAPTURED.update(photo_b64=b64, photo_mime=mime) or json.dumps(
        {"values": {"map": 58},
         "drips": [{"name": "patient John Smith", "amount": 1, "unit": "mg"},
                   {"name": "Levophed", "amount": 0.1, "unit": "mcg/kg/min"}]}))

import uvicorn  # noqa: E402
srv = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=PORT,
                                    log_level="error"))
threading.Thread(target=srv.run, daemon=True).start()
for _ in range(50):
    try:
        with urllib.request.urlopen(BASE + "/api/health", timeout=2) as r:
            if r.status == 200:
                break
    except Exception:
        time.sleep(0.2)


def req(method, path, body=None, token=None, cookie=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if cookie:
        headers["Cookie"] = cookie
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read() or b"{}"
        try:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, json.loads(raw)
        except Exception:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, {}


print("\n== headers / docs ==")
status, headers, _ = req("GET", "/api/health")
for h in ("Strict-Transport-Security", "X-Content-Type-Options",
          "X-Frame-Options", "Referrer-Policy", "Content-Security-Policy",
          "Permissions-Policy"):
    check("header " + h, h.lower() in headers, headers.get(h.lower()))
for path in ("/docs", "/redoc", "/openapi.json"):
    status, _, _ = req("GET", path)
    check(path + " disabled (404)", status == 404, status)

print("\n== PHI gateway ==")
check("reject_phi labelled name", nv_security.reject_phi("patient John Smith"))
check("reject_phi name: label", nv_security.reject_phi("name: Jane Doe"))
check("reject_phi clean vitals", not nv_security.reject_phi("OPTN 123456 MAP 58"))
out, found = server.scrub_phi_text("patient John Smith, MAP 58")
check("scrub labelled name", found and "John Smith" not in out and "MAP 58" in out, out)
status, _, body = req("POST", "/api/chat",
                      {"messages": [{"role": "user",
                                     "content": "patient John Smith MAP 58"}]}, TOKEN)
sent = " ".join(m["content"] for m in CAPTURED["messages"])
check("chat: name never reaches model", "John Smith" not in sent, sent)
check("chat: phiScrubbed", body.get("phiScrubbed") is True)
check("chat: model output scrubbed",
      "John Smith" not in json.dumps(body) and "98765432" not in json.dumps(body), body)

print("\n== photo pipeline ==")
img = Image.new("RGB", (2400, 1200), (200, 30, 30))
exif = Image.Exif()
exif[271] = "SyntheticCamera"      # Make
exif[272] = "SyntheticModel"       # Model
exif[315] = "Synthetic Artist"     # Artist
buf = io.BytesIO()
img.save(buf, format="JPEG", exif=exif.tobytes())
raw_b64 = base64.b64encode(buf.getvalue()).decode()
check("synthetic photo has EXIF", len(Image.open(io.BytesIO(buf.getvalue())).getexif()) > 0)
status, _, body = req("POST", "/api/photo-read",
                      {"image": "data:image/jpeg;base64," + raw_b64,
                       "kind": "monitor", "maskHeader": True}, TOKEN)
check("photo ok", status == 200 and body.get("ok") is True, body)
sent_img = Image.open(io.BytesIO(base64.b64decode(CAPTURED["photo_b64"])))
check("photo sent to model is re-encoded JPEG", CAPTURED["photo_mime"] == "image/jpeg"
      and sent_img.format == "JPEG")
check("photo EXIF gone", len(sent_img.getexif()) == 0, dict(sent_img.getexif()))
check("photo downscaled <=1600", max(sent_img.size) <= 1600, sent_img.size)
check("photo header band masked black", sent_img.getpixel((5, 5)) == (0, 0, 0),
      sent_img.getpixel((5, 5)))
check("photo raw not sent", CAPTURED["photo_b64"] != raw_b64)
check("photo identifier drip dropped, clean kept",
      [d["name"] for d in body.get("drips", [])] == ["Levophed"], body.get("drips"))
db_bytes = open(server.DB_PATH, "rb").read()
check("raw photo not persisted in DB", raw_b64[:200].encode() not in db_bytes)
check("no photo files written", os.listdir(TMP) == ["test.db"], os.listdir(TMP))
status, _, body = req("POST", "/api/photo-read",
                      {"image": "data:image/jpeg;base64,/9j/4AAQSkZJRg==",
                       "kind": "monitor"}, TOKEN)
check("undecodable photo refused (fail closed)", body.get("ok") is False, body)

print("\n== audit log ==")
rows = sqlite3.connect(server.DB_PATH).execute(
    "SELECT actor, action, referral_id, detail FROM audit_log").fetchall()
check("audit rows exist", len(rows) >= 3, rows)
check("audit has chat/photo actions",
      {"chat", "photo_read"} <= {r[1] for r in rows}, rows)
check("audit contains no PHI", "John Smith" not in str(rows)
      and "98765432" not in str(rows), rows)

print("\n== cookie / role / rate limit ==")
status, headers, body = req("POST", "/api/signin",
                            {"email": "tester@example.com", "password": "password123"})
cookie = headers.get("set-cookie", "")
check("signin ok + role", body.get("ok") is True and body.get("role") == "coordinator", body)
check("cookie HttpOnly Secure SameSite",
      "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie, cookie)
pair = cookie.split(";")[0]
status, _, body = req("GET", "/api/me", cookie=pair)
check("cookie auth works", body.get("ok") is True and body.get("role") == "coordinator", body)
status, _, body = req("GET", "/api/me", token=TOKEN)
check("bearer auth still works (seat codes unbroken)", body.get("ok") is True, body)
codes = []
for _ in range(12):
    status, _, _ = req("POST", "/api/signin",
                       {"email": "nobody@example.com", "password": "wrong-password"})
    codes.append(status)
check("auth rate limited (429 after 10 failures)", 429 in codes, codes)

print("\n%d passed, %d failed" % (len(PASSED), len(FAILED)))
if FAILED:
    print("FAILED: " + ", ".join(FAILED)); sys.exit(1)
print("ALL SECURITY TESTS PASSED")
