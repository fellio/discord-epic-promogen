#!/usr/bin/env python3
"""Proxy rotation for NoneCap's per-IP free credits."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

import capture_captcha
import proxy_pool

REAL_GENERATE_LOCAL = proxy_pool.generate_local_proxy


class ProxyPoolTest(unittest.TestCase):
    def setUp(self):
        self._saved = (capture_captcha._NONECAP_EXHAUSTED,
                       capture_captcha._NONECAP_ROTATE_SERIAL,
                       capture_captcha._NONECAP_FREE_FAILURES,
                       capture_captcha._NONECAP_KEY_INDEX)
        capture_captcha._NONECAP_EXHAUSTED = False
        capture_captcha._NONECAP_ROTATE_SERIAL = 0
        self._saved_env = {k: os.environ.get(k) for k in
                           ("NONECAP_USER_KEY", "NONECAP_API_KEY",
                            "NONECAP_FALLBACK_KEYS")}
        os.environ["NONECAP_USER_KEY"] = "nc_live_primary"
        os.environ.pop("NONECAP_API_KEY", None)
        os.environ.pop("NONECAP_FALLBACK_KEYS", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.calls: list[int] = []
        self._gen = proxy_pool.generate_local_proxy
        proxy_pool.generate_local_proxy = (
            lambda outbound=None, timeout=300: self.calls.append(1)
            or f"https://tok{len(self.calls)}.proxy.example.com:7199")
        # Exit-IP checks inside the pool must not hit the network in tests.
        self._exit = proxy_pool.proxy_exit_ip
        self._exit_calls = 0

        def _fake_exit(proxy, timeout=25.0):
            self._exit_calls += 1
            return f"10.0.0.{self._exit_calls}"

        proxy_pool.proxy_exit_ip = _fake_exit
        self._worker_state = (proxy_pool._WORKER_BLOCKED_UNTIL,
                              proxy_pool._WORKER_REJECTS)
        proxy_pool._WORKER_BLOCKED_UNTIL = 0.0
        proxy_pool._WORKER_REJECTS = 0

    def tearDown(self):
        proxy_pool.generate_local_proxy = self._gen
        proxy_pool.proxy_exit_ip = self._exit
        (proxy_pool._WORKER_BLOCKED_UNTIL,
         proxy_pool._WORKER_REJECTS) = self._worker_state
        (capture_captcha._NONECAP_EXHAUSTED,
         capture_captcha._NONECAP_ROTATE_SERIAL,
         capture_captcha._NONECAP_FREE_FAILURES,
         capture_captcha._NONECAP_KEY_INDEX) = self._saved
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _pool(self, target=1, max_uses=9) -> proxy_pool.ProxyPool:
        return proxy_pool.ProxyPool("https://base.proxy.example.com:7119",
                                    max_uses=max_uses, target_count=target,
                                    state_file=Path(self.tmp.name) / "pool.json")

    def test_key_mode_is_direct(self):
        pool = self._pool()
        for _ in range(20):
            self.assertEqual(pool.acquire(), "")   # HF Space IP, no proxy
        self.assertEqual(self.calls, [])

    def test_free_tier_rotates_every_max_uses(self):
        capture_captcha._NONECAP_EXHAUSTED = True
        pool = self._pool(max_uses=9)
        got = [pool.acquire() for _ in range(10)]
        self.assertEqual(len(set(got[:9])), 1)   # 9 accounts share one IP
        self.assertNotEqual(got[9], got[0])      # the 10th gets a fresh IP
        self.assertEqual(len(self.calls), 2)     # initial lease + 1 replacement

    def test_pool_keeps_one_proxy_per_worker(self):
        capture_captcha._NONECAP_EXHAUSTED = True
        pool = self._pool(target=3)
        got = [pool.acquire() for _ in range(6)]
        self.assertEqual(len(set(got[:3])), 3)   # first 3 accounts: 3 IPs
        self.assertEqual(got[3], got[0])         # then least-used again
        self.assertEqual(len(pool.leases), 3)

    def test_state_survives_reload(self):
        capture_captcha._NONECAP_EXHAUSTED = True
        pool = self._pool()
        first = pool.acquire()
        again = self._pool().acquire()
        self.assertEqual(first, again)
        self.assertEqual(len(self.calls), 1)     # generated once, then reused
        self.assertEqual(self._pool().leases[0]["uses"], 2)

    def test_network_failure_retires_this_workers_proxy(self):
        capture_captcha._NONECAP_EXHAUSTED = True
        pool = self._pool()
        proxy_pool.set_active_pool(pool)
        try:
            first = pool.acquire()
            self.assertEqual(len(self.calls), 1)   # initial lease
            proxy_pool.report_failure("429 Too Many Requests")
            second = pool.acquire()
        finally:
            proxy_pool.set_active_pool(None)
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.calls), 2)       # replaced after the failure

    def test_is_network_failure(self):
        self.assertTrue(proxy_pool.is_network_failure(
            Exception("Cloudflare challenge on id/login persisted after clearance attempt")))
        self.assertTrue(proxy_pool.is_network_failure(Exception("429 on /id/api: too many")))
        self.assertTrue(proxy_pool.is_network_failure(
            Exception("NavigationError: net::ERR_TIMED_OUT")))
        self.assertFalse(proxy_pool.is_network_failure(
            Exception("refusing non-free offer 41d30a1d: {}")))

    def test_generation_uses_existing_proxy_as_outbound(self):
        seen: list[list[str]] = []
        proxy_pool.generate_local_proxy = lambda outbound=None, timeout=300: (
            seen.append(list(outbound or [])) or "https://new.proxy.example.com:1")
        pool = self._pool()
        pool.request_rotation("test")
        pool.acquire()
        self.assertTrue(seen)
        self.assertIn("https://base.proxy.example.com:7119", seen[0])

    def test_generation_retries_direct_when_outbound_fails(self):
        calls: list[list[str]] = []

        def fake(outbound=None, timeout=300):
            calls.append(list(outbound or []))
            if outbound:
                raise RuntimeError("urgen failed: rate limited from network address")
            return "https://new.proxy.example.com:1"

        proxy_pool.generate_local_proxy = fake
        pool = self._pool()
        pool.request_rotation("test")
        self.assertEqual(pool.acquire(), "https://new.proxy.example.com:1")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], [])

    def test_worker_renewal_accepts_unused_ip(self):
        capture_captcha._NONECAP_EXHAUSTED = True
        os.environ["URGEN_WORKER_URL"] = "https://worker.example"
        os.environ["URGEN_WORKER_SECRET"] = "secret"
        saved = (proxy_pool.worker_accounts, proxy_pool.proxy_exit_ip,
                 proxy_pool.worker_create, proxy_pool.worker_reissue)
        created: list[int] = []
        try:
            proxy_pool.worker_accounts = lambda: [
                {"sid": "s1", "proxy": {"https_proxy_url": "https://p1.example:1"}}]
            proxy_pool.proxy_exit_ip = lambda proxy, timeout=25: "1.2.3.4"
            proxy_pool.worker_create = lambda timeout=900: created.append(1) or ""
            proxy_pool.worker_reissue = lambda sid: ""
            pool = self._pool()
            fresh = pool.acquire()
        finally:
            (proxy_pool.worker_accounts, proxy_pool.proxy_exit_ip,
             proxy_pool.worker_create, proxy_pool.worker_reissue) = saved
            del os.environ["URGEN_WORKER_URL"]
            del os.environ["URGEN_WORKER_SECRET"]
        self.assertEqual(fresh, "https://p1.example:1")
        self.assertEqual(pool.used_ips[0], "1.2.3.4")
        self.assertEqual(created, [])     # known proxy worked: nothing created
        self.assertEqual(self.calls, [])  # never fell back to local generation

    def test_worker_creates_new_account_when_none_usable(self):
        capture_captcha._NONECAP_EXHAUSTED = True
        os.environ["URGEN_WORKER_URL"] = "https://worker.example"
        os.environ["URGEN_WORKER_SECRET"] = "secret"
        saved = (proxy_pool.worker_accounts, proxy_pool.proxy_exit_ip,
                 proxy_pool.worker_create, proxy_pool.worker_reissue)
        ips = iter(["9.9.9.9", "8.8.8.8"])
        created: list[int] = []
        reissued: list[str] = []
        try:
            proxy_pool.worker_accounts = lambda: [
                {"sid": "s1", "proxy": {"https_proxy_url": "https://p1.example:1"}}]
            proxy_pool.proxy_exit_ip = lambda proxy, timeout=25: next(ips)
            proxy_pool.worker_create = (
                lambda timeout=900: created.append(1) or "https://p2.example:2")
            proxy_pool.worker_reissue = lambda sid: reissued.append(sid) or ""
            pool = self._pool()
            pool.used_ips = ["9.9.9.9"]
            fresh = pool.acquire()
        finally:
            (proxy_pool.worker_accounts, proxy_pool.proxy_exit_ip,
             proxy_pool.worker_create, proxy_pool.worker_reissue) = saved
            del os.environ["URGEN_WORKER_URL"]
            del os.environ["URGEN_WORKER_SECRET"]
        self.assertEqual(fresh, "https://p2.example:2")
        self.assertEqual(reissued, ["s1"])
        self.assertEqual(created, [1])

    def test_local_generator_prefers_fallback_after_failures(self):
        os.environ["PROXY_GEN_FALLBACK_CMD"] = "fallback-gen"
        os.environ["PROXY_FALLBACK_AFTER"] = "2"
        calls: list[str] = []

        def fake(command, outbound, timeout):
            calls.append(command)
            if command != "fallback-gen":
                raise RuntimeError("blocked from your network address")
            return "https://fallback.example:1"

        saved = proxy_pool._run_generator
        proxy_pool._run_generator = fake
        proxy_pool._LOCAL_FAILURES = 0
        stub = proxy_pool.generate_local_proxy
        proxy_pool.generate_local_proxy = REAL_GENERATE_LOCAL
        try:
            self.assertEqual(proxy_pool.generate_local_proxy(),
                             "https://fallback.example:1")
            self.assertEqual(calls[0], "")            # primary tried first
            calls.clear()
            proxy_pool.generate_local_proxy()
            self.assertEqual(calls[0], "fallback-gen")  # now preferred
        finally:
            proxy_pool._run_generator = saved
            proxy_pool.generate_local_proxy = stub
            proxy_pool._LOCAL_FAILURES = 0
            os.environ.pop("PROXY_GEN_FALLBACK_CMD", None)
            os.environ.pop("PROXY_FALLBACK_AFTER", None)

    def test_custom_generator_gets_outbound_env(self):
        captured: dict = {}

        def fake_run(argv, **kw):
            import subprocess
            captured["env"] = kw.get("env")
            return subprocess.CompletedProcess(
                argv, 0, stdout='{"https": "https://p.example:1"}', stderr="")

        saved = proxy_pool.subprocess.run
        proxy_pool.subprocess.run = fake_run
        try:
            url = proxy_pool._run_generator("some-gen --flag",
                                            ["https://out.example:2"], 30)
        finally:
            proxy_pool.subprocess.run = saved
        self.assertEqual(url, "https://p.example:1")
        self.assertEqual(captured["env"]["POLAND_OUTBOUND_PROXY"],
                         "https://out.example:2")

    def test_prefer_local_runs_polandgen_before_worker(self):
        os.environ["PROXY_PREFER_LOCAL"] = "1"
        os.environ["URGEN_WORKER_URL"] = "https://worker.example"
        os.environ["URGEN_WORKER_SECRET"] = "secret"
        calls: list[str] = []
        saved = (proxy_pool.worker_accounts, proxy_pool.generate_local_proxy,
                 proxy_pool.proxy_exit_ip)
        try:
            proxy_pool.worker_accounts = lambda: calls.append("worker") or []
            proxy_pool.generate_local_proxy = (
                lambda outbound=None, timeout=300: calls.append("local")
                or "https://local.example:1")
            proxy_pool.proxy_exit_ip = lambda proxy, timeout=25: "1.1.1.1"
            pool = self._pool()
            pool.request_rotation("test")
            got = pool.acquire()
        finally:
            (proxy_pool.worker_accounts, proxy_pool.generate_local_proxy,
             proxy_pool.proxy_exit_ip) = saved
            del os.environ["PROXY_PREFER_LOCAL"]
            del os.environ["URGEN_WORKER_URL"]
            del os.environ["URGEN_WORKER_SECRET"]
        self.assertEqual(got, "https://local.example:1")
        self.assertEqual(calls[0], "local")

    def test_epic_429_hook_reports(self):
        import gen
        calls: list[str] = []
        saved = gen.ON_429
        gen.ON_429 = calls.append
        try:
            gen._notify_429("https://example.com/api")
        finally:
            gen.ON_429 = saved
        self.assertEqual(calls, ["429 on https://example.com/api"])

    def test_rotate_now_returns_fresh_proxy(self):
        pool = self._pool()
        proxy_pool.set_active_pool(pool)
        try:
            before = pool.acquire()
            fresh = pool.rotate_now("test")
        finally:
            proxy_pool.set_active_pool(None)
        self.assertNotEqual(before, fresh)
        self.assertIn("proxy.example.com", fresh)

    def test_credential_cycles_key_free_key(self):
        capture_captcha._NONECAP_EXHAUSTED = False
        capture_captcha._NONECAP_ROTATE_SERIAL = 0
        capture_captcha._NONECAP_FREE_FAILURES = 0
        capture_captcha.advance_nonecap_key("test")      # key -> free tier
        self.assertTrue(capture_captcha._NONECAP_EXHAUSTED)
        serial = capture_captcha._NONECAP_ROTATE_SERIAL
        capture_captcha.advance_nonecap_key("free failed once")
        self.assertTrue(capture_captcha._NONECAP_EXHAUSTED)   # one more free try
        self.assertEqual(capture_captcha._NONECAP_ROTATE_SERIAL, serial)
        capture_captcha.advance_nonecap_key("free failed twice")  # free -> key
        self.assertFalse(capture_captcha._NONECAP_EXHAUSTED)
        self.assertGreater(capture_captcha._NONECAP_ROTATE_SERIAL, serial)

    def test_stale_worker_does_not_advance_twice(self):
        capture_captcha._NONECAP_EXHAUSTED = False
        capture_captcha._NONECAP_ROTATE_SERIAL = 0
        stale = capture_captcha.nonecap_rotate_serial()
        capture_captcha.advance_nonecap_key("worker A")
        serial = capture_captcha._NONECAP_ROTATE_SERIAL
        capture_captcha.advance_nonecap_key("worker B", expected_serial=stale)
        self.assertEqual(capture_captcha._NONECAP_ROTATE_SERIAL, serial)

    def test_local_generation_discards_proxy_that_does_not_tunnel(self):
        capture_captcha._NONECAP_EXHAUSTED = True
        proxy_pool.proxy_exit_ip = lambda proxy, timeout=25.0: ""
        pool = self._pool()
        got = pool.acquire()
        # The dead proxy must not be leased; the pool falls back to the base.
        self.assertEqual(got, "https://base.proxy.example.com:7119")
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("tok1", " ".join(p["url"] for p in pool.leases))

    def test_rotate_now_respects_generation_backoff(self):
        pool = self._pool()
        pool._gen_next_try = time.monotonic() + 300
        self.assertEqual(pool.rotate_now("test"), "")
        self.assertEqual(self.calls, [])

    def test_worker_attempts_spread_across_accounts(self):
        capture_captcha._NONECAP_EXHAUSTED = True
        os.environ["URGEN_WORKER_URL"] = "https://worker.example"
        os.environ["URGEN_WORKER_SECRET"] = "secret"
        saved = (proxy_pool.worker_accounts, proxy_pool.worker_create,
                 proxy_pool.worker_reissue)
        try:
            proxy_pool.worker_accounts = lambda: [
                {"sid": "s1", "proxy": {"https_proxy_url": "https://p1.example:1"}},
                {"sid": "s2", "proxy": {"https_proxy_url": "https://p2.example:2"}}]
            proxy_pool.proxy_exit_ip = lambda proxy, timeout=25: ""
            proxy_pool.worker_create = lambda timeout=900: ""
            proxy_pool.worker_reissue = lambda sid: ""
            pool = self._pool()
            pool.acquire()
        finally:
            (proxy_pool.worker_accounts, proxy_pool.worker_create,
             proxy_pool.worker_reissue) = saved
            del os.environ["URGEN_WORKER_URL"]
            del os.environ["URGEN_WORKER_SECRET"]
        # Both accounts were tried once (not only the first one repeatedly).
        self.assertEqual(pool.account_uses, {"s1": 1, "s2": 1})

    def test_no_key_env_stays_on_free_tier(self):
        os.environ.pop("NONECAP_USER_KEY", None)
        os.environ.pop("NONECAP_FALLBACK_KEYS", None)
        capture_captcha._NONECAP_EXHAUSTED = False
        self.assertTrue(capture_captcha.nonecap_free_tier_active())
        capture_captcha.advance_nonecap_key("no key")
        for _ in range(3):
            capture_captcha.advance_nonecap_key("free tier failed")
        # Without a key to fall back to, flipping this off would stop the
        # proxy pool from rotating the rate-limited exit IP.
        self.assertTrue(capture_captcha.nonecap_free_tier_active())
        self.assertTrue(capture_captcha._NONECAP_EXHAUSTED)


if __name__ == "__main__":
    unittest.main()
