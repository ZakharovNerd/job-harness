"""Проверки расписания подборки (digest.py), без Telegram. Запуск: python tests/test_digest.py"""
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.update(HARNESS_EMBEDDER="hash", HARNESS_VECTOR="0")

import core  # noqa: E402
import digest  # noqa: E402

MON = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)   # понедельник


def fresh():
    core.DATA_DIR = Path(tempfile.mkdtemp()) / "data"


def test_parse_command():
    assert digest.parse_command("") == ("status", {})
    assert digest.parse_command("OFF")[0] == "off" and digest.parse_command("сейчас")[0] == "now"
    assert digest.parse_command("on")[0] == "on"
    assert digest.parse_command("пт 18:30") == ("set", {"weekday": 4, "hour": 18, "minute": 30})
    assert digest.parse_command("Sun 8.05") == ("set", {"weekday": 6, "hour": 8, "minute": 5})
    assert digest.parse_command("10:00") == ("set", {"hour": 10, "minute": 0})
    assert digest.parse_command("25:00")[0] == "error" and digest.parse_command("когда-нибудь")[0] == "error"


def test_due_catch_up_and_no_double_send():
    fresh()
    cfg = {"enabled": True, "weekday": 0, "hour": 9, "minute": 0}
    assert digest.last_occurrence(cfg, MON) == MON.replace(hour=9)
    assert digest.last_occurrence(cfg, MON.replace(hour=8)).day == 23       # сегодняшний срок ещё не наступил
    assert digest.due(cfg, MON)                                             # понедельник 10:00, срок был в 09:00
    assert not digest.due({**cfg, "enabled": False}, MON)
    digest.mark_sent(MON)
    cfg = digest.load() | {"enabled": True}
    assert not digest.due(cfg, MON + timedelta(minutes=5))                  # второй раз в этот срок не шлём
    assert not digest.due(cfg, MON + timedelta(days=3))                     # середина недели: ждём следующий срок
    assert digest.due(cfg, MON + timedelta(days=7))                         # следующий понедельник
    # бот был выключен в срок: вторник утром догоняем, среду уже нет
    cfg = {"enabled": True, "weekday": 0, "hour": 9, "minute": 0}
    assert digest.due(cfg, MON + timedelta(days=1)) and not digest.due(cfg, MON + timedelta(days=2))


def test_apply_starts_clean_and_failures_back_off():
    fresh()
    cfg = digest.apply("set", {"weekday": MON.weekday(), "hour": 9, "minute": 0})
    assert cfg["enabled"] and not digest.due(cfg, digest.now_local())      # новое расписание не срабатывает «задним числом»
    assert digest.apply("off", {})["enabled"] is False
    digest.apply("on", {})
    assert digest.mark_failed(MON) is False and digest.load()["retry_at"] > MON.timestamp()
    cfg = digest.load() | {"last_sent": 0}
    assert not digest.due(cfg, MON)                                         # ждём 30 минут до повтора
    assert digest.due(cfg, MON + timedelta(minutes=31))
    assert digest.mark_failed(MON) is False
    assert digest.mark_failed(MON) is True                                  # три неудачи: срок пропускаем
    assert "last_sent" in digest.load() and "retry_at" not in digest.load()


def test_describe_mentions_day_and_time():
    t = digest.describe({"enabled": True, "weekday": 4, "hour": 18, "minute": 5}, MON)
    assert "пятницу" in t and "18:05" in t and "/digest off" in t
    assert "выключена" in digest.describe({"enabled": False})


def test_configure_from_conversation_validates_and_describes():
    fresh()
    assert digest.summary()["configured"] is False and digest.summary()["enabled"] is False
    r = digest.configure(frequency="weekly", weekday="пятница", time="18:30", count=8)
    assert r["configured"] and r["enabled"] and r["weekday"] == "пятницу" and r["time"] == "18:30" and r["count"] == 8
    assert "каждую неделю, в пятницу в 18:30" in r["text"] and "по 8" in r["text"]
    r = digest.configure(frequency="daily", time="08:00")
    assert "каждый день в 08:00" in r["text"] and digest.load()["count"] == 8    # не названное остаётся прежним
    r = digest.configure(weekday="вторник")                                      # назвали день: значит не «каждый день»
    assert digest.load()["frequency"] == "weekly" and "вторник" in r["text"]
    assert digest.configure(enabled=False)["enabled"] is False
    assert digest.summary()["configured"] is True                                # отказ тоже считается настройкой
    for bad in ({"frequency": "иногда"}, {"weekday": "послезавтра"}, {"time": "25:00"}, {"count": 0}, {"count": 16}, {"count": "много"}):
        try:
            digest.configure(**bad)
            raise AssertionError(bad)
        except core.HarnessError:
            pass


def test_daily_and_biweekly_schedules():
    fresh()
    daily = {"enabled": True, "frequency": "daily", "weekday": 0, "hour": 9, "minute": 0}
    assert digest.last_occurrence(daily, MON) == MON.replace(hour=9)
    assert digest.last_occurrence(daily, MON.replace(hour=8)).day == 29           # утренний срок ещё не наступил
    assert digest.due(daily, MON) and digest.due(daily, MON + timedelta(days=1))
    digest.mark_sent(MON)
    assert not digest.due(digest.load() | daily, MON + timedelta(hours=2))
    assert digest.due(digest.load() | daily, MON + timedelta(days=1))
    fresh()
    bi = {"enabled": True, "frequency": "biweekly", "weekday": 0, "hour": 9, "minute": 0}
    assert digest.due(bi, MON)
    digest.mark_sent(MON)
    cfg = digest.load() | bi
    assert not digest.due(cfg, MON + timedelta(days=7))                              # через неделю ещё рано
    assert digest.due(cfg, MON + timedelta(days=14))                                 # через две пора


if __name__ == "__main__":
    names = [n for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for n in names:
        globals()[n]()
        print("ok ", n)
    print(f"\nПроверки расписания пройдены: {len(names)}")
