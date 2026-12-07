from __future__ import annotations

import hashlib
import hmac
import json
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import miniapp_host
import bot


def signed_init_data(token: str, params: dict[str, str]) -> str:
    check = "\n".join(f"{key}={params[key]}" for key in sorted(params))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    signature = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode({**params, "hash": signature})


class TelegramAuthTests(unittest.TestCase):
    def test_valid_signed_init_data_is_accepted(self) -> None:
        token = "123456:TEST_TOKEN_FOR_UNIT_TESTS_ONLY"
        params = {
            "auth_date": str(int(time.time())),
            "user": json.dumps({"id": 12345, "username": "tester"}),
        }
        with tempfile.TemporaryDirectory() as directory:
            token_file = Path(directory) / "bot_token.txt"
            token_file.write_text(token, encoding="utf-8")
            with patch.object(miniapp_host, "TOKEN_FILE", token_file):
                user = miniapp_host.validate_telegram_user(signed_init_data(token, params))
        self.assertEqual(user["id"], 12345)

    def test_duplicate_signed_parameters_are_rejected(self) -> None:
        token = "123456:TEST_TOKEN_FOR_UNIT_TESTS_ONLY"
        params = {
            "auth_date": str(int(time.time())),
            "user": json.dumps({"id": 12345}),
        }
        signed = signed_init_data(token, params) + "&auth_date=" + params["auth_date"]
        with tempfile.TemporaryDirectory() as directory:
            token_file = Path(directory) / "bot_token.txt"
            token_file.write_text(token, encoding="utf-8")
            with patch.object(miniapp_host, "TOKEN_FILE", token_file):
                with self.assertRaisesRegex(PermissionError, "duplicate_init_data_parameter"):
                    miniapp_host.validate_telegram_user(signed)

    def test_future_auth_date_is_rejected(self) -> None:
        token = "123456:TEST_TOKEN_FOR_UNIT_TESTS_ONLY"
        params = {
            "auth_date": str(int(time.time()) + 3600),
            "user": json.dumps({"id": 12345}),
        }
        with tempfile.TemporaryDirectory() as directory:
            token_file = Path(directory) / "bot_token.txt"
            token_file.write_text(token, encoding="utf-8")
            with patch.object(miniapp_host, "TOKEN_FILE", token_file):
                with self.assertRaisesRegex(PermissionError, "session_expired"):
                    miniapp_host.validate_telegram_user(signed_init_data(token, params))


    def test_local_owner_mode_is_loopback_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            admin_file = Path(directory) / "admin_ids.json"
            with patch.object(miniapp_host, "ADMIN_IDS_FILE", admin_file), \
                 patch.object(miniapp_host, "PRIVATE_DIR", Path(directory)):
                user = miniapp_host.local_owner_user("127.0.0.1")
                self.assertEqual(user["id"], miniapp_host.OWNER_TELEGRAM_ID)
                self.assertTrue(user["local_mode"])
                self.assertEqual(json.loads(admin_file.read_text(encoding="utf-8")), [miniapp_host.OWNER_TELEGRAM_ID])
                with self.assertRaisesRegex(PermissionError, "local_mode_loopback_only"):
                    miniapp_host.local_owner_user("203.0.113.10")

    def test_owner_username_alone_does_not_grant_access(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            admin_file = Path(directory) / "admin_ids.json"
            admin_file.write_text("[]", encoding="utf-8")
            with patch.object(bot, "ADMIN_IDS_FILE", admin_file):
                sender = {"id": 999, "username": "utronix"}
                self.assertFalse(bot.is_owner(sender))
                self.assertFalse(bot.register_owner({"from": sender}))


if __name__ == "__main__":
    unittest.main()
