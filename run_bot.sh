#!/usr/bin/env bash
# Запуск Telegram-бота. Токены берёт из .env. Остановка: Ctrl+C.
cd "$(dirname "$0")"
[ -f .env ] || { echo "Нет файла .env: скопируй .env.example в .env и впиши токены"; exit 1; }
[ -x .venv/bin/python ] || { echo "Нет .venv: сначала ./setup.sh"; exit 1; }
# Бот хранит данные отдельно от MCP: локальная база Qdrant открывается только одним процессом за раз.
export HARNESS_DATA_DIR="${HARNESS_DATA_DIR:-$PWD/data-telegram}"
exec .venv/bin/python bot.py
