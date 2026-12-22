# Монитор

Локальный учебный ИИ-помощник студента (CDIO SE, УрФУ). Собирает материалы, объявления, сроки и записи пар из разных источников (Telegram, ВКонтакте, eLearn/Moodle, Яндекс.Диск, записи BBB и Контур.Толк, расписание ЛК и ссылки из сообщений), приводит их к единому виду и показывает в одном веб-интерфейсе с расписанием, поиском, задачами и локальным ИИ-наставником.

## Основные возможности

- **Единый сбор и сессии.** Экспорт Telegram, группы ВКонтакте, eLearn (задания, объявления, файлы, сроки), Яндекс.Диск (файлы, папки, архивы), записи BBB и Контур.Толк, расписание из ЛК УрФУ. Автопродление сессий и повторный сбор без дублей.
- **Упрощённые веб-страницы (Reader Mode).** Очистка статей от меню и навигации, честные статусы `no_access` для закрытых страниц/капч/логинов, сохранение снимков форм, экспорт публичных Google Таблиц в `.xlsx`, команда `monitor cleanup-web`.
- **Текст, OCR и гибридный поиск.** Извлечение текста из PDF, DOCX, PPTX, XLSX, EPUB, HTML и изображений (Tesseract OCR). Полнотекстовый поиск SQLite FTS5 объединяется по RRF с локальными векторными эмбеддингами (`text-embedding-bge-m3` через LM Studio / Ollama).
- **Локальная расшифровка видео.** Загрузка видео через сайт или `monitor transcribe-file` со сжатием до 720p, расшифровка через `faster-whisper` (CUDA) или `whisper.cpp` (Vulkan/CUDA), импорт субтитров Толка, плеер со слайдами и экспорт в `txt`/`srt`/`md`.
- **Локальный ИИ-агент (`/chat`), база знаний и MCP.** Работа с локальными OpenAI-совместимыми моделями (LM Studio / Ollama / vLLM / llama.cpp), включая авто-RAG и разбор `<think>`, рабочая песочница `data/agent/workspace/`, встроенные навыки `SKILL.md`, клиент MCP, цитаты `[S1..Sn]` со ссылками на таймкоды лекций, схемы Mermaid и графики.
- **База знаний (`/knowledge`), детектор пробелов и тренажёр (`/exam`).** Карта конфликтов терминов между курсами, граф онтологии, экспорт Obsidian Vault (`.zip`), детектор неполных заданий и пропущенных записей на `/today`, проверка черновиков ДЗ по критериям курса на `/tasks/:id`, тренажёр по билетам.
- **Работа группы.** Режим с `PUBLIC_URL` (например, через Tailscale Funnel) и входом через VK ID: ответственный (староста) управляет источниками и принимает предложения правок, участники работают со своим личным слоем.

## Требования

- **Python 3.12** и менеджер пакетов [uv](https://docs.astral.sh/uv/)
- **Node.js** (для сборки фронтенда в `web/`)
- *Опционально:*
  - **Tesseract 5** с моделями `rus` и `eng` в `data/tessdata` (для OCR картинок и сканов PDF)
  - **Playwright Chromium** (`uv run playwright install chromium`) или установленный Chrome/Edge (для входа в eLearn, ЛК и Контур и снимков JS-страниц)
  - **whisper.cpp** с Vulkan SDK (`scripts/build_whisper.ps1`) или `faster-whisper` с CUDA (для расшифровки видео)
  - **LM Studio** или **Ollama** (для локального ИИ-агента, разбора постов и локальных эмбеддингов)

## Установка

1. Клонируйте репозиторий и установите Python-зависимости:

   ```bash
   git clone <url-репозитория>
   cd <папка-проекта>
   uv sync
   ```

2. Соберите фронтенд:

   ```bash
   cd web && npm install && npm run build
   ```

3. Скопируйте [.env.example](.env.example) в `.env` и заполните нужные параметры (пути к данным, настройки VK при необходимости, локальный сервер LLM `LLM_BASE_URL` / `LLM_MODEL`, Tesseract, Whisper).

4. Создайте `sources.yaml` на основе [sources.example.yaml](sources.example.yaml) с описанием программы и курсов.

5. Сгенерируйте ключ шифрования для хранения токенов в базе:

   ```bash
   uv run monitor secret init
   ```

## Запуск

```bash
uv run monitor web
```

Сайт откроется локально на `http://127.0.0.1:8000` (при пустом `PUBLIC_URL` доступен только с этого компьютера). Вход и подключение доступов (VK ID, eLearn, ЛК УрФУ, Контур.Толк) выполняются в разделе «Источники и доступы» на сайте.

На Windows можно создать ярлык на рабочем столе скриптом `scripts/make_shortcut.ps1` (запускает `scripts/monitor.cmd`).

## Основные команды CLI

Запуск: `uv run monitor <команда>` (подробная справка: `--help`).

### Сбор и источники
| Команда | Назначение |
|---|---|
| `sync TYPE` | Сбор новых записей (`elearn`, `vk`, `telegram`) |
| `import telegram-export PATH [--source ИМЯ]` | Импорт экспорта Telegram Desktop (JSON) |
| `resolve KIND [--recheck] [--days N] [--save]` | Раскрытие ссылок (`yadisk`, `elearn`, `bbb`, `tolk`, `video`, `other`) |
| `elearn login` / `elearn logout` / `elearn courses` | Доступ к eLearn и проверка сопоставления курсов |
| `lk login` / `lk logout` | Доступ к ЛК УрФУ |
| `schedule sync` / `schedule show` / `schedule cancel\|move\|add\|undo` | Синхронизация и локальные правки расписания |

### Обработка и локальный ИИ
| Команда | Назначение |
|---|---|
| `normalize [--limit N] [--no-ocr]` | Извлечение текста из документов и картинок |
| `transcribe [--limit N] [--all] [--with-tolk]` | Расшифровка записей пар |
| `transcribe-file PATH [-l ru\|auto\|en] [-f txt\|plain\|srt\|md] [--save]` | Расшифровка локального видео/аудио |
| `tolk login` / `tolk transcripts` | Импорт готовых расшифровок Толка |
| `llm posts [--limit N] [--days N] [--dry-run]` | Разбор постов и извлечение задач локальной LLM |
| `llm transcripts [--limit N] [--dry-run]` | Поиск заданий в расшифровках пар |
| `llm cost` | Статистика использованных токенов |
| `agent digest [--course KEY] [--provider ID] [--model NAME]` | Построение Wiki-базы знаний в `data/agent/knowledge/` |
| `agent embed [--model NAME] [--force]` | Построение локального векторного индекса (`text-embedding-bge-m3`) |
| `agent providers` | Проверка доступных локальных LLM-провайдеров |
| `cleanup-web [--reparse / --cleanup-only]` | Очистка веб-копий и перепарсинг в Reader Mode |

## Документация

- [docs/ACCESS.md](docs/ACCESS.md) — способы доступа к источникам и ограничения

## Разработка и тесты

```bash
uv run pytest
```

Тесты работают на фикстурах без сети. Миграции БД управляются Alembic (`migrations/`).
Бэкенд: FastAPI (`src/monitor/api/`). Фронтенд: React + Vite + TypeScript (`web/`).
