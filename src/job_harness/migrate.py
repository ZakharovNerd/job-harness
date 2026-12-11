"""Перенос данных старого одноместного бота в папку конкретного пользователя.

Раньше бот хранил профиль, оценки и историю одного владельца прямо в data-telegram/. Теперь у каждого человека своя
папка data-telegram/users/<id>, а файлы в корне не читаются (чтобы не попасть чужому). Этот скрипт переносит старые
файлы человеку, которому они принадлежат.

    job-harness-migrate <id пользователя Telegram> [--data data-telegram]

Бот на это время нужно остановить. Старые файлы переносятся (не копируются); owner.json удаляется.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

from . import core

PERSONAL = ["profile", "feedback", "jobs", "seen", "queue", "digest", "chat_history", "index_meta"]
FOLDERS = ["qdrant", "exports"]


def migrate(data_dir: Path, user_id: int, force: bool = False) -> list[str]:
    data_dir = Path(data_dir)
    target = data_dir / "users" / str(int(user_id))
    legacy = [f"{n}.json" for n in PERSONAL if (data_dir / f"{n}.json").exists()] + [f for f in FOLDERS if (data_dir / f).is_dir()]
    if not legacy:
        return []
    if target.exists() and any(target.iterdir()) and not force:
        raise SystemExit(f"В {target} уже есть данные. Если точно хочешь перезаписать, добавь --force.")
    target.mkdir(parents=True, exist_ok=True)
    moved = []
    for name in legacy:
        dst = target / name
        if dst.exists():
            shutil.rmtree(dst) if dst.is_dir() else dst.unlink()
        shutil.move(str(data_dir / name), str(dst))
        moved.append(name)
    owner = data_dir / "owner.json"
    if owner.exists():
        owner.unlink()
    return moved


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("user_id", type=int, help="id пользователя Telegram, которому принадлежат старые данные")
    ap.add_argument("--data", default=os.environ.get("HARNESS_DATA_DIR") or str(core.DATA_DIR.parent / "data-telegram"))
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    moved = migrate(Path(a.data), a.user_id, a.force)
    print(f"Перенесено в {Path(a.data) / 'users' / str(a.user_id)}: {', '.join(moved)}" if moved else "Старых данных в корне нет, переносить нечего.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
