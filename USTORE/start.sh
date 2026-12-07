#!/data/data/com.termux/files/usr/bin/bash
cd "$(dirname "$0")" || exit 1

echo "================================"
echo "       LUMTRIX MARKET v014"
echo "================================"
mkdir -p .private
export LUMTRIX_ENABLE_TUNNEL=1

if [ ! -s .private/bot_token.txt ]; then
    printf "Вставь токен Telegram-бота: "
    read -rs BOT_TOKEN
    echo
    if [ -z "$BOT_TOKEN" ]; then
        echo "Ошибка: токен пустой."
        exit 1
    fi
    printf '%s' "$BOT_TOKEN" > .private/bot_token.txt
    chmod 600 .private/bot_token.txt
    unset BOT_TOKEN
else
    echo "Существующий токен найден — оставляю его без изменений."
fi

echo "[1/2] Запускаю Mini App..."
python miniapp_host.py &
WEB_PID=$!

sleep 3

if ! kill -0 "$WEB_PID" 2>/dev/null; then
    echo "Mini App не запустился. Проверь ошибку выше."
    exit 1
fi

echo "[2/2] Запускаю Telegram-бота..."
trap 'kill "$WEB_PID" 2>/dev/null' EXIT INT TERM
python bot.py
