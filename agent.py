"""Мозг для Telegram-бота: цикл «модель + инструменты» поверх тех же инструментов, что видит MCP-клиент.

Инструменты берутся прямо из server.py (единый источник правды), модель вызывается через Anthropic API.
Правила поведения те же (instructions.md) плюс короткая приписка про Telegram.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import core
import server

MODEL = os.environ.get("HARNESS_MODEL", "claude-sonnet-5-5")
MAX_STEPS = 10
HISTORY_LIMIT = 40  # сообщений в истории, старше отбрасываем
HIDDEN_TOOLS = {"next_job"}  # служебный, его вызывает бот сам после каждой оценки

TELEGRAM_NOTE = """

## Особенности Telegram
- Ты общаешься в Telegram. Пиши коротко, обычным текстом без таблиц и без Markdown-заголовков.
- Карточки вакансий и кнопки 👍/👎 рисует бот: когда вызываешь `show_job` с `queue`, человек получит карточки в чате и будет оценивать их кнопками, а следующие карточки бот подставит сам. После `show_job` напиши максимум одну строку.
- `export_data`: бот сам пришлёт файлы в чат, ты скажи одной строкой, что выгрузка отправлена.
- Сообщение «[кнопка] ...» приходит от самого бота, а не от человека: это событие, а не реплика.

## Подборка по расписанию (только в Telegram)
- В онбординге после вопроса про исключения и до показа профиля спроси про регулярную подборку. Как и везде: ОДИН вопрос за сообщение, по порядку:
  1. «Как часто присылать подборки: каждый день, раз в неделю или раз в две недели? Если не нужно, так и скажи: тогда буду подбирать только по твоей просьбе».
  2. Если не каждый день: «В какой день и во сколько?» Если назвал только день, ставь 09:00 и скажи об этом.
  3. «Сколько вакансий в каждой подборке? Обычно 5».
- Получив последний ответ, в том же ходе вызови `set_digest` (frequency, weekday, time, count) и одной строкой скажи, что настроено, взяв текст из поля `text` ответа. Если человек отказался, вызови `set_digest(enabled=false)`: так вопрос больше не повторится. Расписание в итоговый профиль включи одной строкой.
- Если онбординг уже пройден, а `get_state` показывает `digest.configured = false`, один раз предложи настроить подборки теми же тремя вопросами.
- Человек может менять расписание словами в любой момент («присылай по пятницам», «хочу 10 вакансий», «выключи рассылку»): вызывай `set_digest` только с теми полями, что он назвал. Часовой пояс берётся с компьютера, где запущен бот: про него не спрашивай. Сам расписание не придумывай.
"""


def system_prompt() -> str:
    return server.PLAYBOOK + TELEGRAM_NOTE


def _history_path() -> Path:
    return core.data_dir() / "chat_history.json"


def load_history() -> list[dict]:
    p = _history_path()
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else []


def save_history(h: list[dict]) -> None:
    # обрезаем так, чтобы история начиналась с реплики человека, а не с хвоста пары tool_use/tool_result
    h = h[-HISTORY_LIMIT:]
    while h and not (h[0]["role"] == "user" and isinstance(h[0]["content"], str)):
        h = h[1:]
    core.data_dir().mkdir(parents=True, exist_ok=True)
    _history_path().write_text(json.dumps(h, ensure_ascii=False), encoding="utf-8")


async def tool_defs() -> list[dict]:
    return [{"name": t.name, "description": t.description or "", "input_schema": t.inputSchema}
            for t in await server.mcp.list_tools() if t.name not in HIDDEN_TOOLS]


def _blocks(content) -> list[dict]:
    out = []
    for b in content:
        if b.type == "text":
            out.append({"type": "text", "text": b.text})
        elif b.type == "tool_use":
            out.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
    return out


async def run_tool(name: str, args: dict) -> dict:
    try:
        # Инструменты синхронные и ходят в сеть: гоняем их в потоке, чтобы бот не замирал на время поиска
        res = await asyncio.to_thread(lambda: asyncio.run(server.mcp.call_tool(name, args)))
        return json.loads(res[0].text)
    except Exception as e:  # плохие аргументы от модели и т.п.: вернём ей текст ошибки, пусть поправится
        return {"error": f"{type(e).__name__}: {e}"}


async def respond(client, user_text: str, on_tool=None) -> dict:
    """Один ход диалога. Возвращает {"text": ответ, "events": [(tool, args, result), ...]}.
    on_tool(name) вызывается перед каждым инструментом: по нему бот обновляет статус «работаю»."""
    history = load_history()
    history.append({"role": "user", "content": user_text})
    tools = await tool_defs()
    events: list[tuple[str, dict, dict]] = []
    text_parts: list[str] = []
    for _ in range(MAX_STEPS):
        msg = await client.messages.create(
            model=MODEL, max_tokens=2000, system=system_prompt(), tools=tools, messages=history)
        history.append({"role": "assistant", "content": _blocks(msg.content)})
        text_parts += [b.text for b in msg.content if b.type == "text" and b.text.strip()]
        calls = [b for b in msg.content if b.type == "tool_use"]
        if not calls:
            break
        results = []
        for c in calls:
            if on_tool:
                try:
                    await on_tool(c.name)
                except Exception:  # статус не должен ломать ход
                    pass
            out = await run_tool(c.name, dict(c.input))
            events.append((c.name, dict(c.input), out))
            results.append({"type": "tool_result", "tool_use_id": c.id,
                            "content": json.dumps(out, ensure_ascii=False)[:20000]})
        history.append({"role": "user", "content": results})
    else:
        text_parts.append("Не успел закончить за один ход, напиши «дальше».")
    save_history(history)
    return {"text": "\n\n".join(text_parts).strip(), "events": events}
