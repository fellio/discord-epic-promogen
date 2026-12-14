"""Offline self-test: the whole pipeline against mocked HAR-shaped responses.

No network.  Used by ``python3 create.py --self-test`` to sanity-check the
flow end to end (register -> sign-in -> email code -> verify -> trial ->
credentials) and the redaction-safe fixtures.
"""

from __future__ import annotations

import json
from urllib.parse import urlparse

import config
from api import Client, gen_fingerprint
from mail import TempMail, extract_code

# --- fixtures: same shapes as the HAR, all values synthetic -----------------
FAKE_CODE = "4821"
FAKE_EMAIL = "gen.test@example.com"
FAKE_PASSWORD = "TestPassw0rd!"
FAKE_PROXY = {
    "trialId": "trial_test",
    "proxyId": "proxy_test",
    "expiresAt": "2026-12-14T08:12:02.078Z",
    "status": "active",
    "host": "s1.proxyapi.eu",
    "port": 10001,
    "socksPort": 10061,
    "login": "0123456789abcdef",
    "password": "fedcba9876543210",
    "rotateUrl": "https://s1.proxyapi.eu/apix/reset_ip_secure?hash=test",
}
FAKE_PROXY_LIST = [{
    "id": "proxy_test",
    "host": "s1.proxyapi.eu",
    "httpPort": 10001,
    "socksPort": 10061,
    "login": "0123456789abcdef",
    "password": "fedcba9876543210",
    "rotationUrl": "https://proxypoland.com/api/rotate/proxy_test.test",
    "status": "ACTIVE",
    "isTrial": True,
    "expiresAt": "2026-12-14T08:11:57.164Z",
    "quotaBytes": 100000000,
    "rotationLimit": {"minIntervalSeconds": 60, "nextRotationAt": None,
                      "lockedUntil": None, "abuseMaxRejections": 5,
                      "abuseWindowSeconds": 600, "abuseLockSeconds": 3600},
}]


class FakeResponse:
    def __init__(self, status: int, payload=None, text: str = ""):
        self.status_code = status
        self._payload = payload
        self.content = (json.dumps(payload) if payload is not None
                        else text).encode("utf-8")
        self.headers = {"content-type": "application/json"}

    def json(self):
        return self._payload


class FakeTransport:
    """Minimal state machine with the same paths/responses as the HAR."""

    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.registered = False
        self.verified = False
        self.trial = False

    def request(self, method, url, *, headers=None, json_body=None, data=None,
                timeout=None, allow_redirects=True):
        path = urlparse(url).path
        query = urlparse(url).query
        if (method, path) == ("GET", "/api/auth/csrf"):
            return FakeResponse(200, {"csrfToken": "test-csrf"})
        if (method, path) == ("POST", "/api/auth/register"):
            body = json_body or {}
            if not body.get("email") or "@" not in body["email"]:
                return FakeResponse(400, {"error": {"code": "INVALID_EMAIL"}})
            if body.get("website"):
                return FakeResponse(400, {"error": {"code": "BOT_DETECTED"}})
            if self.registered:
                return FakeResponse(409, {"error": {"code": "EMAIL_TAKEN",
                                                   "message": "exists"}})
            self.registered = True
            return FakeResponse(201, {"message": "Account created"})
        if (method, path) == ("POST", "/api/auth/callback/credentials"):
            form = data or {}
            if form.get("csrfToken") != "test-csrf":
                return FakeResponse(401, {"url": self.base + "/auth/login?error=Csrf"})
            if not self.registered:
                return FakeResponse(401, {"url": self.base + "/auth/login?error=CredentialsSignin"})
            return FakeResponse(200, {"url": self.base + "/auth/register"})
        if (method, path) == ("GET", "/api/auth/session"):
            if not self.registered:
                return FakeResponse(200, None)
            return FakeResponse(200, {
                "user": {"name": FAKE_EMAIL, "email": FAKE_EMAIL, "id": "user_test"},
                "expires": "2027-01-13T07:09:43.993Z",
                "orgId": "org_test",
                "role": "customer",
            })
        if (method, path) == ("POST", "/api/auth/verify-code"):
            code = str((json_body or {}).get("code") or "")
            if code != FAKE_CODE:
                return FakeResponse(400, {"error": {"code": "INVALID_CODE"}})
            self.verified = True
            return FakeResponse(200, {"verified": True})
        if (method, path) == ("POST", "/api/auth/resend-code"):
            return FakeResponse(200, {"message": "sent"})
        if (method, path) == ("GET", "/api/trial"):
            if not self.verified:
                return FakeResponse(200, {"allowed": False, "reason": "email_unverified"})
            if self.trial:
                return FakeResponse(200, {"allowed": False, "reason": "cooldown",
                                          "secondsRemaining": 3595})
            return FakeResponse(200, {"allowed": True, "queue": None})
        if (method, path) == ("POST", "/api/turnstile/cdata"):
            return FakeResponse(200, {"cdata": "test-cdata", "expiresAt": 1797232415406})
        if (method, path) == ("POST", "/api/trial"):
            if not self.verified:
                return FakeResponse(403, {"error": {"code": "EMAIL_UNVERIFIED"}})
            if self.trial:
                return FakeResponse(409, {"error": {"code": "FINGERPRINT_USED"}})
            self.trial = True
            return FakeResponse(200, dict(FAKE_PROXY))
        if (method, path) == ("GET", "/api/proxies"):
            return FakeResponse(200, list(FAKE_PROXY_LIST) if self.trial else [])
        if path.startswith("/api/proxies/") and path.endswith("/rotate"):
            return FakeResponse(200, {"ok": True, "rotatedAt": "2026-12-14T08:00:00Z",
                                      "newIp": "203.0.113.7"})
        return FakeResponse(404, {"error": {"code": "NOT_FOUND", "path": path}})

    def close(self):
        pass


class FakeMail(TempMail):
    """Temp-mail stub: one message containing FAKE_CODE, then silence."""

    def __init__(self, cfg=None):
        super().__init__(base="https://mail.invalid", cfg=cfg)
        self.polls = 0

    def create(self, domain=None):
        return FAKE_EMAIL, "test-mail-token"

    def messages(self, address, token):
        self.polls += 1
        if self.polls < 2:
            return []
        return [{
            "id": "msg_test",
            "from": "no-reply@proxypoland.com",
            "subject": "Your ProxyPoland verification code",
            "text": f"Your 4-digit code is {FAKE_CODE}. It expires soon.",
            "html": f"<p>Your 4-digit code is <b>{FAKE_CODE}</b>.</p>",
        }]


def _check_code_extraction():
    assert extract_code({"subject": "code", "text": "Use 4821 to continue"}) == "4821"
    assert extract_code({"subject": "ProxyPoland", "text": "Code: 0042"}) == "0042"
    # A year in a footer must not beat a code next to the keyword.
    assert extract_code({"subject": "Your code",
                         "text": "2026 (c) ProxyPoland. Verification code: 7315"}) == "7315"
    # No keyword: fall back to a non-year 4-digit group.
    assert extract_code({"text": "4821"}) == "4821"


def _check_fingerprints():
    a = gen_fingerprint(timezone="Europe/Warsaw")
    b = gen_fingerprint(timezone="Europe/Warsaw")
    assert a["fingerprint"] != b["fingerprint"]
    assert a["legacyFingerprint"] != b["legacyFingerprint"]
    assert len(a["fingerprint"]) == 32 and len(a["legacyFingerprint"]) == 64
    assert len(a["clientSignals"]["signalHash"]) == 64
    assert a["clientSignals"]["timezone"] == "Europe/Warsaw"


def run() -> dict:
    """Run the offline pipeline and return the generated JSON-shaped result."""
    import create

    _check_code_extraction()
    _check_fingerprints()

    cfg = dict(config.CFG)
    cfg.update({
        "api_base": "https://proxypoland.test",
        "mail_poll": 0.01,
        "verify_timeout": 5,
        "resend_after": 2,
        "proxy_wait": 1,
        "turnstile_provider": "manual",
        "turnstile_token": "",
    })
    transport = FakeTransport(cfg["api_base"])
    client = Client(base=cfg["api_base"], transport=transport, cfg=cfg)
    box = FakeMail(cfg=cfg)

    out = create.create_one(
        client=client,
        mailbox=box,
        password=FAKE_PASSWORD,
        cfg=cfg,
        quiet=True,
    )
    assert out["host"] == FAKE_PROXY["host"]
    assert out["port"] == FAKE_PROXY["port"]
    assert out["user"] == FAKE_PROXY["login"]
    assert out["password"] == FAKE_PROXY["password"]
    assert out["http"].startswith("http://")
    assert out["https"] == out["http"]
    assert out["account"] == FAKE_EMAIL
    assert transport.verified and transport.trial

    # Second run must hit the fake's EMAIL_TAKEN guard, proving errors surface.
    try:
        create.create_one(client=Client(base=cfg["api_base"],
                                        transport=transport, cfg=cfg),
                          mailbox=box, password=FAKE_PASSWORD, cfg=cfg, quiet=True)
    except Exception as exc:  # noqa: BLE001
        assert "already has an account" in str(exc), str(exc)
    else:
        raise AssertionError("expected EMAIL_TAKEN on the second run")

    return out
