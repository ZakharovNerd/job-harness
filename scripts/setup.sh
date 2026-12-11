#!/usr/bin/env bash
# Установка: venv, зависимости, смысловая модель, подключение к клиенту.
#   ./scripts/setup.sh                    поставить и напечатать, как подключить
#   ./scripts/setup.sh --claude-desktop   ещё и добавить сервер в конфиг Claude Desktop (с бэкапом)
set -euo pipefail
cd "$(dirname "$0")/.."
HERE="$(pwd)"

PY=""
for c in python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
    PY="$c"; break
  fi
done
[ -n "$PY" ] || { echo "Нужен Python 3.10+ (например: brew install python@3.12)"; exit 1; }

"$PY" -m venv .venv
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -e ".[dev]"
.venv/bin/python -m pytest

echo "Скачиваю смысловую модель для поиска (один раз, около 220 МБ)..."
.venv/bin/python -c "from job_harness import vector; e = vector.get_embedder(); assert e.semantic; print('Модель готова:', e.name)" \
  || echo "Модель не скачалась: поиск будет по словам. Повтори скрипт при доступе к сети."

MCP="$HERE/.venv/bin/job-harness-mcp"
if [ "${1:-}" = "--claude-desktop" ]; then
  CFG="$HOME/Library/Application Support/Claude/claude_desktop_config.json"
  CFG="$CFG" MCP="$MCP" .venv/bin/python - <<'PY'
import json, os, shutil
from pathlib import Path

cfg, mcp = Path(os.environ["CFG"]), os.environ["MCP"]
data = {}
if cfg.exists():
    try:
        data = json.loads(cfg.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError:
        raise SystemExit(f"{cfg} не разобрать как JSON: добавь блок вручную")
    shutil.copy(cfg, cfg.with_name(cfg.name + ".bak"))
data.setdefault("mcpServers", {})["job-harness"] = {"command": mcp}
cfg.parent.mkdir(parents=True, exist_ok=True)
cfg.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
print(f"Добавил job-harness в {cfg} (бэкап рядом, .bak). Закрой Claude Desktop (Cmd+Q) и открой заново.")
PY
else
  cat <<MSG

Готово. Подключение:
  Claude Desktop:  ./scripts/setup.sh --claude-desktop
  Claude Code:     claude mcp add job-harness -- "$MCP"
  Codex:           codex mcp add job-harness -- "$MCP"
  Telegram-бот:    cp .env.example .env, впиши токены, затем make bot
MSG
fi
