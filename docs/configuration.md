# Настройки

Переменные окружения; для бота их удобно держать в `.env` (шаблон: `.env.example`).

| Переменная | Назначение | По умолчанию |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | токен бота от @BotFather | обязательно для бота |
| `ANTHROPIC_API_KEY` | ключ Anthropic API | обязательно для бота |
| `HARNESS_ALLOWED_IDS` | id Telegram через запятую, кому разрешён бот | все |
| `HARNESS_MODEL` | модель Claude для бота | `claude-sonnet-5-5` |
| `HARNESS_DATA_DIR` | папка данных | `data/` (MCP), `data-telegram/` (бот) |
| `HARNESS_TZ` | часовой пояс расписания | пояс компьютера |
| `HARNESS_VECTOR` | `0` выключает векторный поиск (останутся правила) | включён |
| `HARNESS_EMBEDDER` | `hash` или `fastembed` | пробует модель, иначе hash |
| `HARNESS_EMBED_MODEL` | модель эмбеддингов | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` |
| `HARNESS_QDRANT_URL` | свой сервер Qdrant вместо локальной папки | локальный режим |
| `HARNESS_READER` | `off` отключает Jina Reader | включён |
| `JINA_API_KEY` | поднимает лимит Jina Reader (без ключа около 20 запросов в минуту) | нет |
