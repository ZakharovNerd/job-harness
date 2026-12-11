"""Расчёт метрик процесса подбора вакансий из данных бота. Результат: обезличенный снимок для дашборда.

    python scripts/build_metrics.py --data data-telegram --out dashboard/data

Источники (в папке каждого пользователя data-telegram/users/<id>/):
  feedback.json      оценки 👍/👎 с причиной и временем
  seen.json          какие вакансии и когда показаны (одно время = одна подборка)
  events.jsonl       журнал шагов агента (с 11.12.2026): длительность, токены, статус, ошибка
  chat_history.json  история диалога: из неё восстанавливаются вызовы инструментов и ошибки до появления журнала

Обезличивание: id Telegram заменяется на u1, u2…; тексты причин сводятся к категориям; названия вакансий не выгружаются.
Пропуски и ошибки данных: битые строки журнала и записи без времени пропускаются и считаются в meta.json.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# Целевые значения и границы тревоги. Стартовые: калибруются после месяца данных.
TARGETS = {
    "like_rate": {"target": 0.40, "alert": 0.20, "better": "up", "unit": "%"},
    "batch_hit_rate": {"target": 0.70, "alert": 0.40, "better": "up", "unit": "%"},
    "rated_share": {"target": 0.50, "alert": 0.20, "better": "up", "unit": "%"},
    "ndcg10": {"target": 0.75, "alert": 0.60, "better": "up", "unit": ""},
    "minutes_to_first_like": {"target": 30, "alert": 1440, "better": "down", "unit": "мин"},
    "latency_p95_s": {"target": 30, "alert": 60, "better": "down", "unit": "с"},
    "cost_per_like_usd": {"target": 0.10, "alert": 0.30, "better": "down", "unit": "$"},
    "task_success_rate": {"target": 0.95, "alert": 0.85, "better": "up", "unit": "%"},
    "engagement_after_day1": {"target": 0.30, "alert": 0.20, "better": "up", "unit": "%"},
}

REASON_RULES = [
    ("язык", ["немец", "dutch", "язык", "german", "french", "француз"]),
    ("уровень / опыт", ["уровень", "years", "лет", "senior", "опыт"]),
    ("инженерная / прод-роль", ["prod", "инжинер", "инженер", "engineer"]),
    ("research / наука", ["research", "научн", "стат"]),
    ("разметка / AI-тренер", ["размет", "trainer"]),
    ("компания", ["компани"]),
    ("роль не та", ["роль"]),
]


def reason_category(rating: str, reason: str) -> str:
    if rating == "like":
        return ""
    r = (reason or "").lower()
    if not r:
        return "без причины"
    for cat, keys in REASON_RULES:
        if any(k in r for k in keys):
            return cat
    return "другое"


def scrub(text: str) -> str:
    """Убрать из текста ошибки пути и id (дашборд публичный)."""
    text = re.sub(r"/(Users|home)/\S+", "<путь>", text or "")
    return re.sub(r"\d{6,}", "<id>", text)[:300]


def day(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d")


def reconstruct_events(history: list, show_times: list[float], uid: str) -> list[dict]:
    """События до появления журнала: вызовы инструментов из истории диалога. Времени в истории нет,
    поэтому каждому вызову присваивается время ближайшей следующей подборки (точность: до сессии)."""
    out = []
    pending: list[dict] = []
    n_show = sum(1 for m in history if isinstance(m.get("content"), list)
                 for b in m["content"] if b.get("type") == "tool_use" and b["name"] == "show_job")
    k = max(0, len(show_times) - n_show)   # история хранит только последние ходы: привязываем к последним подборкам
    for m in history:
        content = m.get("content")
        if not isinstance(content, list):
            continue
        for b in content:
            if b.get("type") == "tool_use":
                pending.append({"tool": b["name"], "id": b.get("id")})
            elif b.get("type") == "tool_result":
                txt = json.dumps(b.get("content"), ensure_ascii=False)
                call = next((p for p in pending if p["id"] == b.get("tool_use_id")), None)
                if not call:
                    continue
                err = ""
                try:
                    body = json.loads(b["content"]) if isinstance(b.get("content"), str) else {}
                    err = body.get("error", "") if isinstance(body, dict) else ""
                except (ValueError, TypeError):
                    err = "" if '"error"' not in txt[:40] else txt[:300]
                ts = show_times[min(k, len(show_times) - 1)] if show_times else None
                if call["tool"] == "show_job":
                    k += 1
                out.append({"tool_use_id": call["id"], "ts": ts, "user": uid, "task": TASK_BY_TOOL.get(call["tool"], call["tool"]),
                            "stage": f"tool:{call['tool']}", "status": "error" if err else "ok", "error": scrub(err),
                            "source": "история диалога", "trace_id": "-", "duration_ms": None})
    return out


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", default=str(ROOT / "data-telegram"))
    ap.add_argument("--out", default=str(ROOT / "dashboard" / "data"))
    args = ap.parse_args(argv)
    users_dir = Path(args.data) / "users"
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    ratings, shows, evs = [], [], []
    skipped = {"bad_journal_lines": 0, "ratings_without_ts": 0, "ratings_not_in_seen": 0}
    for n, ud in enumerate(sorted(p for p in users_dir.iterdir() if p.is_dir()), 1):
        uid = f"u{n}"
        fb = json.loads((ud / "feedback.json").read_text()) if (ud / "feedback.json").exists() else []
        seen = json.loads((ud / "seen.json").read_text()) if (ud / "seen.json").exists() else {}
        show_times = sorted(set(seen.values()))
        batch_of = {jid: show_times.index(t) + 1 for jid, t in seen.items()}
        for jid, t in seen.items():
            shows.append({"user": uid, "batch": f"{uid}-b{batch_of[jid]}", "ts": t, "date": day(t)})
        for i, e in enumerate(sorted((e for e in fb if e.get("ts")), key=lambda e: e["ts"]), 1):
            if e["job_id"] not in seen:
                skipped["ratings_not_in_seen"] += 1
            ratings.append({"user": uid, "n": i, "ts": e["ts"], "date": day(e["ts"]), "rating": e["rating"],
                            "reason_category": reason_category(e["rating"], e.get("reason", "")),
                            "batch": f"{uid}-b{batch_of[e['job_id']]}" if e["job_id"] in seen else "",
                            "profile_corrected": bool(e.get("applied"))})
        skipped["ratings_without_ts"] += sum(1 for e in fb if not e.get("ts"))
        jpath = ud / "events.jsonl"
        journal: list[dict] = []
        if jpath.exists():
            for line in jpath.read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(line)
                    r.update(user=uid, source="журнал", error=scrub(r.get("error", "")))
                    journal.append(r)
                except ValueError:
                    skipped["bad_journal_lines"] += 1
        evs += journal
        if (ud / "chat_history.json").exists():
            # Шаги, которые уже есть в журнале, из истории не берём: сверка по id вызова инструмента
            # (журнал пишет tool_use_id), а не по времени — у восстановленных шагов время приблизительное.
            # Ходы LLM из истории не восстанавливаются вовсе, поэтому задвоиться они не могут.
            logged = {r.get("tool_use_id") for r in journal if r.get("tool_use_id")}
            rec = reconstruct_events(json.loads((ud / "chat_history.json").read_text()), show_times, uid)
            journal_started = min((r["ts"] for r in journal if r.get("ts")), default=None)
            for e in rec:
                if e["tool_use_id"] in logged:
                    continue
                if journal_started and not logged:
                    # журнал старше tool_use_id: старые записи без id, отсекаем по времени как запасной вариант
                    if e["ts"] is not None and e["ts"] >= journal_started:
                        continue
                evs.append(e)

    for e in evs:
        if e.get("ts"):
            e["date"] = day(e["ts"])
        if e.get("status") == "error":   # классификация по текущим правилам, единая для журнала и истории
            e["error_type"], e["needs_human"] = classify(e.get("error", ""))

    # офлайн-качество ранжирования на золотом наборе
    from job_harness import evaluation as ev
    eval_rows = ev.run_golden() if hasattr(ev, "run_golden") else []

    def write(name, rows, fields):
        with open(out / name, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)

    write("ratings.csv", ratings, ["user", "n", "ts", "date", "rating", "reason_category", "batch", "profile_corrected"])
    write("shows.csv", shows, ["user", "batch", "ts", "date"])
    write("events.csv", evs, ["ts", "date", "user", "trace_id", "task", "stage", "status", "duration_ms", "tokens_in",
                              "tokens_out", "cost_usd", "n_results", "error_type", "needs_human", "error", "source"])
    write("eval.csv", eval_rows, ["variant", "ndcg10", "p5", "mrr", "auc", "embedder"])
    meta = {"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
            "users": len({r["user"] for r in shows}), "ratings": len(ratings), "shown": len(shows),
            "events": len(evs), "skipped": skipped, "targets": TARGETS}
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in meta.items() if k != "targets"}, ensure_ascii=False))


from job_harness.events import TASK_BY_TOOL, classify  # noqa: E402

if __name__ == "__main__":
    main()
