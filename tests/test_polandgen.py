#!/usr/bin/env python3
"""proxypoland generator: API/mail helpers (mocked, no network)."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent
POLAND = next((p for p in (BASE / "polandgen", BASE.parent / "polandgen")
               if p.is_dir()), BASE / "polandgen")
sys.path.insert(0, str(POLAND))
try:
    import api
    import mail
finally:
    sys.path.remove(str(POLAND))


class ProxyLineTest(unittest.TestCase):
    def test_builds_http_and_socks(self):
        line = api.proxy_line({"host": "s1.proxyapi.eu", "httpPort": 10001,
                               "socksPort": 10061, "login": "user", "password": "pw",
                               "rotationUrl": "https://x/api/rotate/1.abc",
                               "expiresAt": "2026-12-15T00:00:00Z"}, account="a@b.c")
        self.assertEqual(line["http"], "http://user:pw@s1.proxyapi.eu:10001")
        self.assertEqual(line["https"], line["http"])
        self.assertEqual(line["socks"], "socks5://user:pw@s1.proxyapi.eu:10061")
        self.assertEqual((line["host"], line["port"]), ("s1.proxyapi.eu", 10001))
        self.assertEqual(line["account"], "a@b.c")

    def test_empty_entry(self):
        line = api.proxy_line({})
        self.assertEqual(line["http"], "")


class MailTest(unittest.TestCase):
    def _mail(self, payload):
        m = mail.TempMail("https://mail.example")
        resp = mock.Mock(status_code=200)
        resp.json.return_value = payload
        m.http = mock.Mock()
        m.http.get.return_value = resp
        return m

    def test_normalizes_message_variants(self):
        m = self._mail({"data": [{"_id": "1", "subject": "hi",
                                  "from": {"address": "x@y.z"}, "text": "code 1234"}]})
        msgs = m.messages("inbox@example.com", "tok")
        self.assertEqual(msgs[0]["id"], "1")
        self.assertEqual(msgs[0]["from"], "x@y.z")

    def test_wait_code_extracts_four_digits(self):
        m = self._mail({"messages": [{"id": 1, "subject": "Verify",
                                      "text": "Your code: 5472"}]})
        self.assertEqual(m.wait_code("a@b.c", "tok", timeout=2, interval=0), "5472")

    def test_health_is_optional(self):
        m = mail.TempMail("https://mail.example")
        m.http = mock.Mock()
        m.http.get.side_effect = RuntimeError("down")
        self.assertEqual(m.health(), {})


class ApiTest(unittest.TestCase):
    def test_register_body(self):
        client = api.PolandAPI()
        client._call = mock.Mock(return_value={"_status": 201})
        client.register("a@b.c", "pw", turnstile_token="tok", name="N",
                        fingerprint="fp", client_signals={"webdriver": False})
        method, path = client._call.call_args.args[:2]
        body = client._call.call_args.kwargs["json"]
        self.assertEqual((method, path), ("POST", "/api/auth/register"))
        self.assertEqual(body["email"], "a@b.c")
        self.assertEqual(body["turnstileToken"], "tok")
        self.assertEqual(body["fingerprint"], "fp")
        self.assertFalse(body["clientSignals"]["webdriver"])

    def test_error_body_becomes_message(self):
        client = api.PolandAPI()
        resp = mock.Mock(status_code=400, text="bad")
        resp.json.return_value = {"error": {"code": "captcha_failed",
                                           "message": "captcha failed"}}
        client.http = mock.Mock()
        client.http.request.return_value = resp
        data = client._call("POST", "/api/auth/register", json={})
        self.assertEqual(data["_status"], 400)
        self.assertIn("captcha", data["error"])

    def test_cookie_import(self):
        client = api.PolandAPI()
        n = client.set_cookies([{"name": "a", "value": "1", "domain": ".proxypoland.com"},
                                {"name": "", "value": "x"}])
        self.assertEqual(n, 1)


if __name__ == "__main__":
    unittest.main()
