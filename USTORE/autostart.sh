#!/data/data/com.termux/files/usr/bin/bash
# Запуск из любой папки: использует каталог, в котором лежит сам скрипт.
cd "$(dirname "$0")" || exit 1
mkdir -p .private

find_pid() {
    for p in /proc/[0-9]*; do
        [ -r "$p/cmdline" ] || continue
        args=$(tr '\0' ' ' < "$p/cmdline" 2>/dev/null)
        case "$args" in
            *"$PWD/miniapp_host.py"*) echo "${p##*/}"; return 0 ;;
        esac
    done
    return 1
}

HOST_PID=$(find_pid || true)
if [ -z "$HOST_PID" ]; then
    rm -f .private/miniapp_url.json
    nohup python -u "$PWD/miniapp_host.py" >> .private/miniapp.log 2>&1 </dev/null &
    HOST_PID=$!
    echo "$HOST_PID" > .private/autostart_miniapp.pid
    echo "Mini App запускается..."
else
    echo "Mini App уже работает: PID $HOST_PID"
fi

READY=0
for i in $(seq 1 120); do
    if [ ! -d "/proc/$HOST_PID" ]; then HOST_PID=$(find_pid || true); fi
    if [ -n "$HOST_PID" ] && [ -f .private/miniapp_url.json ]; then
        if python -c 'import json,urllib.request; u=json.load(open(".private/miniapp_url.json"))["url"].rstrip("/"); r=urllib.request.urlopen(u+"/api/status",timeout=5); assert r.status==200' >/dev/null 2>&1; then READY=1; break; fi
    fi
    sleep 2
done
if [ "$READY" -ne 1 ]; then
    echo "HTTPS-адрес не прошёл проверку за 240 секунд. Бот не запущен."
    tail -25 .private/miniapp.log 2>/dev/null
    exit 1
fi

URL=$(python -c 'import json; print(json.load(open(".private/miniapp_url.json"))["url"])')
echo "Mini App готова: $URL"
BOT_PID=""
for p in /proc/[0-9]*; do
    [ -r "$p/cmdline" ] || continue
    args=$(tr '\0' ' ' < "$p/cmdline" 2>/dev/null)
    case "$args" in *"$PWD/bot.py"*) BOT_PID="${p##*/}"; break ;; esac
done
if [ -z "$BOT_PID" ]; then
    nohup python -u "$PWD/bot.py" >> .private/bot.log 2>&1 </dev/null &
    echo "$!" > .private/autostart_bot.pid
    echo "Telegram-бот запускается."
else
    echo "Telegram-бот уже работает: PID $BOT_PID"
fi
echo "LUMTRIX MARKET v014: автозапуск выполнен."
