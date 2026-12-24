"""Novem Vitae shared security controls (Dec 23, 2026 audit fixes).

- Security headers middleware (HSTS/CSP/frame/nosniff/referrer/permissions).
- Central PHI gateway: reject identifiers before storage/model. Counts only in logs.
- Audit log: who/when/action/referral-id only, never PHI payloads.
- Session cookie helpers: HttpOnly Secure SameSite, short-lived, hashed server-side.
Synthetic-only apps: this is defense-in-depth, not a HIPAA certification.
"""
import hashlib, hmac, json, os, re, secrets, sqlite3, time
from collections import defaultdict, deque

HEADERS = {
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(self), geolocation=()",
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    "Cache-Control": "no-store",
}

def add_security_headers(app):
    @app.middleware("http")
    async def _headers(request, call_next):
        resp = await call_next(request)
        for k, v in HEADERS.items():
            resp.headers.setdefault(k, v)
        return resp
    return app

_MONTHS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
PHI_PATTERNS = [
    r"\b\d{3}-\d{2}-\d{4}\b",                                            # SSN
    r"\b(?:MRN|medical record|chart|account|encounter)\s*(?:#|no\.?|number)?\s*[:#]?\s*\d{4,}\b",
    r"\b(?:DOB|date of birth|birth ?date|born)\s*[:#]?\s*(?:" + _MONTHS + r"\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+(?:19|20)\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|(?:in\s+)?(?:19|20)\d{2})",  # labelled DOB
    r"\b\d{1,2}[/-]\d{1,2}[/-](?:19|20)\d{2}\b",                        # numeric date
    r"\b" + _MONTHS + r"\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+(?:19|20)\d{2}\b",  # Jan 5, 1980
    r"\b\d{1,2}(?:st|nd|rd|th)?\s+" + _MONTHS + r"\.?\s+(?:19|20)\d{2}\b",    # 5 Jan 1980
    r"(?:\+?1[\s.-]?)?(?:\(\d{3}\)|\b\d{3})[\s.-]\d{3}[\s.-]\d{4}\b",   # phone
    r"\b[\w.+-]+@[\w-]+\.[\w.]+\b",                                      # email
    r"\b(?:patient|donor|pt)(?:\s+name)?\s*[:#]?\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+",  # labelled name, colon optional
    r"\bname\s*[:#]\s*[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+",  # name: John Smith
    r"\b\d{1,6}\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*\s+(?:St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Blvd|Court|Ct)\b",  # street address
    r"\b(?:SSN|social security)\b",
]
_PHI = [re.compile(p, re.I) for p in PHI_PATTERNS]
# Fields allowed to carry identifiers by design (referral/OPTN ids only).
_ALLOWED_KEYS = {"referral_id", "referral_number", "optn_id", "case_id", "access_code", "seat_code", "code", "learner", "name_of_org", "organization"}

def phi_hits(payload):
    """Return count of PHI-pattern hits (never the matched text)."""
    if isinstance(payload, dict):
        payload = {k: v for k, v in payload.items() if k not in _ALLOWED_KEYS}
    s = payload if isinstance(payload, str) else json.dumps(payload, default=str)
    return sum(1 for p in _PHI if p.search(s))

def reject_phi(payload):
    return phi_hits(payload) > 0

class AuditLog:
    """Append-only audit table: actor/action/referral_id/ts only."""
    def __init__(self, db_path):
        self.db_path = db_path
    def _db(self):
        c = sqlite3.connect(self.db_path)
        c.execute("CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY,ts REAL,actor TEXT,action TEXT,referral_id TEXT,detail TEXT)")
        return c
    def log(self, actor, action, referral_id="", detail=""):
        try:
            c = self._db()
            c.execute("INSERT INTO audit_log(ts,actor,action,referral_id,detail) VALUES(?,?,?,?,?)",
                      (time.time(), str(actor)[:80], str(action)[:80], str(referral_id)[:40], str(detail)[:120]))
            c.commit(); c.close()
        except Exception:
            pass

def new_session_token():
    return secrets.token_urlsafe(32)

def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()

def set_session_cookie(resp, name, token, max_age=8 * 3600):
    resp.set_cookie(name, token, max_age=max_age, httponly=True, secure=True, samesite="lax", path="/")
    return resp

def code_ok(code, env_name):
    exp = os.environ.get(env_name, "").strip()
    if not exp:
        return False  # fail closed in production; set env to enable
    if len(exp) == 64:
        return bool(code) and hmac.compare_digest(hashlib.sha256(code.encode()).hexdigest(), exp)
    return bool(code) and hmac.compare_digest(code, exp)


REDACTION = "[identifier removed — use OPTN ID only]"

def scrub_phi(text, token=REDACTION):
    """Redact PHI-pattern matches. Returns (scrubbed_text, found_any).
    Bare unlabelled names are not reliably detectable and are NOT caught;
    labelled names (patient/donor/pt/name + Capitalized Name) are."""
    if not isinstance(text, str) or not text:
        return text, False
    out, found = text, False
    for pat in _PHI:
        out, n = pat.subn(token, out)
        found = found or bool(n)
    return out, found

class RateLimiter:
    """In-memory sliding-window limiter for auth attempts (per key)."""
    def __init__(self, max_events=10, window_seconds=900):
        self.max_events = max_events
        self.window = window_seconds
        self._events = defaultdict(deque)
    def allow(self, key):
        now = time.time()
        q = self._events[str(key)[:200]]
        while q and q[0] <= now - self.window:
            q.popleft()
        return len(q) < self.max_events
    def record(self, key):
        self._events[str(key)[:200]].append(time.time())
    def reset(self, key):
        self._events.pop(str(key)[:200], None)
