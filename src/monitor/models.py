"""Модель данных (CONCEPT.md, раздел 8).

Хранение в четыре уровня:
- items — сообщения и записи из источников (короткий текст прямо в БД);
- blobs — файлы, контентно-адресуемые по sha256; сами байты лежат на диске, не в БД;
- artifacts — логические документы (файл, запись пары, файл из архива) + artifact_sources с provenance;
- chunks — нормализованный контент «текст + изображение + локатор» для поиска и LLM.

Только портабельные типы: модели должны работать и на SQLite, и на Postgres.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from monitor.db import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


# --- Пользователи, программы, курсы ---


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    tg_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    # Вход на сайт через VK ID. Имя и фото берутся из ВК при первом входе; поменянные на сайте не затираются
    vk_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    name: Mapped[str | None] = mapped_column(String(255))
    photo_url: Mapped[str | None] = mapped_column(String(1024))
    photo_blob_id: Mapped[int | None] = mapped_column(ForeignKey("blobs.id"))
    profile_edited: Mapped[bool] = mapped_column(Boolean, default=False)
    role: Mapped[str] = mapped_column(String(20), default="student")  # student / teacher
    settings_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Group(Base):
    """Учебная группа. Источники собирает ответственный (староста), участники читают общее.

    Общие данные группы (источники, пары, сроки, задачи) хранятся под owner_id — пользователем-«хозяином
    данных» группы; у каждого участника поверх них свой слой правок (task_states, личные event_overrides).
    """

    __tablename__ = "groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("group_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    role: Mapped[str] = mapped_column(String(20), default="student")  # steward / student
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Invite(Base):
    """Ссылка-приглашение в группу: код со сроком и числом использований."""

    __tablename__ = "invites"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(64), unique=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id"), index=True)
    role: Mapped[str] = mapped_column(String(20), default="student")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    max_uses: Mapped[int] = mapped_column(Integer, default=50)
    uses: Mapped[int] = mapped_column(Integer, default=0)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class Credential(Base):
    """Секрет пользователя (токен eLearn, позже токен бота), зашифрованный ключом SECRET_KEY из .env.

    Открытого текста в БД нет: утечка одной БД или её копии токен не раскрывает.
    """

    __tablename__ = "credentials"
    __table_args__ = (UniqueConstraint("user_id", "kind", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(50))  # elearn_token, ...
    name: Mapped[str] = mapped_column(String(255))  # к чему относится, например адрес сайта
    ciphertext: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Program(Base):
    __tablename__ = "programs"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(50), unique=True)
    name: Mapped[str] = mapped_column(String(255))
    start_year: Mapped[int | None] = mapped_column(Integer)  # год поступления потока

    courses: Mapped[list["Course"]] = relationship(back_populates="program")


class Course(Base):
    __tablename__ = "courses"
    __table_args__ = (UniqueConstraint("program_id", "name"), UniqueConstraint("program_id", "key"))

    id: Mapped[int] = mapped_column(primary_key=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("programs.id"))
    # Постоянный ключ из sources.yaml: курс можно переименовать, не создавая дубль
    key: Mapped[str | None] = mapped_column(String(50))
    name: Mapped[str] = mapped_column(String(255))
    short_name: Mapped[str | None] = mapped_column(String(50))  # ЭКиС, ЦТУП: так курс зовут в чатах
    aliases: Mapped[list[str]] = mapped_column(JSON, default=list)
    teacher: Mapped[str | None] = mapped_column(String(255))
    semester: Mapped[int | None] = mapped_column(Integer)
    assessment: Mapped[str | None] = mapped_column(String(20))  # экзамен / зачёт
    elearn_id: Mapped[str | None] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20), default="active")  # active / archive / ignore
    # Статус, выбранный на сайте. Главнее статуса из sources.yaml и не затирается им
    status_manual: Mapped[str | None] = mapped_column(String(20))

    program: Mapped[Program] = relationship(back_populates="courses")

    @property
    def current_status(self) -> str:
        return self.status_manual or self.status


# --- Источники ---


class Source(Base):
    __tablename__ = "sources"
    __table_args__ = (UniqueConstraint("user_id", "type", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    type: Mapped[str] = mapped_column(String(30))  # telegram, yadisk, elearn, ...
    name: Mapped[str] = mapped_column(String(255))
    config_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    cursor: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[str | None] = mapped_column(String(20))  # ok / auth_expired / no_access / error

    course_links: Mapped[list["CourseSource"]] = relationship(
        back_populates="source", cascade="all, delete-orphan"
    )


class CourseSource(Base):
    """Какой источник относится к какому курсу.

    filter_json пустой — к курсу относится весь источник; {"thread_ids": ["24"]} — только эти темы чата.
    """

    __tablename__ = "course_sources"

    course_id: Mapped[int] = mapped_column(ForeignKey("courses.id"), primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"), primary_key=True)
    filter_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)

    source: Mapped[Source] = relationship(back_populates="course_links")
    course: Mapped[Course] = relationship()


# --- Сообщения и ссылки ---


class Item(Base):
    __tablename__ = "items"
    __table_args__ = (UniqueConstraint("source_id", "external_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"), index=True)
    # Пусто, если источник общий: курс определит LLM или пользователь в Inbox
    course_id: Mapped[int | None] = mapped_column(ForeignKey("courses.id"), index=True)
    external_id: Mapped[str] = mapped_column(String(255))
    author: Mapped[str | None] = mapped_column(String(255))
    author_id: Mapped[str | None] = mapped_column(String(64))
    text: Mapped[str | None] = mapped_column(Text)
    # Очищенная разметка поста (абзацы, списки, ссылки, картинки) для полной копии на сайте; text — то же без разметки
    html: Mapped[str | None] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(String(1024))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    reply_to_external_id: Mapped[str | None] = mapped_column(String(255))
    # Тема (ветка) внутри источника: id темы форума Telegram; пусто — общая лента
    thread_id: Mapped[str | None] = mapped_column(String(255), index=True)
    # Версии одного поста (задание eLearn, которое правили): у всех один ключ. Отдельно от темы thread_id
    revision_key: Mapped[str | None] = mapped_column(String(255), index=True)
    # Когда источник отметил правку на месте (Telegram), если прежний текст не сохранился
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    raw_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    hash: Mapped[str | None] = mapped_column(String(64), index=True)
    # Разбор нейронкой (processing/posts.py): класс записи, курс, если угадан, причина, версия промпта
    analysis_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    links: Mapped[list["Link"]] = relationship(back_populates="item")


class Link(Base):
    __tablename__ = "links"
    __table_args__ = (UniqueConstraint("item_id", "url"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("items.id"), index=True)
    url: Mapped[str] = mapped_column(String(2048))
    kind: Mapped[str] = mapped_column(String(20), index=True)  # yadisk / elearn / bbb / tolk / video / other
    status: Mapped[str] = mapped_column(String(20), default="new")  # new / resolved / no_access / failed
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)

    item: Mapped[Item] = relationship(back_populates="links")


# --- Файлы и документы ---


class Blob(Base):
    """Файл, хранящийся один раз по хешу содержимого. Байты — в BlobStore на диске."""

    __tablename__ = "blobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    size: Mapped[int] = mapped_column(BigInteger)
    mime: Mapped[str | None] = mapped_column(String(255))
    storage_path: Mapped[str] = mapped_column(String(1024))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Artifact(Base):
    """Документ = конкретное место: файл в папке Диска, вложение в сообщении, файл внутри архива.

    Содержимое хранится отдельно (blobs): два места с одинаковыми байтами ссылаются на один блоб,
    но обновляются независимо. «Одинаковые документы» — это документы с одним текущим blob_id.
    """

    __tablename__ = "artifacts"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Ключ места в источнике, например yadisk:<resource_id>; не меняется при переименовании
    external_key: Mapped[str | None] = mapped_column(String(512), unique=True)
    kind: Mapped[str] = mapped_column(String(20))  # document / photo / video / audio / voice / folder / archive
    title: Mapped[str | None] = mapped_column(String(1024))
    mime: Mapped[str | None] = mapped_column(String(255))
    size: Mapped[int | None] = mapped_column(BigInteger)
    blob_id: Mapped[int | None] = mapped_column(ForeignKey("blobs.id"), index=True)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("artifacts.id"))  # архив или папка
    course_id: Mapped[int | None] = mapped_column(ForeignKey("courses.id"), index=True)
    # pending / stored / too_large / needs_password / unsupported / failed
    status: Mapped[str] = mapped_column(String(20), default="pending")
    modified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Место исчезло из источника (файл удалили, ссылку закрыли). Сам документ не удаляется
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    meta_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    sources: Mapped[list["ArtifactSource"]] = relationship(back_populates="artifact")


class ArtifactVersion(Base):
    """История содержимого документа. artifacts.blob_id указывает на последнюю версию."""

    __tablename__ = "artifact_versions"

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifacts.id"), index=True)
    blob_id: Mapped[int] = mapped_column(ForeignKey("blobs.id"))
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int | None] = mapped_column(BigInteger)
    modified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ArtifactEvent(Base):
    """Лента изменений документов: added / updated / renamed / removed / restored.

    Отсюда бот и дайджест узнают, что нового, а нормализация, что нужно переобработать.
    """

    __tablename__ = "artifact_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifacts.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    details_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class ArtifactSource(Base):
    """Provenance: откуда и когда пришёл документ. У одного документа может быть много источников."""

    __tablename__ = "artifact_sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int] = mapped_column(ForeignKey("artifacts.id"), index=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    item_id: Mapped[int | None] = mapped_column(ForeignKey("items.id"), index=True)
    link_id: Mapped[int | None] = mapped_column(ForeignKey("links.id"), index=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    artifact: Mapped[Artifact] = relationship(back_populates="sources")


class Chunk(Base):
    """Кусок нормализованного контента: страница, слайд, фрагмент расшифровки с таймкодом.

    locator — где это в оригинале: {"page": 3}, {"slide": 7}, {"t_start": 760.0, "t_end": 790.5}.
    """

    __tablename__ = "chunks"
    __table_args__ = (
        CheckConstraint("(artifact_id IS NULL) <> (item_id IS NULL)", name="one_owner"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    artifact_id: Mapped[int | None] = mapped_column(ForeignKey("artifacts.id"), index=True)
    item_id: Mapped[int | None] = mapped_column(ForeignKey("items.id"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    locator: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    text: Mapped[str | None] = mapped_column(Text)
    image_blob_id: Mapped[int | None] = mapped_column(ForeignKey("blobs.id"))
    image_caption: Mapped[str | None] = mapped_column(Text)


# --- Задачи, календарь, напоминания ---


class Task(Base):
    """Задача: что сделать и к какому сроку. Её находит нейронка в постах и на парах или добавляет пользователь.

    Одно задание из чата и из eLearn — одна задача с несколькими источниками (task_sources).
    Поля, которые пользователь поправил на сайте (meta_json.edited), повторный разбор не трогает.
    """

    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    course_id: Mapped[int | None] = mapped_column(ForeignKey("courses.id"), index=True)
    title: Mapped[str] = mapped_column(String(500))
    description: Mapped[str | None] = mapped_column(Text)
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open / done / maybe / dismissed
    confidence: Mapped[float | None] = mapped_column(Float)
    # submit — как сдавать, deadline_text — срок словами из источника, edited — поля, правленные вручную
    meta_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class TaskSource(Base):
    """Откуда задача: пост (item_id) или место на паре (artifact_id записи и locator {"t": секунды})."""

    __tablename__ = "task_sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    item_id: Mapped[int | None] = mapped_column(ForeignKey("items.id"), index=True)
    artifact_id: Mapped[int | None] = mapped_column(ForeignKey("artifacts.id"), index=True)
    locator: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    quote: Mapped[str | None] = mapped_column(Text)  # что сказано или написано о задаче
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChecklistItem(Base):
    __tablename__ = "checklist_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    text: Mapped[str] = mapped_column(Text)
    done: Mapped[bool] = mapped_column(Boolean, default=False)
    position: Mapped[int] = mapped_column(Integer, default=0)


class Event(Base):
    """Событие календаря: пара (class) или срок (deadline).

    Событие из источника — «как написано в источнике»: синхронизация его перезаписывает.
    Правки пользователя («как на самом деле») лежат отдельно в event_overrides и не затираются.
    Событие, добавленное вручную, — без source_id. Сроки любой источник поставляет через deadlines.py.
    """

    __tablename__ = "events"
    __table_args__ = (UniqueConstraint("source_id", "external_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    source_id: Mapped[int | None] = mapped_column(ForeignKey("sources.id"), index=True)
    external_id: Mapped[str | None] = mapped_column(String(255))  # id пары в ЛК, задания в eLearn...
    course_id: Mapped[int | None] = mapped_column(ForeignKey("courses.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # class / deadline
    title: Mapped[str] = mapped_column(String(500))
    # В концепте start/end; end — зарезервированное слово SQL
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    location: Mapped[str | None] = mapped_column(String(255))  # аудитория или BigBlueButton / Толк
    teacher: Mapped[str | None] = mapped_column(String(255))
    meta_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # Пары нет в свежем импорте (отменили в ЛК). Не удаляем: на неё могут ссылаться правки и записи
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id"))
    caldav_uid: Mapped[str | None] = mapped_column(String(255))


class EventOverride(Base):
    """Ручная правка события: отменить, перенести, поменять место или преподавателя.

    base_json — как событие выглядело в импорте в момент правки. Если импорт потом изменил пару
    по-другому, правка становится конфликтом (status=conflict), а не тихо затирается или затирает.
    Если импорт сам пришёл к тому же, что в правке, она помечается applied.
    """

    __tablename__ = "event_overrides"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), index=True)
    action: Mapped[str] = mapped_column(String(20))  # cancel / edit
    fields_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # что меняем: starts_at, location...
    base_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="active")  # active / applied / conflict / undone
    note: Mapped[str | None] = mapped_column(Text)
    # Пусто — правка для всей группы (ответственный); иначе личная правка этого участника
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Reminder(Base):
    __tablename__ = "reminders"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    fire_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TaskState(Base):
    """Личный слой участника поверх общей задачи группы: своё «сделано», свои название и срок, отметки шагов."""

    __tablename__ = "task_states"
    __table_args__ = (UniqueConstraint("user_id", "task_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    status: Mapped[str | None] = mapped_column(String(20))  # своё: open / done / dismissed; пусто — как у группы
    fields_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # title, description, deadline
    steps_done: Mapped[list[int]] = mapped_column(JSON, default=list)  # id отмеченных шагов
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ChangeRequest(Base):
    """Личная правка, предложенная группе: ответственный принимает (становится общей) или отклоняет."""

    __tablename__ = "change_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    target: Mapped[str] = mapped_column(String(20))  # task / event
    target_id: Mapped[int] = mapped_column(Integer)
    fields_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # что предлагается
    base_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # как было в момент предложения
    note: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open / accepted / rejected
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LlmRun(Base):
    """Вызов нейронки: вход, ответ и токены. Тот же вход (key) второй раз не отправляется."""

    __tablename__ = "llm_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(64), unique=True)  # sha256 модели, версии промпта и сообщений
    task: Mapped[str] = mapped_column(String(50), index=True)  # post / transcript
    model: Mapped[str] = mapped_column(String(100))
    request_json: Mapped[list[Any]] = mapped_column(JSON)
    response_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    took_s: Mapped[float | None] = mapped_column(Float)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Digest(Base):
    __tablename__ = "digests"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    content: Mapped[str] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# --- Чат с ИИ-агентом ---


class ChatThread(Base):
    """Личный диалог пользователя с ИИ-агентом: контекст курса, модель, навык, прикреплённые материалы."""

    __tablename__ = "chat_threads"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    course_id: Mapped[int | None] = mapped_column(ForeignKey("courses.id"), index=True)
    title: Mapped[str] = mapped_column(String(255), default="Новый чат")
    provider_id: Mapped[str | None] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(128))
    skill_name: Mapped[str | None] = mapped_column(String(64))
    # Прикреплённые объекты: [{"kind": "recording"|"document"|"task"|"workspace", "id": ..., "title": ...}]
    pinned_context_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, index=True)

    messages: Mapped[list["ChatMessage"]] = relationship(
        back_populates="thread",
        cascade="all, delete-orphan",
        order_by="ChatMessage.id",
    )


class ChatMessage(Base):
    """Сообщение в диалоге с агентом: текст, рассуждения, цитаты [S1], шаги инструментов и артефакты."""

    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    thread_id: Mapped[int] = mapped_column(ForeignKey("chat_threads.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(20))  # user / assistant
    content: Mapped[str] = mapped_column(Text, default="")
    thinking: Mapped[str | None] = mapped_column(Text)
    citations_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    tool_calls_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    artifacts_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    model: Mapped[str | None] = mapped_column(String(128))
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cached_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    thread: Mapped[ChatThread] = relationship(back_populates="messages")


def _create_search_index(target, connection, **kw) -> None:
    # Индекс поиска появляется вместе с таблицей chunks и при create_all (тесты), и в миграции 0008
    from monitor.search_index import create_index

    create_index(connection)


event.listen(Chunk.__table__, "after_create", _create_search_index)
