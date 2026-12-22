# BPMN 2.0 схемы основных процессов «Монитора» (bpmn.io)

Все 5 диаграмм построены напрямую через официальный движок **bpmn.io (`bpmn-js` Modeler)** (скрипты [scripts/bpmn_builder.js](../../scripts/bpmn_builder.js) и [scripts/build_bpmn.py](../../scripts/build_bpmn.py)) и проверены повторным импортом `importXML` без ошибок и предупреждений.

## Как открыть и редактировать

1. **Локальный офлайн-просмотрщик и редактор bpmn.io:** откройте [index.html](index.html) двойным кликом в браузере (работает без сервера и без интернета — переключение всех 5 схем, зум, режим **«Редактор (bpmn.io)»**, экспорт `.bpmn` и `.svg`).
2. **Онлайн на demo.bpmn.io:** откройте [https://demo.bpmn.io](https://demo.bpmn.io) и перетащите любой `.bpmn` файл из этой папки на холст.
3. **Пересборка после правок в `scripts/bpmn_builder.js`:**
   ```powershell
   uv run python scripts/build_bpmn.py
   ```

## Состав диаграмм

### 00. Сквозные процессы системы «Монитор»
- Исходник BPMN 2.0: [00_overview.bpmn](00_overview.bpmn) · [SVG](rendered/00_overview.svg) · [PNG](rendered/00_overview.png)
- Кооперация 4 пулов: Студент/Староста, Система «Монитор» (3 дорожки), Внешние источники (УрФУ, Telegram, VK, Я.Диск, Веб) и Вычислительный контур (GPU CUDA/NVENC, LM Studio `bge-m3`, локальная LLM).

![00. Сквозные процессы системы «Монитор»](rendered/00_overview.svg)

---

### 01. Сбор источников, сессии и очистка веб-страниц
- Исходник BPMN 2.0: [01_sync_and_ingest.bpmn](01_sync_and_ingest.bpmn) · [SVG](rendered/01_sync_and_ingest.svg) · [PNG](rendered/01_sync_and_ingest.png)
- Таймер APScheduler и ручной запуск, тихое продление сессий (УрФУ 40 мин / VK / eLearn), сбор постов и сроков, канонизация и классификация URL, веб-парсер с отсечением капч/WAF/логинов как `no_access`, экспорт Google Таблиц в `.xlsx`, PDF до 100 МБ, Reader Mode и дедупликация.

![01. Сбор источников, сессии и очистка веб-страниц](rendered/01_sync_and_ingest.svg)

---

### 02. Обработка документов, видео на CUDA и извлечение задач
- Исходник BPMN 2.0: [02_media_and_tasks.bpmn](02_media_and_tasks.bpmn) · [SVG](rendered/02_media_and_tasks.svg) · [PNG](rendered/02_media_and_tasks.png)
- Экстракторы документов + OCR Tesseract, сжатие видео 720p на GPU (`h264_nvenc`), расшифровка `faster-whisper` CUDA / `whisper.cpp` / субтитры Толка, генерация краткого конспекта, индексация FTS5 и LLM-извлечение задач с защитой ручных правок (`meta.edited`).

![02. Обработка документов, видео на CUDA и извлечение задач](rendered/02_media_and_tasks.svg)

---

### 03. Совместная работа группы и старосты (VK ID и правки)
- Исходник BPMN 2.0: [03_group_collaboration.bpmn](03_group_collaboration.bpmn) · [SVG](rendered/03_group_collaboration.svg) · [PNG](rendered/03_group_collaboration.png)
- Collaboration из 3 пулов: вступление по ссылке-приглашению через VK ID и Tailscale Funnel (`PUBLIC_URL`), личные правки задач и расписания (`TaskState` / `EventOverride`), отправка «Предложить группе» (`ChangeRequest`) и решение старосты «Принять / Отклонить».

![03. Совместная работа группы и старосты](rendered/03_group_collaboration.svg)

---

### 04. ИИ-агент, Knowledge Wiki, локальный RAG и MCP
- Исходник BPMN 2.0: [04_ai_agent_and_rag.bpmn](04_ai_agent_and_rag.bpmn) · [SVG](rendered/04_ai_agent_and_rag.svg) · [PNG](rendered/04_ai_agent_and_rag.png)
- Два контура: подготовка базы знаний (`agent digest` -> Wiki и конфликты терминов, `agent embed` -> `text-embedding-bge-m3` на GPU) и живой потоковый диалог `/chat` (автодетект `tools` vs `авто-RAG`, гибридный поиск FTS5 + RRF, песочница, 8 навыков `SKILL.md`, MCP, парсер `<think>`, цитаты `[S1..Sn]` и Canvas).

![04. ИИ-агент, Knowledge Wiki, локальный RAG и MCP](rendered/04_ai_agent_and_rag.svg)
