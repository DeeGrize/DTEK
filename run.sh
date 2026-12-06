#!/bin/sh
# Запуск бота графиков ДТЭК на сервере из cron:
#   */5 * * * * /home/ubuntu/dtek-bot/run.sh
# Настройки лежат в .env рядом (шаблон: .env.example).
cd "$(dirname "$0")" || exit 1
[ -f .env ] || exit 0
set -a; . ./.env; set +a
# Пока токен и chat_id не вписаны, ничего не делаем.
[ -n "$TELEGRAM_TOKEN" ] && [ -n "$CHAT_ID" ] || exit 0
# Состояние сервера хранится отдельно от state.json в git, чтобы git pull не конфликтовал.
export STATE_FILE="${STATE_FILE:-$PWD/server-state.json}"
# Не даём двум запускам наложиться.
exec 9>.lock
flock -n 9 || exit 0
# Не даём логу разрастись больше ~1 МБ.
if [ -f monitor.log ] && [ "$(wc -c < monitor.log)" -gt 1000000 ]; then
  tail -n 2000 monitor.log > monitor.log.tmp && mv monitor.log.tmp monitor.log
fi
python3 monitor.py 2>&1 | while IFS= read -r line; do
  echo "$(date '+%F %T') $line"
done >> monitor.log
