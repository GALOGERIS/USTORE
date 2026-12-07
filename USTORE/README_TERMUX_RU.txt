USTORE v014 — запуск в Termux (Android)

УСТАНОВКА:
  pkg update && pkg upgrade -y
  pkg install python openssh cloudflared unzip -y

ПЕРВЫЙ ЗАПУСК:
  cd ~/LUMTRIX_MARKET_v014
  chmod +x start.sh autostart.sh
  python -m py_compile bot.py miniapp_host.py marketplace_db.py ton_verifier.py
  python -m unittest discover -s tests -v
  bash start.sh

start.sh запускает Mini App и Telegram-бота вместе. Не закрывайте Termux, пока магазин должен работать. Отключите оптимизацию батареи для Termux.

ТОКЕН:
  При первом запуске бот запросит токен BotFather и сохранит его в .private/bot_token.txt. Не отправляйте никому .private.

АДМИНИСТРАТОРЫ:
  Отправьте боту /whoami. Создайте .private/admin_ids.json со списком ID:
  [123456789, 987654321]
  Сохраняйте все действующие ID при редактировании.

ПРОВЕРКА:
  python -m py_compile bot.py miniapp_host.py marketplace_db.py ton_verifier.py
  python -m unittest discover -s tests -v
  node --check web/assets/escrow-ui.js

ВАЖНО:
- Сохраняйте существующую .private при обновлении: там SQLite, токен и настройки.
- Не запускайте второй экземпляр бота одновременно.
- Покупательская оплата не автоматизирована; владелец подтверждает её вручную.
- TON Center проверяет залог продавца, а не оплату покупателя.
- Текущая сборка использует локальный Python API + SQLite. Worker/D1 из описания пользователя в переданном архиве не найден.
- HTTPS-туннель временный, его адрес может меняться.
