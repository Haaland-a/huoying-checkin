# -*- coding: utf-8 -*-
"""配置密钥保留/显式清除的离线回归测试；使用临时数据库，不接触真实配置。"""
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from fastapi import HTTPException

_tmp = tempfile.TemporaryDirectory(prefix="hyrz-config-test-")
os.environ["HYRZ_DB"] = os.path.join(_tmp.name, "test.db")
os.environ["FERNET_KEY"] = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="

import db  # noqa: E402
import config_store  # noqa: E402
import main  # noqa: E402


class ConfigSecretTests(unittest.TestCase):
    def setUp(self):
        db.init_db()
        config_store.reset()

    def test_blank_and_masked_keep_secret_but_explicit_clear_removes_it(self):
        original = {"notify": {"webhook_url": "https://hook.example.invalid/a-token",
                               "serverchan_key": "SCT-secret-value", "telegram_token": "123:secret"},
                    "network": {"ulink_proxy_key": "ulink-secret"}}
        config_store.patch(original)
        current = config_store.load_stored()
        self.assertEqual(current["notify"]["webhook_url"], original["notify"]["webhook_url"])

        kept = main._preserve_config_secrets({"notify": {"webhook_url": "", "serverchan_key": "SCT-secret-value"}}, current)
        config_store.patch(kept)
        self.assertEqual(config_store.load_stored()["notify"]["webhook_url"], original["notify"]["webhook_url"])

        cleared = main._preserve_config_secrets({"notify": {"webhook_url": ""}}, config_store.load_stored(),
                                                {"notify.webhook_url"})
        config_store.patch(cleared)
        stored = config_store.load_stored()
        self.assertEqual(stored["notify"]["webhook_url"], "")
        self.assertEqual(stored["notify"]["serverchan_key"], "SCT-secret-value")
        self.assertEqual(stored["notify"]["telegram_token"], "123:secret")
        self.assertEqual(stored["network"]["ulink_proxy_key"], "ulink-secret")

        raw = main._preserve_config_secrets({"network": {}}, config_store.load_stored(), {"network.ulink_proxy_key"})
        config_store.save(raw)
        self.assertEqual(config_store.load_stored()["network"]["ulink_proxy_key"], "")

    def test_public_config_hides_all_secret_values_and_clear_validation_rejects_unknown(self):
        cfg = {"notify": {"webhook_url": "https://hook.example.invalid/private",
                          "serverchan_key": "SCT-private", "telegram_token": "999:private"},
               "network": {"ulink_proxy_key": "private-ulink"}}
        public = main._public_config(cfg)
        text = repr(public)
        for secret in ("SCT-private", "999:private", "private-ulink", "private"):
            self.assertNotIn(secret, text)
        self.assertTrue(public["notify"]["has_webhook_url"])
        self.assertEqual(public["notify"]["webhook_url"], "")
        self.assertEqual(main._validated_clear_secrets(["notify.webhook_url"]), {"notify.webhook_url"})
        with self.assertRaises(HTTPException) as cm:
            main._validated_clear_secrets(["notify.not_a_secret", "../anything"])
        self.assertEqual(cm.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
