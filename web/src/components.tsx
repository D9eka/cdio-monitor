import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, eventTime, fileUrl, KIND_LABEL, SOURCE_TITLE, type ArtifactInfo, type CalendarEvent, type Deadline, type Item, type Locator, type Pair, type Task } from "./api";
import { UpdateCard } from "./cards";
import { useSteward } from "./session";
import { OriginButton, OriginalLink, RevisionHistory } from "./origin";
import { dateTime, dayKey, dayLabel, duration, isoToLocalInput, localInputToIso, relative, size, time } from "./format";

// Загрузка данных страницы: состояние, ошибка, перезагрузка после правок
export function useLoad<T>(load: () => Promise<T>, deps: unknown[]) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const reload = useCallback(() => {
    load().then(setData, (e: Error) => setError(e.message));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  useEffect(reload, [reload]);
  return { data, error, reload };
}

export function Loading({ error }: { error: string | null }) {
  return error ? <p className="error">{error}</p> : <p className="muted">Загрузка…</p>;
}

export function CourseTag({ course }: { course: { id: number; short: string } | null }) {
  return course ? (
    <Link className="tag" to={`/courses/${course.id}`}>
      {course.short}
    </Link>
  ) : (
    <span className="tag tag-none">без курса</span>
  );
}

const STATUS: Record<Pair["status"], string> = {
  ok: "",
  cancelled: "отменена",
  removed: "нет в ЛК",
  conflict: "конфликт с ЛК",
};

// Пара в расписании; с editable — кнопки ручной правки
export function PairRow({ pair, editable, onChange }: { pair: Pair; editable?: boolean; onChange?: () => void }) {
  const steward = useSteward();
  const [mode, setMode] = useState<"view" | "move">("view");
  const [start, setStart] = useState(isoToLocalInput(pair.starts_at));
  const [place, setPlace] = useState(pair.location ?? "");
  const [busy, setBusy] = useState(false);

  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await fn();
      setMode("view");
      onChange?.();
    } catch (e) {
      alert((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className={`pair pair-${pair.status}`}>
      <div className="pair-time">
        {time(pair.starts_at)}
        {pair.ends_at && <span className="muted">–{time(pair.ends_at)}</span>}
      </div>
      <div className="pair-body">
        <div className="pair-title">
          {pair.title} <CourseTag course={pair.course} />
          {pair.status !== "ok" && <span className={`badge badge-${pair.status}`}>{STATUS[pair.status]}</span>}
          {pair.edited && pair.status === "ok" && !pair.mine && <span className="badge">правка</span>}
          {pair.mine && <span className="badge badge-mine">изменено у вас</span>}
          {pair.manual && <span className="badge">вручную</span>}
        </div>
        <div className="muted">
          {pair.location ?? "место не указано"}
          {pair.teacher && ` · ${pair.teacher}`}
        </div>
        {editable && mode === "move" && (
          <div className="pair-form">
            <label>
              Начало <input type="datetime-local" value={start} onChange={(e) => setStart(e.target.value)} />
            </label>
            <label>
              Место <input value={place} onChange={(e) => setPlace(e.target.value)} />
            </label>
            <button
              disabled={busy}
              onClick={() =>
                act(() =>
                  api.move(pair.id, {
                    starts_at: start !== isoToLocalInput(pair.starts_at) ? localInputToIso(start) : undefined,
                    location: place !== (pair.location ?? "") ? place : undefined,
                  }),
                )
              }
            >
              Сохранить
            </button>
            <button className="link" onClick={() => setMode("view")}>
              Отмена
            </button>
          </div>
        )}
        {editable && mode === "view" && (
          <div className="pair-actions">
            {pair.status !== "cancelled" && !pair.manual && (
              <button className="link" disabled={busy} onClick={() => act(() => api.cancel(pair.id))}>
                отменить
              </button>
            )}
            {!pair.manual && (
              <button className="link" onClick={() => setMode("move")}>
                перенести
              </button>
            )}
            {(pair.edited || pair.manual) && (
              <button className="link" disabled={busy} onClick={() => act(() => api.undo(pair.id))}>
                {pair.manual ? "удалить" : "снять правку"}
              </button>
            )}
            {!steward && pair.mine && !pair.manual && (
              <button
                className="link"
                disabled={busy}
                onClick={() =>
                  act(() =>
                    api.propose({
                      target: "event",
                      target_id: pair.id,
                      fields:
                        pair.status === "cancelled"
                          ? { action: "cancel" }
                          : { action: "edit", starts_at: pair.starts_at, location: pair.location ?? undefined },
                    }).then(() => alert("Отправлено ответственному: после проверки правка станет общей")),
                  )
                }
              >
                предложить группе
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

// «1 раз», «2 раза», «5 раз»
const times = (n: number) => `${n} ${n % 10 >= 2 && n % 10 <= 4 && (n % 100 < 12 || n % 100 > 14) ? "раза" : "раз"}`;

// Сообщение, задание или объявление
export function ItemCard({ item, showCourse }: { item: Item; showCourse?: boolean }) {
  const [open, setOpen] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  const [showNoise, setShowNoise] = useState(false);
  const changed = (item.revisions ?? 1) > 1;
  const a = item.analysis;
  // Болтовню нейронка помечает «шум»: в ленте она свёрнута в строку
  if (a?.kind === "noise" && !showNoise) {
    return (
      <button className="card card-noise muted small" onClick={() => setShowNoise(true)}>
        {item.author ?? "сообщение"} · {dateTime(item.created_at)} · {(item.text || "без текста").slice(0, 80)}
      </button>
    );
  }
  // Файлы прикреплены ниже: строка «Файлы: a.pdf, b.pdf» в тексте их только повторяет
  const full = item.files.length ? item.text.replace(/^Файлы: .*$\n?/m, "").trimEnd() : item.text;
  const long = full.length > 400;
  const text = open || !long ? full : full.slice(0, 400) + "…";
  return (
    <article className="card">
      <div className="card-head">
        <span className={`kind kind-${item.kind}`}>{item.kind}</span>
        {a && a.kind !== "noise" && <span className={`badge badge-ai badge-${a.kind}`} title={a.summary ?? undefined}>{KIND_LABEL[a.kind]}</span>}
        {showCourse && <CourseTag course={item.course} />}
        {a?.course_guessed && <span className="muted small" title="Канал общий, курс определила нейронка">курс угадан</span>}
        <span className="muted">
          {item.author ? `${item.author} · ` : ""}
          {dateTime(item.created_at)} · {SOURCE_TITLE[item.source?.type ?? ""] ?? item.source?.type}
        </span>
        <Link to={`/posts/${item.id}`}>открыть</Link>
        <OriginalLink url={item.url} />
        {changed && (
          <button className="badge badge-updated badge-btn" onClick={() => setShowHistory(!showHistory)}>
            изменено {times(item.revisions! - 1)} · {showHistory ? "скрыть" : "что изменилось"}
          </button>
        )}
        {item.edited_at && !changed && (
          <span className="muted small" title="Telegram в экспорте отдаёт только последний текст, прежний неизвестен">
            отредактировано {dateTime(item.edited_at)}
          </span>
        )}
        <OriginButton kind="item" id={item.id} />
      </div>
      {showHistory && <RevisionHistory id={item.id} />}
      {a && a.tasks.length > 0 && (
        <div className="small">
          {a.tasks.map((id) => (
            <Link key={id} to={`/tasks/${id}`} className="task-chip">
              ☑ задача
            </Link>
          ))}
        </div>
      )}
      <div className="card-text">{text || <span className="muted">без текста</span>}</div>
      {long && (
        <button className="link" onClick={() => setOpen(!open)}>
          {open ? "свернуть" : "показать полностью"}
        </button>
      )}
      {item.files.length > 0 && (
        <div className="attachments">
          {item.files.map((f) => (
            <FileRow key={f.id} file={f} />
          ))}
        </div>
      )}
      {item.links.length > 0 && (
        <div className="links">
          {item.links.map((l) => (
            <a key={l.url} href={l.url} target="_blank" rel="noreferrer" title={l.url}>
              {l.kind}
            </a>
          ))}
        </div>
      )}
    </article>
  );
}

const KIND_ICON: Record<string, string> = { document: "📄", photo: "🖼", video: "🎬", audio: "🎧", voice: "🎤", archive: "🗜" };

export function FileRow({ file }: { file: ArtifactInfo }) {
  return (
    <div className={`file ${file.removed ? "file-removed" : ""}`}>
      <span>{KIND_ICON[file.kind] ?? "📄"}</span>
      {file.downloadable ? (
        <a href={fileUrl(file.id)} target="_blank" rel="noreferrer">
          {file.title}
        </a>
      ) : (
        <span>{file.title ?? "без имени"}</span>
      )}
      <span className="muted">
        {size(file.size)}
        {!file.downloadable && " · не скачано"}
        {file.removed && " · удалён в источнике"}
      </span>
      {file.kind === "archive" && (
        <Link to={`/folders/${file.id}`} className="small">
          содержимое
        </Link>
      )}
      {file.text_status === "ok" && (
        <Link to={`/documents/${file.id}`} className="small">
          текст
        </Link>
      )}
      <OriginButton kind="artifact" id={file.id} />
    </div>
  );
}

// --- пары и сроки ---

// Пара целиком: идёт — «Подключиться», прошла — запись и что было в этот день, впереди — правки
export function PairCard({ pair, editable, onChange }: { pair: Pair; editable?: boolean; onChange?: () => void }) {
  return (
    <div className={`pair-card pair-card-${pair.state}`}>
      {pair.state === "current" && <div className="pair-live">● Идёт сейчас</div>}
      {pair.alert && <div className="now-alert">🔔 {pair.alert}</div>}
      <PairRow pair={pair} editable={editable && pair.state !== "past"} onChange={onChange} />
      {pair.state !== "past" && pair.join_url && (
        <a className={`button-link ${pair.state === "current" ? "primary big" : ""}`} href={pair.join_url} target="_blank" rel="noreferrer">
          Подключиться
        </a>
      )}
      {pair.state === "past" && (
        <div className="pair-past">
          {pair.recording ? (
            <Link to={`/recordings/${pair.recording.id}`} className="button-link primary">
              ▶ Запись · {duration(pair.recording.duration_s)}
              {pair.recording.slides > 0 && ` · слайдов ${pair.recording.slides}`}
              {pair.recording.transcript && " · есть расшифровка"}
              {pair.recording.markers > 0 && ` · ⚑ ${pair.recording.markers}`}
            </Link>
          ) : (
            <span className="muted small">Записи этой пары нет</span>
          )}
          {pair.summary && pair.summary.length > 0 && (
            <div className="pair-summary">
              <div className="muted small">Что было в этот день:</div>
              {pair.summary.map((c, i) => (
                <UpdateCard key={i} card={c} showCourse={false} />
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

// Срок: сколько осталось, курс, откуда, переносили ли
export function DeadlineCard({ deadline, onClick }: { deadline: Deadline; onClick?: () => void }) {
  const soon = !deadline.passed && new Date(deadline.due_at).getTime() - Date.now() < 2 * 86400000;
  // Наша копия задания, если она есть; оригинал — отдельной кнопкой
  const title = deadline.task_id ? (
    <Link to={`/tasks/${deadline.task_id}`} onClick={(e) => e.stopPropagation()}>
      {deadline.title}
    </Link>
  ) : deadline.post_id ? (
    <Link to={`/posts/${deadline.post_id}`} onClick={(e) => e.stopPropagation()}>
      {deadline.title}
    </Link>
  ) : deadline.url ? (
    <a href={deadline.url} target="_blank" rel="noreferrer" onClick={(e) => e.stopPropagation()}>
      {deadline.title}
    </a>
  ) : (
    deadline.title
  );
  return (
    <div
      className={`deadline ${soon ? "deadline-soon" : ""} ${deadline.passed ? "deadline-passed" : ""} pair-${deadline.status}`}
      onClick={onClick}
      role={onClick ? "button" : undefined}
    >
      <div className="deadline-icon">⏰</div>
      <div className="pair-body">
        <div className="pair-title">
          {title} <CourseTag course={deadline.course} />
          {deadline.post_id && <OriginalLink url={deadline.url} />}
          {deadline.manual && <span className="badge">вручную</span>}
          {deadline.check && <span className="badge badge-check" title="Срок понят нейронкой неуверенно">проверь</span>}
          {deadline.recording && (
            <Link to={`/recordings/${deadline.recording.id}?t=${Math.floor(deadline.recording.t ?? 0)}`} onClick={(e) => e.stopPropagation()} className="small">
              🎬 сказано на паре
            </Link>
          )}
          {deadline.status === "cancelled" && <span className="badge badge-cancelled">отменён</span>}
        </div>
        <div className="muted small">
          до {dayLabel(deadline.due_at).toLowerCase()}, {time(deadline.due_at)} · {relative(deadline.due_at)}
          {deadline.moved_from && <span className="warn"> · перенесли с {dateTime(deadline.moved_from)}</span>}
        </div>
      </div>
    </div>
  );
}

// Пара строкой в ленте ближайших событий
export function PairMini({ pair }: { pair: Pair }) {
  return (
    <Link to={pair.course ? `/courses/${pair.course.id}` : "/schedule"} className="event-mini">
      <span className="event-time">
        {time(pair.starts_at)}
        {pair.ends_at && <span className="muted">–{time(pair.ends_at)}</span>}
      </span>
      <span className="event-body">
        <span className="pair-title">{pair.title}</span> <CourseTag course={pair.course} />
        <span className="muted small">
          {" "}
          · {pair.location ?? "место не указано"}
          {pair.online && " · онлайн"}
        </span>
        {pair.alert && <span className="small warn"> 🔔</span>}
      </span>
    </Link>
  );
}

// События по дням: «Сегодня», «Завтра», «пн, 16 ноября»
export function EventsByDay({ events, onDeadline }: { events: CalendarEvent[]; onDeadline?: (d: Deadline) => void }) {
  const days: [string, CalendarEvent[]][] = [];
  for (const e of events) {
    const key = dayKey(eventTime(e));
    if (!days.length || days[days.length - 1][0] !== key) days.push([key, []]);
    days[days.length - 1][1].push(e);
  }
  return (
    <>
      {days.map(([key, list]) => (
        <div key={key} className="events-day">
          <h3>{dayLabel(eventTime(list[0]))}</h3>
          {list.map((e) =>
            e.kind === "pair" ? (
              <PairMini key={`p${e.id}`} pair={e} />
            ) : (
              <DeadlineCard key={`d${e.id}`} deadline={e} onClick={onDeadline && (() => onDeadline(e))} />
            ),
          )}
        </div>
      ))}
    </>
  );
}

// --- текст документов и поиск ---

// «Стр. 3», «Слайд 7», «Лист «Итоги»», «Глава 2, часть 3»
export function locatorLabel(loc: Locator | null | undefined): string {
  if (!loc) return "";
  const parts: string[] = [];
  if (loc.page) parts.push(`Стр. ${loc.page}`);
  if (loc.slide) parts.push(`Слайд ${loc.slide}`);
  if (loc.sheet) parts.push(`Лист «${loc.sheet}»`);
  if (loc.chapter) parts.push(`Глава ${loc.chapter}`);
  if (loc.part && loc.part > 1) parts.push(`часть ${loc.part}`);
  return parts.join(", ");
}

// Якорь куска на странице документа: #page-3, #slide-7, #part-c2-1 (только из locator: им же ссылается поиск)
export const locatorAnchor = (loc: Locator | null | undefined) =>
  loc?.page
    ? `page-${loc.page}`
    : loc?.slide
      ? `slide-${loc.slide}`
      : `part-${loc?.chapter ?? ""}-${encodeURIComponent(loc?.sheet ?? "")}-${loc?.part ?? 1}`;

// Фрагмент из поиска: сервер отмечает найденное символами \u0002 … \u0003
export function Snippet({ text }: { text: string }) {
  const parts = text.split(/(\u0002[^\u0003]*\u0003)/);
  return (
    <span className="snippet">
      {parts.map((p, i) => (p.startsWith("\u0002") ? <mark key={i}>{p.slice(1, -1)}</mark> : <span key={i}>{p}</span>))}
    </span>
  );
}

// Подсветка слов запроса в полном тексте документа
export function Highlighted({ text, terms }: { text: string; terms: string[] }) {
  if (!terms.length) return <>{text}</>;
  const escaped = terms.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const re = new RegExp(`(${escaped.join("|")})`, "gi");
  return (
    <>
      {text.split(re).map((p, i) => (i % 2 ? <mark key={i}>{p}</mark> : <span key={i}>{p}</span>))}
    </>
  );
}

// Задача строкой: срок, курс, явные источники (чат / PDF / лекция / eLearn), быстрое подтверждение; клик открывает карточку
export function TaskRow({
  task,
  showCourse = true,
  onChange,
}: {
  task: Task;
  showCourse?: boolean;
  onChange?: () => void;
}) {
  const nav = useNavigate();
  const steward = useSteward();
  const [busy, setBusy] = useState(false);
  const [confirmedOpt, setConfirmedOpt] = useState<boolean | null>(null);
  const [dismissedOpt, setDismissedOpt] = useState(false);

  if (dismissedOpt) return null;

  const isConfirmed = confirmedOpt ?? Boolean(task.confirmed ?? task.origin === "manual");
  const canConfirm = (steward || Boolean(task.personal)) && task.origin === "llm" && !isConfirmed && task.status !== "dismissed";
  const effectiveStatus = confirmedOpt && task.status === "maybe" ? "open" : task.status;
  const soon = task.deadline && !task.passed && new Date(task.deadline).getTime() - Date.now() < 2 * 86400000;
  const badges = task.source_badges ?? [];

  const confirmTask = async (e: React.MouseEvent) => {
    e.preventDefault();
    e.stopPropagation();
    if (busy) return;
    setBusy(true);
    try {
      await api.editTask(task.id, {
        confirmed: true,
        ...(task.status === "maybe" ? { status: "open" } : {}),
      });
      setConfirmedOpt(true);
      onChange?.();
    } finally {
      setBusy(false);
    }
  };

  const dismissTask = async (e: React.MouseEvent) => {
    e.preventDefault();
    e.stopPropagation();
    if (busy) return;
    setBusy(true);
    try {
      await api.editTask(task.id, { status: "dismissed" });
      setDismissedOpt(true);
      onChange?.();
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className={`task-row task-${effectiveStatus} ${soon ? "deadline-soon" : ""} ${task.passed ? "deadline-passed" : ""}`}
      onClick={() => nav(`/tasks/${task.id}`)}
      role="link"
      tabIndex={0}
      onKeyDown={(e) => {
        if (e.key === "Enter") nav(`/tasks/${task.id}`);
      }}
    >
      <span className="task-check">{effectiveStatus === "done" ? "✔" : effectiveStatus === "maybe" ? "?" : "☐"}</span>
      <span className="task-body">
        <span className="task-title">
          <Link to={`/tasks/${task.id}`} className="task-title-link" onClick={(e) => e.stopPropagation()}>
            {task.title}
          </Link>{" "}
          {showCourse && (task.course ? <span className="tag">{task.course.short}</span> : <span className="tag tag-none">без курса</span>)}
          {task.personal && <span className="badge">своя</span>}
          {!!task.mine?.length && <span className="badge badge-mine">изменено у вас</span>}
          {effectiveStatus === "maybe" && <span className="badge badge-check">возможно</span>}
          {task.origin === "llm" && isConfirmed && (
            <span className="badge badge-confirmed" title="Задание проверено и защищено от удаления при сбросе нейронки">
              ✓ подтверждено
            </span>
          )}
        </span>
        <span className="task-meta-line muted small">
          <span>
            {task.deadline ? `до ${dayLabel(task.deadline).toLowerCase()}, ${time(task.deadline)} · ${relative(task.deadline)}` : "без срока"}
            {task.deadline && task.deadline_from === "elearn" && (
              <span className="deadline-origin-tag" title="Официальный срок из eLearn">
                {" "}
                · 🎓 срок eLearn
              </span>
            )}
            {task.deadline && task.deadline_from === "llm" && (
              <span className="deadline-origin-tag" title="Срок распознан нейронкой из текста/лекции">
                {" "}
                · ✦ срок от нейронки
              </span>
            )}
            {task.steps_total > 0 && ` · шаги ${task.steps_done}/${task.steps_total}`}
            {task.source_preview?.author && ` · от ${task.source_preview.author}`}
          </span>
          {badges.length > 0 && (
            <span className="task-source-pills">
              {badges.map((b, i) =>
                b.href ? (
                  <Link
                    key={`${b.kind}-${b.href}-${i}`}
                    to={b.href}
                    className={`source-pill source-pill-${b.kind}`}
                    title={`Источник задания: ${b.title}${task.source_preview?.quote ? `\n«${task.source_preview.quote}»` : ""}`}
                    onClick={(e) => e.stopPropagation()}
                  >
                    {b.label}
                  </Link>
                ) : (
                  <span key={`${b.kind}-${i}`} className={`source-pill source-pill-${b.kind}`} title={b.title}>
                    {b.label}
                  </span>
                ),
              )}
            </span>
          )}
        </span>
        {task.source_preview?.quote && (
          <span className="task-source-quote muted small">«{task.source_preview.quote}»</span>
        )}
      </span>
      {canConfirm && (
        <span className="task-quick-actions" onClick={(e) => e.stopPropagation()}>
          <button
            type="button"
            className="task-confirm-btn"
            disabled={busy}
            onClick={confirmTask}
            title="Подтвердить, что это реальное учебное задание (сохранится при любом сбросе нейронки)"
          >
            ✓ Подтвердить
          </button>
          <button
            type="button"
            className="task-dismiss-btn"
            disabled={busy}
            onClick={dismissTask}
            title="Это не задание — убрать из списка"
          >
            ✕
          </button>
        </span>
      )}
    </div>
  );
}
