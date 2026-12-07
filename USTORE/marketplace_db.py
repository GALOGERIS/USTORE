from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterator

from ton_verifier import verify_incoming_payment


ROOT = Path(__file__).resolve().parent
PRIVATE_DIR = ROOT / ".private"
DB_PATH = Path(os.environ.get("LUMTRIX_DB_PATH", str(PRIVATE_DIR / "lumtrix.sqlite3")))

LISTING_STATES = {
    "pending_payment",
    "pending_approval",
    "active",
    "reserved",
    "completed",
    "rejected",
    "blocked",
}
DEAL_STATES = {"awaiting_payment", "paid", "delivery", "completed", "disputed", "cancelled"}

DEFAULT_SETTINGS: dict[str, str] = {
    "bank_username": "",
    "bank_fee_currency": "TON",
    "bank_fee_minor": "0",
    "stars_per_100_byn_minor": "550",
    "collateral_ton_enabled": "1",
    "collateral_byn_enabled": "0",
    "collateral_markup_bps": "1000",
    "ton_wallet": "",
    "byn_requisites": "",
    "ton_byn_rate_micros": "10000000",
}


def now() -> int:
    return int(time.time())


@contextmanager
def connection() -> Iterator[sqlite3.Connection]:
    PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA journal_mode = WAL")
    db.execute("PRAGMA busy_timeout = 15000")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def initialize() -> None:
    with connection() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL DEFAULT '',
                first_name TEXT NOT NULL DEFAULT '',
                last_name TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('user','seller','admin')),
                blocked INTEGER NOT NULL DEFAULT 0 CHECK(blocked IN (0,1)),
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                updated_by INTEGER
            );

            CREATE TABLE IF NOT EXISTS listings (
                id TEXT PRIMARY KEY,
                seller_id INTEGER NOT NULL REFERENCES users(telegram_id),
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                category TEXT NOT NULL,
                price_minor INTEGER NOT NULL CHECK(price_minor > 0),
                price_currency TEXT NOT NULL CHECK(price_currency IN ('TON','BYN')),
                image_path TEXT,
                guarantee_type TEXT NOT NULL CHECK(guarantee_type IN ('deposit','bank')),
                collateral_currency TEXT CHECK(collateral_currency IN ('TON','BYN')),
                collateral_total_minor INTEGER NOT NULL DEFAULT 0 CHECK(collateral_total_minor >= 0),
                collateral_refund_minor INTEGER NOT NULL DEFAULT 0 CHECK(collateral_refund_minor >= 0),
                platform_fee_minor INTEGER NOT NULL DEFAULT 0 CHECK(platform_fee_minor >= 0),
                bank_fee_minor INTEGER NOT NULL DEFAULT 0 CHECK(bank_fee_minor >= 0),
                bank_fee_currency TEXT CHECK(bank_fee_currency IN ('TON','BYN')),
                payment_reference TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL CHECK(status IN ('pending_payment','pending_approval','active','reserved','completed','rejected','blocked')),
                rejection_reason TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                expires_at INTEGER,
                approved_at INTEGER,
                approved_by INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_listings_status ON listings(status, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_listings_seller ON listings(seller_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS collateral_payments (
                id TEXT PRIMARY KEY,
                listing_id TEXT NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
                payer_id INTEGER NOT NULL REFERENCES users(telegram_id),
                method TEXT NOT NULL CHECK(method IN ('TON','BYN','BANK')),
                amount_minor INTEGER NOT NULL CHECK(amount_minor >= 0),
                currency TEXT NOT NULL CHECK(currency IN ('TON','BYN')),
                transaction_hash TEXT,
                manual_reference TEXT,
                evidence_path TEXT,
                verification_status TEXT NOT NULL CHECK(verification_status IN ('submitted','verified','rejected')),
                chain_verified INTEGER NOT NULL DEFAULT 0 CHECK(chain_verified IN (0,1)),
                chain_payload TEXT,
                reviewed_by INTEGER,
                reviewed_at INTEGER,
                created_at INTEGER NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS uq_collateral_tx_hash
                ON collateral_payments(transaction_hash) WHERE transaction_hash IS NOT NULL AND transaction_hash <> '';
            CREATE UNIQUE INDEX IF NOT EXISTS uq_collateral_listing_submitted
                ON collateral_payments(listing_id) WHERE verification_status IN ('submitted','verified');

            CREATE TABLE IF NOT EXISTS deals (
                id TEXT PRIMARY KEY,
                listing_id TEXT NOT NULL UNIQUE REFERENCES listings(id),
                buyer_id INTEGER NOT NULL REFERENCES users(telegram_id),
                seller_id INTEGER NOT NULL REFERENCES users(telegram_id),
                status TEXT NOT NULL CHECK(status IN ('awaiting_payment','paid','delivery','completed','disputed','cancelled')),
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                completed_at INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_deals_buyer ON deals(buyer_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_deals_seller ON deals(seller_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS deal_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                deal_id TEXT NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
                sender_id INTEGER NOT NULL REFERENCES users(telegram_id),
                body TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_deal_messages_deal ON deal_messages(deal_id, id);

            CREATE TABLE IF NOT EXISTS refund_tasks (
                id TEXT PRIMARY KEY,
                deal_id TEXT NOT NULL UNIQUE REFERENCES deals(id),
                seller_id INTEGER NOT NULL REFERENCES users(telegram_id),
                amount_minor INTEGER NOT NULL CHECK(amount_minor >= 0),
                currency TEXT NOT NULL CHECK(currency IN ('TON','BYN')),
                status TEXT NOT NULL CHECK(status IN ('pending','processing','paid','rejected')),
                payout_transaction_hash TEXT UNIQUE,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                processed_by INTEGER
            );

            CREATE TABLE IF NOT EXISTS financial_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                listing_id TEXT,
                deal_id TEXT,
                entry_type TEXT NOT NULL,
                amount_minor INTEGER NOT NULL,
                currency TEXT NOT NULL CHECK(currency IN ('TON','BYN','XTR')),
                reference TEXT NOT NULL UNIQUE,
                metadata TEXT NOT NULL DEFAULT '{}',
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_ledger_user ON financial_ledger(user_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS admin_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                old_value TEXT,
                new_value TEXT,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS idempotency_keys (
                key TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                response_json TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            """
        )
        stamp = now()
        for key, value in DEFAULT_SETTINGS.items():
            db.execute(
                "INSERT OR IGNORE INTO settings(key,value,updated_at) VALUES(?,?,?)",
                (key, value, stamp),
            )
        payment_columns = {row["name"] for row in db.execute("PRAGMA table_info(collateral_payments)").fetchall()}
        if "chain_verified" not in payment_columns:
            db.execute("ALTER TABLE collateral_payments ADD COLUMN chain_verified INTEGER NOT NULL DEFAULT 0")


def upsert_user(user: dict[str, Any], *, role: str | None = None) -> None:
    user_id = int(user.get("id") or 0)
    if not user_id:
        raise ValueError("user_missing")
    stamp = now()
    with connection() as db:
        db.execute(
            """
            INSERT INTO users(telegram_id,username,first_name,last_name,role,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name,
                last_name=excluded.last_name,
                updated_at=excluded.updated_at
            """,
            (
                user_id,
                str(user.get("username") or "")[:64],
                str(user.get("first_name") or "")[:100],
                str(user.get("last_name") or "")[:100],
                role or "user",
                stamp,
                stamp,
            ),
        )
        if role in {"user", "seller", "admin"}:
            db.execute("UPDATE users SET role=?,updated_at=? WHERE telegram_id=?", (role, stamp, user_id))


def set_role(user_id: int, role: str) -> None:
    if role not in {"user", "seller", "admin"}:
        raise ValueError("invalid_role")
    with connection() as db:
        db.execute("UPDATE users SET role=?,updated_at=? WHERE telegram_id=?", (role, now(), user_id))


def get_settings() -> dict[str, Any]:
    with connection() as db:
        rows = db.execute("SELECT key,value FROM settings").fetchall()
    raw = {row["key"]: row["value"] for row in rows}
    return {
        "bank_username": raw.get("bank_username", ""),
        "bank_fee_currency": raw.get("bank_fee_currency", "TON"),
        "bank_fee_minor": int(raw.get("bank_fee_minor", "0")),
        "stars_per_100_byn_minor": int(raw.get("stars_per_100_byn_minor", "550")),
        "collateral_ton_enabled": raw.get("collateral_ton_enabled", "1") == "1",
        "collateral_byn_enabled": raw.get("collateral_byn_enabled", "0") == "1",
        "collateral_markup_bps": int(raw.get("collateral_markup_bps", "1000")),
        "ton_wallet": raw.get("ton_wallet", ""),
        "byn_requisites": raw.get("byn_requisites", ""),
        "ton_byn_rate_micros": int(raw.get("ton_byn_rate_micros", "10000000")),
    }


def update_settings(admin_id: int, values: dict[str, Any]) -> dict[str, Any]:
    allowed: dict[str, str] = {}
    if "bank_username" in values:
        username = str(values["bank_username"] or "").strip().lstrip("@")
        if username and not username.replace("_", "").isalnum():
            raise ValueError("invalid_bank_username")
        allowed["bank_username"] = username[:64]
    if "bank_fee_currency" in values:
        currency = str(values["bank_fee_currency"]).upper()
        if currency not in {"TON", "BYN"}:
            raise ValueError("invalid_currency")
        allowed["bank_fee_currency"] = currency
    for key in ("bank_fee_minor", "collateral_markup_bps", "ton_byn_rate_micros", "stars_per_100_byn_minor"):
        if key in values:
            number = int(values[key])
            maximum = 10000 if key == "collateral_markup_bps" else 10**18
            if number < 0 or number > maximum:
                raise ValueError(f"invalid_{key}")
            allowed[key] = str(number)
    for key in ("collateral_ton_enabled", "collateral_byn_enabled"):
        if key in values:
            allowed[key] = "1" if bool(values[key]) else "0"
    for key in ("ton_wallet", "byn_requisites"):
        if key in values:
            allowed[key] = str(values[key] or "").strip()[:500]
    if not allowed:
        raise ValueError("nothing_to_update")
    stamp = now()
    with connection() as db:
        old = get_settings()
        for key, value in allowed.items():
            db.execute(
                "INSERT INTO settings(key,value,updated_at,updated_by) VALUES(?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
                (key, value, stamp, admin_id),
            )
        db.execute(
            "INSERT INTO admin_audit_log(admin_id,action,entity_type,entity_id,old_value,new_value,created_at) VALUES(?,?,?,?,?,?,?)",
            (admin_id, "guarantee_settings_updated", "settings", "guarantee", json.dumps(old, ensure_ascii=False), json.dumps(allowed, ensure_ascii=False), stamp),
        )
    return get_settings()


def parse_amount(value: Any, currency: str) -> int:
    try:
        amount = Decimal(str(value).replace(",", "."))
    except (InvalidOperation, ValueError) as error:
        raise ValueError("invalid_amount") from error
    if not amount.is_finite() or amount <= 0:
        raise ValueError("invalid_amount")
    scale = Decimal(10**9 if currency == "TON" else 100)
    minor = int((amount * scale).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if minor <= 0 or minor > 10**18:
        raise ValueError("invalid_amount")
    return minor


def calculate_collateral(price_minor: int, price_currency: str, collateral_currency: str, settings: dict[str, Any]) -> tuple[int, int, int]:
    markup_bps = int(settings["collateral_markup_bps"])
    principal = price_minor
    if price_currency != collateral_currency:
        rate = Decimal(int(settings["ton_byn_rate_micros"])) / Decimal(10**6)
        if rate <= 0:
            raise ValueError("ton_rate_not_configured")
        if price_currency == "BYN":
            principal = int(((Decimal(price_minor) / 100) / rate * Decimal(10**9)).quantize(Decimal("1"), rounding=ROUND_CEILING))
        else:
            principal = int(((Decimal(price_minor) / Decimal(10**9)) * rate * 100).quantize(Decimal("1"), rounding=ROUND_CEILING))
    fee = (principal * markup_bps + 9999) // 10000
    return principal + fee, principal, fee


def _new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(5).upper()}"


def create_listing(seller_id: int, payload: dict[str, Any], image_path: str | None, idempotency_key: str) -> dict[str, Any]:
    title = str(payload.get("title") or "").strip()[:120]
    description = str(payload.get("description") or "").strip()[:3000]
    category = str(payload.get("category") or "").strip()[:80]
    price_currency = str(payload.get("price_currency") or "").upper()
    guarantee_type = str(payload.get("guarantee_type") or "deposit").lower()
    collateral_currency = str(payload.get("collateral_currency") or "TON").upper()
    if len(title) < 4 or len(description) < 10 or not category:
        raise ValueError("invalid_listing")
    if price_currency not in {"TON", "BYN"}:
        raise ValueError("invalid_currency")
    is_nft = "nft" in category.lower() or "нфт" in category.lower()
    if guarantee_type == "bank" and not is_nft:
        raise ValueError("bank_only_for_nft")
    if guarantee_type not in {"deposit", "bank"}:
        raise ValueError("invalid_guarantee_type")
    settings = get_settings()
    price_minor = parse_amount(payload.get("price"), price_currency)
    if guarantee_type == "deposit":
        if collateral_currency == "TON" and not settings["collateral_ton_enabled"]:
            raise ValueError("ton_disabled")
        if collateral_currency == "BYN" and not settings["collateral_byn_enabled"]:
            raise ValueError("byn_disabled")
        if collateral_currency == "TON" and not settings["ton_wallet"]:
            raise ValueError("ton_wallet_not_configured")
        if collateral_currency == "BYN" and not settings["byn_requisites"]:
            raise ValueError("byn_requisites_not_configured")
        total, refundable, fee = calculate_collateral(price_minor, price_currency, collateral_currency, settings)
        bank_fee_minor = 0
        bank_fee_currency = None
    else:
        if not settings["bank_username"]:
            raise ValueError("bank_not_configured")
        total = refundable = fee = 0
        bank_fee_minor = int(settings["bank_fee_minor"])
        bank_fee_currency = str(settings["bank_fee_currency"])
        collateral_currency = None
    listing_id = _new_id("LT")
    reference = f"USTORE-{listing_id}-{secrets.token_hex(2).upper()}"
    stamp = now()
    response = {
        "ok": True,
        "listing_id": listing_id,
        "status": "pending_payment",
        "payment_reference": reference,
        "guarantee_type": guarantee_type,
        "collateral_currency": collateral_currency,
        "collateral_total_minor": total,
        "collateral_refund_minor": refundable,
        "platform_fee_minor": fee,
        "bank_username": settings["bank_username"] if guarantee_type == "bank" else "",
        "bank_fee_minor": bank_fee_minor,
        "bank_fee_currency": bank_fee_currency,
        "ton_wallet": settings["ton_wallet"] if collateral_currency == "TON" else "",
        "byn_requisites": settings["byn_requisites"] if collateral_currency == "BYN" else "",
    }
    with connection() as db:
        cached = db.execute("SELECT response_json FROM idempotency_keys WHERE key=? AND user_id=? AND action='create_listing'", (idempotency_key, seller_id)).fetchone()
        if cached:
            return json.loads(cached["response_json"])
        user = db.execute("SELECT role,blocked FROM users WHERE telegram_id=?", (seller_id,)).fetchone()
        if not user or user["role"] not in {"seller", "admin"} or user["blocked"]:
            raise PermissionError("seller_required")
        db.execute(
            """
            INSERT INTO listings(id,seller_id,title,description,category,price_minor,price_currency,image_path,
                guarantee_type,collateral_currency,collateral_total_minor,collateral_refund_minor,platform_fee_minor,
                bank_fee_minor,bank_fee_currency,payment_reference,status,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (listing_id, seller_id, title, description, category, price_minor, price_currency, image_path,
             guarantee_type, collateral_currency, total, refundable, fee, bank_fee_minor, bank_fee_currency,
             reference, "pending_payment", stamp, stamp),
        )
        db.execute(
            "INSERT INTO idempotency_keys(key,user_id,action,response_json,created_at) VALUES(?,?,?,?,?)",
            (idempotency_key, seller_id, "create_listing", json.dumps(response, ensure_ascii=False), stamp),
        )
    return response


def submit_guarantee(seller_id: int, listing_id: str, payload: dict[str, Any], evidence_path: str | None = None) -> dict[str, Any]:
    with connection() as db:
        listing = db.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
        if not listing or int(listing["seller_id"]) != seller_id:
            raise PermissionError("listing_not_found")
        if listing["status"] != "pending_payment":
            raise ValueError("invalid_listing_state")
        if listing["guarantee_type"] == "deposit":
            method = str(listing["collateral_currency"])
            amount_minor = int(listing["collateral_total_minor"])
            currency = method
        else:
            method = "BANK"
            amount_minor = int(listing["bank_fee_minor"])
            currency = str(listing["bank_fee_currency"])
        transaction_hash = str(payload.get("transaction_hash") or "").strip()[:160]
        manual_reference = str(payload.get("manual_reference") or "").strip()[:300]
        if method == "TON" and (len(transaction_hash) < 32 or not all(c.isalnum() or c in "_-=/+" for c in transaction_hash)):
            raise ValueError("transaction_hash_required")
        if method in {"BYN", "BANK"} and len(manual_reference) < 4:
            raise ValueError("manual_reference_required")
        chain_result: dict[str, Any] = {"verified": False, "reason": "manual_review"}
        if method == "TON":
            settings = get_settings()
            chain_result = verify_incoming_payment(
                transaction_hash,
                str(settings["ton_wallet"]),
                amount_minor,
                str(listing["payment_reference"]),
            )
        payment_id = _new_id("CP")
        stamp = now()
        try:
            db.execute(
                """
                INSERT INTO collateral_payments(id,listing_id,payer_id,method,amount_minor,currency,transaction_hash,
                    manual_reference,evidence_path,verification_status,chain_verified,chain_payload,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,'submitted',?,?,?)
                """,
                (payment_id, listing_id, seller_id, method, amount_minor, currency, transaction_hash or None,
                 manual_reference or None, evidence_path, 1 if chain_result.get("verified") else 0,
                 json.dumps(chain_result, ensure_ascii=False), stamp),
            )
        except sqlite3.IntegrityError as error:
            raise ValueError("payment_already_submitted_or_hash_reused") from error
        db.execute("UPDATE listings SET status='pending_approval',updated_at=? WHERE id=? AND status='pending_payment'", (stamp, listing_id))
    return {
        "ok": True,
        "listing_id": listing_id,
        "payment_id": payment_id,
        "status": "pending_approval",
        "chain_verified": bool(chain_result.get("verified")),
        "chain_verification_reason": str(chain_result.get("reason") or ""),
    }


def moderate_listing(admin_id: int, listing_id: str, approve: bool, reason: str = "") -> dict[str, Any]:
    stamp = now()
    with connection() as db:
        listing = db.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
        if not listing:
            raise ValueError("listing_not_found")
        if listing["status"] != "pending_approval":
            raise ValueError("invalid_listing_state")
        payment = db.execute(
            "SELECT * FROM collateral_payments WHERE listing_id=? AND verification_status='submitted' ORDER BY created_at DESC LIMIT 1",
            (listing_id,),
        ).fetchone()
        if not payment:
            raise ValueError("payment_submission_missing")
        new_status = "active" if approve else "rejected"
        verification = "verified" if approve else "rejected"
        db.execute(
            "UPDATE collateral_payments SET verification_status=?,reviewed_by=?,reviewed_at=? WHERE id=? AND verification_status='submitted'",
            (verification, admin_id, stamp, payment["id"]),
        )
        db.execute(
            "UPDATE listings SET status=?,rejection_reason=?,approved_at=?,approved_by=?,updated_at=?,expires_at=? WHERE id=? AND status='pending_approval'",
            (new_status, "" if approve else reason[:500], stamp if approve else None, admin_id, stamp, stamp + 86400 if approve else None, listing_id),
        )
        if approve:
            if listing["guarantee_type"] == "deposit":
                db.execute(
                    "INSERT INTO financial_ledger(user_id,listing_id,entry_type,amount_minor,currency,reference,metadata,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (listing["seller_id"], listing_id, "collateral_received", listing["collateral_refund_minor"], listing["collateral_currency"], f"{payment['id']}:principal", "{}", stamp),
                )
                if int(listing["platform_fee_minor"]):
                    db.execute(
                        "INSERT INTO financial_ledger(user_id,listing_id,entry_type,amount_minor,currency,reference,metadata,created_at) VALUES(?,?,?,?,?,?,?,?)",
                        (listing["seller_id"], listing_id, "platform_fee_accrued", listing["platform_fee_minor"], listing["collateral_currency"], f"{payment['id']}:fee", "{}", stamp),
                    )
            elif int(listing["bank_fee_minor"]):
                db.execute(
                    "INSERT INTO financial_ledger(user_id,listing_id,entry_type,amount_minor,currency,reference,metadata,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (listing["seller_id"], listing_id, "bank_fee_accrued", listing["bank_fee_minor"], listing["bank_fee_currency"], f"{payment['id']}:bankfee", "{}", stamp),
                )
        db.execute(
            "INSERT INTO admin_audit_log(admin_id,action,entity_type,entity_id,old_value,new_value,created_at) VALUES(?,?,?,?,?,?,?)",
            (admin_id, "listing_approved" if approve else "listing_rejected", "listing", listing_id, "pending_approval", new_status, stamp),
        )
    return {"ok": True, "listing_id": listing_id, "status": new_status}


def create_deal(buyer_id: int, listing_id: str) -> dict[str, Any]:
    stamp = now()
    deal_id = _new_id("DL")
    with connection() as db:
        listing = db.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
        if not listing or listing["status"] != "active":
            raise ValueError("listing_not_available")
        if int(listing["seller_id"]) == buyer_id:
            raise ValueError("cannot_buy_own_listing")
        updated = db.execute("UPDATE listings SET status='reserved',updated_at=? WHERE id=? AND status='active'", (stamp, listing_id))
        if updated.rowcount != 1:
            raise ValueError("listing_not_available")
        db.execute(
            "INSERT INTO deals(id,listing_id,buyer_id,seller_id,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (deal_id, listing_id, buyer_id, listing["seller_id"], "awaiting_payment", stamp, stamp),
        )
    return {"ok": True, "deal_id": deal_id, "status": "awaiting_payment", "seller_id": int(listing["seller_id"]), "listing_title": str(listing["title"])}


def list_deal_messages(user_id: int, deal_id: str) -> dict[str, Any]:
    with connection() as db:
        deal = db.execute("SELECT id,buyer_id,seller_id FROM deals WHERE id=?", (deal_id,)).fetchone()
        if not deal or user_id not in {int(deal["buyer_id"]), int(deal["seller_id"])}:
            raise PermissionError("deal_not_found")
        rows = db.execute(
            "SELECT m.id,m.sender_id,m.body,m.created_at,u.username,u.first_name FROM deal_messages m JOIN users u ON u.telegram_id=m.sender_id WHERE m.deal_id=? ORDER BY m.id ASC LIMIT 500",
            (deal_id,),
        ).fetchall()
    return {"ok": True, "deal_id": deal_id, "messages": [dict(row) for row in rows]}


def send_deal_message(user_id: int, deal_id: str, body: str) -> dict[str, Any]:
    text = str(body or "").strip()
    if not text:
        raise ValueError("message_empty")
    if len(text) > 2000:
        raise ValueError("message_too_long")
    stamp = now()
    with connection() as db:
        deal = db.execute("SELECT id,buyer_id,seller_id,status FROM deals WHERE id=?", (deal_id,)).fetchone()
        if not deal or user_id not in {int(deal["buyer_id"]), int(deal["seller_id"])}:
            raise PermissionError("deal_not_found")
        if deal["status"] in {"completed", "cancelled"}:
            raise ValueError("deal_chat_closed")
        cur = db.execute(
            "INSERT INTO deal_messages(deal_id,sender_id,body,created_at) VALUES(?,?,?,?)",
            (deal_id, user_id, text, stamp),
        )
        row = db.execute(
            "SELECT m.id,m.sender_id,m.body,m.created_at,u.username,u.first_name FROM deal_messages m JOIN users u ON u.telegram_id=m.sender_id WHERE m.id=?",
            (cur.lastrowid,),
        ).fetchone()
    recipient_id = int(deal["seller_id"] if int(deal["buyer_id"]) == user_id else deal["buyer_id"])
    return {"ok": True, "message": dict(row), "recipient_id": recipient_id}


def confirm_receipt(buyer_id: int, deal_id: str) -> dict[str, Any]:
    stamp = now()
    with connection() as db:
        deal = db.execute("SELECT d.*,l.collateral_refund_minor,l.collateral_currency FROM deals d JOIN listings l ON l.id=d.listing_id WHERE d.id=?", (deal_id,)).fetchone()
        if not deal or int(deal["buyer_id"]) != buyer_id:
            raise PermissionError("deal_not_found")
        if deal["status"] not in {"paid", "delivery"}:
            raise ValueError("deal_not_ready_for_completion")
        db.execute("UPDATE deals SET status='completed',completed_at=?,updated_at=? WHERE id=?", (stamp, stamp, deal_id))
        db.execute("UPDATE listings SET status='completed',updated_at=? WHERE id=?", (stamp, deal["listing_id"]))
        refund_minor = int(deal["collateral_refund_minor"] or 0)
        if refund_minor:
            task_id = _new_id("RF")
            db.execute(
                "INSERT INTO refund_tasks(id,deal_id,seller_id,amount_minor,currency,status,created_at,updated_at) VALUES(?,?,?,?,?,'pending',?,?)",
                (task_id, deal_id, deal["seller_id"], refund_minor, deal["collateral_currency"], stamp, stamp),
            )
        else:
            task_id = ""
    return {"ok": True, "deal_id": deal_id, "status": "completed", "refund_task_id": task_id, "buyer_id": int(deal["buyer_id"]), "seller_id": int(deal["seller_id"])}


def admin_set_deal_state(admin_id: int, deal_id: str, target: str) -> dict[str, Any]:
    transitions = {
        "awaiting_payment": {"paid", "cancelled"},
        "paid": {"delivery", "disputed"},
        "delivery": {"disputed"},
        "disputed": {"delivery"},
    }
    if target not in DEAL_STATES:
        raise ValueError("invalid_deal_state")
    stamp = now()
    with connection() as db:
        deal = db.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()
        if not deal:
            raise ValueError("deal_not_found")
        current = str(deal["status"])
        if target not in transitions.get(current, set()):
            raise ValueError("invalid_deal_transition")
        db.execute("UPDATE deals SET status=?,updated_at=? WHERE id=? AND status=?", (target, stamp, deal_id, current))
        if target == "cancelled":
            db.execute("UPDATE listings SET status='active',updated_at=? WHERE id=? AND status='reserved'", (stamp, deal["listing_id"]))
        db.execute(
            "INSERT INTO admin_audit_log(admin_id,action,entity_type,entity_id,old_value,new_value,created_at) VALUES(?,?,?,?,?,?,?)",
            (admin_id, "deal_state_changed", "deal", deal_id, current, target, stamp),
        )
    return {"ok": True, "deal_id": deal_id, "status": target, "old_status": current, "buyer_id": int(deal["buyer_id"]), "seller_id": int(deal["seller_id"])}


def update_refund_task(admin_id: int, task_id: str, target: str, payout_reference: str = "") -> dict[str, Any]:
    if target not in {"processing", "paid", "rejected"}:
        raise ValueError("invalid_refund_state")
    reference = str(payout_reference or "").strip()[:160]
    if target == "paid" and len(reference) < 4:
        raise ValueError("refund_reference_required")
    stamp = now()
    with connection() as db:
        task = db.execute("SELECT * FROM refund_tasks WHERE id=?", (task_id,)).fetchone()
        if not task:
            raise ValueError("refund_task_not_found")
        current = str(task["status"])
        transitions = {
            "pending": {"processing", "paid", "rejected"},
            "processing": {"paid", "rejected"},
        }
        if target not in transitions.get(current, set()):
            raise ValueError("invalid_refund_transition")
        db.execute(
            "UPDATE refund_tasks SET status=?,payout_transaction_hash=?,updated_at=?,processed_by=? WHERE id=? AND status=?",
            (target, reference if target == "paid" else None, stamp, admin_id, task_id, current),
        )
        if target == "paid":
            db.execute(
                "INSERT INTO financial_ledger(user_id,deal_id,entry_type,amount_minor,currency,reference,metadata,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    int(task["seller_id"]),
                    str(task["deal_id"]),
                    "collateral_refunded",
                    int(task["amount_minor"]),
                    str(task["currency"]),
                    f"{task_id}:refund",
                    json.dumps({"payout_reference": reference}, ensure_ascii=False),
                    stamp,
                ),
            )
        db.execute(
            "INSERT INTO admin_audit_log(admin_id,action,entity_type,entity_id,old_value,new_value,created_at) VALUES(?,?,?,?,?,?,?)",
            (admin_id, "refund_task_updated", "refund_task", task_id, current, target, stamp),
        )
        updated = db.execute("SELECT * FROM refund_tasks WHERE id=?", (task_id,)).fetchone()
    return {"ok": True, "refund_task": dict(updated), "old_status": current, "seller_id": int(task["seller_id"]), "deal_id": str(task["deal_id"])}


def list_payload(user_id: int, is_admin: bool) -> dict[str, Any]:
    with connection() as db:
        active = db.execute(
            """SELECT l.*,u.username AS seller_username FROM listings l JOIN users u ON u.telegram_id=l.seller_id
               WHERE l.status='active' AND (l.expires_at IS NULL OR l.expires_at>?) ORDER BY l.approved_at DESC LIMIT 200""",
            (now(),),
        ).fetchall()
        mine = db.execute("SELECT * FROM listings WHERE seller_id=? ORDER BY created_at DESC LIMIT 200", (user_id,)).fetchall()
        purchases = db.execute("SELECT d.*,l.title AS listing_title,l.price_minor,l.price_currency FROM deals d JOIN listings l ON l.id=d.listing_id WHERE d.buyer_id=? ORDER BY d.created_at DESC LIMIT 200", (user_id,)).fetchall()
        sales = db.execute("SELECT d.*,l.title AS listing_title,l.price_minor,l.price_currency FROM deals d JOIN listings l ON l.id=d.listing_id WHERE d.seller_id=? ORDER BY d.created_at DESC LIMIT 200", (user_id,)).fetchall()
        ledger = db.execute("SELECT * FROM financial_ledger WHERE user_id=? ORDER BY created_at DESC LIMIT 200", (user_id,)).fetchall()
        pending = []
        admin_deals = []
        refunds = []
        audit = []
        admin_stats = {}
        if is_admin:
            pending = db.execute(
                """SELECT l.*,u.username AS seller_username,p.id AS payment_id,p.method,p.transaction_hash,p.manual_reference,p.evidence_path,p.chain_verified,p.chain_payload
                   FROM listings l JOIN users u ON u.telegram_id=l.seller_id
                   LEFT JOIN collateral_payments p ON p.listing_id=l.id AND p.verification_status='submitted'
                   WHERE l.status='pending_approval' ORDER BY l.created_at"""
            ).fetchall()
            refunds = db.execute("SELECT * FROM refund_tasks WHERE status IN ('pending','processing') ORDER BY created_at").fetchall()
            audit = db.execute("SELECT * FROM admin_audit_log ORDER BY created_at DESC LIMIT 200").fetchall()
            admin_deals = db.execute(
                "SELECT d.*,l.title AS listing_title FROM deals d JOIN listings l ON l.id=d.listing_id WHERE d.status NOT IN ('completed','cancelled') ORDER BY d.created_at DESC LIMIT 200"
            ).fetchall()
            admin_stats = {
                "active_deals": int(db.execute("SELECT COUNT(*) FROM deals WHERE status NOT IN ('completed','cancelled')").fetchone()[0]),
                "pending_listings": int(db.execute("SELECT COUNT(*) FROM listings WHERE status='pending_approval'").fetchone()[0]),
                "open_disputes": int(db.execute("SELECT COUNT(*) FROM deals WHERE status='disputed'").fetchone()[0]),
                "pending_refunds": int(db.execute("SELECT COUNT(*) FROM refund_tasks WHERE status IN ('pending','processing')").fetchone()[0]),
                "completed_deals": int(db.execute("SELECT COUNT(*) FROM deals WHERE status='completed'").fetchone()[0]),
            }
    return {
        "listings": [dict(row) for row in active],
        "my_listings": [dict(row) for row in mine],
        "purchases": [dict(row) for row in purchases],
        "sales": [dict(row) for row in sales],
        "financial_history": [dict(row) for row in ledger],
        "moderation_queue": [dict(row) for row in pending],
        "refund_tasks": [dict(row) for row in refunds],
        "admin_audit": [dict(row) for row in audit],
        "admin_deals": [dict(row) for row in admin_deals],
        "admin_stats": admin_stats,
    }


def get_listing(listing_id: str) -> dict[str, Any] | None:
    with connection() as db:
        row = db.execute(
            """SELECT l.*,u.username AS seller_username,u.telegram_id AS seller_telegram_id,
                      p.id AS payment_id,p.method,p.transaction_hash,p.manual_reference,p.evidence_path,p.verification_status,p.chain_verified,p.chain_payload
               FROM listings l JOIN users u ON u.telegram_id=l.seller_id
               LEFT JOIN collateral_payments p ON p.listing_id=l.id
               WHERE l.id=? ORDER BY p.created_at DESC LIMIT 1""",
            (listing_id,),
        ).fetchone()
    return dict(row) if row else None


initialize()
