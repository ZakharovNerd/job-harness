"""MCP-сервер: тонкая обёртка над core. Клиент (Claude, Codex) запускает его по stdio."""
import functools
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP

from . import core, digest, reader

PLAYBOOK = (Path(__file__).parent / "prompts" / "instructions.md").read_text(encoding="utf-8")

mcp = FastMCP("job-harness", instructions=PLAYBOOK)


def safe(fn):
    """Ожидаемые ошибки уходят агенту как {"error": ...}, чтобы он объяснил их человеку."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except core.HarnessError as e:
            return {"error": str(e)}
    return wrapper


@mcp.tool()
@safe
def get_state() -> dict:
    """Вызывай первым в каждой сессии. Возвращает профиль, готов ли онбординг, счётчики лайков и
    дизлайков, последние оценки, чему система научилась, и playbook с правилами поведения агента."""
    return {**core.state(), "digest": digest.summary(), "playbook": PLAYBOOK}


@mcp.tool()
@safe
def save_profile(updates: dict, applied_feedback: list[str] | None = None) -> dict:
    """Сохранить или обновить профиль поиска. Ключи сливаются с существующими; None или пустое значение
    удаляет ключ. Поля: summary, target_roles, queries (короткие английские запросы для Himalayas),
    must_have_keywords, avoid_keywords, work_from_country (английское название страны),
    seniority (Entry-level, Mid-level, Senior, Manager, Director, Executive),
    employment_types (Full Time, Part Time, Contractor, ...), min_salary_usd_year, notes.
    В онбординге вызывай только после явного подтверждения профиля человеком в этом чате.
    applied_feedback = job_id оценок из feedback_to_apply, причины которых ты учёл в этой правке:
    они помечаются обработанными и больше не всплывают."""
    return core.save_profile(updates, applied_feedback)


@mcp.tool()
@safe
def sample_role(role: str, n: int = 10) -> dict:
    """Выборка живых вакансий по роли для ассессмента: названия, уровни, тексты требований и
    распределение по уровням. Сравни с тем, что рассказал человек. Вердикт не выноси: говори только о реальном несоответствии."""
    return core.sample_role(role, n)


@mcp.tool()
@safe
def search_jobs(limit: int = 8, extra_queries: list[str] | None = None, include_seen: bool = False,
                max_age_days: int = 30, sort: str = "recent") -> dict:
    """Найти вакансии на Himalayas по профилю: жёсткие фильтры (страна, уровень, доход, тип занятости,
    исключения в названии), затем предварительный скоринг по ключевым словам, лайкам/дизлайкам и свежести.
    По умолчанию показывает только вакансии, которых человек ещё не видел. Смысловое ранжирование
    делает агент."""
    return core.search(limit, extra_queries, include_seen, max_age_days, sort)


@mcp.tool()
@safe
def get_job_details(job_id: str) -> dict:
    """Полный текст вакансии (требования, условия, упоминания визы и релокации) по id из search_jobs."""
    return core.job_details(job_id)


@mcp.tool()
@safe
def rate_job(job_id: str, rating: str, reason: str = "") -> dict:
    """Записать оценку вакансии: rating = like или dislike, reason = причина словами человека.
    Оценка сразу влияет на следующие подборки."""
    return core.rate(job_id, rating, reason)


@mcp.tool()
@safe
def set_digest(enabled: bool | None = None, frequency: Literal["daily", "weekly", "biweekly"] | None = None,
               weekday: str | None = None, time: str | None = None, count: int | None = None) -> dict:
    """Настроить подборку по расписанию (её присылает Telegram-бот; в MCP-клиенте рассылки нет, там настройка
    только сохранится). frequency: daily (каждый день), weekly (раз в неделю), biweekly (раз в две недели);
    weekday: день недели словами («понедельник», «пт»), нужен для weekly и biweekly; time: ЧЧ:ММ; count:
    сколько вакансий в подборке (1–15). Любое из полей расписания включает рассылку, enabled=false выключает.
    Вызывай со слов человека: сам расписание не придумывай."""
    return digest.configure(enabled, frequency, weekday, time, count)


UI_URI = "ui://job-harness/job-card"
UI_HTML = (Path(__file__).parent / "resources" / "ui_card.html").read_text(encoding="utf-8")


@mcp.resource(UI_URI, name="job-card", mime_type="text/html;profile=mcp-app")
def job_card_ui() -> str:
    """Интерфейс карточки вакансии с кнопками 👍/👎."""
    return UI_HTML


@mcp.tool(meta={"ui": {"resourceUri": UI_URI}})
@safe
def show_job(job_id: str, why: str = "", risk: str = "", queue: list[dict] | None = None) -> dict:
    """Показать человеку вакансию карточкой с кнопками 👍/👎 (оценка сохраняется кнопкой сама).
    why = одна строка, почему подходит именно этому человеку; risk = одна строка несоответствия или риска,
    только если оно есть. job_id берётся из search_jobs. queue = ОСТАЛЬНЫЕ вакансии подборки по порядку,
    список {job_id, why, risk}: карточка показывает вакансии тройками и, когда оценены все три, сама загружает следующую тройку, без сообщений в чат."""
    return core.job_card(job_id, why, risk, queue)


@mcp.tool()
@safe
def next_job() -> dict:
    """Служебный: следующая вакансия из очереди show_job. Вызывает карточка после оценки; агенту не нужен."""
    return core.next_job()


@mcp.tool()
@safe
def read_url(url: str) -> dict:
    """Прочитать публичную веб-страницу (например, вакансию-пример) и вернуть её текст. Не читает страницы за
    входом (LinkedIn и т.п.): при ok=false попроси человека вставить текст."""
    return reader.read_url(url)


@mcp.tool()
@safe
def export_data() -> dict:
    """Выгрузить всё накопленное (профиль, оценки с причинами, показанные вакансии) в файлы JSON и Markdown
    в папку «Загрузки» человека. Вызывай, когда человек просит выгрузку или экспорт."""
    return core.export_data()


@mcp.prompt()
def start() -> str:
    """Начать сессию подбора вакансий."""
    return PLAYBOOK + "\n\n---\nНачни сессию: вызови get_state и действуй по правилам выше."


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
