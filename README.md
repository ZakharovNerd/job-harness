# job-harness

Агент подбора удалённых вакансий. Один набор инструментов, два интерфейса:

- **MCP-сервер** для Claude Desktop, Claude Code и Codex;
- **Telegram-бот** (мозг на Anthropic API, карточки с кнопками 👍/👎).

Агент расспрашивает о целях, ищет вакансии на [Himalayas](https://himalayas.app), показывает их карточками и учится на оценках: лайки и дизлайки двигают профиль и вектор поиска. По расписанию присылает подборки.

## Быстрый старт

Нужен Python 3.10+.

```bash
git clone https://github.com/ZakharovNerd/job-harness.git && cd job-harness
./scripts/setup.sh                    # venv, зависимости, смысловая модель (~220 МБ)
```

**Claude Desktop** (добавит сервер в конфиг, бэкап рядом; потом Cmd+Q и открыть заново):
```bash
./scripts/setup.sh --claude-desktop
```
**Claude Code / Codex:** `claude mcp add job-harness -- "$PWD/.venv/bin/job-harness-mcp"` (для Codex `codex mcp add`).

**Telegram-бот:** `cp .env.example .env`, впиши `TELEGRAM_BOT_TOKEN` и `ANTHROPIC_API_KEY`, затем `make bot`.
Подробности: [docs/telegram-bot.md](docs/telegram-bot.md).

## Метрики и дашборд

Метрики процесса описаны в [docs/metrics.md](docs/metrics.md); дашборд на Streamlit: `dashboard/app.py`.

```bash
make metrics     # пересчитать обезличенный снимок из data-telegram/ в dashboard/data/
make dashboard   # открыть дашборд локально
```

## Структура

```
src/job_harness/
  core.py          ядро: источник, фильтры, скоринг, профиль, фидбек, хранилище
  vector.py        эмбеддинги и каталог Qdrant
  reader.py        чтение страниц вакансий (защита от локальной сети)
  digest.py        расписание подборок
  documents.py     текст из резюме (PDF, DOCX, TXT)
  evaluation.py    метрики качества ранжирования
  events.py        журнал шагов агента (events.jsonl)
  mcp_server.py    MCP-адаптер (11 инструментов)
  telegram/        бот и его агентный цикл
  prompts/         правила поведения агента (instructions.md)
dashboard/         Streamlit-дашборд и снимок метрик
scripts/           установка, расчёт метрик
tests/             pytest, всё офлайн
docs/              архитектура, бот, качество, настройки
```

## Разработка

```bash
make install   # editable-установка с dev-зависимостями
make test      # pytest, без сети
make lint      # ruff
make eval      # метрики на золотом наборе
```

Документация: [архитектура](docs/architecture.md) · [Telegram-бот](docs/telegram-bot.md) · [замер качества](docs/evaluation.md) · [настройки](docs/configuration.md) · [метрики](docs/metrics.md).

## Ограничения

Только удалённые вакансии Himalayas; данных о визовой поддержке нет, агент читает текст вакансии. Данные принадлежат Himalayas: не публикуй их на сторонних сайтах и указывай источник.

Лицензия: MIT.
