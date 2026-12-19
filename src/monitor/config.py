"""Настройки из .env через pydantic-settings."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, PrivateAttr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
    _isolated_no_env: bool = PrivateAttr(default=False)

    def __init__(self, **values):
        isolated = ("_env_file" in values and values["_env_file"] is None and "data_dir" not in values)
        super().__init__(**values)
        self._isolated_no_env = isolated

    database_url: str = "sqlite:///data/monitor.db"

    tg_api_id: int | None = None
    tg_api_hash: str | None = None
    tg_session_path: Path = Path("data/telegram")

    history_days: int = 30
    sources_file: Path = Path("sources.yaml")
    owner_tg_id: int | None = None

    data_dir: Path = Path("data")
    # Файлы (видео, документы) можно держать отдельно от БД, например на другом диске.
    # Пусто — data/blobs. Перенос: скопировать папку и поменять путь, БД трогать не нужно
    blobs_path: Path | None = Field(None, validation_alias="BLOBS_DIR")

    # Ключ шифрования секретов в БД (monitor secret init). Без него токены не сохранить и не прочитать
    secret_key: str | None = None

    elearn_url: str = "https://elearn.urfu.ru"

    # Файлы больше лимита не скачиваются (статус too_large)
    download_max_mb: int = 500
    # Защита от zip-бомб: суммарный распакованный размер, число файлов, вложенность архивов
    archive_max_total_mb: int = 2048
    archive_max_files: int = 5000
    archive_max_depth: int = 3

    # Автообновление, пока работает сайт: раз в столько минут eLearn и ссылки (ЛК и Диск — реже). 0 — выключено
    auto_sync_minutes: int = 60
    # Автообновление раскрывает ссылки только из сообщений за столько дней (по дате сообщения или правки).
    # Старое качается вручную: monitor resolve. 0 — без ограничения
    auto_resolve_days: int = 60
    # Автоматическая проверка ссылок по таймеру. По умолчанию выключено — сайт спрашивает пользователя на /sources
    auto_resolve_links: bool = False

    # OCR: Tesseract. Пусто — ищется в PATH и в C:\Program Files\Tesseract-OCR
    tesseract_cmd: Path | None = None
    tessdata_dir: Path = Path("data/tessdata")  # модели rus и eng; нет папки — модели самого Tesseract
    ocr_langs: str = "rus+eng"

    # Расшифровка пар: auto выбирает faster-whisper (CUDA), иначе whisper.cpp (Vulkan/CUDA), см. docs/ACCESS.md
    whisper_backend: Literal["auto", "faster_whisper", "whisper_cpp"] = "auto"
    whisper_device: str = "cuda"
    whisper_compute_type: str = "int8_float16"
    whisper_batch_size: int = 16
    whisper_beam_size: int = 1
    whisper_ct2_model: str = "large-v3-turbo"
    whisper_cli: Path = Path("data/whisper/bin/whisper-cli.exe")
    whisper_model: Path = Path("data/whisper/models/ggml-large-v3-turbo.bin")
    whisper_vad_model: Path | None = Path("data/whisper/models/ggml-silero-v5.1.2.bin")
    whisper_threads: int = 4  # потоки процессора на то, что не ушло на видеокарту
    # Автообновление само расшифровывает новые записи. По умолчанию нет: это часы работы видеокарты
    auto_transcribe: bool = False

    # Автоматическое поддержание токенов и кук (ВК, ЛК УрФУ и любые внешние провайдеры)
    token_keepalive_minutes: int = 40
    # Постоянный профиль браузера data/browser/lk для тихого авто-продления сессии ЛК (Keycloak «Запомнить меня»)
    lk_persistent_profile: bool = True

    # Доступ из интернета (этап 12): адрес туннеля, например https://pc.tailnet.ts.net. Пусто — сайт только для этого ПК,
    # без входа. Задан — вход через VK ID обязателен для всех, даже для запросов с localhost (их шлёт туннель)
    public_url: str | None = None
    # Подпись куки входа; пусто — берётся SECRET_KEY
    session_secret: str | None = None
    session_days: int = 30
    # ВКонтакте: сервисный ключ приложения (можно ввести и на сайте в «Доступах», там он хранится зашифрованным)
    vk_service_token: str | None = None

    llm_base_url: str | None = None
    llm_api_key: str | None = None
    llm_model: str | None = None
    # Рассуждения перед ответом (thinking у DeepSeek V4). Для разбора постов не нужны: дольше и дороже.
    # false — выключить явно, пусто — как у модели по умолчанию (для провайдеров без этого параметра)
    llm_thinking: bool | None = None
    # Примерные цены, рублей за миллион токенов (deepseek-flash в часы пик: вход, вход из кэша, ответ) — для monitor llm cost
    llm_price_in: float = 24.0
    llm_price_cached: float = 0.5
    llm_price_out: float = 96.0
    # Сколько вызовов нейронки идёт одновременно
    llm_parallel: int = 6
    # Автообновление разбирает нейронкой новые посты и расшифровки (если задан ключ)
    auto_llm: bool = True

    # ИИ-агент (чат + база знаний Wiki + локальные LLM + MCP)
    chat_llm_model: str | None = None
    chat_llm_thinking: bool | None = None
    chat_max_steps: int = 10
    lmstudio_url: str = "http://127.0.0.1:1234/v1"
    ollama_url: str = "http://127.0.0.1:11434/v1"
    nightrig_url: str = "http://127.0.0.1:8787"
    embedding_base_url: str | None = None
    embedding_model: str = "text-embedding-bge-m3"
    embedding_api_key: str = "lm-studio"

    @field_validator("tesseract_cmd", "blobs_path", mode="before")
    @classmethod
    def _empty_path_is_none(cls, value):
        # «TESSERACT_CMD=» в .env — не задано, а не текущая папка
        return None if value == "" else value

    @property
    def blobs_dir(self) -> Path:
        return self.blobs_path or self.data_dir / "blobs"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def agent_dir(self) -> Path:
        return self.data_dir / "agent"


@lru_cache
def get_settings() -> Settings:
    return Settings()
