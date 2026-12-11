"""Подборка по расписанию: раз в неделю бот сам присылает новые вакансии.

Логика расписания не зависит от Telegram: ядро решает «пора ли», бот только доставляет. Состояние лежит
в data/digest.json: день недели, время, включено ли, когда последний раз отправлено. Если бот был выключен
в нужный момент, при запуске он догонит подборку (в пределах 36 часов), позже ждёт следующего срока.
Часовой пояс: HARNESS_TZ (например Europe/Madrid), иначе часовой пояс этого компьютера.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone

from . import core

DAYS = {
    "пн": 0, "пон": 0, "понедельник": 0, "mon": 0, "monday": 0,
    "вт": 1, "вто": 1, "вторник": 1, "tue": 1, "tuesday": 1,
    "ср": 2, "сре": 2, "среда": 2, "wed": 2, "wednesday": 2,
    "чт": 3, "чет": 3, "четверг": 3, "thu": 3, "thursday": 3,
    "пт": 4, "пят": 4, "пятница": 4, "fri": 4, "friday": 4,
    "сб": 5, "суб": 5, "суббота": 5, "sat": 5, "saturday": 5,
    "вс": 6, "вос": 6, "воскресенье": 6, "sun": 6, "sunday": 6,
}
DAY_NAMES = ["понедельник", "вторник", "среду", "четверг", "пятницу", "субботу", "воскресенье"]
SIZE_DEFAULT = 5  # вакансий в подборке по умолчанию
FREQ = {
    "daily": "daily", "ежедневно": "daily", "каждый день": "daily",
    "weekly": "weekly", "еженедельно": "weekly", "раз в неделю": "weekly",
    "biweekly": "biweekly", "раз в две недели": "biweekly", "раз в 2 недели": "biweekly", "каждые две недели": "biweekly",
}
DEFAULT = {"enabled": False, "frequency": "weekly", "weekday": 0, "hour": 9, "minute": 0, "count": SIZE_DEFAULT}
MAX_COUNT = 15
CATCH_UP = timedelta(hours=36)
RETRY_AFTER = timedelta(minutes=30)
MAX_FAILS = 3


def now_local() -> datetime:
    name = os.environ.get("HARNESS_TZ")
    if name:
        try:
            from zoneinfo import ZoneInfo
            return datetime.now(ZoneInfo(name))
        except Exception:
            pass
    return datetime.now(timezone.utc).astimezone()


def load() -> dict:
    return {**DEFAULT, **core._read("digest", {})}


def save(cfg: dict) -> None:
    core._write("digest", cfg)


def _when(cfg: dict) -> str:
    t = f"в {cfg['hour']:02d}:{cfg['minute']:02d}"
    if cfg.get("frequency") == "daily":
        return f"каждый день {t}"
    if cfg.get("frequency") == "biweekly":
        return f"раз в две недели, в {DAY_NAMES[cfg['weekday']]} {t}"
    return f"каждую неделю, в {DAY_NAMES[cfg['weekday']]} {t}"


def describe(cfg: dict, now: datetime | None = None) -> str:
    if not cfg.get("enabled"):
        return ("Подборка по расписанию выключена. Скажи мне словами, как часто, в какой день и сколько вакансий "
                "присылать, или командой: /digest on, /digest пн 10:00")
    now = now or now_local()
    return (f"Присылаю подборку {_when(cfg)} ({now.tzname() or 'местное время'}), по {cfg.get('count', SIZE_DEFAULT)} "
            "вакансий. Сейчас: /digest now. Выключить: /digest off. Изменить можно словами или командой.")


def summary() -> dict:
    """Для get_state: что настроено и спрашивал ли уже человека про расписание."""
    cfg = load()
    return {"configured": "enabled" in core._read("digest", {}), "enabled": cfg["enabled"], "frequency": cfg["frequency"],
            "weekday": DAY_NAMES[cfg["weekday"]], "time": f"{cfg['hour']:02d}:{cfg['minute']:02d}", "count": cfg["count"],
            "text": describe(cfg)}


def configure(enabled: bool | None = None, frequency: str | None = None, weekday: str | int | None = None,
              time: str | None = None, count: int | None = None) -> dict:
    """Настроить подборку по расписанию (вызывается агентом из разговора). Любое поле расписания включает её,
    если явно не передано enabled=False. Ошибки значений: core.HarnessError с понятным текстом."""
    cfg = load()
    fields: dict = {}
    if frequency is not None:
        f = FREQ.get(str(frequency).strip().lower())
        if not f:
            raise core.HarnessError("frequency: daily (каждый день), weekly (раз в неделю) или biweekly (раз в две недели)")
        fields["frequency"] = f
    if weekday is not None:
        key = str(weekday).strip().lower()
        if key in DAYS:
            fields["weekday"] = DAYS[key]
        elif key.isdigit() and 0 <= int(key) <= 6:
            fields["weekday"] = int(key)
        else:
            raise core.HarnessError("weekday: день недели, например «понедельник», «пт», «sunday»")
    if time is not None:
        m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", str(time).strip())
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            raise core.HarnessError("time: время в формате ЧЧ:ММ, например 09:30")
        fields.update(hour=int(m.group(1)), minute=int(m.group(2)))
    if count is not None:
        try:
            n = int(count)
        except (TypeError, ValueError):
            n = 0
        if not 1 <= n <= MAX_COUNT:
            raise core.HarnessError(f"count: число вакансий в подборке от 1 до {MAX_COUNT}")
        fields["count"] = n
    if fields.get("weekday") is not None and not fields.get("frequency") and cfg["frequency"] == "daily":
        fields["frequency"] = "weekly"   # назвали день недели: значит, не «каждый день»
    if enabled is False:
        cfg["enabled"] = False
    else:
        cfg.update(fields)
        if enabled or fields:
            cfg["enabled"] = True
            cfg["last_sent"] = now_local().timestamp()   # первая подборка по новому расписанию, а не «задним числом»
            cfg.pop("retry_at", None)
            cfg.pop("fails", None)
    save(cfg)
    return summary()


def parse_command(arg: str) -> tuple[str, dict]:
    """Разбор аргументов /digest. Возвращает (действие, поля): status | on | off | now | set | error."""
    a = (arg or "").strip().lower()
    if not a:
        return "status", {}
    if a in ("off", "выкл", "выключить", "стоп", "stop"):
        return "off", {}
    if a in ("now", "сейчас", "send"):
        return "now", {}
    if a in ("on", "вкл", "включить"):
        return "on", {}
    fields: dict = {}
    for tok in a.replace(",", " ").split():
        m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", tok)
        if m:
            h, mi = int(m.group(1)), int(m.group(2))
            if h > 23 or mi > 59:
                return "error", {"msg": f"Время «{tok}» не похоже на часы и минуты. Пример: /digest пн 10:00"}
            fields.update(hour=h, minute=mi)
        elif tok in DAYS:
            fields["weekday"] = DAYS[tok]
        elif tok in ("daily", "ежедневно", "weekly", "еженедельно", "biweekly"):
            fields["frequency"] = FREQ[tok]
        else:
            return "error", {"msg": f"Не понял «{tok}». Примеры: /digest on, /digest пн 10:00, /digest off, /digest now"}
    return "set", fields


def apply(action: str, fields: dict) -> dict:
    cfg = load()
    if action == "off":
        cfg["enabled"] = False
    elif action in ("on", "set"):
        cfg.update(fields)
        if "weekday" in fields and "frequency" not in fields and cfg["frequency"] == "daily":
            cfg["frequency"] = "weekly"
        cfg["enabled"] = True
        # новое расписание начинает с чистого листа: иначе «пт 10:00» в пятницу в 11:00 сразу сработало бы
        cfg["last_sent"] = now_local().timestamp()
        cfg.pop("retry_at", None)
        cfg.pop("fails", None)
    save(cfg)
    return cfg


def last_occurrence(cfg: dict, now: datetime) -> datetime:
    """Последний срок расписания, который уже наступил."""
    occ = now.replace(hour=cfg["hour"], minute=cfg["minute"], second=0, microsecond=0)
    if cfg.get("frequency") == "daily":
        return occ - timedelta(days=1) if occ > now else occ
    occ -= timedelta(days=(now.weekday() - cfg["weekday"]) % 7)
    if occ > now:
        occ -= timedelta(days=7)
    return occ


def due(cfg: dict, now: datetime) -> bool:
    if not cfg.get("enabled"):
        return False
    occ = last_occurrence(cfg, now)
    if now - occ > CATCH_UP:
        return False
    if (cfg.get("last_sent") or 0) >= occ.timestamp():
        return False
    if cfg.get("frequency") == "biweekly" and occ.timestamp() - (cfg.get("last_digest") or 0) < 13 * 86400:
        return False   # раз в две недели: прошлая подборка была слишком недавно
    return now.timestamp() >= (cfg.get("retry_at") or 0)


def mark_sent(now: datetime, delivered: bool = True) -> None:
    cfg = load()
    cfg.update(last_sent=now.timestamp())
    if delivered:
        cfg["last_digest"] = now.timestamp()
    cfg.pop("retry_at", None)
    cfg.pop("fails", None)
    save(cfg)


def mark_failed(now: datetime) -> bool:
    """Отложить повтор. True, если попытки кончились и этот срок пропускаем."""
    cfg = load()
    cfg["fails"] = cfg.get("fails", 0) + 1
    if cfg["fails"] >= MAX_FAILS:
        save(cfg)
        mark_sent(now, delivered=False)
        return True
    cfg["retry_at"] = (now + RETRY_AFTER).timestamp()
    save(cfg)
    return False


def pick(n: int = SIZE_DEFAULT) -> dict:
    """Собрать подборку: первая карточка сразу, остальные в очередь (бот подтянет их после оценок).
    {"done": True}, если новых подходящих вакансий нет. Бросает core.HarnessError при сбое источника."""
    found = core.search(limit=n)["jobs"]
    if not found:
        return {"done": True}
    core._write("queue", [{"job_id": j["id"], "why": "", "risk": ""} for j in found[1:]])
    card = core._job_card(found[0]["id"])
    card["queue_left"] = len(found) - 1
    card["total"] = len(found)
    return card
