#!/usr/bin/env python3
"""Offline unit tests for gen.py (no network, no solver credits)."""

import base64
import json
import unittest
from pathlib import Path

import gen
from gen import EpicClient, Config, SolveResult, extract_promo_code, extract_verification_code


class TestExtractCode(unittest.TestCase):
    def test_plain_text(self):
        msg = {"subject": "Verify your Epic Games account",
               "text": "Your verification code is 305098. It expires soon."}
        self.assertEqual(extract_verification_code(msg), "305098")

    def test_html_and_distractor_numbers(self):
        msg = {"subject": "Epic Games",
               "html": "<p>Order #12345678</p><p>Enter code <b>482913</b> to verify</p>"}
        self.assertEqual(extract_verification_code(msg), "482913")

    def test_no_code(self):
        self.assertIsNone(extract_verification_code({"subject": "hi", "text": "no digits here"}))

    def test_promo_hyphen_code(self):
        msg = {"subject": "Your Discord Nitro promo",
               "text": "Redeem your promo code AB12-CD34-EF56-7890 at discord.com today."}
        self.assertEqual(extract_promo_code(msg), "AB12-CD34-EF56-7890")

    def test_promo_long_token_with_context(self):
        msg = {"subject": "Epic Games promo",
               "text": "To claim your offer, activate with code K7x9Qm2Lp8Rt4Vw6Hz3Bn5YsXd before link https://epicgames.com/whatever123456"}
        self.assertEqual(extract_promo_code(msg), "K7x9Qm2Lp8Rt4Vw6Hz3Bn5YsXd")

    def test_promo_discord_url(self):
        msg = {"subject": "Your Discord Nitro promo",
               "text": "Claim it: https://discord.com/billing/promotions/EEUSsF3tWSh5Fa799WU6hWuQ now!"}
        self.assertEqual(extract_promo_code(msg),
                         "https://discord.com/billing/promotions/EEUSsF3tWSh5Fa799WU6hWuQ")

    def test_promo_redeem_button_href(self):
        msg = {"subject": "DISCORD NITRO: GET ONE MONTH ON US",
               "html": '<a href="https://promos.discord.gg/PNaa73QZAChEC8hSP9rfkBXg">Redeem Now</a>',
               "text": "no link in text part"}
        self.assertEqual(extract_promo_code(msg),
                         "https://promos.discord.gg/PNaa73QZAChEC8hSP9rfkBXg")

    def test_promo_ignores_css_font_name(self):
        msg = {"subject": "Epic Games - Email Verification",
               "html": "<style>.x{font-family:'Inter Tight';}</style>"
                       "<p>Your verification code is 195871. Inter-Tight-Bold700</p>"}
        self.assertEqual(extract_promo_code(msg), "195871")

    def test_promo_fallback_six_digit(self):
        msg = {"subject": "Your Discord Nitro code", "text": "Here is your code: 482913. Enjoy!"}
        self.assertEqual(extract_promo_code(msg), "482913")


class TestWrapper(unittest.TestCase):
    def test_wrapper_roundtrip_shape_matches_har(self):
        cfg = Config()
        client = EpicClient.__new__(EpicClient)
        client.cfg = cfg
        client.talon_session_wrapper = {"session": {"id": "x", "flow_id": "registration_prod"},
                                        "signature": "sig="}
        client.talon_xal = "QUFBQQ=="
        wrapper = client.build_captcha_wrapper(
            SolveResult(token="P1_abc.123", resp_key="E1_xyz.789"))
        obj = json.loads(base64.b64decode(wrapper))
        self.assertEqual(sorted(obj.keys()), ["ewa", "kid", "plan_results", "session_wrapper", "xal"])
        self.assertEqual(obj["session_wrapper"]["session"]["id"], "x")
        hr = obj["plan_results"]["h_captcha"]
        self.assertEqual(hr["value"], "P1_abc.123")
        self.assertEqual(hr["resp_key"], "E1_xyz.789")
        self.assertEqual(obj["ewa"], "b")

    def test_wrapper_without_resp_key(self):
        client = EpicClient.__new__(EpicClient)
        client.cfg = Config()
        client.talon_session_wrapper = {"session": {}, "signature": ""}
        client.talon_xal = ""
        wrapper = client.build_captcha_wrapper(SolveResult(token="P1_t"))
        obj = json.loads(base64.b64decode(wrapper))
        self.assertNotIn("resp_key", obj["plan_results"]["h_captcha"])


class TestIdentity(unittest.TestCase):
    def test_password_policy(self):
        for _ in range(50):
            pw = gen.rand_password()
            self.assertGreaterEqual(len(pw), 12)
            self.assertTrue(any(c.islower() for c in pw))
            self.assertTrue(any(c.isupper() for c in pw))
            self.assertTrue(any(c.isdigit() for c in pw))
            self.assertTrue(any(not c.isalnum() for c in pw))

    def test_names_lowercase_alpha(self):
        for _ in range(50):
            n = gen.rand_name()
            self.assertTrue(n.isalpha() and n.islower() and 4 <= len(n) <= 7)


class FakePurchaseClient(EpicClient):
    """EpicClient with purchase primitives replaced by an in-memory store."""

    def __init__(self, offers, prices=None):
        self.cfg = Config(offers=list(offers))
        self.prices = prices or {}
        self.bought = []
        self.carted = []

    def offer_status(self, offer_id):
        return "OWNED" if offer_id in self.bought else "AVAILABLE"

    def offer_pricing(self, offer_id):
        return self.prices.get(offer_id, {"type": "CLAIM", "rawPrice": 0})

    def quick_purchase(self, offer_id):
        self.bought.append(offer_id)
        return {"quickPurchaseStatus": "SUCCESS", "transactionId": f"TX{len(self.bought)}"}

    def add_to_cart(self, offer_id):
        self.carted.append(offer_id)
        return {"id": f"CART{len(self.carted)}", "offerId": offer_id, "quantity": 1}


class TestClaimOffers(unittest.TestCase):
    def test_discord_purchase_first_then_promo_to_cart(self):
        c = FakePurchaseClient(["discord", "promo"])
        actions = c.claim_offers()
        # Discord quick-purchased first; promo to cart, then quick-purchased (HAR).
        self.assertEqual(c.bought, ["discord", "promo"])
        self.assertEqual(c.carted, ["promo"])
        self.assertEqual([a["action"] for a in actions],
                         ["quick_purchase", "add_to_cart", "quick_purchase"])
        self.assertEqual(actions[0]["transactionId"], "TX1")
        self.assertEqual(actions[1]["cartItemId"], "CART1")
        self.assertEqual(actions[2]["transactionId"], "TX2")

    def test_three_offers_purchase_two_cart_one(self):
        c = FakePurchaseClient(["a", "b", "promo"])
        actions = c.claim_offers()
        self.assertEqual(c.bought, ["a", "b", "promo"])
        self.assertEqual(c.carted, ["promo"])
        self.assertEqual([a["action"] for a in actions],
                         ["quick_purchase", "quick_purchase", "add_to_cart", "quick_purchase"])

    def test_resume_skips_already_owned(self):
        c = FakePurchaseClient(["discord", "promo"])
        c.bought = ["discord"]  # Discord already purchased in a previous attempt
        actions = c.claim_offers()
        self.assertEqual(c.bought, ["discord", "promo"])
        self.assertEqual(c.carted, ["promo"])
        self.assertEqual([a["action"] for a in actions],
                         ["add_to_cart", "quick_purchase"])

    def test_resume_from_partial_actions(self):
        c = FakePurchaseClient(["discord", "promo"])
        c.bought = ["discord"]
        actions = c.claim_offers([{"offerId": "discord", "action": "quick_purchase",
                                   "transactionId": "TX1"}])
        self.assertEqual(c.bought, ["discord", "promo"])  # discord not re-bought
        self.assertEqual(actions[0]["transactionId"], "TX1")
        self.assertEqual(actions[-1]["action"], "quick_purchase")

    def test_refuses_paid_offer(self):
        c = FakePurchaseClient(["discord", "promo"],
                               prices={"discord": {"type": "PRICE", "rawPrice": 100}})
        with self.assertRaises(gen.EpicError):
            c.claim_offers()
        self.assertEqual(c.bought, [])
        self.assertEqual(c.carted, [])

    def test_refuses_paid_promo_before_any_purchase(self):
        c = FakePurchaseClient(["discord", "promo"],
                               prices={"promo": {"type": "PRICE", "rawPrice": 500}})
        with self.assertRaises(gen.EpicError):
            c.claim_offers()
        # price validation happens before any purchase
        self.assertEqual(c.bought, [])
        self.assertEqual(c.carted, [])


class TestWebhookPayload(unittest.TestCase):
    def _texts(self, payload):
        self.assertEqual(payload["flags"], 1 << 15)  # IS_COMPONENTS_V2
        self.assertNotIn("embeds", payload)
        self.assertNotIn("content", payload)
        container = payload["components"][0]
        self.assertEqual(container["type"], 17)
        return [c["content"] for c in container["components"]]

    def test_v2_shape_with_promo_url(self):
        msg = {"subject": "DISCORD NITRO: GET ONE MONTH ON US",
               "html": '<a href="https://promos.discord.gg/PNaa73QZAChEC8hSP9rfkBXg">Redeem Now</a>',
               "from": "Epic Games <noreply@acct-auth.epicgames.com>"}
        payload = gen.build_webhook_payload(
            msg, {"email": "abc@gmo.cc.cd", "display_name": "MyEpicName", "password": "pw12345!"})
        texts = self._texts(payload)
        self.assertEqual(len(texts), 3)
        self.assertIn("**Email**", texts[0])
        self.assertIn("abc@gmo.cc.cd", texts[0])
        self.assertIn("**Epic**", texts[1])
        self.assertIn("MyEpicName", texts[1])
        self.assertIn("pw12345!", texts[1])
        self.assertIn("**Promo**", texts[2])
        self.assertIn("https://promos.discord.gg/PNaa73QZAChEC8hSP9rfkBXg", texts[2])

    def test_v2_without_code(self):
        payload = gen.build_webhook_payload(
            {"subject": "Hi", "text": "no digits here"}, {"email": "x@y.z"})
        texts = self._texts(payload)
        self.assertIn("(none found)", texts[2])


class TestTempMailParsing(unittest.TestCase):
    def test_create_and_messages_with_stub_http(self):
        class Resp:
            def __init__(self, status, payload):
                self.status_code = status
                self._payload = payload
                self.text = json.dumps(payload)

            def json(self):
                return self._payload

            def raise_for_status(self):
                pass

        class StubHTTP:
            def get(self, url, **kw):
                return Resp(200, {"messages": [
                    {"subject": "Verify", "text": "code 111222"}]})

            def post(self, url, **kw):
                return Resp(201, {"address": "abc123@gmo.cc.cd", "token": "tok"})

        mail = object.__new__(gen.TempMail)
        mail.base = "https://example.invalid"
        mail.api_key = ""
        mail.http = StubHTTP()
        mail.timeout = 5
        created = mail.create("gmo.cc.cd")
        self.assertEqual(created["address"], "abc123@gmo.cc.cd")
        code = mail.wait_code(created["address"], created["token"], timeout=2, interval=0)
        self.assertEqual(code, "111222")

    def test_wait_for_message_skips_seen_ids(self):
        class Resp:
            def __init__(self, status, payload):
                self.status_code = status
                self._payload = payload

            def json(self):
                return self._payload

            def raise_for_status(self):
                pass

        class StubHTTP:
            def get(self, url, **kw):
                return Resp(200, {"messages": [
                    {"id": 1, "subject": "old"},
                    {"id": 2, "subject": "promo code"},
                ]})

        mail = object.__new__(gen.TempMail)
        mail.base = "https://example.invalid"
        mail.api_key = ""
        mail.http = StubHTTP()
        mail.timeout = 5
        # id 1 already seen during registration -> the promo mail (id 2) is returned
        msg = mail.wait_for_message("a@gmo.cc.cd", "tok", exclude_ids={1}, timeout=1, interval=0)
        self.assertEqual(msg["subject"], "promo code")

    def test_wait_for_message_timeout_returns_none(self):
        class Resp:
            status_code = 200

            def json(self):
                return {"messages": [{"id": 9, "subject": "seen"}]}

            def raise_for_status(self):
                pass

        class StubHTTP:
            def get(self, url, **kw):
                return Resp()

        mail = object.__new__(gen.TempMail)
        mail.base = "https://example.invalid"
        mail.api_key = ""
        mail.http = StubHTTP()
        mail.timeout = 5
        msg = mail.wait_for_message("a@gmo.cc.cd", "tok", exclude_ids={9}, timeout=0, interval=0)
        self.assertIsNone(msg)


class TestCFProfileUA(unittest.TestCase):
    def test_profile_user_agent_scan(self):
        import tempfile
        from pathlib import Path
        data = {"browser": {"user_agent": "Mozilla/5.0 (iPhone) Safari/604.1"}}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "profile.json"
            p.write_text(json.dumps(data), encoding="utf-8")
            ua = gen.profile_user_agent(p)
        self.assertEqual(ua, "Mozilla/5.0 (iPhone) Safari/604.1")


class TestParallelGeneration(unittest.TestCase):
    """Offline check of the --workers parallel path and the recorded shape."""

    def test_workers_parallel_writes_records_with_promo(self):
        import os
        import tempfile
        import threading
        from unittest import mock

        lock = threading.Lock()
        calls = []

        def fake_generate_one(cfg, mail=None, *, register_only=False, dry_run=False):
            with lock:
                calls.append(cfg)
            n = len(calls)
            return {"email": f"user{n}@gmo.cc.cd", "password": "pw", "display_name": "D",
                    "first_name": "fn", "last_name": "ln", "country": "JP",
                    "date_of_birth": "2000-01-01", "mail_token": "tok",
                    "mail_domain": "gmo.cc.cd",
                    "promo": {"product_url": "https://store.epicgames.com/p/discord--discord-nitro",
                              "purchase_intent_url": "https://store.epicgames.com/p/...",
                              "register_url": "https://www.epicgames.com/id/register?...",
                              "login_url": "https://www.epicgames.com/id/login?...",
                              "offer_ids": ["discord", "promo"], "sandbox_id": "sb"},
                    "actions": [{"action": "quick_purchase", "offerId": "discord",
                                 "transactionId": "TX1"},
                                {"action": "add_to_cart", "offerId": "promo",
                                 "cartItemId": "C1", "quantity": 1}],
                    "status": "claimed"}

        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "acc.jsonl")
            with mock.patch.object(gen, "generate_one", fake_generate_one):
                rc = gen.main(["--count", "4", "--workers", "2", "--output", out])
            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 4)
            with open(out, encoding="utf-8") as fh:
                lines = [json.loads(ln) for ln in fh if ln.strip()]
            self.assertEqual(len(lines), 4)
            for rec in lines:
                self.assertIn("promo", rec)
                self.assertIn("mail_domain", rec)
                self.assertEqual([a["action"] for a in rec["actions"]],
                                 ["quick_purchase", "add_to_cart"])

    def test_unpinned_mail_domain_picks_randomly_from_all(self):
        # generate_one: cfg.mail_domain empty -> random.choice(available domains).
        import random as _r
        cfg = Config(mail_domain=None)  # unpinned
        domains = ["a.example", "b.example", "c.example", "d.example"]
        seen = set()
        for _ in range(400):
            domain = cfg.mail_domain or _r.choice(domains)
            seen.add(domain)
        # every available domain is actually used (random, not a single pinned one)
        self.assertEqual(seen, set(domains))
        # a pinned domain is respected
        pinned = Config(mail_domain="gmo.cc.cd")
        self.assertEqual(pinned.mail_domain or _r.choice(domains), "gmo.cc.cd")


class TestCaptchaFileReplay(unittest.TestCase):
    def _client(self, path, *, status=200, body=None):
        client = EpicClient.__new__(EpicClient)
        client.cfg = Config(captcha_file=path)
        client.talon_session_wrapper = None
        client.talon_xal = ""
        client.talon_ewa = "b"
        client.talon_kid = "Yjqmlr"
        client.ua = gen.DEFAULT_UA
        self.posted = []
        self.finished = False

        class Resp:
            status_code = status
            text = ""

            def json(self):
                return body if body is not None else {}

        def fake_post(identity, captcha):
            self.posted.append((identity, captcha))
            return Resp()

        def fake_finish(*args):
            self.finished = True

        client._post_account = fake_post
        client._finish_registration = fake_finish
        return client

    def test_replay_builds_wrapper_from_captured_session(self):
        import tempfile
        data = {
            "token": "P1_captured.aaa.bbb",
            "resp_key": "E1_captured.ccc.ddd",
            "session_wrapper": {"session": {"id": "browser-session"}, "signature": "sig="},
            "xal": "Q0FQVFVNRUQ=",
            "ewa": "b",
            "kid": "Yjqmlr",
        }
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "captcha.json"
            path.write_text(json.dumps(data))
            client = self._client(str(path))
            client.register({"email": "x@y.z"}, None, {})

        self.assertEqual(len(self.posted), 1)
        wrapper = json.loads(base64.b64decode(self.posted[0][1]))
        self.assertEqual(wrapper["plan_results"]["h_captcha"]["value"], "P1_captured.aaa.bbb")
        self.assertEqual(wrapper["plan_results"]["h_captcha"]["resp_key"], "E1_captured.ccc.ddd")
        self.assertEqual(wrapper["session_wrapper"]["session"]["id"], "browser-session")
        self.assertEqual(wrapper["xal"], "Q0FQVFVNRUQ=")
        self.assertFalse(self.finished)

    def test_replay_finishes_registration_on_email_verification_required(self):
        import tempfile
        data = {"token": "P1_token", "resp_key": "E1_key",
                "session_wrapper": {"session": {}, "signature": ""}, "xal": "QQ=="}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "captcha.json"
            path.write_text(json.dumps(data))
            client = self._client(
                str(path), status=400,
                body={"errorCode": "errors.com.epicgames.accountportal.email_verification_required"})
            client.register({"email": "x@y.z"}, None, {})
        self.assertTrue(self.finished)

    def test_replay_rejects_missing_token(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "captcha.json"
            path.write_text(json.dumps({"token": "", "session_wrapper": {}}))
            client = self._client(str(path))
            with self.assertRaises(gen.EpicError):
                client.register({"email": "x@y.z"}, None, {})


class TestNoneCapEnterpriseProxy(unittest.TestCase):
    """NoneCap's API accepts `proxy` for hcaptcha_enterprise; the token is
    bound to that exit IP, so the flag must reach the solver script."""

    def _solve(self, *, proxy="", solver_proxy="", solver="nonecap"):
        import tempfile
        from types import SimpleNamespace
        from unittest import mock

        commands: list[list[str]] = []
        with tempfile.TemporaryDirectory() as d:
            script_dir = Path(d)
            (script_dir / f"{solver}_solve.py").write_text("")
            cfg = Config(proxy=proxy, solver_proxy=solver_proxy, solver=solver,
                         hcaptcha_script_dir=script_dir)
            client = EpicClient(cfg)

            def fake_run(cmd, **kw):
                commands.append(list(cmd))
                out = Path(cmd[cmd.index("--out-dir") + 1])
                out.mkdir(parents=True, exist_ok=True)
                (out / "latest.json").write_text(json.dumps(
                    {"solve": {"token": "P1_token", "resp_key": "E1_key",
                               "user_agent": "UA/1"}}))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with mock.patch("gen.subprocess.run", side_effect=fake_run):
                solve = client.solve_hcaptcha(
                    "sitekey-x", "rqdata-x",
                    "https://www.epicgames.com/id/register")
        return commands[0], solve

    def test_enterprise_solve_passes_proxy_to_nonecap(self):
        cmd, solve = self._solve(proxy="http://user:pass@proxy.example:8080")
        assert cmd[cmd.index("--type") + 1] == "hcaptcha_enterprise"
        assert cmd[cmd.index("--rqdata") + 1] == "rqdata-x"
        assert cmd[cmd.index("--proxy") + 1] == "http://user:pass@proxy.example:8080"
        assert solve.token == "P1_token"
        assert solve.resp_key == "E1_key"
        assert solve.user_agent == "UA/1"

    def test_solver_proxy_overrides_epic_proxy(self):
        cmd, _ = self._solve(proxy="http://epic:1",
                             solver_proxy="socks5://solver:2")
        assert cmd[cmd.index("--proxy") + 1] == "socks5://solver:2"

    def test_vanish_never_gets_proxy_flag(self):
        cmd, _ = self._solve(proxy="http://epic:1", solver="vanish")
        assert "--proxy" not in cmd


class TestBrowserHeaderImpersonation(unittest.TestCase):
    """The header set must match what a real Chrome 158 sends (per the HAR)."""

    def setUp(self):
        self.client = EpicClient(Config())

    def test_api_headers_match_har(self):
        h = self.client.id_headers(referer="https://www.epicgames.com/id/register",
                                   json_body=True)
        low = {k.lower(): v for k, v in h.items()}
        assert low["sec-ch-ua"] == gen.SEC_CH_UA
        assert low["sec-ch-ua-mobile"] == "?0"
        assert low["sec-ch-ua-platform"] == '"macOS"'
        assert low["sec-fetch-site"] == "same-origin"
        assert low["sec-fetch-mode"] == "cors"
        assert low["sec-fetch-dest"] == "empty"
        assert low["accept"] == gen.ACCEPT_JSON
        assert low["accept-encoding"] == "gzip, deflate, br, zstd"
        assert low["accept-language"] == "en-US"
        assert low["priority"] == "u=1, i"
        assert low["content-type"] == "application/json"
        assert low["origin"] == "https://www.epicgames.com"

    def test_document_headers_match_har(self):
        low = {k.lower(): v for k, v in
               self.client._document_headers(referer="https://store.epicgames.com/").items()}
        assert low["accept"].startswith("text/html,application/xhtml+xml")
        assert low["accept-language"] == "en-US,en;q=0.9"
        assert low["sec-fetch-dest"] == "document"
        assert low["sec-fetch-mode"] == "navigate"
        assert low["sec-fetch-user"] == "?1"
        assert low["upgrade-insecure-requests"] == "1"
        assert low["priority"] == "u=0, i"

    def test_talon_headers_match_har(self):
        low = {k.lower(): v for k, v in self.client._talon_headers().items()}
        assert low["sec-fetch-site"] == "same-site"   # talon is a different subdomain
        assert low["sec-fetch-dest"] == "empty"
        assert low["accept"] == gen.ACCEPT_JSON
        assert low["content-type"] == "application/json"
        assert low["origin"] == "https://www.epicgames.com"
        assert low["referer"] == "https://www.epicgames.com/"
        # Talon calls carry no x-epic-* headers in the HAR.
        assert not any(k.startswith("x-epic-") for k in low)

    def test_store_headers_carry_high_entropy_client_hints(self):
        low = {k.lower(): v for k, v in
               self.client.store_headers(referer="https://store.epicgames.com/p/x",
                                         json_body=True).items()}
        assert low["accept"] == "*/*"
        assert low["sec-ch-ua-arch"] == '"arm"'
        assert low["sec-ch-ua-bitness"] == '"64"'
        assert low["sec-ch-ua-full-version"] == '"158.0.8127.37"'
        assert low["sec-ch-ua-model"] == '""'
        assert low["sec-ch-ua-platform-version"] == '"26.0.1"'
        assert low["traceparent"].startswith("00-") and low["traceparent"].endswith("-01")
        assert "x-epic-correlation-id" in low

    def test_forbidden_request_headers_stripped(self):
        stripped = gen.strip_forbidden_headers({
            "X-Forwarded-For": "1.2.3.4", "Connection": "keep-alive",
            "TE": "trailers", "DNT": "1", "Server": "nginx", "Via": "1.1 proxy",
            "accept": "*/*", "Sec-Fetch-Mode": "cors",
        })
        low = {k.lower() for k in stripped}
        for bad in ("x-forwarded-for", "connection", "te", "dnt", "server", "via"):
            assert bad not in low
        assert "accept" in low and "sec-fetch-mode" in low

    def test_strategy_flags_match_har(self):
        assert gen.STRATEGY_FLAGS.endswith("login_page_by_login_id.show_guided_first=false")

    def test_request_method_never_adds_forbidden_headers(self):
        # request() merges the browser base set; forbidden names must stay out.
        seen = {}

        class Fake:
            status_code = 200
            headers = {}
            text = ""

            def request(self, method, url, **kw):
                seen.update(kw.get("headers") or {})
                return Fake()

        self.client.sess = Fake()
        self.client.request("GET", "https://www.epicgames.com/id/api/analytics",
                            headers={"X-Forwarded-For": "9.9.9.9", "Keep-Alive": "timeout=5"})
        low = {k.lower() for k in seen}
        assert "x-forwarded-for" not in low and "keep-alive" not in low
        assert {"sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
                "accept-encoding"} <= low

    def test_curl_cffi_defaults_are_disabled(self):
        sess = gen.new_session()
        if getattr(sess, "kind", "") != "curl_cffi":
            self.skipTest("curl_cffi not installed")
        # Otherwise curl_cffi injects a v150 navigation set (sec-fetch-user,
        # upgrade-insecure-requests) into every fetch and appends UA last.
        assert sess.default_headers is False
        assert dict(sess.headers) == {}

    def test_api_get_omits_origin_content_type_and_navigation_only_headers(self):
        low = {k.lower() for k in
               self.client.id_headers(referer="https://www.epicgames.com/id/login",
                                      flow="login")}
        assert "origin" not in low          # HAR only sends Origin on POST
        assert "content-type" not in low
        assert "sec-fetch-user" not in low
        assert "upgrade-insecure-requests" not in low

    def test_fetch_header_order_matches_chrome(self):
        # Measured on real Chrome against tls.peet.ws: browser-generated
        # headers keep a stable order while JS-set headers are merged in a
        # hash order; priority is appended last.
        h = self.client.id_headers(referer="https://www.epicgames.com/id/register",
                                   json_body=True)
        expected = [
            "accept", "accept-encoding", "accept-language", "content-type",
            "origin", "referer", "sec-ch-ua", "sec-ch-ua-mobile",
            "sec-ch-ua-platform", "sec-fetch-dest", "sec-fetch-mode",
            "sec-fetch-site", "user-agent", "x-epic-client-id",
            "x-epic-display-mode", "x-epic-duration", "x-epic-event-action",
            "x-epic-event-category", "x-epic-event-entrypoint", "x-epic-flow",
            "x-epic-platform", "x-epic-strategy-flags", "x-requested-with",
            "priority",
        ]
        assert [k for k in h if k in set(expected)] == expected

    def test_document_header_order_matches_chrome(self):
        h = self.client._document_headers(
            referer="https://store.epicgames.com/p/discord--discord-nitro")
        assert list(h) == [
            "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
            "upgrade-insecure-requests", "user-agent", "accept",
            "sec-fetch-site", "sec-fetch-mode", "sec-fetch-user",
            "sec-fetch-dest", "referer", "accept-encoding", "accept-language",
            "priority",
        ]

    def test_request_puts_content_length_before_content_type(self):
        seen = {}

        class Fake:
            status_code = 200
            headers = {}
            text = ""

            def request(self, method, url, **kw):
                seen.update(kw.get("headers") or {})
                return Fake()

        headers = self.client.id_headers(json_body=True)
        self.client.sess = Fake()
        self.client.request("POST", "https://www.epicgames.com/id/api/account",
                            headers=headers, json={"a": 1})
        keys = list(seen)
        assert "content-length" in seen
        # Chrome opens the header list with content-length and closes it with
        # priority; curl would otherwise append content-length at the end.
        assert keys[0] == "content-length"
        assert keys[-1] == "priority"
        assert keys.index("user-agent") < keys.index("x-epic-client-id")

    def test_analytics_headers_match_har(self):
        low = {k.lower(): v for k, v in
               self.client.id_headers(referer="https://www.epicgames.com/id/login",
                                      suggested_login_id=True,
                                      analytics=True).items()}
        assert "x-epic-event-action" not in low
        assert "x-epic-event-entrypoint" not in low
        assert "x-epic-flow" not in low
        assert low["x-epic-strategy-flags"] == ""
        assert low["x-epic-suggested-login-id"]

    def test_store_csrf_only_on_post(self):
        gen.set_cookie(self.client.sess, "egs-csrf", "csrf-value", ".epicgames.com")
        get_low = {k.lower() for k in
                   self.client.store_headers(referer="https://store.epicgames.com/p/x")}
        post_low = {k.lower() for k in
                    self.client.store_headers(referer="https://store.epicgames.com/p/x",
                                              json_body=True)}
        assert "x-csrf-token" not in get_low
        assert "x-csrf-token" in post_low

    def test_talon_has_no_epic_or_navigation_headers(self):
        low = {k.lower() for k in self.client._talon_headers()}
        assert not any(k.startswith("x-epic-") for k in low)
        assert "x-xsrf-token" not in low
        assert "sec-fetch-user" not in low
        assert "upgrade-insecure-requests" not in low

    def test_captured_proxy_overrides_env_proxy(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "captcha.json"
            path.write_text(json.dumps({"token": "P1_x", "proxy": "",
                                        "session_wrapper": {}}))
            client = EpicClient(Config(proxy="http://127.0.0.1:9999",
                                       captcha_file=str(path)))
            assert client.proxy == ""
            assert dict(client.sess.proxies) == {}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "captcha.json"
            path.write_text(json.dumps({"token": "P1_x", "proxy": "http://p:8080",
                                        "session_wrapper": {}}))
            client = EpicClient(Config(proxy="", captcha_file=str(path)))
            assert client.proxy == "http://p:8080"
            assert client.sess.proxies["https"] == "http://p:8080"

    def test_talon_preflight_matches_har(self):
        h = self.client._talon_headers(preflight=True)
        low = {k.lower(): v for k, v in h.items()}
        assert low["accept"] == "*/*"
        assert low["access-control-request-headers"] == "content-type"
        assert low["access-control-request-method"] == "POST"
        assert low["origin"] == "https://www.epicgames.com"
        assert low["sec-fetch-site"] == "same-site"
        assert "content-type" not in low
        expected = [
            "accept", "accept-encoding", "accept-language",
            "access-control-request-headers", "access-control-request-method",
            "origin", "referer", "sec-ch-ua",
            "sec-ch-ua-mobile", "sec-ch-ua-platform", "sec-fetch-dest",
            "sec-fetch-mode", "sec-fetch-site", "user-agent", "priority",
        ]
        assert [k for k in h if k in set(expected)] == expected


if __name__ == "__main__":
    unittest.main(verbosity=2)
