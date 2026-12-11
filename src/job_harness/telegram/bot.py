"""Telegram-адаптер: тонкий слой над ядром (core) и мозгом (agent).

Запуск: job-harness-bot (токены в .env). Бот многопользовательский: у каждого человека свои данные,
круг допустимых id ограничивается HARNESS_ALLOWED_IDS.
"""
from __future__ import annotations

import asyncio
import contextvars
import html
import io
import logging
import os
from pathlib import Path

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import BotCommand, CallbackQuery, ForceReply, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .. import core, digest, documents, events
from . import agent

log = logging.getLogger("job-harness-bot")
SLOTS = 3  # сколько карточек показываем разом, следующие после оценки всех
REASON_CHIPS = ["Роль", "Компания", "Уровень", "Условия", "Сфера"]
STATUS = {  # что показываем, пока работает инструмент
    "search_jobs": "⏳ Ищу вакансии, это займёт до минуты…",
    "sample_role": "⏳ Смотрю, что требуют в таких ролях…",
    "read_url": "⏳ Читаю страницу…",
    "save_profile": "⏳ Сохраняю профиль…",
    "get_job_details": "⏳ Читаю вакансию…",
    "export_data": "⏳ Готовлю выгрузку…",
    "show_job": "⏳ Готовлю карточки…",
}
THINKING = "⏳ Думаю…"


def friendly_error(e: Exception) -> str:
    """Понятное человеку объяснение сбоя API вместо имени исключения."""
    name, msg = type(e).__name__.lower(), str(e).lower()
    if "auth" in name or "permission" in name or "api_key" in msg:
        return "Не получилось ответить: ключ Anthropic не подошёл. Проверь ANTHROPIC_API_KEY в .env и перезапусти бота."
    if "ratelimit" in name or "429" in msg:
        return "Anthropic просит подождать (лимит запросов). Напиши то же самое через минуту."
    if "overloaded" in msg or "529" in msg or "timeout" in name or "connection" in name or "internalserver" in name:
        return "Сервис Anthropic сейчас недоступен или отвечает слишком долго. Я уже пробовал несколько раз; напиши ещё раз через минуту."
    if "credit" in msg or "billing" in msg:
        return "На счёте Anthropic API закончились средства. Пополни баланс в console.anthropic.com."
    return f"Не получилось ответить: {type(e).__name__}. Подробности в терминале, где запущен бот."


# ---------- карточка ----------

def card_text(c: dict) -> str:
    e = html.escape
    lines = [f"<b>{e(c['title'])}</b>", e(c["company"]), ""]
    if c.get("what"):
        lines += [e(c["what"]), ""]
    if c.get("why"):
        lines.append(f"Почему подходит: {e(c['why'])}")
    if c.get("risk"):
        lines.append(f"Риск: {e(c['risk'])}")
    if c.get("why") or c.get("risk"):
        lines.append("")
    meta = f"{e(c['level'])} · {e(c['salary'])} · {e(c['location'])}"
    url = c.get("url") or ""
    if url.startswith(("http://", "https://")):
        meta += f' · <a href="{e(url, quote=True)}">ссылка</a>'
    lines.append(meta)
    return "\n".join(lines)


def kb_rate(job_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="👍 Нравится", callback_data=f"l:{job_id}"),
        InlineKeyboardButton(text="👎 Не то", callback_data=f"d:{job_id}")]])


def kb_reasons(job_id: str) -> InlineKeyboardMarkup:
    chips = [InlineKeyboardButton(text=t, callback_data=f"c:{job_id}:{i}") for i, t in enumerate(REASON_CHIPS)]
    return InlineKeyboardMarkup(inline_keyboard=[
        chips[:3], chips[3:], [InlineKeyboardButton(text="Без причины", callback_data=f"n:{job_id}")]])


def split_text(t: str, n: int = 3900) -> list[str]:
    out = []
    while len(t) > n:
        cut = t.rfind("\n", 0, n)
        cut = cut if cut > n // 2 else n
        out.append(t[:cut])
        t = t[cut:].lstrip()
    return out + ([t] if t else [])


# ---------- доступ и пользователи ----------
# Бот многопользовательский: у каждого человека своя папка данных (core.user_context), своя сессия в памяти.
# Список допустимых id можно ограничить в .env: HARNESS_ALLOWED_IDS=123456,789012 (иначе бот открыт всем,
# и каждый тратит ваш ключ Anthropic).

def allowed_ids() -> set[int] | None:
    raw = os.environ.get("HARNESS_ALLOWED_IDS", "")
    ids = {int(x) for x in raw.replace(";", ",").replace(" ", ",").split(",") if x.strip().lstrip("-").isdigit()}
    return ids or None


def is_allowed(chat_id: int) -> bool:
    ids = allowed_ids()
    return ids is None or chat_id in ids


# ---------- диспетчер ----------

class Session:
    """Состояние чата в памяти: что показано и какая оценка ждёт причину."""
    def __init__(self):
        self.batch: set[str] = set()          # id карточек текущей тройки без оценки
        self.awaiting_reason: str | None = None
        self.prompt_id: int | None = None      # сообщение «Что не так?» с полем ввода
        self.lock = asyncio.Lock()


_SESSION: contextvars.ContextVar = contextvars.ContextVar("harness_session", default=None)


class _Current:
    """`s.batch`, `s.lock` и т.д. всегда относятся к сессии человека, чьё сообщение сейчас обрабатывается."""
    def __getattr__(self, name):
        return getattr(_SESSION.get(), name)

    def __setattr__(self, name, value):
        setattr(_SESSION.get(), name, value)


class UserScope(BaseMiddleware):
    """Каждое обновление обрабатывается в контексте своего человека: его папка данных и его сессия.
    Чужие чаты (группы, каналы) и не из списка допустимых отсекаются здесь."""
    def __init__(self, sessions: dict):
        self.sessions = sessions

    async def __call__(self, handler, event, data):
        msg = event if isinstance(event, Message) else getattr(event, "message", None)
        chat = msg.chat if msg else None
        chat_id = chat.id if chat else event.from_user.id
        if chat is not None and chat.type != "private":
            return None
        if not is_allowed(chat_id):
            log.warning("Отказано пользователю %s: его нет в HARNESS_ALLOWED_IDS", chat_id)
            if isinstance(event, Message):
                await event.answer(f"Это закрытый бот. Твой id: {chat_id}. Передай его владельцу, чтобы тебя добавили.")
            return None
        session = self.sessions.setdefault(chat_id, Session())
        token = _SESSION.set(session)
        try:
            with core.user_context(chat_id):
                return await handler(event, data)
        finally:
            _SESSION.reset(token)


def build_dispatcher(client) -> Dispatcher:
    r = Router()
    sessions: dict[int, Session] = {}
    s = _Current()
    r.message.outer_middleware(UserScope(sessions))
    r.callback_query.outer_middleware(UserScope(sessions))

    async def say(bot: Bot, chat_id: int, text: str):
        for part in split_text(text):
            await bot.send_message(chat_id, part)

    async def send_card(bot: Bot, chat_id: int, card: dict):
        await bot.send_message(chat_id, card_text(card), parse_mode="HTML", reply_markup=kb_rate(card["id"]),
                               disable_web_page_preview=True)
        s.batch.add(card["id"])

    async def send_next_batch(bot: Bot, chat_id: int, first: dict | None = None) -> int:
        cards = [first] if first else []
        while len(cards) < SLOTS:
            nx = await asyncio.to_thread(core.next_job)  # может искать в сети
            if nx.get("done"):
                break
            cards.append(nx)
        for c in cards:
            await send_card(bot, chat_id, c)
        return len(cards)

    async def handle_events(bot: Bot, chat_id: int, events):
        for name, _args, res in events:
            if name == "show_job" and "title" in res:
                await send_next_batch(bot, chat_id, first=res)
            elif name == "save_profile" and res.get("feedback_marked_applied") and res.get("changes"):
                await bot.send_message(chat_id, "🔧 Учёл твои причины и поправил профиль:\n"
                                       + "\n".join("• " + c for c in res["changes"]))
            elif name == "export_data" and res.get("saved"):
                for key in ("markdown", "json"):
                    if res.get(key) and Path(res[key]).exists():
                        await bot.send_document(chat_id, FSInputFile(res[key]))

    async def keep_typing(bot: Bot, chat_id: int):
        while True:  # индикатор «печатает…» живёт около 5 секунд, обновляем
            try:
                await bot.send_chat_action(chat_id, "typing")
            except Exception:
                pass
            await asyncio.sleep(4)

    async def ask_agent(bot: Bot, chat_id: int, text: str, quiet: bool = False):
        async with s.lock:
            status = None
            shown = THINKING
            try:
                status = await bot.send_message(chat_id, THINKING)
            except Exception:
                log.debug("status send failed", exc_info=True)
            typing = asyncio.create_task(keep_typing(bot, chat_id))
            await asyncio.sleep(0)  # сразу отправить первое «печатает…»

            async def on_tool(name: str):
                nonlocal shown
                new = STATUS.get(name)
                if status and new and new != shown:
                    shown = new
                    await bot.edit_message_text(new, chat_id=chat_id, message_id=status.message_id)

            try:
                try:
                    out = await agent.respond(client, text, on_tool=on_tool)
                except Exception as e:
                    log.exception("agent failed")
                    if not getattr(e, "journaled", False):   # сбой LLM уже записан агентом, не считаем дважды
                        events.log("dialog", "agent", "error", 0, f"{type(e).__name__}: {e}", user_visible=True)
                    out = {"text": friendly_error(e), "events": []}
            finally:
                typing.cancel()
                if status:
                    try:
                        await bot.delete_message(chat_id, status.message_id)
                    except Exception:
                        log.debug("status delete failed", exc_info=True)
            await handle_events(bot, chat_id, out["events"])
            told = any(n == "save_profile" and r.get("changes") and r.get("feedback_marked_applied") for n, _, r in out["events"])
            if out["text"] and not (quiet and told):  # при тихом режиме достаточно сообщения «поправил профиль»
                await say(bot, chat_id, out["text"])

    async def clear_prompt(bot: Bot, chat_id: int):
        pid, s.prompt_id = s.prompt_id, None
        if pid:
            try:
                await bot.delete_message(chat_id, pid)
            except Exception:
                log.debug("prompt delete failed", exc_info=True)

    async def ask_reason(bot: Bot, chat_id: int):
        await clear_prompt(bot, chat_id)
        m = await bot.send_message(
            chat_id, "Что не так? Выбери причину кнопкой под вакансией или напиши своими словами.",
            reply_markup=ForceReply(input_field_placeholder="Что не так с этой вакансией?"))
        s.prompt_id = m.message_id

    async def finish_rating(bot: Bot, chat_id: int, job_id: str):
        s.batch.discard(job_id)
        if s.batch:
            return
        if core.pending_feedback():  # причины оценок превращаем в правки профиля до следующей тройки
            await ask_agent(bot, chat_id, "[кнопка] Тройка оценена. Разбери feedback_to_apply: поправь профиль через "
                            "save_profile (applied_feedback) и ответь одной короткой строкой. Новые вакансии не показывай.",
                            quiet=True)
        n = await send_next_batch(bot, chat_id)
        if n == 0:
            await bot.send_message(chat_id, "Подборка закончилась. Все подходящие вакансии ты уже видел.",
                                   reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                       InlineKeyboardButton(text="Подобрать новую", callback_data="more")]]))

    @r.message(Command("start"))
    async def on_start(m: Message, bot: Bot):
        await ask_agent(bot, m.chat.id, "Начни сессию.")

    async def deliver_digest(bot: Bot, chat_id: int) -> bool:
        """Прислать подборку. True, если доставлена (или честно «новых нет»), False при сбое источника."""
        async with s.lock:
            try:
                first = await asyncio.to_thread(digest.pick, digest.load()["count"])
            except core.HarnessError as e:
                log.warning("digest failed: %s", e)
                events.log("digest", "digest:pick", "error", 0, str(e))
                return False
            if first.get("done"):
                await bot.send_message(chat_id, "📬 Новых подходящих вакансий пока нет. Загляну в следующий раз.")
                events.log("digest", "digest:deliver", "ok", 0, n_results=0)
                return True
            await bot.send_message(chat_id, f"📬 Подборка: {first['total']} вакансий. Оцени кнопками, "
                                   "я учту это в следующий раз.")
            await send_next_batch(bot, chat_id, first=first)
            events.log("digest", "digest:deliver", "ok", 0, n_results=first.get("total", 0))
            return True

    async def digest_for(bot: Bot, chat_id: int, now):
        with core.user_context(chat_id):
            token = _SESSION.set(sessions.setdefault(chat_id, Session()))
            try:
                if not digest.due(digest.load(), now):
                    return
                if await deliver_digest(bot, chat_id):
                    digest.mark_sent(now)
                elif digest.mark_failed(now):
                    await bot.send_message(chat_id, "📬 Не получилось собрать подборку (источник вакансий недоступен). "
                                           "Пропускаю этот раз, следующая по расписанию. Сейчас можно попробовать: /digest now")
            finally:
                _SESSION.reset(token)

    async def digest_tick(bot: Bot, now=None):
        """Вызывается раз в минуту: каждому человеку, у кого по его расписанию пора, шлёт его подборку."""
        now = now or digest.now_local()
        for chat_id in core.list_users():
            if not is_allowed(chat_id):
                continue
            try:
                await digest_for(bot, chat_id, now)
            except Exception:  # недоступный чат (заблокировал бота) не мешает остальным
                log.exception("digest for %s failed", chat_id)

    @r.message(Command("digest"))
    async def on_digest(m: Message, bot: Bot, command: CommandObject):
        action, fields = digest.parse_command(command.args or "")
        if action == "error":
            await m.answer(fields["msg"])
        elif action == "status":
            await m.answer(digest.describe(digest.load()))
        elif action == "now":
            if not core.load_profile().get("queries") and not core.load_profile().get("target_roles"):
                await m.answer("Сначала нужен профиль: напиши мне о себе, и я соберу его.")
            elif not await deliver_digest(bot, m.chat.id):
                await m.answer("Не получилось собрать подборку: источник вакансий недоступен. Попробуй через пару минут.")
        else:
            await m.answer(digest.describe(digest.apply(action, fields)))

    @r.message(Command("export"))
    async def on_export(m: Message, bot: Bot):
        res = core.export_data()
        await handle_events(bot, m.chat.id, [("export_data", {}, res)])
        await m.answer(f"Выгрузка: оценок {res['counts']['ratings']}, показано вакансий {res['counts']['shown']}.")

    @r.message(Command("reset"))
    async def on_reset(m: Message):
        p = agent._history_path()
        if p.exists():
            p.unlink()
        s.batch.clear()
        s.awaiting_reason = None
        s.prompt_id = None
        await m.answer("Историю диалога очистил. Профиль и оценки остались.")

    @r.message(F.text)
    async def on_text(m: Message, bot: Bot):
        if s.awaiting_reason:
            jid, s.awaiting_reason = s.awaiting_reason, None
            core.rate(jid, "dislike", m.text.strip())
            await clear_prompt(bot, m.chat.id)
            await m.answer("👎 Записал причину.")
            await finish_rating(bot, m.chat.id, jid)
            return
        await ask_agent(bot, m.chat.id, m.text)

    MAX_FILE = 10 * 1024 * 1024

    @r.message(F.document)
    async def on_document(m: Message, bot: Bot):
        d = m.document
        if d.file_size and d.file_size > MAX_FILE:
            await m.answer("Файл больше 10 МБ, пришли покороче или вставь текст сообщением.")
            return
        buf = io.BytesIO()
        try:
            await bot.download(d, destination=buf)
            body = documents.extract_text(buf.getvalue(), d.file_name or "")
        except documents.UnsupportedFile as e:
            await m.answer(f"{e}. Пришли файл в одном из этих форматов или вставь текст сообщением.")
            return
        except Exception:
            log.exception("file read failed")
            await m.answer("Не получилось прочитать файл. Вставь текст сообщением.")
            return
        if len(body) < 50:
            await m.answer("В файле почти нет текста (возможно, это скан). Вставь текст сообщением.")
            return
        head = f"[файл {d.file_name or 'без имени'}" + (f", подпись: {m.caption}" if m.caption else "") + "]"
        await m.answer(f"Прочитал файл ({len(body)} символов), разбираюсь.")
        await ask_agent(bot, m.chat.id, f"{head}\n{body[:30000]}")

    @r.message()
    async def on_other(m: Message):
        await m.answer("Пока читаю только текст и файлы PDF, DOCX, TXT. Голос, фото и стикеры не понимаю: напиши текстом.")

    async def mark(q: CallbackQuery, suffix: str):
        try:
            base = q.message.html_text if q.message else ""
            await q.message.edit_text(f"{base}\n\n{suffix}", parse_mode="HTML", reply_markup=None,
                                      disable_web_page_preview=True)
        except Exception:
            log.debug("edit failed", exc_info=True)

    @r.callback_query()
    async def on_button(q: CallbackQuery, bot: Bot):
        chat_id = q.message.chat.id if q.message else q.from_user.id
        kind, _, rest = (q.data or "").partition(":")
        if kind == "more":
            await q.answer()
            await ask_agent(bot, chat_id, "[кнопка] Подборка закончилась. Учти мои оценки и покажи новую.")
            return
        job_id, _, extra = rest.partition(":")
        if kind in ("l", "d", "c", "n") and job_id in {e["job_id"] for e in core._read("feedback", [])}:
            await q.answer("Эта карточка уже оценена")
            return
        try:
            if kind == "l":
                core.rate(job_id, "like")
                await q.answer("👍")
                await mark(q, "👍 Нравится")
                await finish_rating(bot, chat_id, job_id)
            elif kind == "d":
                s.awaiting_reason = job_id
                await q.answer()
                await q.message.edit_reply_markup(reply_markup=kb_reasons(job_id))
                await ask_reason(bot, chat_id)
            elif kind in ("c", "n"):
                reason = f"{REASON_CHIPS[int(extra)].lower()} не подходит" if kind == "c" else ""
                core.rate(job_id, "dislike", reason)
                s.awaiting_reason = None
                await clear_prompt(bot, chat_id)
                await q.answer("👎")
                await mark(q, "👎 " + (reason or "Не то"))
                await finish_rating(bot, chat_id, job_id)
            else:
                await q.answer()
        except core.HarnessError as e:
            await q.answer(str(e)[:150], show_alert=True)

    dp = Dispatcher()
    dp.include_router(r)
    dp.digest_tick = digest_tick   # для цикла расписания и тестов
    return dp


async def digest_loop(bot: Bot, tick, every: float = 60.0):
    while True:
        try:
            await tick(bot)
        except Exception:
            log.exception("digest tick failed")
        await asyncio.sleep(every)


# ---------- запуск ----------

async def amain():
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[3] / ".env")
    load_dotenv(Path.cwd() / ".env")
    if not os.environ.get("HARNESS_DATA_DIR"):   # данные бота отдельно от MCP: локальный Qdrant открывает один процесс
        core.DATA_DIR = core.DATA_DIR.parent / "data-telegram"
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("Нет TELEGRAM_BOT_TOKEN: впиши токен в .env (см. .env.example)")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit("Нет ANTHROPIC_API_KEY: впиши ключ в .env (см. .env.example)")
    import anthropic
    core.MULTIUSER = True   # без контекста человека данные не читаются и не пишутся (см. core.data_dir)
    client = anthropic.AsyncAnthropic(max_retries=4, timeout=90.0)  # сам повторяет при 429, 5xx и обрывах сети
    bot = Bot(token)
    await bot.set_my_commands([BotCommand(command="start", description="Начать или продолжить"),
                               BotCommand(command="digest", description="Подборка по расписанию"),
                               BotCommand(command="export", description="Выгрузить мои данные"),
                               BotCommand(command="reset", description="Очистить историю диалога")])
    me = await bot.get_me()
    log.info("Бот @%s запущен. Откройте его в Telegram и нажмите /start. Допустимые id: %s", me.username,
             ", ".join(map(str, sorted(allowed_ids()))) if allowed_ids() else "любые (ограничить: HARNESS_ALLOWED_IDS в .env)")
    dp = build_dispatcher(client)
    loop_task = asyncio.create_task(digest_loop(bot, dp.digest_tick))
    try:
        await dp.start_polling(bot)
    finally:
        loop_task.cancel()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    asyncio.run(amain())


if __name__ == "__main__":
    main()
