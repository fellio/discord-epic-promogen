#!/usr/bin/env python3
"""Offline tests for manual_register.py promo output (no network)."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gen
import manual_register as mr


PROMO_URL = "https://promos.discord.gg/PNaa73QZAChEC8hSP9rfkBXg"
PROMO_MSG = {"id": 2, "subject": "DISCORD NITRO: GET ONE MONTH ON US",
             "html": f'<a href="{PROMO_URL}">Redeem Now</a>'}


class _FakeClient:
    purchase_intent_url = "https://store.epicgames.com/purchase"
    register_url = "https://www.epicgames.com/id/register"
    login_url = "https://www.epicgames.com/id/login"

    def __init__(self, cfg):
        self.cfg = cfg

    def bootstrap(self):
        pass

    def _finish_registration(self, identity, mail, mailbox):
        pass


class _InlineThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        self._target(*self._args, **self._kwargs)


class TestPromoOutput(unittest.TestCase):
    def _run(self, *, webhook_url="", promo_wait_async=False):
        cfg = gen.Config(webhook_url=webhook_url, webhook_timeout=1, webhook_poll=0)
        identity = {"first_name": "F", "last_name": "L", "display_name": "D",
                    "email": "user@gmo.cc.cd", "password": "pw"}
        mailbox = {"address": "user@gmo.cc.cd", "token": "tok"}
        mail = mock.Mock()
        mail.messages.return_value = []
        mail.wait_for_message.return_value = PROMO_MSG
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(gen, "EpicClient", _FakeClient), \
                mock.patch.object(gen, "attach_browser_cf_solver", lambda c: None), \
                mock.patch.object(mr, "browser_store_claim",
                                  lambda client, cfg, actions: list(actions)), \
                mock.patch.object(mr, "DATA", Path(d)), \
                mock.patch.object(mr.threading, "Thread", _InlineThread), \
                mock.patch.object(gen, "post_webhook") as post:
            record, ok = mr.http_continue(cfg, identity, mail, mailbox, "gmo.cc.cd",
                                          False, promo_wait_async=promo_wait_async)
            mr._append_record(record)
            promo_path = Path(d) / "promo.txt"
            promo_text = promo_path.read_text(encoding="utf-8") if promo_path.is_file() else ""
            return ok, record, promo_text, post

    def test_sync_writes_promo_txt_without_webhook(self):
        ok, record, promo_text, post = self._run(webhook_url="")
        self.assertTrue(ok)
        self.assertIn(PROMO_URL, promo_text)
        self.assertEqual(record["promo_email"]["code"], PROMO_URL)
        post.assert_not_called()

    def test_async_writes_promo_txt_without_webhook(self):
        ok, record, promo_text, post = self._run(webhook_url="", promo_wait_async=True)
        self.assertTrue(ok)
        self.assertIn(PROMO_URL, promo_text)
        post.assert_not_called()

    def test_sync_posts_webhook_when_configured(self):
        ok, record, promo_text, post = self._run(webhook_url="https://discord.test/hook")
        self.assertTrue(ok)
        self.assertIn(PROMO_URL, promo_text)
        post.assert_called_once()
