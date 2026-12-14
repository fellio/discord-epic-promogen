#!/usr/bin/env python3
"""NoneCap status probe: extension-id derivation and remediation advice."""
from __future__ import annotations

import unittest

import nonecap_status


class ExtensionIdTest(unittest.TestCase):
    def test_id_shape(self):
        eid = nonecap_status.extension_id("/home/user/app/extensions/nonecap")
        self.assertEqual(len(eid), 32)
        self.assertTrue(all("a" <= c <= "p" for c in eid))

    def test_id_is_path_dependent(self):
        self.assertNotEqual(nonecap_status.extension_id("/a/nonecap"),
                            nonecap_status.extension_id("/b/nonecap"))


class AdviceTest(unittest.TestCase):
    def test_probe_error_changes_nothing(self):
        adv = nonecap_status.advice({"ok": False, "error": "timeout"})
        self.assertEqual((adv["fatal"], adv["advance_key"], adv["rotate_proxy"]),
                         (False, False, False))

    def test_fresh_profile_without_registration_is_not_fatal(self):
        adv = nonecap_status.advice({"ok": True, "registered": False})
        self.assertFalse(adv["fatal"])

    def test_registration_refused_rotates_proxy(self):
        adv = nonecap_status.advice({"ok": True, "registered": False,
                                     "registerFailure": {"kind": "rate_limited"}})
        self.assertTrue(adv["fatal"])
        self.assertTrue(adv["rotate_proxy"])
        self.assertFalse(adv["advance_key"])

    def test_out_of_free_solves_rotates_proxy_only(self):
        adv = nonecap_status.advice({"ok": True, "registered": True,
                                     "keyKind": "free", "outOfFreeSolves": True})
        self.assertTrue(adv["fatal"])
        self.assertTrue(adv["rotate_proxy"])
        self.assertFalse(adv["advance_key"])

    def test_dead_paid_key_advances(self):
        adv = nonecap_status.advice({"ok": True, "registered": True,
                                     "keyKind": "paid", "creditsBalance": 0})
        self.assertTrue(adv["fatal"])
        self.assertTrue(adv["advance_key"])

    def test_rejected_key_reason_advances(self):
        adv = nonecap_status.advice({"ok": True, "registered": True, "keyKind": "paid",
                                     "creditsBalance": None,
                                     "recentSolves": [{"reason": "key_rejected"}]})
        self.assertTrue(adv["fatal"])
        self.assertTrue(adv["advance_key"])

    def test_last_free_solve_rotates_next_account(self):
        adv = nonecap_status.advice({"ok": True, "registered": True,
                                     "keyKind": "free", "freeRemaining": 5})
        self.assertFalse(adv["fatal"])
        self.assertTrue(adv["rotate_proxy"])

    def test_healthy_state_does_nothing(self):
        adv = nonecap_status.advice({"ok": True, "registered": True,
                                     "keyKind": "free", "freeRemaining": 80})
        self.assertEqual((adv["fatal"], adv["advance_key"], adv["rotate_proxy"]),
                         (False, False, False))


if __name__ == "__main__":
    unittest.main()
