from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bot as bot_module


class DealNotificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.events = root / "web_events"
        self.events.mkdir()
        self.admin_ids = root / "admin_ids.json"
        self.admin_ids.write_text("[3003]", encoding="utf-8")
        self.blocked_ids = root / "blocked_ids.json"
        self.blocked_ids.write_text("[]", encoding="utf-8")
        self.settings = root / "system_settings.json"
        self.settings.write_text('{"maintenance": false}', encoding="utf-8")
        self.patches = [
            patch.object(bot_module, "WEB_EVENTS_DIR", self.events),
            patch.object(bot_module, "ADMIN_IDS_FILE", self.admin_ids),
            patch.object(bot_module, "BLOCKED_IDS_FILE", self.blocked_ids),
            patch.object(bot_module, "SYSTEM_SETTINGS_FILE", self.settings),
        ]
        for item in self.patches:
            item.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(lambda: [item.stop() for item in reversed(self.patches)])

    def _event(self, payload: dict) -> None:
        (self.events / "0001.json").write_text(
            json.dumps({"user": {"id": 3003}, "event": payload}, ensure_ascii=False),
            encoding="utf-8",
        )

    def test_deal_status_notifies_buyer_seller_and_owner(self) -> None:
        self._event({
            "type": "deal_state_changed", "deal_id": "DL-TEST", "status": "delivery",
            "buyer_id": 2002, "seller_id": 1001,
        })
        sent: list[dict] = []

        def fake_api(_token: str, method: str, payload: dict | None = None, timeout: int = 40):
            if method == "sendMessage":
                sent.append(payload or {})
                return {"ok": True}
            return {"ok": True}

        with patch.object(bot_module, "api", side_effect=fake_api):
            bot_module.process_web_events("test-token")

        self.assertEqual({int(item["chat_id"]) for item in sent}, {1001, 2002, 3003})
        self.assertTrue(all("передача товара" in item["text"] for item in sent))
        self.assertEqual(list(self.events.glob("*.json")), [])

    def test_refund_update_notifies_seller_and_owner(self) -> None:
        self._event({
            "type": "refund_task_updated", "seller_id": 1001, "deal_id": "DL-TEST",
            "refund_task": {"status": "paid", "amount_minor": 1_500_000_000, "currency": "TON"},
        })
        sent: list[dict] = []

        def fake_api(_token: str, method: str, payload: dict | None = None, timeout: int = 40):
            if method == "sendMessage":
                sent.append(payload or {})
                return {"ok": True}
            return {"ok": True}

        with patch.object(bot_module, "api", side_effect=fake_api):
            bot_module.process_web_events("test-token")

        self.assertEqual({int(item["chat_id"]) for item in sent}, {1001, 3003})
        self.assertTrue(all("1.500000000 TON" in item["text"] for item in sent))


if __name__ == "__main__":
    unittest.main()
