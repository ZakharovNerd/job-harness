#!/usr/bin/env bash
# Установка: venv, зависимости, самопроверка без сети, подключение к клиенту.
#   ./setup.sh                    поставить и напечатать, как подключить
#   ./setup.sh --claude-desktop   ещё и добавить сервер в конфиг Claude Desktop (с бэкапом)
set -euo pipefail
cd "$(dirname "$0")"
HERE="$(pwd)"

PY=""
for c in python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
    PY="$c"; break
  fi
done
if [ -z "$PY" ]; then
  echo "Нужен Python 3.10+ (например: brew install python@3.12)"; exit 1
fi

"$PY" -m venv .venv
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -r requirements.txt
.venv/bin/python tests/test_core.py | tail -1
.venv/bin/python tests/test_vector.py 2>/dev/null | tail -1
.venv/bin/python tests/test_bot.py 2>/dev/null | tail -1
.venv/bin/python tests/test_digest.py | tail -1
.venv/bin/python tests/test_eval.py 2>/dev/null | tail -1
echo "Скачиваю смысловую модель для поиска (один раз, около 220 МБ)..."
if .venv/bin/python -c "import vector; e = vector.get_embedder(); assert e.semantic; print('Модель готова:', e.name)"; then :; else
  echo "Модель не скачалась: харнесс будет работать на упрощённом поиске по словам. Повтори ./setup.sh при доступе к сети."
fi
.venv/bin/python tests/smoke_mcp.py

if [ "${1:-}" = "--claude-desktop" ]; then
  CFG="$HOME/Library/Application Support/Claude/claude_desktop_config.json"
  HERE="$HERE" CFG="$CFG" .venv/bin/python - <<'PY'
import json, os, shutil
from pathlib import Path

cfg, here = Path(os.environ["CFG"]), os.environ["HERE"]
data = {}
if cfg.exists():
    try:
        data = json.loads(cfg.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError:
        raise SystemExit(f"{cfg} не разобрать как JSON: добавь блок из README вручную")
    shutil.copy(cfg, cfg.with_name(cfg.name + ".bak"))
data.setdefault("mcpServers", {})["job-harness"] = {
    "command": f"{here}/.venv/bin/python",
    "args": [f"{here}/server.py"],
}
cfg.parent.mkdir(parents=True, exist_ok=True)
cfg.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
print(f"Добавил job-harness в {cfg} (бэкап рядом, .bak).")
print("Полностью закрой Claude Desktop (Cmd+Q) и открой заново.")
PY
else
  cat <<EOF

Готово. Подключение:

Claude Desktop (одной командой):  ./setup.sh --claude-desktop
Claude Code:  claude mcp add job-harness -- "$HERE/.venv/bin/python" "$HERE/server.py"
Codex:        codex mcp add job-harness -- "$HERE/.venv/bin/python" "$HERE/server.py"
EOF
fi
