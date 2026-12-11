"""Журнал событий агента: по строке JSON на каждый шаг (ход LLM, вызов инструмента, доставка подборки).

Пишется в events.jsonl в папке пользователя. По нему считаются метрики эффективности и надёжности
(scripts/build_metrics.py) и разбираются сбои: trace_id связывает все шаги одного сообщения человека.
"""
from __future__ import annotations

import contextvars
import json
import time
import uuid

from . import core

_TRACE: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace", default=None)

# Цены Claude Sonnet за 1M токенов, $: вход / выход. Для оценки стоимости, не для биллинга.
PRICE_IN, PRICE_OUT = 3.0, 15.0

# Какую задачу человека обслуживает инструмент
TASK_BY_TOOL = {
    "search_jobs": "search", "show_job": "show", "next_job": "show", "get_job_details": "search",
    "rate_job": "rate", "save_profile": "profile", "get_state": "profile", "sample_role": "onboarding",
    "read_url": "read_url", "set_digest": "digest_setup", "export_data": "export",
}

# Ошибки, которые сами не проходят и требуют человека (оператора)
NEEDS_HUMAN = ("already accessed", "занята другим", "authentication", "api key", "401", "403", "credit balance")


def new_trace() -> str:
    t = uuid.uuid4().hex[:12]
    _TRACE.set(t)
    return t


def classify(error: str) -> tuple[str, bool]:
    """Тип ошибки и нужен ли человек."""
    e = error.lower()
    if "already accessed" in e or "занята" in e:
        kind = "storage_locked"
    elif "credit balance" in e or "billing" in e:
        kind = "billing"
    elif "authentication" in e or "api key" in e or "401" in e:
        kind = "auth"
    elif "timeout" in e or "timed out" in e:
        kind = "timeout"
    elif "429" in e or "rate limit" in e or "overloaded" in e:
        kind = "rate_limit"
    elif "himalayas" in e or "connect" in e or "network" in e:
        kind = "source_unavailable"
    elif "validation" in e or "argument" in e:
        kind = "bad_tool_args"
    else:
        kind = "other"
    return kind, any(k in e for k in NEEDS_HUMAN)


def log(task: str, stage: str, status: str = "ok", duration_ms: float = 0, error: str = "", **extra) -> None:
    """Записать событие. Никогда не роняет основной поток: журнал вторичен."""
    try:
        rec = {"ts": round(time.time(), 3), "trace_id": _TRACE.get() or "-", "task": task, "stage": stage,
               "status": status, "duration_ms": round(duration_ms)}
        if error:
            kind, human = classify(error)
            rec.update(error_type=kind, error=error[:300], needs_human=human)
        rec.update(extra)
        path = core.data_dir() / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with core._IO, open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def cost_usd(tokens_in: int, tokens_out: int) -> float:
    return round(tokens_in / 1e6 * PRICE_IN + tokens_out / 1e6 * PRICE_OUT, 6)
