from __future__ import annotations

import os
import tempfile
import unittest
import uuid


_temporary = tempfile.TemporaryDirectory()
os.environ["LUMTRIX_DB_PATH"] = os.path.join(_temporary.name, "test.sqlite3")

import marketplace_db as db  # noqa: E402


class MarketplaceDatabaseTests(unittest.TestCase):
    seller_id = 1001
    buyer_id = 2002
    admin_id = 3003

    @classmethod
    def setUpClass(cls) -> None:
        db.verify_incoming_payment = lambda *args, **kwargs: {"verified": False, "reason": "test_manual_review"}
        db.upsert_user({"id": cls.seller_id, "username": "seller"}, role="seller")
        db.upsert_user({"id": cls.buyer_id, "username": "buyer"}, role="user")
        db.upsert_user({"id": cls.admin_id, "username": "admin"}, role="admin")
        db.update_settings(
            cls.admin_id,
            {
                "ton_wallet": "UQ_TEST_WALLET_FOR_UNIT_TESTS_ONLY",
                "collateral_markup_bps": 1000,
                "collateral_byn_enabled": True,
                "byn_requisites": "TEST BYN REQUISITES",
                "ton_byn_rate_micros": 10_000_000,
                "bank_username": "LumtrixBank",
                "bank_fee_currency": "TON",
                "bank_fee_minor": 100_000_000,
            },
        )

    def test_collateral_formula_and_full_state_flow(self) -> None:
        listing = db.create_listing(
            self.seller_id,
            {
                "title": "Telegram Premium 3 месяца",
                "description": "Передача официальным подарком после оплаты",
                "category": "Premium",
                "price": "30",
                "price_currency": "BYN",
                "guarantee_type": "deposit",
                "collateral_currency": "BYN",
            },
            "/media/test.jpg",
            str(uuid.uuid4()),
        )
        self.assertEqual(listing["collateral_total_minor"], 3300)
        self.assertEqual(listing["collateral_refund_minor"], 3000)
        self.assertEqual(listing["platform_fee_minor"], 300)

        submitted = db.submit_guarantee(
            self.seller_id,
            listing["listing_id"],
            {"manual_reference": "TEST-BYN-TRANSFER-001"},
        )
        self.assertEqual(submitted["status"], "pending_approval")

        approved = db.moderate_listing(self.admin_id, listing["listing_id"], True)
        self.assertEqual(approved["status"], "active")

        deal = db.create_deal(self.buyer_id, listing["listing_id"])
        self.assertEqual(deal["seller_id"], self.seller_id)
        paid = db.admin_set_deal_state(self.admin_id, deal["deal_id"], "paid")
        self.assertEqual(paid["buyer_id"], self.buyer_id)
        self.assertEqual(paid["seller_id"], self.seller_id)
        self.assertEqual(paid["old_status"], "awaiting_payment")
        db.admin_set_deal_state(self.admin_id, deal["deal_id"], "delivery")
        completed = db.confirm_receipt(self.buyer_id, deal["deal_id"])
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["buyer_id"], self.buyer_id)
        self.assertEqual(completed["seller_id"], self.seller_id)
        self.assertTrue(completed["refund_task_id"].startswith("RF-"))
        with self.assertRaisesRegex(ValueError, "refund_reference_required"):
            db.update_refund_task(self.admin_id, completed["refund_task_id"], "paid", "")
        db.update_refund_task(self.admin_id, completed["refund_task_id"], "processing")
        updated = db.update_refund_task(self.admin_id, completed["refund_task_id"], "paid", "TEST-REFUND-001")
        self.assertEqual(updated["refund_task"]["status"], "paid")
        self.assertEqual(updated["seller_id"], self.seller_id)
        self.assertEqual(updated["deal_id"], deal["deal_id"])
        self.assertEqual(updated["old_status"], "processing")
        self.assertEqual(updated["refund_task"]["payout_transaction_hash"], "TEST-REFUND-001")
        with db.connection() as conn:
            refund_entry = conn.execute(
                "SELECT entry_type,amount_minor FROM financial_ledger WHERE reference=?",
                (f"{completed['refund_task_id']}:refund",),
            ).fetchone()
        self.assertEqual(refund_entry["entry_type"], "collateral_refunded")
        self.assertEqual(refund_entry["amount_minor"], 3000)

    def test_deal_chat_is_persisted_and_private_to_participants(self) -> None:
        listing = db.create_listing(
            self.seller_id,
            {
                "title": "Тестовый товар для чата",
                "description": "Описание товара для проверки чата сделки",
                "category": "Premium",
                "price": "5",
                "price_currency": "BYN",
                "guarantee_type": "deposit",
                "collateral_currency": "BYN",
            },
            None,
            str(uuid.uuid4()),
        )
        db.submit_guarantee(self.seller_id, listing["listing_id"], {"manual_reference": "CHAT-TEST-" + uuid.uuid4().hex})
        db.moderate_listing(self.admin_id, listing["listing_id"], True)
        deal = db.create_deal(self.buyer_id, listing["listing_id"])
        sent = db.send_deal_message(self.buyer_id, deal["deal_id"], "Здравствуйте, товар ещё доступен?")
        self.assertEqual(sent["recipient_id"], self.seller_id)
        history = db.list_deal_messages(self.seller_id, deal["deal_id"])
        self.assertEqual(len(history["messages"]), 1)
        self.assertEqual(history["messages"][0]["body"], "Здравствуйте, товар ещё доступен?")
        with self.assertRaises(PermissionError):
            db.list_deal_messages(self.admin_id, deal["deal_id"])

    def test_transaction_hash_cannot_be_reused(self) -> None:
        transaction_hash = "A" * 64
        first = self._ton_listing("NFT One")
        db.submit_guarantee(self.seller_id, first["listing_id"], {"transaction_hash": transaction_hash})
        second = self._ton_listing("NFT Two")
        with self.assertRaisesRegex(ValueError, "hash_reused"):
            db.submit_guarantee(self.seller_id, second["listing_id"], {"transaction_hash": transaction_hash})

    def test_bank_is_only_available_for_nft(self) -> None:
        with self.assertRaisesRegex(ValueError, "bank_only_for_nft"):
            db.create_listing(
                self.seller_id,
                {
                    "title": "Обычная услуга",
                    "description": "Описание обычной услуги для проверки",
                    "category": "Услуги",
                    "price": "1",
                    "price_currency": "TON",
                    "guarantee_type": "bank",
                },
                None,
                str(uuid.uuid4()),
            )


    def test_paid_deal_cannot_be_cancelled_without_refund_flow(self) -> None:
        listing = db.create_listing(
            self.seller_id,
            {
                "title": "Товар для проверки отмены",
                "description": "Проверка безопасного запрета отмены оплаченной сделки",
                "category": "Premium",
                "price": "7",
                "price_currency": "BYN",
                "guarantee_type": "deposit",
                "collateral_currency": "BYN",
            },
            None,
            str(uuid.uuid4()),
        )
        db.submit_guarantee(self.seller_id, listing["listing_id"], {"manual_reference": "CANCEL-TEST-" + uuid.uuid4().hex})
        db.moderate_listing(self.admin_id, listing["listing_id"], True)
        deal = db.create_deal(self.buyer_id, listing["listing_id"])
        db.admin_set_deal_state(self.admin_id, deal["deal_id"], "paid")
        with self.assertRaisesRegex(ValueError, "invalid_deal_transition"):
            db.admin_set_deal_state(self.admin_id, deal["deal_id"], "cancelled")
        with db.connection() as conn:
            state = conn.execute("SELECT status FROM deals WHERE id=?", (deal["deal_id"],)).fetchone()["status"]
            listing_state = conn.execute("SELECT status FROM listings WHERE id=?", (listing["listing_id"],)).fetchone()["status"]
        self.assertEqual(state, "paid")
        self.assertEqual(listing_state, "reserved")

    def test_stars_rate_is_saved_in_server_settings(self) -> None:
        updated = db.update_settings(self.admin_id, {"stars_per_100_byn_minor": 725})
        self.assertEqual(updated["stars_per_100_byn_minor"], 725)
        self.assertEqual(db.get_settings()["stars_per_100_byn_minor"], 725)

    def _ton_listing(self, title: str) -> dict:
        return db.create_listing(
            self.seller_id,
            {
                "title": title,
                "description": "Уникальный улучшенный подарок Telegram",
                "category": "NFT",
                "price": "1",
                "price_currency": "TON",
                "guarantee_type": "deposit",
                "collateral_currency": "TON",
            },
            None,
            str(uuid.uuid4()),
        )


if __name__ == "__main__":
    unittest.main()
