from __future__ import annotations

import http.server
import base64
import binascii
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from pathlib import Path

from marketplace_db import (
    admin_set_deal_state,
    create_deal,
    create_listing,
    confirm_receipt,
    get_settings as get_guarantee_settings,
    list_payload,
    list_deal_messages,
    send_deal_message,
    moderate_listing,
    set_role as db_set_role,
    submit_guarantee,
    update_settings as update_guarantee_settings,
    update_refund_task,
    upsert_user as db_upsert_user,
)


ROOT = Path(__file__).resolve().parent
PRIVATE_DIR = ROOT / ".private"
URL_FILE = PRIVATE_DIR / "miniapp_url.json"
HOST_PID_FILE = PRIVATE_DIR / "miniapp_pid.txt"
TOKEN_FILE = PRIVATE_DIR / "bot_token.txt"
ADMIN_IDS_FILE = PRIVATE_DIR / "admin_ids.json"
SELLER_IDS_FILE = PRIVATE_DIR / "seller_ids.json"
APPLICATIONS_FILE = PRIVATE_DIR / "seller_applications.json"
ORDERS_FILE = PRIVATE_DIR / "orders.json"
BLOCKED_IDS_FILE = PRIVATE_DIR / "blocked_ids.json"
SYSTEM_SETTINGS_FILE = PRIVATE_DIR / "system_settings.json"
USERS_DIR = PRIVATE_DIR / "users"
WEB_EVENTS_DIR = PRIVATE_DIR / "web_events"
UPLOADS_DIR = PRIVATE_DIR / "uploads"
CLOUDFLARED = Path(shutil.which("cloudflared") or str(ROOT / "tools" / "cloudflared.exe"))
TUNNEL_KEY = PRIVATE_DIR / "tunnel_ed25519"
PORT = 5174
OWNER_TELEGRAM_ID = 1634037980
DATA_LOCK = threading.Lock()


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, _format: str, *args) -> None:
        return

    def copyfile(self, source, outputfile) -> None:
        try:
            super().copyfile(source, outputfile)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def end_headers(self) -> None:
        if self.path.lower().split("?", 1)[0].endswith((".png", ".jpg", ".jpeg", ".webp", ".svg", ".mp4")):
            self.send_header("Cache-Control", "public, max-age=604800, immutable")
        else:
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def send_json(self, status: int, value: dict) -> None:
        payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        route = urllib.parse.urlsplit(self.path).path
        if route.startswith("/media/"):
            filename = route.removeprefix("/media/")
            if not re.fullmatch(r"[a-f0-9]{32}\.(?:png|jpg)", filename):
                self.send_error(404)
                return
            target = UPLOADS_DIR / filename
            if not target.is_file():
                self.send_error(404)
                return
            payload = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/png" if filename.endswith(".png") else "image/jpeg")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(payload)
            return
        if route == "/api/status":
            settings = read_json_file(
                SYSTEM_SETTINGS_FILE,
                {"maintenance": False, "maintenance_reason": "Техническое обслуживание"},
            )
            self.send_json(
                200,
                {
                    "ok": True,
                    "local_mode": True,
                    "maintenance": bool(settings.get("maintenance")),
                    "maintenance_reason": str(settings.get("maintenance_reason") or "Техническое обслуживание")[:300],
                },
            )
            return
        super().do_GET()

    def do_POST(self) -> None:
        route = urllib.parse.urlsplit(self.path).path
        if route not in {
            "/api/session",
            "/api/events",
            "/api/admin/settings",
            "/api/admin/block",
            "/api/listings/create",
            "/api/listings/submit-guarantee",
            "/api/admin/guarantee-settings",
            "/api/admin/moderate-listing",
            "/api/admin/deal-state",
            "/api/admin/refund-task",
            "/api/deals/start",
            "/api/deals/confirm-receipt",
            "/api/deals/messages",
            "/api/deals/send-message",
        }:
            self.send_json(404, {"ok": False, "error": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 6 * 1024 * 1024:
            self.send_json(400, {"ok": False, "error": "bad_size"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            init_data = str(body.get("init_data") or "")
            if init_data:
                user = validate_telegram_user(init_data)
            elif body.get("local_mode") is True:
                user = local_owner_user(self.client_address[0])
            else:
                raise PermissionError("telegram_required")
        except PermissionError as error:
            self.send_json(401, {"ok": False, "error": str(error)})
            return
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            self.send_json(400, {"ok": False, "error": "bad_request"})
            return

        user_id = int(user.get("id") or 0)
        record_user(user)
        admin_ids = {int(value) for value in read_json_file(ADMIN_IDS_FILE, [])}
        blocked_ids = {int(value) for value in read_json_file(BLOCKED_IDS_FILE, [])}
        settings = read_json_file(
            SYSTEM_SETTINGS_FILE,
            {"maintenance": False, "maintenance_reason": "Техническое обслуживание"},
        )
        is_admin = user_id in admin_ids
        is_blocked = user_id in blocked_ids and not is_admin
        seller_ids = {int(value) for value in read_json_file(SELLER_IDS_FILE, [])}
        db_upsert_user(user, role="admin" if is_admin else "seller" if user_id in seller_ids else None)
        if route == "/api/session":
            if is_blocked:
                self.send_json(200, {"ok": True, "is_admin": False, "is_seller": False, "blocked": True, "maintenance": False})
                return
            if bool(settings.get("maintenance")) and not is_admin:
                self.send_json(
                    200,
                    {
                        "ok": True,
                        "is_admin": False,
                        "is_seller": False,
                        "blocked": False,
                        "maintenance": True,
                        "maintenance_reason": str(settings.get("maintenance_reason") or "Техническое обслуживание")[:300],
                    },
                )
                return
            applications = read_json_file(APPLICATIONS_FILE, [])
            users = read_user_records() if is_admin else []
            application = next(
                (item for item in reversed(applications) if int(item.get("user_id") or 0) == user_id),
                None,
            )
            marketplace = list_payload(user_id, is_admin)
            self.send_json(
                200,
                {
                    "ok": True,
                    "local_mode": bool(user.get("local_mode")),
                    "is_admin": is_admin,
                    "is_seller": user_id in seller_ids and not is_blocked,
                    "blocked": is_blocked,
                    "maintenance": bool(settings.get("maintenance")) and not is_admin,
                    "maintenance_enabled": bool(settings.get("maintenance")) if is_admin else False,
                    "maintenance_reason": str(settings.get("maintenance_reason") or "Техническое обслуживание")[:300],
                    "blocked_ids": sorted(blocked_ids) if is_admin else [],
                    "users": sorted(users, key=lambda item: int(item.get("last_seen") or 0), reverse=True)[:500] if is_admin else [],
                    "application_status": application.get("status") if application else "none",
                    "legacy_orders": [
                        item for item in read_json_file(ORDERS_FILE, [])
                        if int(item.get("buyer_id") or 0) == user_id
                    ][-100:],
                    "admin_orders": read_json_file(ORDERS_FILE, [])[-100:] if is_admin else [],
                    "guarantee_settings": get_guarantee_settings(),
                    **marketplace,
                },
            )
            return

        event = body.get("event") if isinstance(body.get("event"), dict) else {}
        if route == "/api/admin/settings":
            if not is_admin:
                self.send_json(403, {"ok": False, "error": "admin_required"})
                return
            enabled = bool(event.get("maintenance"))
            reason = str(event.get("reason") or "Техническое обслуживание").strip()[:300]
            if not reason:
                reason = "Техническое обслуживание"
            write_json_file(
                SYSTEM_SETTINGS_FILE,
                {"maintenance": enabled, "maintenance_reason": reason, "updated_at": int(time.time()), "updated_by": user_id},
            )
            self.send_json(200, {"ok": True, "maintenance": enabled, "maintenance_reason": reason})
            return
        if route == "/api/admin/block":
            if not is_admin:
                self.send_json(403, {"ok": False, "error": "admin_required"})
                return
            try:
                target_id = int(event.get("user_id") or 0)
            except (TypeError, ValueError):
                target_id = 0
            if not target_id or target_id in admin_ids:
                self.send_json(400, {"ok": False, "error": "invalid_user"})
                return
            if event.get("blocked", True):
                blocked_ids.add(target_id)
            else:
                blocked_ids.discard(target_id)
            write_json_file(BLOCKED_IDS_FILE, sorted(blocked_ids))
            self.send_json(200, {"ok": True, "blocked_ids": sorted(blocked_ids)})
            return
        if route == "/api/admin/guarantee-settings":
            if not is_admin:
                self.send_json(403, {"ok": False, "error": "admin_required"})
                return
            try:
                result = update_guarantee_settings(user_id, event)
            except (TypeError, ValueError) as error:
                self.send_json(400, {"ok": False, "error": str(error)})
                return
            self.send_json(200, {"ok": True, "guarantee_settings": result})
            return
        if route == "/api/admin/moderate-listing":
            if not is_admin:
                self.send_json(403, {"ok": False, "error": "admin_required"})
                return
            try:
                result = moderate_listing(
                    user_id,
                    str(event.get("listing_id") or ""),
                    bool(event.get("approve")),
                    str(event.get("reason") or ""),
                )
            except (PermissionError, TypeError, ValueError) as error:
                self.send_json(400, {"ok": False, "error": str(error)})
                return
            queue_web_event(user, {"type": "listing_moderated", **result})
            self.send_json(200, result)
            return
        if route == "/api/admin/deal-state":
            if not is_admin:
                self.send_json(403, {"ok": False, "error": "admin_required"})
                return
            try:
                result = admin_set_deal_state(
                    user_id,
                    str(event.get("deal_id") or ""),
                    str(event.get("status") or ""),
                )
            except (TypeError, ValueError) as error:
                self.send_json(400, {"ok": False, "error": str(error)})
                return
            queue_web_event(user, {"type": "deal_state_changed", **result})
            self.send_json(200, result)
            return
        if route == "/api/admin/refund-task":
            if not is_admin:
                self.send_json(403, {"ok": False, "error": "admin_required"})
                return
            try:
                result = update_refund_task(
                    user_id,
                    str(event.get("refund_task_id") or ""),
                    str(event.get("status") or ""),
                    str(event.get("payout_reference") or ""),
                )
            except (TypeError, ValueError) as error:
                self.send_json(400, {"ok": False, "error": str(error)})
                return
            queue_web_event(user, {"type": "refund_task_updated", **result})
            self.send_json(200, result)
            return
        if is_blocked:
            self.send_json(403, {"ok": False, "error": "blocked"})
            return
        if bool(settings.get("maintenance")) and not is_admin:
            self.send_json(503, {"ok": False, "error": "maintenance"})
            return
        if route == "/api/listings/create":
            try:
                image_path = save_data_image(str(event.get("image_data") or ""), "listing")
                result = create_listing(
                    user_id,
                    event,
                    image_path,
                    str(event.get("idempotency_key") or secrets.token_hex(16))[:100],
                )
            except PermissionError as error:
                self.send_json(403, {"ok": False, "error": str(error)})
                return
            except (TypeError, ValueError) as error:
                self.send_json(400, {"ok": False, "error": str(error)})
                return
            self.send_json(201, result)
            return
        if route == "/api/listings/submit-guarantee":
            try:
                evidence_path = save_data_image(str(event.get("evidence_data") or ""), "evidence", required=False)
                result = submit_guarantee(
                    user_id,
                    str(event.get("listing_id") or ""),
                    event,
                    evidence_path,
                )
            except PermissionError as error:
                self.send_json(403, {"ok": False, "error": str(error)})
                return
            except (TypeError, ValueError) as error:
                self.send_json(400, {"ok": False, "error": str(error)})
                return
            queue_web_event(user, {"type": "guarantee_submitted", **result})
            self.send_json(202, result)
            return
        if route == "/api/deals/start":
            try:
                result = create_deal(user_id, str(event.get("listing_id") or ""))
            except (PermissionError, TypeError, ValueError) as error:
                self.send_json(400, {"ok": False, "error": str(error)})
                return
            queue_web_event(user, {"type": "deal_started", **result})
            self.send_json(201, result)
            return
        if route == "/api/deals/messages":
            try:
                result = list_deal_messages(user_id, str(event.get("deal_id") or ""))
            except PermissionError as error:
                self.send_json(403, {"ok": False, "error": str(error)})
                return
            self.send_json(200, result)
            return
        if route == "/api/deals/send-message":
            try:
                result = send_deal_message(user_id, str(event.get("deal_id") or ""), str(event.get("message") or ""))
            except PermissionError as error:
                self.send_json(403, {"ok": False, "error": str(error)})
                return
            except (TypeError, ValueError) as error:
                self.send_json(400, {"ok": False, "error": str(error)})
                return
            queue_web_event(user, {"type": "deal_message", "deal_id": str(event.get("deal_id") or ""), "recipient_id": result["recipient_id"], "message": result["message"]["body"][:300]})
            self.send_json(201, result)
            return
        if route == "/api/deals/confirm-receipt":
            try:
                result = confirm_receipt(user_id, str(event.get("deal_id") or ""))
            except PermissionError as error:
                self.send_json(403, {"ok": False, "error": str(error)})
                return
            except (TypeError, ValueError) as error:
                self.send_json(400, {"ok": False, "error": str(error)})
                return
            queue_web_event(user, {"type": "deal_completed", **result})
            self.send_json(200, result)
            return
        if event.get("type") not in {"new_order", "seller_application", "support_request"}:
            self.send_json(400, {"ok": False, "error": "unsupported_event"})
            return
        if event.get("type") == "support_request":
            message = str(event.get("message") or "").strip()
            if len(message) < 10 or len(message) > 2000:
                self.send_json(400, {"ok": False, "error": "support_message_invalid"})
                return
            event = {
                "type": "support_request",
                "category": str(event.get("category") or "вопрос")[:40],
                "deal_id": str(event.get("deal_id") or "")[:64],
                "message": message,
            }
        queue_web_event(user, event)
        self.send_json(202, {"ok": True})


class ExclusiveThreadingHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self) -> None:
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


@dataclass(frozen=True)
class Tunnel:
    name: str
    command: list[str]
    url_pattern: str


def read_json_file(path: Path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, TypeError):
        return fallback


def write_json_file(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def queue_web_event(user: dict, event: dict) -> None:
    WEB_EVENTS_DIR.mkdir(parents=True, exist_ok=True)
    event_file = WEB_EVENTS_DIR / f"{time.time_ns()}-{secrets.token_hex(4)}.json"
    temporary = event_file.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({"user": user, "event": event, "received_at": int(time.time())}, ensure_ascii=False),
        encoding="utf-8",
    )
    temporary.replace(event_file)


def save_data_image(value: str, prefix: str, *, required: bool = True) -> str | None:
    if not value:
        if required:
            raise ValueError("image_required")
        return None
    match = re.fullmatch(r"data:image/(png|jpeg);base64,([A-Za-z0-9+/=\r\n]+)", value)
    if not match:
        raise ValueError("invalid_image")
    try:
        payload = base64.b64decode(match.group(2), validate=True)
    except (binascii.Error, ValueError) as error:
        raise ValueError("invalid_image") from error
    if not payload or len(payload) > 4 * 1024 * 1024:
        raise ValueError("image_too_large")
    extension = "png" if match.group(1) == "png" else "jpg"
    if extension == "png" and not payload.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("invalid_image")
    if extension == "jpg" and not payload.startswith(b"\xff\xd8\xff"):
        raise ValueError("invalid_image")
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{secrets.token_hex(16)}.{extension}"
    target = UPLOADS_DIR / filename
    target.write_bytes(payload)
    return f"/media/{filename}"


def record_user(user: dict) -> None:
    user_id = int(user.get("id") or 0)
    if not user_id:
        return
    with DATA_LOCK:
        user_file = USERS_DIR / f"{user_id}.json"
        existing = read_json_file(user_file, {})
        value = {
            "id": user_id,
            "username": str(user.get("username") or "")[:64],
            "first_name": str(user.get("first_name") or "")[:100],
            "last_name": str(user.get("last_name") or "")[:100],
            "last_seen": int(time.time()),
        }
        existing.update(value)
        write_json_file(user_file, existing)


def read_user_records() -> list[dict]:
    if not USERS_DIR.exists():
        return []
    result: list[dict] = []
    for user_file in USERS_DIR.glob("*.json"):
        value = read_json_file(user_file, {})
        if isinstance(value, dict) and int(value.get("id") or 0):
            result.append(value)
    return result


def ensure_owner_ids() -> None:
    """Create the initial owner allowlist once; never overwrite an existing list."""
    if not ADMIN_IDS_FILE.exists():
        write_json_file(ADMIN_IDS_FILE, [OWNER_TELEGRAM_ID])


def local_owner_user(remote_address: str) -> dict:
    """Local desktop mode is deliberately restricted to loopback connections."""
    if remote_address not in {"127.0.0.1", "::1"}:
        raise PermissionError("local_mode_loopback_only")
    ensure_owner_ids()
    allowed = {int(value) for value in read_json_file(ADMIN_IDS_FILE, [])}
    if OWNER_TELEGRAM_ID not in allowed:
        raise PermissionError("local_owner_not_configured")
    return {
        "id": OWNER_TELEGRAM_ID,
        "first_name": "USTORE",
        "last_name": "OWNER",
        "username": "ustore_owner",
        "local_mode": True,
    }


def validate_telegram_user(init_data: str) -> dict:
    if not TOKEN_FILE.exists():
        raise PermissionError("bot_not_ready")
    token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not token or not init_data:
        raise PermissionError("telegram_required")
    pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True)
    values = dict(pairs)
    if len(values) != len(pairs):
        raise PermissionError("duplicate_init_data_parameter")
    received_hash = values.pop("hash", "")
    if not received_hash:
        raise PermissionError("signature_missing")
    data_check_string = "\n".join(f"{key}={values[key]}" for key in sorted(values))
    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(received_hash, expected_hash):
        raise PermissionError("signature_invalid")
    try:
        auth_date = int(values.get("auth_date") or 0)
    except ValueError as error:
        raise PermissionError("auth_date_invalid") from error
    current_time = int(time.time())
    if not auth_date or auth_date > current_time + 60 or current_time - auth_date > 86400:
        raise PermissionError("session_expired")
    try:
        user = json.loads(values.get("user") or "{}")
    except json.JSONDecodeError as error:
        raise PermissionError("user_invalid") from error
    if not isinstance(user, dict) or not int(user.get("id") or 0):
        raise PermissionError("user_missing")
    return user


def web_root() -> Path:
    for candidate in (ROOT / "web", ROOT / "dist"):
        if (candidate / "index.html").exists():
            return candidate
    raise RuntimeError("Не найдена папка web или dist с файлом index.html.")


def start_web_server() -> tuple[http.server.ThreadingHTTPServer, int]:
    root = web_root()
    handler = lambda *args, **kwargs: QuietHandler(*args, directory=str(root), **kwargs)
    server = None
    selected_port = 0
    last_error: OSError | None = None
    for candidate_port in range(PORT, PORT + 20):
        try:
            server = ExclusiveThreadingHTTPServer(("127.0.0.1", candidate_port), handler)
            selected_port = candidate_port
            break
        except OSError as error:
            last_error = error
    if server is None:
        raise RuntimeError(f"Не найден свободный локальный порт {PORT}-{PORT + 19}.") from last_error
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Локальная Mini App: http://127.0.0.1:{selected_port}")
    return server, selected_port


def tunnel_options(port: int) -> list[Tunnel]:
    options: list[Tunnel] = []
    ssh = shutil.which("ssh")
    key = ensure_tunnel_key(ssh) if ssh else None
    common_ssh = [
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "BatchMode=yes",
    ]
    if key:
        common_ssh.extend(["-o", "IdentitiesOnly=yes", "-i", str(key)])
    if ssh:
        options.append(
            Tunnel(
                "localhost.run",
                [
                    ssh,
                    *common_ssh,
                    "-R",
                    f"80:127.0.0.1:{port}",
                    "nokey@localhost.run",
                    "--",
                    "--output",
                    "json",
                ],
                r"https://[a-z0-9.-]+\.lhr\.life",
            )
        )
        options.append(
            Tunnel(
                "Pinggy",
                [ssh, "-p", "443", *common_ssh, "-R0:127.0.0.1:" + str(port), "free.pinggy.io"],
                r"https://[a-z0-9.-]+(?:\.free\.pinggy\.net|\.pinggy\.link|\.pinggy-free\.link|\.pinggy\.online)",
            )
        )
        options.append(
            Tunnel(
                "Pinggy EU",
                [ssh, "-p", "443", "-o", "HostKeyAlias=free.pinggy.io", *common_ssh, "-R0:127.0.0.1:" + str(port), "172.104.241.168"],
                r"https://[a-z0-9.-]+(?:\.free\.pinggy\.net|\.pinggy\.link|\.pinggy-free\.link|\.pinggy\.online)",
            )
        )
    if CLOUDFLARED.exists():
        options.insert(
            0,
            Tunnel(
                "Cloudflare",
                [str(CLOUDFLARED), "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"],
                r"https://(?!api\.trycloudflare\.com)[a-z0-9-]+\.trycloudflare\.com",
            )
        )
    if not options:
        raise RuntimeError(
            "Не найден ни SSH, ни tools\\cloudflared.exe. Установите компонент OpenSSH Client в Windows."
        )
    return options


def ensure_tunnel_key(ssh: str | None) -> Path | None:
    if not ssh:
        return None
    if TUNNEL_KEY.exists():
        return TUNNEL_KEY
    ssh_keygen = shutil.which("ssh-keygen")
    if not ssh_keygen:
        return None
    PRIVATE_DIR.mkdir(exist_ok=True)
    result = subprocess.run(
        [ssh_keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(TUNNEL_KEY)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if result.returncode != 0:
        return None
    return TUNNEL_KEY


def save_url(url: str, provider: str, pid: int) -> None:
    PRIVATE_DIR.mkdir(exist_ok=True)
    value = {
        "url": url,
        "provider": provider,
        "pid": pid,
        "updated_at": int(time.time()),
    }
    temporary = URL_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(URL_FILE)


def clear_url(pid: int) -> None:
    try:
        current = json.loads(URL_FILE.read_text(encoding="utf-8"))
        if int(current.get("pid") or 0) == pid:
            URL_FILE.unlink(missing_ok=True)
    except (FileNotFoundError, json.JSONDecodeError, TypeError, ValueError):
        return


def stop_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()


def open_tunnel(tunnel: Tunnel) -> None:
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    process = subprocess.Popen(
        tunnel.command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=flags,
    )
    output: queue.Queue[str] = queue.Queue()

    def collect_output() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            output.put(line)

    threading.Thread(target=collect_output, daemon=True).start()
    deadline = time.time() + 20
    recent: list[str] = []
    url = ""
    try:
        while time.time() < deadline and process.poll() is None:
            try:
                line = output.get(timeout=1)
            except queue.Empty:
                continue
            recent.append(line.strip())
            match = re.search(tunnel.url_pattern, line, re.IGNORECASE)
            if match:
                url = match.group(0)
                break
        if not url:
            details = " | ".join(item for item in recent[-3:] if item)
            raise RuntimeError(details or "адрес не получен за 60 секунд")

        save_url(url, tunnel.name, process.pid)
        print(f"\nHTTPS-туннель: {tunnel.name}")
        print(f"Публичный адрес: {url}")
        print("Если соединение оборвётся, будет автоматически включён запасной туннель.")
        print("Не закрывайте это окно.\n")

        last_heartbeat = 0.0
        last_healthcheck = 0.0
        failed_healthchecks = 0
        while process.poll() is None:
            if time.time() - last_heartbeat >= 10:
                save_url(url, tunnel.name, process.pid)
                last_heartbeat = time.time()
            if time.time() - last_healthcheck >= 15:
                try:
                    request = urllib.request.Request(
                        f"{url.rstrip('/')}/api/status",
                        headers={
                            "User-Agent": "LUMTRIX-Tunnel-Health/1.0",
                            "X-Pinggy-No-Screen": "1",
                        },
                    )
                    with urllib.request.urlopen(request, timeout=8) as response:
                        if response.status != 200:
                            raise RuntimeError(f"HTTP {response.status}")
                    failed_healthchecks = 0
                except Exception as error:
                    failed_healthchecks += 1
                    print(f"Проверка туннеля не пройдена ({failed_healthchecks}/3): {error}")
                    if failed_healthchecks >= 3:
                        raise RuntimeError("публичный адрес перестал отвечать")
                last_healthcheck = time.time()
            time.sleep(1)
        raise RuntimeError(f"туннель завершился с кодом {process.returncode}")
    finally:
        clear_url(process.pid)
        stop_process(process)


def run() -> None:
    PRIVATE_DIR.mkdir(exist_ok=True)
    ensure_owner_ids()
    HOST_PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    URL_FILE.unlink(missing_ok=True)
    server, port = start_web_server()
    local_url = f"http://127.0.0.1:{port}"
    print("\nUSTORE — ЛОКАЛЬНЫЙ РЕЖИМ (БЕЗ ТУННЕЛЯ)")
    print(f"Адрес: {local_url}")
    print("Панель владельца доступна только на этом компьютере.")
    try:
        webbrowser.open(local_url, new=2)
    except Exception:
        pass
    try:
        print("Сервер работает. Туннель не запускается. Для остановки нажмите Ctrl+C.")
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nMini App остановлена.")
    finally:
        URL_FILE.unlink(missing_ok=True)
        HOST_PID_FILE.unlink(missing_ok=True)
        server.shutdown()


if __name__ == "__main__":
    try:
        run()
    except Exception as error:
        print(f"\nНе удалось запустить Mini App: {error}")
        try:
            input("Нажмите Enter, чтобы закрыть окно...")
        except EOFError:
            pass
        raise SystemExit(1)
