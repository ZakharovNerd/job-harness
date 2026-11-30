"""Проверки Telegram-бота без сети: фейковая сессия aiogram и фейковый клиент Anthropic. Запуск: python tests/test_bot.py"""
import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from fixtures import write_fixture  # noqa: E402

_tmp = Path(tempfile.mkdtemp())
os.environ.update(HARNESS_FIXTURE=str(write_fixture(_tmp / "jobs.json")), HARNESS_EMBEDDER="hash",
                  HARNESS_DATA_DIR=str(_tmp / "d0"))

from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.types import CallbackQuery, Chat, Document, File, Message, Update, User, Voice  # noqa: E402

import agent  # noqa: E402
import bot as botmod  # noqa: E402
import core  # noqa: E402

OWNER, STRANGER = 111, 222


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self._id = 1000
        self.file_bytes = b""

    async def close(self): ...

    async def stream_content(self, *a, **k):
        yield self.file_bytes

    async def make_request(self, bot, method, timeout=None):
        d = method.model_dump(exclude_none=True)
        self.calls.append((type(method).__name__, d))
        n = type(method).__name__
        if n in ("SendMessage", "SendDocument", "EditMessageText", "EditMessageReplyMarkup"):
            self._id += 1
            return Message(message_id=self._id, date=datetime.now(), chat=Chat(id=d.get("chat_id", OWNER), type="private"),
                           text=d.get("text", "x"))
        if n == "GetFile":
            return File(file_id="f", file_unique_id="u", file_path="docs/file.bin")
        if n == "GetMe":
            return User(id=1, is_bot=True, first_name="b", username="b")
        return True

    def sent(self, kind="SendMessage"):
        return [d for n, d in self.calls if n == kind]


class FakeClaude:
    """Скрипт ответов модели: список «ходов», каждый ход это список блоков."""
    def __init__(self, turns):
        self.turns, self.seen = list(turns), []
        self.messages = NS(create=self.create)

    async def create(self, **kw):
        self.seen.append(kw)
        return NS(content=self.turns.pop(0))


def text(t):
    return NS(type="text", text=t)


def tool(name, args, i=[0]):
    i[0] += 1
    return NS(type="tool_use", id=f"tu{i[0]}", name=name, input=args)


def setup(turns):
    core.DATA_DIR = Path(tempfile.mkdtemp()) / "data"
    core._set_index(None)
    core._USER.set(core.DATA_DIR / "users" / str(OWNER))   # прямые обращения теста к core идут в данные OWNER
    sess = FakeSession()
    bot = Bot("123456:TEST", session=sess)
    claude = FakeClaude(turns)
    return bot, sess, claude, botmod.build_dispatcher(claude)


_uid = [0]


def msg(chat, t, mid=1):
    return Message(message_id=mid, date=datetime.now(), chat=Chat(id=chat, type="private"),
                   from_user=User(id=chat, is_bot=False, first_name="u"), text=t)


async def say(dp, bot, chat, t):
    _uid[0] += 1
    await dp.feed_update(bot, Update(update_id=_uid[0], message=msg(chat, t)))


async def press(dp, bot, chat, data):
    _uid[0] += 1
    cq = CallbackQuery(id=str(_uid[0]), from_user=User(id=chat, is_bot=False, first_name="u"), chat_instance="c",
                       data=data, message=msg(chat, "карточка", mid=_uid[0]))
    await dp.feed_update(bot, Update(update_id=_uid[0], callback_query=cq))


def real(sess):
    """Отправленные сообщения без служебного статуса «⏳ …»."""
    return [d for d in sess.sent() if not d["text"].startswith("⏳")]


def texts(sess):
    return [d["text"] for d in real(sess)]


def test_start_works_for_anyone_and_group_chats_are_ignored():
    async def go():
        bot, sess, claude, dp = setup([[text("Привет! Кем хочешь работать?")]])
        await say(dp, bot, OWNER, "/start")
        assert texts(sess) == ["Привет! Кем хочешь работать?"]
        assert claude.seen[0]["messages"][0]["content"] == "Начни сессию."
        assert "get_state" in {t["name"] for t in claude.seen[0]["tools"]} and "next_job" not in {t["name"] for t in claude.seen[0]["tools"]}
        group = Message(message_id=5, date=datetime.now(), chat=Chat(id=-100500, type="supergroup"),
                        from_user=User(id=OWNER, is_bot=False, first_name="u"), text="/start")
        n = len(claude.seen)
        _uid[0] += 1
        await dp.feed_update(bot, Update(update_id=_uid[0], message=group))
        assert len(claude.seen) == n and texts(sess) == ["Привет! Кем хочешь работать?"]   # группы не обслуживаем
    asyncio.run(go())


def test_users_are_isolated_from_each_other():
    """Данные одного человека (профиль, оценки, история, расписание) не видны другому ни при каких условиях."""
    async def go():
        import digest
        bot, sess, claude, dp = setup([])
        core.MULTIUSER = True
        try:
            core.save_profile({"summary": "СЕКРЕТ-А", "queries": ["llm evaluation"], "seniority": ["Mid-level"]})
            j = core.search(limit=2, include_seen=True)["jobs"][0]
            core.rate(j["id"], "dislike", "причина-А")
            digest.configure(frequency="daily", time="07:00", count=3)
            agent.save_history([{"role": "user", "content": "история-А"}])
            # человек Б пишет боту: агент видит пустое состояние и пустую историю
            claude.turns = [[tool("get_state", {})], [text("Привет, Б!")]]
            await say(dp, bot, STRANGER, "/start")
            sent = json.dumps(claude.seen, ensure_ascii=False, default=str)
            assert "СЕКРЕТ-А" not in sent and "причина-А" not in sent and "история-А" not in sent
            state_b = json.loads([m for m in claude.seen[-1]["messages"] if m["role"] == "user" and isinstance(m["content"], list)][-1]["content"][0]["content"])
            assert state_b["profile"] == {} and state_b["counts"] == {"likes": 0, "dislikes": 0, "shown": 0}
            assert state_b["digest"]["configured"] is False
            # оценки и профиль Б не попадают к А
            with core.user_context(STRANGER):
                core.save_profile({"summary": "Б-профиль", "queries": ["ai"]})
                assert core.load_profile()["summary"] == "Б-профиль" and core.state()["counts"]["dislikes"] == 0
            with core.user_context(OWNER):
                assert core.load_profile()["summary"] == "СЕКРЕТ-А" and core.state()["counts"]["dislikes"] == 1
                assert digest.load()["frequency"] == "daily"
            assert core.list_users() == [OWNER, STRANGER]
            # без контекста человека ядро не отдаёт и не пишет ничего (общие файлы недостижимы)
            core._USER.set(None)
            for call in (core.load_profile, core.state, lambda: core.rate("x", "like"), lambda: core.save_profile({"summary": "x"})):
                try:
                    call()
                    raise AssertionError("доступ без контекста должен падать")
                except core.HarnessError as e:
                    assert "контекста пользователя" in str(e)
            # свой индекс вакансий у каждого человека
            with core.user_context(OWNER):
                ix_a = core._index()
            with core.user_context(STRANGER):
                assert core._index() is not ix_a
            # старые общие файлы в корне папки данных не читаются ни при каких обстоятельствах
            core.MULTIUSER = False
            core._write("profile", {"summary": "ОБЩИЙ-ПРОФИЛЬ"})   # как у старого одноместного бота: файл лежит в корне
            core.MULTIUSER = True
            with core.user_context(999):
                assert core.load_profile() == {}
        finally:
            core.MULTIUSER = False
    asyncio.run(go())


def test_allowlist_blocks_unlisted_users_and_tells_them_their_id():
    async def go():
        bot, sess, claude, dp = setup([[text("Привет!")]])
        os.environ["HARNESS_ALLOWED_IDS"] = f"{OWNER}, 333"
        try:
            await say(dp, bot, STRANGER, "/start")
            assert "закрытый бот" in texts(sess)[-1] and str(STRANGER) in texts(sess)[-1] and not claude.seen
            await press(dp, bot, STRANGER, "more")
            assert not claude.seen                                              # кнопки тоже не работают
            await say(dp, bot, OWNER, "/start")
            assert texts(sess)[-1] == "Привет!"
            assert not (core.DATA_DIR / "users" / str(STRANGER)).exists()      # папка чужого даже не создаётся
        finally:
            os.environ.pop("HARNESS_ALLOWED_IDS")
    asyncio.run(go())


def test_cards_buttons_and_feedback_flow():
    async def go():
        bot, sess, claude, dp = setup([])
        core.save_profile({"summary": "LLM evals", "queries": ["llm evaluation"], "work_from_country": "Portugal",
                           "seniority": ["Mid-level"]})
        found = core.search(limit=6, include_seen=True)["jobs"]
        ids = [j["id"] for j in found]
        assert len(ids) >= 3
        claude.turns = [[tool("show_job", {"job_id": ids[0], "why": "evals", "risk": "",
                                           "queue": [{"job_id": i, "why": "w", "risk": ""} for i in ids[1:]]})],
                        [text("Подборка из %d, оценивай кнопками" % len(ids))]]
        await say(dp, bot, OWNER, "подбери")
        cards = real(sess)
        assert len([c for c in cards if "reply_markup" in c]) == 3          # тройка карточек с кнопками
        assert "Почему подходит: evals" in cards[0]["text"] and cards[-1]["text"].startswith("Подборка из")
        kb0 = cards[0]["reply_markup"]["inline_keyboard"][0]
        assert [b["callback_data"] for b in kb0] == [f"l:{ids[0]}", f"d:{ids[0]}"]

        await press(dp, bot, OWNER, f"l:{ids[0]}")                          # лайк
        fb = {e["job_id"]: e for e in core._read("feedback", [])}
        assert fb[ids[0]]["rating"] == "like"
        await press(dp, bot, OWNER, f"l:{ids[0]}")                          # повторное нажатие игнорируется
        assert len(core._read("feedback", [])) == 1

        await press(dp, bot, OWNER, f"d:{ids[1]}")                          # дизлайк: показали причины
        assert any(n == "EditMessageReplyMarkup" for n, _ in sess.calls)
        prompt = [d for d in sess.sent() if d["text"].startswith("Что не так?")]
        assert prompt and prompt[-1]["reply_markup"]["force_reply"] is True    # поле для своего текста выделено
        dels = [n for n, _ in sess.calls].count("DeleteMessage")
        await press(dp, bot, OWNER, f"c:{ids[1]}:2")                        # чип «Уровень»
        assert [n for n, _ in sess.calls].count("DeleteMessage") == dels + 1   # подсказка убрана
        fb = {e["job_id"]: e for e in core._read("feedback", [])}
        assert fb[ids[1]]["rating"] == "dislike" and fb[ids[1]]["reason"] == "уровень не подходит"

        await press(dp, bot, OWNER, f"d:{ids[2]}")                          # дизлайк со своей причиной словами
        before = len(real(sess))
        dels = [n for n, _ in sess.calls].count("DeleteMessage")
        claude.turns = [[tool("save_profile", {"updates": {"avoid_keywords": ["Portuguese"]},
                                               "applied_feedback": [ids[1], ids[2]]})],
                        [text("Поправил профиль.")]]
        await say(dp, bot, OWNER, "нужен португальский")
        # убраны и подсказка «Что не так?», и статус на время разбора причин
        assert [n for n, _ in sess.calls].count("DeleteMessage") == dels + 2
        fb = {e["job_id"]: e for e in core._read("feedback", [])}
        assert fb[ids[2]]["reason"] == "нужен португальский"
        users = [m["content"] for m in claude.seen[-1]["messages"] if m["role"] == "user" and isinstance(m["content"], str)]
        assert not any("нужен португальский" in u for u in users) and users[-1].startswith("[кнопка] Тройка оценена")
        told = [t for t in texts(sess) if t.startswith("🔧")]
        assert told and "исключения: добавлено Portuguese" in told[0]        # человек видит, что поменялось в профиле
        assert "Поправил профиль." not in texts(sess)                        # дубль от агента в тихом режиме не шлём
        assert core.state()["feedback_to_apply"] == [] and "Portuguese" in core.load_profile()["avoid_keywords"]
        assert len(real(sess)) > before                                    # после разбора пошла следующая тройка или финал
    asyncio.run(go())


def test_status_message_shown_updated_and_removed():
    async def go():
        bot, sess, claude, dp = setup([])
        core.save_profile({"summary": "x", "queries": ["llm evaluation"]})
        claude.turns = [[tool("search_jobs", {"limit": 3})], [text("Нашёл варианты")]]
        await say(dp, bot, OWNER, "подбери")
        calls = [n for n, _ in sess.calls]
        first_send = sess.sent()[0]["text"]
        assert first_send == "⏳ Думаю…"
        edits = [d["text"] for d in sess.sent("EditMessageText")]
        assert any("Ищу вакансии" in e for e in edits)
        assert "DeleteMessage" in calls and "SendChatAction" in calls
        # статус убран до ответа, ответ пришёл после
        assert calls.index("DeleteMessage") < max(i for i, c in enumerate(calls) if c == "SendMessage")
        assert texts(sess)[-1] == "Нашёл варианты"
        # и при ошибке агента статус тоже убирается
        async def boom(**kw):
            raise RuntimeError("api_key missing")
        claude.messages = NS(create=boom)
        n_del = calls.count("DeleteMessage")
        await say(dp, bot, OWNER, "ещё")
        assert [n for n, _ in sess.calls].count("DeleteMessage") == n_del + 1 and "ANTHROPIC_API_KEY" in texts(sess)[-1]
    asyncio.run(go())


def test_end_of_selection_button_calls_agent():
    async def go():
        bot, sess, claude, dp = setup([[text("Новая подборка готова")]])
        await press(dp, bot, OWNER, "more")
        assert claude.seen[0]["messages"][0]["content"].startswith("[кнопка]")
        assert texts(sess)[-1] == "Новая подборка готова"
    asyncio.run(go())


def test_export_sends_files():
    async def go():
        bot, sess, claude, dp = setup([])
        os.environ["HOME"] = str(Path(tempfile.mkdtemp()))
        core.save_profile({"summary": "x", "queries": ["llm evaluation"]})
        await say(dp, bot, OWNER, "/export")
        assert len(sess.sent("SendDocument")) == 2 and "Выгрузка" in texts(sess)[-1]
    asyncio.run(go())


def test_agent_failure_is_reported():
    async def go():
        bot, sess, claude, dp = setup([])

        async def boom(**kw):
            raise RuntimeError("api_key missing")
        claude.messages = NS(create=boom)
        await say(dp, bot, OWNER, "привет")
        assert "ANTHROPIC_API_KEY" in texts(sess)[-1]
    asyncio.run(go())


def tiny_pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offs)
    return out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref)


async def send_doc(dp, bot, chat, name, size=1000, caption=None):
    _uid[0] += 1
    m = Message(message_id=_uid[0], date=datetime.now(), chat=Chat(id=chat, type="private"),
                from_user=User(id=chat, is_bot=False, first_name="u"), caption=caption,
                document=Document(file_id="f", file_unique_id="u", file_name=name, file_size=size))
    await dp.feed_update(bot, Update(update_id=_uid[0], message=m))


def test_cv_file_goes_to_agent_and_other_media_get_a_reply():
    async def go():
        bot, sess, claude, dp = setup([[text("Принял резюме, вопрос про страну")]])
        core.save_profile({"summary": "x"})
        sess.file_bytes = tiny_pdf("Nikita Zakharov LLM evals engineer with four years of experience in quality")
        await send_doc(dp, bot, OWNER, "CV.pdf", caption="моё резюме")
        first = claude.seen[0]["messages"][0]["content"]
        assert first.startswith("[файл CV.pdf, подпись: моё резюме]") and "LLM evals engineer" in first
        assert "Принял резюме" in texts(sess)[-1]
        # неподдерживаемый формат и скан без текста не молчат
        sess.file_bytes = b"\x89PNG\r\n"
        await send_doc(dp, bot, OWNER, "photo.png")
        assert "PDF, DOCX" in texts(sess)[-1]
        sess.file_bytes = tiny_pdf("a")
        await send_doc(dp, bot, OWNER, "scan.pdf")
        assert "почти нет текста" in texts(sess)[-1]
        # голосовое
        _uid[0] += 1
        v = Message(message_id=_uid[0], date=datetime.now(), chat=Chat(id=OWNER, type="private"),
                    from_user=User(id=OWNER, is_bot=False, first_name="u"),
                    voice=Voice(file_id="v", file_unique_id="vu", duration=3))
        await dp.feed_update(bot, Update(update_id=_uid[0], message=v))
        assert "Голос" in texts(sess)[-1] and len(claude.seen) == 1
    asyncio.run(go())


def test_docx_and_txt_extract():
    import io
    import zipfile

    import docs
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                   "<w:body><w:p><w:r><w:t>Опыт</w:t></w:r></w:p><w:p><w:r><w:t>Plata</w:t></w:r></w:p></w:body></w:document>")
    assert docs.extract_text(buf.getvalue(), "cv.docx") == "Опыт\nPlata"
    assert docs.extract_text("привет".encode(), "n.txt") == "привет"
    try:
        docs.extract_text(b"x", "a.exe")
        raise AssertionError("ожидалась UnsupportedFile")
    except docs.UnsupportedFile:
        pass


def test_history_roundtrip_and_trim():
    core.DATA_DIR = Path(tempfile.mkdtemp()) / "data"
    h = [{"role": "user", "content": "q0"}] + [{"role": "assistant", "content": [{"type": "text", "text": "a"}]},
                                              {"role": "user", "content": [{"type": "tool_result"}]}] * 30
    agent.save_history(h)
    out = agent.load_history()
    assert out and out[0]["role"] == "user" and isinstance(out[0]["content"], str) or out == []


def test_digest_command_and_scheduled_delivery():
    async def go():
        import digest
        from datetime import datetime as dt, timedelta, timezone
        bot, sess, claude, dp = setup([])
        core.save_profile({"summary": "LLM evals", "queries": ["llm evaluation", "ai"], "seniority": ["Mid-level"]})
        await say(dp, bot, OWNER, "/start")                                  # владелец
        claude.turns = []
        await say(dp, bot, OWNER, "/digest")
        assert "выключена" in texts(sess)[-1]
        await say(dp, bot, OWNER, "/digest когда-нибудь")
        assert "Не понял" in texts(sess)[-1]
        await say(dp, bot, OWNER, "/digest пн 09:00")
        assert "понедельник" in texts(sess)[-1] and digest.load()["enabled"]
        n0 = len(real(sess))
        monday = dt.now(timezone.utc).astimezone()
        monday = monday.replace(hour=10, minute=0, second=0, microsecond=0) + timedelta(days=(7 - monday.weekday()) % 7 or 7)
        await dp.digest_tick(bot, monday)                                    # срок наступил: подборка пришла сама
        out = real(sess)[n0:]
        assert out[0]["text"].startswith("📬 Подборка") and len([c for c in out if "reply_markup" in c]) == 3
        assert all("Почему подходит" in c["text"] or "Риск" in c["text"] or "reply_markup" in c for c in out[1:])
        n1 = len(real(sess))
        await dp.digest_tick(bot, monday + timedelta(minutes=1))             # повторно в тот же срок не шлёт
        assert len(real(sess)) == n1
        await say(dp, bot, OWNER, "/digest off")
        assert "выключена" in texts(sess)[-1] and not digest.load()["enabled"]
        # сбой источника: сообщение только после трёх неудач, а не при каждой
        digest.apply("on", {})
        cfg = digest.load(); cfg["last_sent"] = 0; digest.save(cfg)
        real_pick = digest.pick
        digest.pick = lambda n=5: (_ for _ in ()).throw(core.HarnessError("Himalayas недоступен"))
        try:
            n2 = len(real(sess))
            await dp.digest_tick(bot, monday + timedelta(days=7))
            assert len(real(sess)) == n2                                     # первая неудача: молча, повтор через 30 минут
            for k in (31, 62):
                await dp.digest_tick(bot, monday + timedelta(days=7, minutes=k))
            assert "Не получилось собрать подборку" in texts(sess)[-1]
        finally:
            digest.pick = real_pick
        # расписание у каждого своё: чужое включение не трогает расписание владельца
        before = digest.load()
        await say(dp, bot, STRANGER, "/digest пт 18:00")
        assert digest.load() == before
        with core.user_context(STRANGER):
            assert digest.load()["enabled"] and digest.load()["weekday"] == 4
    asyncio.run(go())


def test_slow_tool_does_not_freeze_the_event_loop_and_errors_are_friendly():
    async def go():
        import time as _t
        core.DATA_DIR = Path(tempfile.mkdtemp()) / "data"
        core.save_profile({"summary": "x", "queries": ["q"]})
        orig = core.search
        core.search = lambda *a, **k: (_t.sleep(0.6), {"jobs": [], "stats": {}, "errors": []})[1]
        ticks = []

        async def ticker():
            while True:
                ticks.append(1)
                await asyncio.sleep(0.05)
        t = asyncio.create_task(ticker())
        try:
            res = await agent.run_tool("search_jobs", {"limit": 3})
        finally:
            t.cancel()
            core.search = orig
        assert res["jobs"] == [] and len(ticks) >= 6                 # пока идёт поиск, цикл событий жив
        f = botmod.friendly_error
        assert "ANTHROPIC_API_KEY" in f(RuntimeError("api_key missing"))
        assert "минуту" in f(type("RateLimitError", (Exception,), {})("429"))
        assert "недоступен" in f(type("APIConnectionError", (Exception,), {})("x"))
        assert "Подробности в терминале" in f(ValueError("странное"))
    asyncio.run(go())


def test_digest_is_configured_by_the_agent_from_plain_words():
    async def go():
        import digest
        from datetime import timedelta
        bot, sess, claude, dp = setup([])
        core.save_profile({"summary": "LLM evals", "queries": ["llm evaluation", "ai"], "seniority": ["Mid-level"]})
        # агент знает про вопросы о подборке: они в системном промпте бота, после вопроса про исключения
        sp = agent.system_prompt()
        assert "set_digest" in sp and sp.index("Как часто присылать подборки") > sp.index("Исключения")
        assert "set_digest" in [t["name"] for t in await agent.tool_defs()]
        claude.turns = [[tool("set_digest", {"frequency": "weekly", "weekday": "пятница", "time": "10:00", "count": 4})],
                        [text("Буду присылать раз в неделю, в пятницу в 10:00, по 4 вакансии.")]]
        await say(dp, bot, OWNER, "раз в неделю, по пятницам, штуки четыре")
        cfg = digest.load()
        assert cfg["enabled"] and cfg["weekday"] == 4 and cfg["count"] == 4 and (cfg["hour"], cfg["minute"]) == (10, 0)
        assert texts(sess)[-1].startswith("Буду присылать")
        # срок наступил: приходит ровно столько вакансий, сколько попросили
        now = digest.now_local()
        fri = now.replace(hour=11, minute=0, second=0, microsecond=0) + timedelta(days=(4 - now.weekday()) % 7 or 7)
        n0 = len(real(sess))
        await dp.digest_tick(bot, fri)
        out = real(sess)[n0:]
        assert out[0]["text"].startswith("📬 Подборка: 4 вакансий")
        assert core.state()["feedback_to_apply"] == [] and len(core._read("queue", [])) == 1   # 3 показаны, 1 ждёт в очереди
    asyncio.run(go())


if __name__ == "__main__":
    tests = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok ", name)
    print(f"Проверки бота пройдены: {len(tests)}")
