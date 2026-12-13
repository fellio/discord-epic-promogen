#!/usr/bin/env python3
"""Proxy rotation for NoneCap's per-IP free credits."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

import capture_captcha
import proxy_pool


class ProxyPoolTest(unittest.TestCase):
    def setUp(self):
        self._saved = (capture_captcha._NONECAP_EXHAUSTED,
                       capture_captcha._NONECAP_ROTATE_SERIAL)
        capture_captcha._NONECAP_EXHAUSTED = False
        capture_captcha._NONECAP_ROTATE_SERIAL = 0
        self.tmp = tempfile.TemporaryDirectory()
        self.calls: list[int] = []
        self._gen = proxy_pool.generate_local_proxy
        proxy_pool.generate_local_proxy = (
            lambda outbound=None, timeout=300: self.calls.append(1)
            or f"https://tok{len(self.calls)}.proxy.example.com:7199")

    def tearDown(self):
        proxy_pool.generate_local_proxy = self._gen
        (capture_captcha._NONECAP_EXHAUSTED,
         capture_captcha._NONECAP_ROTATE_SERIAL) = self._saved
        self.tmp.cleanup()

    def _pool(self) -> proxy_pool.ProxyPool:
        return proxy_pool.ProxyPool("https://base.proxy.example.com:7119",
                                    max_uses=9,
                                    state_file=Path(self.tmp.name) / "pool.json")

    def test_key_mode_never_rotates(self):
        pool = self._pool()
        for _ in range(20):
            self.assertEqual(pool.acquire(), "https://base.proxy.example.com:7119")
        self.assertEqual(self.calls, [])

    def test_free_tier_rotates_every_max_uses(self):
        capture_captcha._NONECAP_EXHAUSTED = True
        pool = self._pool()
        got = [pool.acquire() for _ in range(10)]
        self.assertEqual(len(set(got[:9])), 1)   # 9 accounts share one IP
        self.assertNotEqual(got[9], got[0])      # the 10th gets a fresh IP
        self.assertEqual(len(self.calls), 1)

    def test_exhaustion_serial_forces_rotation(self):
        capture_captcha._NONECAP_EXHAUSTED = True
        pool = self._pool()
        pool.acquire()
        before = len(self.calls)
        capture_captcha._NONECAP_ROTATE_SERIAL += 1
        pool.acquire()
        self.assertEqual(len(self.calls), before + 1)

    def test_state_survives_reload(self):
        capture_captcha._NONECAP_EXHAUSTED = True
        pool = self._pool()
        first = pool.acquire()
        again = self._pool().acquire()
        self.assertEqual(first, again)
        self.assertEqual(len(self.calls), 0)
        self.assertEqual(self._pool().uses, 2)

    def test_network_failure_rotates_next_acquire(self):
        pool = self._pool()
        proxy_pool.set_active_pool(pool)
        try:
            first = pool.acquire()
            self.assertEqual(len(self.calls), 0)
            proxy_pool.report_failure("429 Too Many Requests")
            second = pool.acquire()
        finally:
            proxy_pool.set_active_pool(None)
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.calls), 1)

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
            pool.request_rotation("test")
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
            pool.request_rotation("test")
            fresh = pool.acquire()
        finally:
            (proxy_pool.worker_accounts, proxy_pool.proxy_exit_ip,
             proxy_pool.worker_create, proxy_pool.worker_reissue) = saved
            del os.environ["URGEN_WORKER_URL"]
            del os.environ["URGEN_WORKER_SECRET"]
        self.assertEqual(fresh, "https://p2.example:2")
        self.assertEqual(reissued, ["s1"])
        self.assertEqual(created, [1])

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


if __name__ == "__main__":
    unittest.main()
