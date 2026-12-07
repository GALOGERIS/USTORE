from __future__ import annotations

import getpass
import http.server
import json
import os
import queue
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from marketplace_db import (
    get_listing as db_get_listing,
    moderate_listing as db_moderate_listing,
    set_role as db_set_role,
    upsert_user as db_upsert_user,
)


ROOT = Path(__file__).resolve().parent
PRIVATE_DIR = ROOT / ".private"
TOKEN_FILE = PRIVATE_DIR / "bot_token.txt"
BOT_PID_FILE = PRIVATE_DIR / "bot_pid.txt"
ADMIN_IDS_FILE = PRIVATE_DIR / "admin_ids.json"
OWNER_TELEGRAM_ID = 1634037980
ORDERS_FILE = PRIVATE_DIR / "orders.json"
APPLICATIONS_FILE = PRIVATE_DIR / "seller_applications.json"
SELLER_IDS_FILE = PRIVATE_DIR / "seller_ids.json"
BLOCKED_IDS_FILE = PRIVATE_DIR / "blocked_ids.json"
SYSTEM_SETTINGS_FILE = PRIVATE_DIR / "system_settings.json"
USERS_DIR = PRIVATE_DIR / "users"
MINIAPP_URL_FILE = PRIVATE_DIR / "miniapp_url.json"
WEB_EVENTS_DIR = PRIVATE_DIR / "web_events"
import shutil

CLOUDFLARED = Path(shutil.which("cloudflared") or str(ROOT / "tools" / "cloudflared.exe"))
SUPPORT = "@LumtrixSupport"
SUPPORT_URL = "https://t.me/LumtrixSupport"
BOT_MEDIA = {
    "welcome": "bot-welcome-v1.png",
    "operations": "bot-operations-v1.png",
    "purchases": "bot-purchases-v1.png",
    "seller": "bot-seller-v1.png",
    "verification": "bot-verification-v1.png",
    "support": "bot-support-v1.png",
    "maintenance": "bot-maintenance-v1.png",
}


def api(token: str, method: str, payload: dict | None = None, timeout: int = 40) -> dict:
    data = urllib.parse.urlencode(payload or {}).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Telegram {method}: HTTP {error.code}: {details}") from error
    if not result.get("ok"):
        raise RuntimeError(result.get("description", "Telegram API error"))
    return result



def safe_api(token: str, method: str, payload: dict | None = None, timeout: int = 40) -> dict | None:
    try:
        return api(token, method, payload, timeout)
    except Exception as error:
        print(f"Не удалось выполнить Telegram {method}: {error}")
        return None


def api_photo(token: str, chat_id: int, photo_path: Path, caption: str,
              reply_markup: str | None = None) -> dict:
    boundary = f"----Lumtrix{time.time_ns()}"
    body = bytearray()

    fields = {"chat_id": str(chat_id), "caption": caption[:1024]}
    if reply_markup:
        fields["reply_markup"] = reply_markup

    for name, value in fields.items():
        body.extend(f"--{boundary}\r\n".encode())
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        body.extend(value.encode("utf-8"))
        body.extend(b"\r\n")

    body.extend(f"--{boundary}\r\n".encode())
    body.extend(
        f'Content-Disposition: form-data; name="photo"; filename="{photo_path.name}"\r\n'.encode()
    )
    body.extend(b"Content-Type: image/png\r\n\r\n")
    body.extend(photo_path.read_bytes())
    body.extend(f"\r\n--{boundary}--\r\n".encode())

    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendPhoto",
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )

    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Telegram sendPhoto: HTTP {error.code}: {details}") from error

    if not result.get("ok"):
        raise RuntimeError(result.get("description", "Telegram API error"))
    return result


def send_branded_photo(
    token: str,
    chat_id: int,
    media_key: str,
    caption: str,
    reply_markup: str | None = None,
) -> None:
    filename = BOT_MEDIA.get(media_key)
    photo_path = ROOT / "web" / "assets" / filename if filename else None

    if photo_path and photo_path.is_file():
        try:
            api_photo(token, chat_id, photo_path, caption, reply_markup)
            return
        except Exception as error:
            print(f"Не удалось отправить фирменную карточку {media_key}: {error}")

    fallback = {"chat_id": chat_id, "text": caption}
    if reply_markup:
        fallback["reply_markup"] = reply_markup
    api(token, "sendMessage", fallback)


def read_json(path: Path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, TypeError):
        return fallback


def write_json(path: Path, value) -> None:
    PRIVATE_DIR.mkdir(exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def load_token() -> str:
    env_token = os.environ.get("LUMTRIX_BOT_TOKEN", "").strip()
    if env_token:
        return env_token
    if TOKEN_FILE.exists():
        saved = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if saved:
            return saved

    print("\nПервый запуск USTORE")
    print("Токен сохранится только на этом компьютере в закрытой папке .private.")
    token = getpass.getpass("Вставьте токен нового Telegram-бота и нажмите Enter: ").strip()
    if not token:
        raise RuntimeError("Токен не введён")
    info = api(token, "getMe")
    PRIVATE_DIR.mkdir(exist_ok=True)
    TOKEN_FILE.write_text(token, encoding="utf-8")
    print(f"Бот подтверждён: @{info['result']['username']}")
    return token


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, _format: str, *args) -> None:
        return


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def start_web_server() -> tuple[http.server.ThreadingHTTPServer, int]:
    web_root = ROOT / "web"
    if not web_root.exists():
        web_root = ROOT / "dist"
    if not (web_root / "index.html").exists():
        raise RuntimeError("Не найдена папка web с сайтом. Распакуйте ZIP полностью.")
    port = free_port()
    handler = lambda *args, **kwargs: QuietHandler(*args, directory=str(web_root), **kwargs)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


def start_https_tunnel(port: int) -> tuple[subprocess.Popen, str]:
    if not CLOUDFLARED.exists():
        raise RuntimeError("Не найден tools\\cloudflared.exe. Используйте полный архив LUMTRIX.")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    process = subprocess.Popen(
        [str(CLOUDFLARED), "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=flags,
    )
    lines: queue.Queue[str] = queue.Queue()

    def read_output() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            lines.put(line)

    threading.Thread(target=read_output, daemon=True).start()
    deadline = time.time() + 60
    recent: list[str] = []
    while time.time() < deadline:
        if process.poll() is not None:
            break
        try:
            line = lines.get(timeout=1)
        except queue.Empty:
            continue
        recent.append(line.strip())
        for candidate in re.findall(r"https://[a-z0-9-]+\.trycloudflare\.com", line):
            if candidate != "https://api.trycloudflare.com":
                return process, candidate
    process.terminate()
    details = " | ".join(recent[-4:])
    raise RuntimeError(f"Не удалось получить HTTPS-адрес. Проверьте интернет. {details}")


def is_owner(sender: dict) -> bool:
    user_id = int(sender.get("id") or 0)
    admin_ids = {int(value) for value in read_json(ADMIN_IDS_FILE, [])}
    return bool(user_id and user_id in admin_ids)


def is_blocked(sender: dict) -> bool:
    user_id = int(sender.get("id") or 0)
    blocked_ids = {int(value) for value in read_json(BLOCKED_IDS_FILE, [])}
    return bool(user_id and user_id in blocked_ids and not is_owner(sender))


def system_settings() -> dict:
    value = read_json(
        SYSTEM_SETTINGS_FILE,
        {"maintenance": False, "maintenance_reason": "Техническое обслуживание"},
    )
    return value if isinstance(value, dict) else {"maintenance": False, "maintenance_reason": "Техническое обслуживание"}


def record_user(sender: dict) -> None:
    user_id = int(sender.get("id") or 0)
    if not user_id:
        return
    USERS_DIR.mkdir(parents=True, exist_ok=True)
    user_file = USERS_DIR / f"{user_id}.json"
    value = read_json(user_file, {})
    value.update(
        {
            "id": user_id,
            "username": str(sender.get("username") or "")[:64],
            "first_name": str(sender.get("first_name") or "")[:100],
            "last_name": str(sender.get("last_name") or "")[:100],
            "last_seen": int(time.time()),
        }
    )
    write_json(user_file, value)
    db_upsert_user(sender)


def register_owner(message: dict) -> bool:
    sender = message.get("from") or {}
    user_id = int(sender.get("id") or 0)
    if not user_id or not is_owner(sender):
        return False
    db_upsert_user(sender, role="admin")
    return True


def public_keyboard(web_url: str, owner: bool = False) -> str:
    rows = [
        [{"text": "🛒 Покупателям"}, {"text": "🏪 Продавцам"}],
        [{"text": "💬 Связаться с поддержкой"}, {"text": "📦 Мои заказы"}],
        [{"text": "❓ Частые вопросы"}, {"text": "🛡 Правила и безопасность"}],
    ]
    if owner:
        rows.extend(
            [
                [{"text": "📊 Статистика"}, {"text": "📥 Последние заказы"}],
            ]
        )
    return json.dumps({"keyboard": rows, "resize_keyboard": True, "is_persistent": True}, ensure_ascii=False)


def read_miniapp_url() -> str:
    state = read_json(MINIAPP_URL_FILE, {})
    url = str(state.get("url") or "").strip()
    if not re.fullmatch(r"https://[^\s/]+(?:/[^\s]*)?", url):
        return ""
    return url


def wait_for_miniapp_url(timeout: int = 180) -> str:
    deadline = time.time() + timeout
    announced = False
    while time.time() < deadline:
        url = read_miniapp_url()
        if url:
            return url
        if not announced:
            print("Ожидаю HTTPS-адрес Mini App. Окно MINI APP должно оставаться открытым...")
            announced = True
        time.sleep(2)
    raise RuntimeError("Mini App не запущена. Сначала откройте START_MINIAPP.bat.")


def configure_bot(token: str, web_url: str) -> None:
    # LUMTRIX работает через long polling с этого ПК. Старая webhook-привязка
    # вызывает Telegram 409 и должна быть снята перед запуском getUpdates.
    api(token, "deleteWebhook", {"drop_pending_updates": "false"})
    if web_url:
        menu_button = {
            "type": "web_app",
            "text": "🛍 MARKET",
            "web_app": {"url": web_url},
        }
        api(token, "setChatMenuButton", {"menu_button": json.dumps(menu_button, ensure_ascii=False)})
    else:
        api(token, "setChatMenuButton", {"menu_button": json.dumps({"type": "default"})})
    commands = [
        {"command": "start", "description": "Запустить USTORE"},
        {"command": "market", "description": "Открыть маркет"},
        {"command": "support", "description": "Связаться с поддержкой"},
        {"command": "orders", "description": "Мои заказы"},
        {"command": "buyer", "description": "Информация покупателю"},
        {"command": "seller", "description": "Информация продавцу"},
    ]
    api(token, "setMyCommands", {"commands": json.dumps(commands, ensure_ascii=False)})


def send_welcome(token: str, chat_id: int, web_url: str, owner: bool) -> None:
    settings = system_settings()
    if settings.get("maintenance") and not owner:
        reason = str(settings.get("maintenance_reason") or "Техническое обслуживание")[:300]
        send_branded_photo(
            token,
            chat_id,
            "maintenance",
            f"🛠 USTORE временно не работает.\n\nПричина: {reason}\n\nПопробуйте открыть маркет позже.",
            json.dumps({"remove_keyboard": True}),
        )
        return
    if web_url:
        text = f"Добро пожаловать в USTORE!\n\nОткройте маркет кнопкой 🛍 MARKET возле поля сообщения.\nПоддержка: {SUPPORT}"
    else:
        text = f"USTORE запущен в локальном режиме на компьютере владельца.\n\nОткройте MARKET в браузере на компьютере, где запущен сервер. Команды бота и уведомления доступны здесь.\nПоддержка: {SUPPORT}"
    send_branded_photo(token, chat_id, "welcome", text, public_keyboard(web_url, owner))


def send_support(token: str, chat_id: int) -> None:
    markup = json.dumps({"inline_keyboard": [[{"text": "💬 Открыть поддержку", "url": SUPPORT_URL}]]}, ensure_ascii=False)
    send_branded_photo(
        token,
        chat_id,
        "support",
        f"Официальная поддержка USTORE: {SUPPORT}\n\nПоможем с заказами, проверкой продавца и спорными ситуациями.",
        markup,
    )


def send_buyer_guide(token: str, chat_id: int) -> None:
    send_branded_photo(
        token,
        chat_id,
        "purchases",
        "🛒 Покупателю\n\n• Покупать можно без проверки.\n• Выберите лот в MARKET и создайте заказ.\n• Проверяйте описание, цену и продавца.\n• Подтверждайте получение только после проверки товара.\n• При проблеме сохраните переписку и напишите в поддержку.",
    )


def send_seller_guide(token: str, chat_id: int) -> None:
    send_branded_photo(
        token,
        chat_id,
        "seller",
        "🏪 Продавцу\n\n• Сначала отправьте заявку на проверку в Mini App.\n• После одобрения откроется кабинет продавца.\n• Добавьте фотографию, честное описание, цену и способ получения оплаты.\n• Лот размещается на 24 часа.\n• Передача товара проходит только внутри подтверждённой сделки.",
    )


def send_faq(token: str, chat_id: int) -> None:
    text = (
        "Частые вопросы\n\n"
        "• Покупать можно сразу после запуска бота.\n"
        "• Для публикации своего лота нужна проверка продавца.\n"
        "• Статус заказа отображается в боте.\n"
        "• Если возникла проблема, напишите в поддержку."
    )
    send_branded_photo(token, chat_id, "welcome", text)


def send_rules(token: str, chat_id: int) -> None:
    text = (
        "Правила и безопасность\n\n"
        "• Не передавайте пароли и коды подтверждения в чате.\n"
        "• Проверяйте товар до подтверждения получения.\n"
        "• Не переводите деньги по реквизитам из чужих сообщений.\n"
        "• При споре сохраняйте чеки и переписку."
    )
    send_branded_photo(token, chat_id, "verification", text)


def order_line(order: dict) -> str:
    username = order.get("buyer_username") or str(order.get("buyer_id"))
    return f"{order['id']} · {order['product']} · {order['price']} · @{username} · {order['status']}"


def send_my_orders(token: str, chat_id: int, user_id: int) -> None:
    rows = [order for order in read_json(ORDERS_FILE, []) if int(order.get("buyer_id") or 0) == user_id]
    text = "Ваши операции в USTORE:\n\n" + "\n".join(order_line(order) for order in rows[-10:]) if rows else "Ваши операции в USTORE\n\nЗдесь появятся покупки и их статусы. Пока операций нет."
    send_branded_photo(token, chat_id, "operations", text)


def notify_admins(token: str, order: dict) -> None:
    admin_ids = {int(value) for value in read_json(ADMIN_IDS_FILE, [])}
    text = (
        f"🆕 Новый заказ {order['id']}\n\n"
        f"Товар: {order['product']}\n"
        f"Цена: {order['price']}\n"
        f"Покупатель: @{order['buyer_username'] or 'без_username'}\n"
        f"Telegram ID: {order['buyer_id']}\n\n"
        "Перед выполнением проверьте данные вручную."
    )
    markup = json.dumps(
        {
            "inline_keyboard": [[
                {"text": "✅ Принять", "callback_data": f"order_accept:{order['id']}"},
                {"text": "❌ Отклонить", "callback_data": f"order_reject:{order['id']}"},
            ]]
        },
        ensure_ascii=False,
    )
    for admin_id in admin_ids:
        try:
            api(token, "sendMessage", {"chat_id": admin_id, "text": text, "reply_markup": markup})
        except Exception as error:
            print(f"Не удалось уведомить администратора {admin_id}: {error}")


def create_order(token: str, message: dict) -> None:
    sender = message.get("from") or {}
    chat = message.get("chat") or {}
    raw = (message.get("web_app_data") or {}).get("data") or ""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return api(token, "sendMessage", {"chat_id": chat.get("id"), "text": "Не удалось прочитать заказ. Откройте MARKET заново."})
    if data.get("type") != "new_order":
        return
    product = str(data.get("product") or "").strip()[:100]
    price = str(data.get("price") or "").strip()[:50]
    if not product or not price:
        return api(token, "sendMessage", {"chat_id": chat.get("id"), "text": "В заказе не хватает товара или цены."})
    orders = read_json(ORDERS_FILE, [])
    order_id = f"LM-{time.time_ns() % 10**12:012d}"
    order = {
        "id": order_id,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "buyer_id": int(sender.get("id") or 0),
        "buyer_chat_id": int(chat.get("id") or 0),
        "buyer_username": (sender.get("username") or "")[:64],
        "product": product,
        "price": price,
        "currency": str(data.get("currency") or "")[:12],
        "seller": str(data.get("seller") or "")[:64],
        "status": "новый",
    }
    orders.append(order)
    write_json(ORDERS_FILE, orders[-1000:])
    try:
        api(token, "sendMessage", {"chat_id": chat.get("id"), "text": f"Заказ {order_id} создан. Ожидайте подтверждения."})
    except Exception as error:
        print(f"Не удалось подтвердить заказ пользователю {sender.get('id')}: {error}")
    notify_admins(token, order)


def notify_admins_about_application(token: str, application: dict) -> int:
    admin_ids = {int(value) for value in read_json(ADMIN_IDS_FILE, [])}
    username = application.get("username") or "без_username"
    text = (
        f"🛡 Новая заявка продавца {application['id']}\n\n"
        f"Пользователь: @{username}\n"
        f"Telegram ID: {application['user_id']}\n"
        f"Связь: {application['contact']}\n\n"
        f"Что планирует продавать:\n{application['about']}\n\n"
        "Проверяйте заявку вручную. Паспортные данные не запрашивайте."
    )
    markup = json.dumps(
        {
            "inline_keyboard": [[
                {"text": "✅ Одобрить", "callback_data": f"seller_accept:{application['id']}"},
                {"text": "❌ Отклонить", "callback_data": f"seller_reject:{application['id']}"},
            ]]
        },
        ensure_ascii=False,
    )
    delivered = 0
    for admin_id in admin_ids:
        try:
            send_branded_photo(token, admin_id, "verification", text, markup)
            delivered += 1
        except Exception as error:
            print(f"Не удалось отправить заявку администратору {admin_id}: {error}")
    return delivered


def create_seller_application(token: str, message: dict, data: dict) -> None:
    sender = message.get("from") or {}
    chat = message.get("chat") or {}
    user_id = int(sender.get("id") or 0)
    contact = str(data.get("contact") or "").strip()[:100]
    about = str(data.get("about") or "").strip()[:1000]
    if not user_id or not contact or len(about) < 10:
        api(token, "sendMessage", {"chat_id": chat.get("id"), "text": "Не удалось принять заявку: заполните связь и описание подробнее."})
        return
    applications = read_json(APPLICATIONS_FILE, [])
    previous = next(
        (item for item in reversed(applications) if int(item.get("user_id") or 0) == user_id and item.get("status") == "на проверке"),
        None,
    )
    application_id = previous.get("id") if previous else f"SA-{int(time.time() * 1000) % 10000000:07d}"
    application = {
        "id": application_id,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "user_id": user_id,
        "chat_id": int(chat.get("id") or 0),
        "username": str(sender.get("username") or "")[:64],
        "contact": contact,
        "about": about,
        "status": "на проверке",
    }
    if previous:
        applications[applications.index(previous)] = application
    else:
        applications.append(application)
    write_json(APPLICATIONS_FILE, applications[-1000:])
    delivered = notify_admins_about_application(token, application)
    if delivered:
        text = (
            f"Заявка {application_id} отправлена владельцам.\n\n"
            "Если хотите приложить подтверждающую картинку, отправьте её следующим сообщением прямо в этот чат."
        )
    else:
        text = (
            f"Заявка {application_id} сохранена, но владельцы ещё не активировали уведомления. "
            "Каждый владелец должен один раз отправить этому боту /start."
        )
    try:
        send_branded_photo(token, int(chat.get("id") or 0), "verification", text)
    except Exception as error:
        print(f"Не удалось отправить подтверждение заявки пользователю {user_id}: {error}")


def handle_web_app_data(token: str, message: dict) -> None:
    raw = (message.get("web_app_data") or {}).get("data") or ""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        api(token, "sendMessage", {"chat_id": (message.get("chat") or {}).get("id"), "text": "Не удалось прочитать данные Mini App. Откройте MARKET заново."})
        return
    if data.get("type") == "new_order":
        create_order(token, message)
    elif data.get("type") == "seller_application":
        create_seller_application(token, message, data)


def forward_seller_proof(token: str, message: dict) -> bool:
    sender = message.get("from") or {}
    user_id = int(sender.get("id") or 0)
    if not user_id or not (message.get("photo") or message.get("document")):
        return False
    applications = read_json(APPLICATIONS_FILE, [])
    application = next(
        (item for item in reversed(applications) if int(item.get("user_id") or 0) == user_id and item.get("status") == "на проверке"),
        None,
    )
    if not application:
        return False
    delivered = 0
    for admin_id in {int(value) for value in read_json(ADMIN_IDS_FILE, [])}:
        try:
            api(token, "sendMessage", {"chat_id": admin_id, "text": f"📎 Подтверждение к заявке {application['id']}"})
            api(
                token,
                "copyMessage",
                {
                    "chat_id": admin_id,
                    "from_chat_id": (message.get("chat") or {}).get("id"),
                    "message_id": message.get("message_id"),
                },
            )
            delivered += 1
        except Exception as error:
            print(f"Не удалось переслать подтверждение администратору {admin_id}: {error}")
    response = "Подтверждение добавлено к заявке." if delivered else "Файл сохранён в чате, но владельцы ещё не активировали уведомления через /start."
    api(token, "sendMessage", {"chat_id": (message.get("chat") or {}).get("id"), "text": response})
    return True


def format_minor(amount: int, currency: str) -> str:
    divisor = 1_000_000_000 if currency == "TON" else 100
    value = amount / divisor
    return f"{value:.9f}".rstrip("0").rstrip(".") + f" {currency}"


def notify_admins_about_guarantee(token: str, listing_id: str) -> None:
    listing = db_get_listing(listing_id)
    if not listing:
        return
    guarantee = "Залог" if listing["guarantee_type"] == "deposit" else "BANK"
    if listing["guarantee_type"] == "deposit":
        amount = format_minor(int(listing["collateral_total_minor"]), str(listing["collateral_currency"]))
        chain_status = "✅ TON Center подтвердил совпадение" if listing.get("chain_verified") else "⚠️ требуется ручная проверка блокчейна"
        proof = f"Хеш сообщения: {listing.get('transaction_hash') or 'ручная проверка'}\n{chain_status}"
    else:
        amount = format_minor(int(listing["bank_fee_minor"]), str(listing["bank_fee_currency"]))
        proof = f"Комментарий: {listing.get('manual_reference') or 'не указан'}"
    text = (
        f"🛡 Лот ожидает проверки: {listing_id}\n\n"
        f"Товар: {listing['title']}\n"
        f"Продавец: @{listing.get('seller_username') or 'без_username'} ({listing['seller_id']})\n"
        f"Гарантия: {guarantee}\n"
        f"К проверке: {amount}\n"
        f"{proof}\n\n"
        "Одобрение означает, что администратор самостоятельно подтвердил реальное поступление средств/подарка. "
        "Скриншот сам по себе подтверждением не является."
    )
    markup = json.dumps(
        {"inline_keyboard": [[
            {"text": "✅ Одобрить лот", "callback_data": f"listing_approve:{listing_id}"},
            {"text": "❌ Отклонить", "callback_data": f"listing_reject:{listing_id}"},
        ]]},
        ensure_ascii=False,
    )
    for admin_id in {int(value) for value in read_json(ADMIN_IDS_FILE, [])}:
        try:
            api(token, "sendMessage", {"chat_id": admin_id, "text": text, "reply_markup": markup})
        except Exception as error:
            print(f"Не удалось уведомить администратора {admin_id} о залоге: {error}")


def notify_listing_result(token: str, listing_id: str, status: str) -> None:
    listing = db_get_listing(listing_id)
    if not listing:
        return
    seller_id = int(listing["seller_id"])
    if status == "active":
        text = f"✅ Лот {listing_id} одобрен и опубликован в маркете. Срок размещения — 24 часа."
    else:
        text = f"❌ Лот {listing_id} отклонён. Подробности можно уточнить в {SUPPORT}."
    try:
        api(token, "sendMessage", {"chat_id": seller_id, "text": text})
    except Exception as error:
        print(f"Не удалось уведомить продавца {seller_id}: {error}")


def process_web_events(token: str) -> None:
    if not WEB_EVENTS_DIR.exists():
        return
    for event_file in sorted(WEB_EVENTS_DIR.glob("*.json")):
        try:
            record = json.loads(event_file.read_text(encoding="utf-8"))
            user = record.get("user") if isinstance(record.get("user"), dict) else {}
            event = record.get("event") if isinstance(record.get("event"), dict) else {}
            user_id = int(user.get("id") or 0)
            if not user_id or not event:
                event_file.unlink(missing_ok=True)
                continue
            if is_blocked(user):
                event_file.unlink(missing_ok=True)
                continue
            if system_settings().get("maintenance") and not is_owner(user):
                event_file.unlink(missing_ok=True)
                continue
            event_type = str(event.get("type") or "")
            if event_type == "guarantee_submitted":
                notify_admins_about_guarantee(token, str(event.get("listing_id") or ""))
            elif event_type == "listing_moderated":
                notify_listing_result(token, str(event.get("listing_id") or ""), str(event.get("status") or ""))
            elif event_type in {"deal_completed", "deal_started", "deal_state_changed"}:
                deal_id = str(event.get("deal_id") or "")
                buyer_id = int(event.get("buyer_id") or (user_id if event_type == "deal_started" else 0))
                seller_id = int(event.get("seller_id") or 0)
                status = str(event.get("status") or "")
                status_labels = {
                    "awaiting_payment": "ожидает оплаты",
                    "paid": "оплата подтверждена",
                    "delivery": "передача товара",
                    "disputed": "открыт спор",
                    "cancelled": "отменена",
                    "completed": "завершена",
                }
                status_label = status_labels.get(status, status or "обновлён")
                if event_type == "deal_started":
                    buyer_text = f"🛒 Вы создали сделку {deal_id}.\nОжидается подтверждение оплаты. Следите за обновлениями в MARKET → Сделки."
                    seller_text = f"🛒 Новая покупка по вашему объявлению!\nТовар: {event.get('listing_title') or 'Лот'}\nСделка: {deal_id}\nПокупатель создал сделку. Ожидается подтверждение оплаты."
                    admin_text = f"🛒 Новая сделка {deal_id}.\nПокупатель: {buyer_id}\nПродавец: {seller_id}\nТовар: {event.get('listing_title') or 'Лот'}"
                elif event_type == "deal_completed":
                    buyer_text = f"✅ Сделка {deal_id} завершена. Спасибо за покупку!"
                    seller_text = f"✅ Покупатель подтвердил получение товара. Сделка {deal_id} завершена.\nЗадача возврата залога: {event.get('refund_task_id') or 'не требуется'}."
                    admin_text = f"✅ Сделка {deal_id} завершена. Задача возврата залога: {event.get('refund_task_id') or 'не требуется'}."
                else:
                    buyer_text = f"🔔 Обновление сделки {deal_id}: {status_label}.\nОткройте MARKET → Сделки, чтобы посмотреть подробности."
                    seller_text = f"🔔 Обновление сделки {deal_id}: {status_label}.\nОткройте MARKET → Сделки, чтобы посмотреть подробности."
                    admin_text = f"Статус сделки {deal_id}: {status_label}."
                for recipient_id, message_text in ((buyer_id, buyer_text), (seller_id, seller_text)):
                    if recipient_id:
                        safe_api(token, "sendMessage", {"chat_id": recipient_id, "text": message_text})
                for admin_id in {int(value) for value in read_json(ADMIN_IDS_FILE, [])}:
                    safe_api(token, "sendMessage", {"chat_id": admin_id, "text": admin_text})
            elif event_type == "refund_task_updated":
                task = event.get("refund_task") if isinstance(event.get("refund_task"), dict) else {}
                seller_id = int(event.get("seller_id") or task.get("seller_id") or 0)
                deal_id = str(event.get("deal_id") or task.get("deal_id") or "")
                refund_status = str(task.get("status") or "")
                refund_labels = {
                    "pending": "ожидает обработки",
                    "processing": "обрабатывается",
                    "paid": "выплачен",
                    "rejected": "отклонён",
                }
                status_label = refund_labels.get(refund_status, refund_status or "обновлён")
                amount_minor = int(task.get("amount_minor") or 0)
                currency = str(task.get("currency") or "")
                amount_scale = 1_000_000_000 if currency == "TON" else 100
                amount_digits = 9 if currency == "TON" else 2
                amount = f"{amount_minor / amount_scale:.{amount_digits}f} {currency}" if currency else str(amount_minor)
                if seller_id:
                    safe_api(token, "sendMessage", {"chat_id": seller_id, "text": f"💸 Обновление возврата залога по сделке {deal_id}: {status_label}.\nСумма: {amount}."})
                admin_text = f"💸 Возврат залога по сделке {deal_id}: {status_label}.\nПродавец: {seller_id}\nСумма: {amount}."
                for admin_id in {int(value) for value in read_json(ADMIN_IDS_FILE, [])}:
                    safe_api(token, "sendMessage", {"chat_id": admin_id, "text": admin_text})
            elif event_type == "deal_message":
                recipient_id = int(event.get("recipient_id") or 0)
                if recipient_id:
                    try:
                        api(token, "sendMessage", {"chat_id": recipient_id, "text": f"💬 Новое сообщение по сделке {event.get('deal_id')}:\n{str(event.get('message') or '')[:300]}\nОткройте MARKET → Сделки, чтобы ответить."})
                    except Exception as error:
                        print(f"Не удалось уведомить участника {recipient_id} о сообщении: {error}")
            elif event_type == "support_request":
                message_text = str(event.get("message") or "").strip()[:2000]
                delivered = 0
                for admin_id in {int(value) for value in read_json(ADMIN_IDS_FILE, [])}:
                    try:
                        api(token, "sendMessage", {"chat_id": admin_id, "text": f"🆘 Обращение в поддержку от пользователя {user_id}\nТип: {str(event.get('category') or 'вопрос')[:40]}\nСделка: {str(event.get('deal_id') or 'не указана')[:64]}\n\n{message_text}"})
                        delivered += 1
                    except Exception as error:
                        print(f"Не удалось передать обращение администратору {admin_id}: {error}")
                reply = "Обращение передано владельцам. Ожидайте ответа." if delivered else "Обращение принято. Владельцы ещё не активировали уведомления; напишите @LumtrixSupport."
                try:
                    api(token, "sendMessage", {"chat_id": user_id, "text": reply})
                except Exception as error:
                    print(f"Не удалось отправить подтверждение обращения пользователю {user_id}: {error}")
            else:
                message = {
                    "from": user,
                    "chat": {"id": user_id, "type": "private"},
                    "web_app_data": {"data": json.dumps(event, ensure_ascii=False)},
                }
                handle_web_app_data(token, message)
            event_file.unlink(missing_ok=True)
        except (json.JSONDecodeError, TypeError, ValueError):
            event_file.unlink(missing_ok=True)


def send_admin_stats(token: str, chat_id: int) -> None:
    orders = read_json(ORDERS_FILE, [])
    new_count = sum(order.get("status") == "новый" for order in orders)
    accepted = sum(order.get("status") == "принят" for order in orders)
    rejected = sum(order.get("status") == "отклонён" for order in orders)
    text = f"Статистика USTORE\n\nВсего заказов: {len(orders)}\nНовые: {new_count}\nПриняты: {accepted}\nОтклонены: {rejected}"
    api(token, "sendMessage", {"chat_id": chat_id, "text": text})


def send_recent_orders(token: str, chat_id: int) -> None:
    orders = read_json(ORDERS_FILE, [])[-10:]
    text = "Последние заказы:\n\n" + "\n".join(order_line(order) for order in reversed(orders)) if orders else "Заказов пока нет."
    api(token, "sendMessage", {"chat_id": chat_id, "text": text})


def handle_callback(token: str, callback: dict) -> None:
    sender = callback.get("from") or {}
    callback_id = callback.get("id")
    if not is_owner(sender):
        safe_api(token, "answerCallbackQuery", {"callback_query_id": callback_id, "text": "Нет доступа", "show_alert": "true"})
        return
    data = callback.get("data") or ""
    seller_match = re.fullmatch(r"seller_(accept|reject):(SA-\d+)", data)
    if seller_match:
        action, application_id = seller_match.groups()
        applications = read_json(APPLICATIONS_FILE, [])
        application = next((item for item in applications if item.get("id") == application_id), None)
        if not application:
            safe_api(token, "answerCallbackQuery", {"callback_query_id": callback_id, "text": "Заявка не найдена", "show_alert": "true"})
            return
        if application.get("status") != "на проверке":
            safe_api(token, "answerCallbackQuery", {"callback_query_id": callback_id, "text": f"Заявка уже обработана: {application.get('status')}", "show_alert": "true"})
            return
        approved = action == "accept"
        application["status"] = "одобрена" if approved else "отклонена"
        application["updated_by"] = int(sender.get("id") or 0)
        write_json(APPLICATIONS_FILE, applications)
        if approved:
            seller_ids = {int(value) for value in read_json(SELLER_IDS_FILE, [])}
            seller_ids.add(int(application.get("user_id") or 0))
            write_json(SELLER_IDS_FILE, sorted(value for value in seller_ids if value))
            db_set_role(int(application.get("user_id") or 0), "seller")
        safe_api(token, "answerCallbackQuery", {"callback_query_id": callback_id, "text": f"Заявка {application['status']}"})
        callback_message = callback.get("message") or {}
        original = callback_message.get("text") or f"Заявка {application_id}"
        api(
            token,
            "editMessageText",
            {
                "chat_id": (callback_message.get("chat") or {}).get("id"),
                "message_id": callback_message.get("message_id"),
                "text": f"{original}\n\nСтатус: {application['status']}",
            },
        )
        if application.get("chat_id"):
            applicant_text = (
                "Ваша заявка продавца одобрена. Откройте MARKET заново."
                if approved
                else "Ваша заявка продавца отклонена. За уточнением обратитесь в @LumtrixSupport."
            )
            reply_markup = None
            current_url = read_miniapp_url()
            if approved and current_url:
                reply_markup = json.dumps(
                    {"inline_keyboard": [[{"text": "🛍 Открыть MARKET", "web_app": {"url": current_url}}]]},
                    ensure_ascii=False,
                )
            try:
                send_branded_photo(
                    token,
                    int(application["chat_id"]),
                    "seller" if approved else "support",
                    applicant_text,
                    reply_markup,
                )
            except Exception as error:
                print(f"Не удалось уведомить заявителя {application.get('user_id')}: {error}")
        return
    listing_match = re.fullmatch(r"listing_(approve|reject):(LT-[A-F0-9]{10})", data)
    if listing_match:
        action, listing_id = listing_match.groups()
        try:
            result = db_moderate_listing(
                int(sender.get("id") or 0),
                listing_id,
                action == "approve",
                "Отклонено администратором",
            )
        except (PermissionError, TypeError, ValueError) as error:
            safe_api(token, "answerCallbackQuery", {"callback_query_id": callback_id, "text": str(error), "show_alert": "true"})
            return
        safe_api(token, "answerCallbackQuery", {"callback_query_id": callback_id, "text": f"Лот: {result['status']}"})
        message = callback.get("message") or {}
        try:
            api(
                token,
                "editMessageReplyMarkup",
                {
                    "chat_id": (message.get("chat") or {}).get("id"),
                    "message_id": message.get("message_id"),
                    "reply_markup": json.dumps({"inline_keyboard": []}),
                },
            )
        except Exception:
            pass
        notify_listing_result(token, listing_id, str(result["status"]))
        return
    match = re.fullmatch(r"order_(accept|reject):(LM-\d+)", data)
    if not match:
        return
    action, order_id = match.groups()
    orders = read_json(ORDERS_FILE, [])
    order = next((item for item in orders if item.get("id") == order_id), None)
    if not order:
        safe_api(token, "answerCallbackQuery", {"callback_query_id": callback_id, "text": "Заказ не найден", "show_alert": "true"})
        return
    if order.get("status") != "новый":
        safe_api(token, "answerCallbackQuery", {"callback_query_id": callback_id, "text": f"Заказ уже обработан: {order.get('status')}", "show_alert": "true"})
        return
    order["status"] = "принят" if action == "accept" else "отклонён"
    order["updated_by"] = int(sender.get("id") or 0)
    write_json(ORDERS_FILE, orders)
    safe_api(token, "answerCallbackQuery", {"callback_query_id": callback_id, "text": f"Заказ {order['status']}"})
    message = callback.get("message") or {}
    original = message.get("text") or f"Заказ {order_id}"
    safe_api(token, "editMessageText", {"chat_id": (message.get("chat") or {}).get("id"), "message_id": message.get("message_id"), "text": f"{original}\n\nСтатус: {order['status']}"})
    if order.get("buyer_chat_id"):
        safe_api(token, "sendMessage", {"chat_id": order["buyer_chat_id"], "text": f"Заказ {order_id}: {order['status']}."})


def run() -> None:
    PRIVATE_DIR.mkdir(exist_ok=True)
    if not ADMIN_IDS_FILE.exists():
        write_json(ADMIN_IDS_FILE, [OWNER_TELEGRAM_ID])
    BOT_PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    token = load_token()
    web_url = read_miniapp_url()
    if not web_url:
        print("Локальный режим: Telegram Mini App URL не настраивается (без туннеля).")
    configure_bot(token, web_url)
    bot = api(token, "getMe")["result"]
    print("\nUSTORE запущен с вашего компьютера")
    print(f"Бот: https://t.me/{bot['username']}")
    print(f"Web App: {web_url}")
    print("Не закрывайте окна BOT и MINI APP.\n")

    offset = 0
    try:
        while True:
            try:
                latest_web_url = read_miniapp_url()
                if latest_web_url and latest_web_url != web_url:
                    web_url = latest_web_url
                    configure_bot(token, web_url)
                    print(f"Кнопка MARKET обновлена: {web_url}")
                process_web_events(token)
                updates = api(
                    token,
                    "getUpdates",
                    {"timeout": 30, "offset": offset, "allowed_updates": json.dumps(["message", "callback_query"])},
                    timeout=40,
                )["result"]
                for update in updates:
                    if update.get("callback_query"):
                        handle_callback(token, update["callback_query"])
                        offset = update["update_id"] + 1
                        continue
                    message = update.get("message") or {}
                    chat = message.get("chat") or {}
                    chat_id = int(chat.get("id") or 0)
                    sender = message.get("from") or {}
                    record_user(sender)
                    text = (message.get("text") or "").strip()
                    owner = register_owner(message)
                    if is_blocked(sender):
                        send_branded_photo(
                            token,
                            chat_id,
                            "support",
                            "⛔ Доступ к USTORE заблокирован. Если это ошибка, обратитесь в @LumtrixSupport.",
                            json.dumps({"remove_keyboard": True}),
                        )
                    elif message.get("web_app_data"):
                        handle_web_app_data(token, message)
                    elif forward_seller_proof(token, message):
                        pass
                    elif text.startswith("/start") or text.startswith("/market"):
                        send_welcome(token, chat_id, web_url, owner or is_owner(sender))
                    elif text.startswith("/support") or text == "💬 Связаться с поддержкой":
                        send_support(token, chat_id)
                    elif text.startswith("/orders") or text == "📦 Мои заказы":
                        send_my_orders(token, chat_id, int(sender.get("id") or 0))
                    elif text.startswith("/buyer") or text == "🛒 Покупателям":
                        send_buyer_guide(token, chat_id)
                    elif text.startswith("/seller") or text == "🏪 Продавцам":
                        send_seller_guide(token, chat_id)
                    elif text == "❓ Частые вопросы":
                        send_faq(token, chat_id)
                    elif text == "🛡 Правила и безопасность":
                        send_rules(token, chat_id)
                    elif (text.startswith("/admin") or text == "⚙️ Админ-панель") and is_owner(sender):
                        send_welcome(token, chat_id, web_url, True)
                    elif text == "📊 Статистика" and is_owner(sender):
                        send_admin_stats(token, chat_id)
                    elif text == "📥 Последние заказы" and is_owner(sender):
                        send_recent_orders(token, chat_id)
                    elif text.startswith("/whoami"):
                        api(token, "sendMessage", {"chat_id": chat_id, "text": f"Ваш Telegram ID: {sender.get('id')}"})
                    elif text.startswith("/admin") or text.startswith("📊") or text.startswith("📥"):
                        api(token, "sendMessage", {"chat_id": chat_id, "text": "Нет доступа."})
                    offset = update["update_id"] + 1
            except (urllib.error.URLError, TimeoutError, RuntimeError, ssl.SSLError) as error:
                print(f"Связь временно потеряна: {error}. Повтор через 5 секунд.")
                time.sleep(5)
    except KeyboardInterrupt:
        print("\nБот остановлен.")


if __name__ == "__main__":
    try:
        run()
    except Exception as error:
        print(f"\nНе удалось запустить: {error}")
        try:
            input("Нажмите Enter, чтобы закрыть окно...")
        except EOFError:
            pass
        sys.exit(1)
