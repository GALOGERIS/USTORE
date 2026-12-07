from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
API_KEY_FILE = ROOT / ".private" / "toncenter_api_key.txt"
API_URL = "https://toncenter.com/api/v3/transactionsByMessage"


def _api_key() -> str:
    value = os.environ.get("TONCENTER_API_KEY", "").strip()
    if value:
        return value
    try:
        return API_KEY_FILE.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def _decoded_text(message: dict[str, Any]) -> str:
    content = message.get("message_content")
    if not isinstance(content, dict):
        return ""
    decoded = content.get("decoded")
    if isinstance(decoded, str):
        return decoded
    if isinstance(decoded, dict):
        for key in ("comment", "text", "message", "payload"):
            value = decoded.get(key)
            if isinstance(value, str):
                return value
    return ""


def verify_incoming_payment(
    message_hash: str,
    destination: str,
    minimum_nano_ton: int,
    required_comment: str,
    *,
    timeout: int = 12,
) -> dict[str, Any]:
    """Verify an indexed inbound TON message without signing or moving funds.

    A positive result requires the configured destination filter, sufficient value,
    a successful non-bounced transaction, indexed finality and the unique listing
    reference in the decoded comment. Any uncertainty returns verified=False.
    """
    query = urllib.parse.urlencode(
        {
            "msg_hash": message_hash,
            "destination": destination,
            "direction": "in",
            "limit": 10,
            "sort": "desc",
        }
    )
    headers = {"Accept": "application/json", "User-Agent": "LUMTRIX-Payment-Check/1.0"}
    key = _api_key()
    if key:
        headers["X-API-Key"] = key
    request = urllib.request.Request(f"{API_URL}?{query}", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as error:
        return {"verified": False, "reason": "toncenter_unavailable", "detail": str(error)[:200]}

    transactions = payload.get("transactions") if isinstance(payload, dict) else None
    if not isinstance(transactions, list) or not transactions:
        return {"verified": False, "reason": "transaction_not_found"}
    for transaction in transactions:
        if not isinstance(transaction, dict):
            continue
        incoming = transaction.get("in_msg")
        description = transaction.get("description")
        if not isinstance(incoming, dict) or not isinstance(description, dict):
            continue
        try:
            value = int(incoming.get("value") or 0)
            finality = int(transaction.get("finality") or 0)
        except (TypeError, ValueError):
            continue
        comment = _decoded_text(incoming)
        successful = not bool(description.get("aborted")) and not bool(incoming.get("bounced"))
        if successful and finality > 0 and value >= minimum_nano_ton and required_comment in comment:
            return {
                "verified": True,
                "reason": "verified",
                "transaction_hash": str(transaction.get("hash") or ""),
                "message_hash": str(incoming.get("hash") or message_hash),
                "value": value,
                "finality": finality,
                "created_at": str(incoming.get("created_at") or ""),
            }
    return {"verified": False, "reason": "transaction_does_not_match"}
