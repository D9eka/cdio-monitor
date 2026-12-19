import { useEffect, useMemo, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, fileUrl, type AgentProvider, type HomeworkAuditReport, type Task, type TaskFull, type TaskStatus } from "../api";
import { CourseTag, Loading, TaskRow, useLoad } from "../components";
import { OriginalLink } from "../origin";
import { useSteward } from "../session";
import { clock, dateTime, dayLabel, isoToLocalInput, localInputToIso, relative, time } from "../format";

// Список задач по группам: проверить, впереди, без срока, прошло, сделано
export default function TasksPage() {
  const { data, error, reload } = useLoad(() => api.tasks(), []);
  const [course, setCourse] = useState<number | "none" | null>(null);
  const [confirmFilter, setConfirmFilter] = useState<"all" | "unconfirmed" | "confirmed">("all");
  const [sourceFilter, setSourceFilter] = useState<"all" | "chat" | "file" | "recording" | "elearn" | "manual">("all");
  const [showOld, setShowOld] = useState(false);
  if (!data) return <Loading error={error} />;

  const activeData = data.filter((t) => t.status !== "dismissed");
  const unconfirmedCount = activeData.filter((t) => t.origin === "llm" && !t.confirmed).length;
  const confirmedCount = activeData.filter((t) => Boolean(t.confirmed ?? t.origin === "manual")).length;
  const hasUnassigned = activeData.some((t) => !t.course);

  const hasSourceKind = (t: Task, kind: "chat" | "file" | "recording" | "elearn" | "manual") => {
    const badges = t.source_badges ?? [];
    if (kind === "manual") return t.origin === "manual" || badges.some((b) => b.kind === "manual");
    if (kind === "chat") return badges.some((b) => b.kind === "telegram" || b.kind === "vk" || b.kind === "post");
    if (kind === "recording") return badges.some((b) => b.kind === "recording");
    if (kind === "elearn") return badges.some((b) => b.kind === "elearn") || t.deadline_from === "elearn";
    return badges.some((b) => !["telegram", "vk", "post", "recording", "elearn", "manual"].includes(b.kind));
  };

  const list = activeData.filter((t) => {
    if (course === "none" && t.course !== null) return false;
    if (typeof course === "number" && t.course?.id !== course) return false;
    const isConf = Boolean(t.confirmed ?? t.origin === "manual");
    if (confirmFilter === "unconfirmed" && isConf) return false;
    if (confirmFilter === "confirmed" && !isConf) return false;
    if (sourceFilter !== "all" && !hasSourceKind(t, sourceFilter)) return false;
    return true;
  });
  const courses = [...new Map(activeData.filter((t) => t.course).map((t) => [t.course!.id, t.course!])).values()];
  // Задача без срока считается свежей месяц с того дня, как её дали (пост или пара)
  const monthAgo = Date.now() - 30 * 86400000;
  const recent = (t: Task) => new Date(t.source_at ?? t.created_at).getTime() > monthAgo;
  const alive = (t: Task) => (t.deadline ? !t.passed : recent(t));
  const groups: [string, Task[], string?][] = [
    ["Проверить: возможно, задание", list.filter((t) => t.status === "maybe" && alive(t))],
    ["Впереди", list.filter((t) => t.status === "open" && t.deadline && !t.passed)],
    ["Без срока", list.filter((t) => t.status === "open" && !t.deadline && recent(t))],
  ];
  const old = list.filter(
    (t) => (t.status === "open" || t.status === "maybe") && !groups.some(([, g]) => g.includes(t)),
  );
  const done = list.filter((t) => t.status === "done");
  return (
    <>
      <div className="section-head">
        <h2>Задачи</h2>
        <NewTask onDone={reload} />
      </div>
      <p className="muted small">
        У каждой задачи указан источник (чат, PDF/DOCX-файл, запись лекции, eLearn). Нажмите «✓ Подтвердить» у реальных заданий: при сбросе нейронки подтверждённые задачи сохраняются, а остальные пересобираются заново.
      </p>
      <div className="tabs">
        <button className={confirmFilter === "all" ? "active" : ""} onClick={() => setConfirmFilter("all")}>
          все ({activeData.length})
        </button>
        <button className={confirmFilter === "unconfirmed" ? "active" : ""} onClick={() => setConfirmFilter("unconfirmed")}>
          на проверку от нейронки ({unconfirmedCount})
        </button>
        <button className={confirmFilter === "confirmed" ? "active" : ""} onClick={() => setConfirmFilter("confirmed")}>
          ✓ подтверждённые ({confirmedCount})
        </button>
      </div>
      <div className="tabs">
        {(
          [
            ["all", "все источники"],
            ["chat", "💬 чат"],
            ["file", "📄 файлы"],
            ["recording", "🎬 лекции"],
            ["elearn", "🎓 eLearn"],
            ["manual", "✍ вручную"],
          ] as const
        ).map(([key, label]) => (
          <button key={key} className={sourceFilter === key ? "active" : ""} onClick={() => setSourceFilter(key)}>
            {label}
          </button>
        ))}
      </div>
      {(courses.length > 1 || hasUnassigned) && (
        <div className="tabs">
          <button className={course === null ? "active" : ""} onClick={() => setCourse(null)}>
            все курсы
          </button>
          {courses.map((c) => (
            <button key={c.id} className={course === c.id ? "active" : ""} onClick={() => setCourse(c.id)}>
              {c.short}
            </button>
          ))}
          {hasUnassigned && (
            <button className={course === "none" ? "active" : ""} onClick={() => setCourse("none")}>
              без курса
            </button>
          )}
        </div>
      )}
      {list.length === 0 && <p className="muted">По выбранному фильтру задач нет.</p>}
      {groups.map(
        ([title, tasks]) =>
          tasks.length > 0 && (
            <section key={title}>
              <h3>
                {title} <span className="muted">({tasks.length})</span>
              </h3>
              {tasks.map((t) => (
                <TaskRow key={t.id} task={t} showCourse={typeof course !== "number"} onChange={reload} />
              ))}
            </section>
          ),
      )}
      {(old.length > 0 || done.length > 0) && (
        <button className="link" onClick={() => setShowOld(!showOld)}>
          {showOld ? "скрыть старое" : `старое и сделанное (${old.length + done.length})`}
        </button>
      )}
      {showOld && (
        <>
          {old.length > 0 && <h3>Срок прошёл или давно без срока</h3>}
          {old.map((t) => (
            <TaskRow key={t.id} task={t} showCourse={typeof course !== "number"} onChange={reload} />
          ))}
          {done.length > 0 && <h3>Сделано</h3>}
          {done.map((t) => (
            <TaskRow key={t.id} task={t} showCourse={typeof course !== "number"} onChange={reload} />
          ))}
        </>
      )}
    </>
  );
}

function NewTask({ onDone }: { onDone: () => void }) {
  const [open, setOpen] = useState(false);
  const [title, setTitle] = useState("");
  const [deadline, setDeadline] = useState("");
  if (!open)
    return (
      <button className="button-link" onClick={() => setOpen(true)}>
        + задача
      </button>
    );
  return (
    <form
      className="inline-form"
      onSubmit={async (e) => {
        e.preventDefault();
        await api.addTask({ title, deadline: deadline ? localInputToIso(deadline) : undefined });
        setOpen(false);
        setTitle("");
        setDeadline("");
        onDone();
      }}
    >
      <input placeholder="Что сделать" value={title} onChange={(e) => setTitle(e.target.value)} required />
      <input type="datetime-local" value={deadline} onChange={(e) => setDeadline(e.target.value)} />
      <button type="submit">Добавить</button>
      <button type="button" className="link" onClick={() => setOpen(false)}>
        отмена
      </button>
    </form>
  );
}

const STATUS_LABEL: Record<TaskStatus, string> = { open: "задание", maybe: "возможно задание", done: "сделано", dismissed: "не задание" };

// Карточка задачи: описание, срок, чек-лист, откуда она
export function TaskPage() {
  const id = Number(useParams().id);
  const steward = useSteward();
  const { data, error } = useLoad(() => api.task(id), [id]);
  const [task, setTask] = useState<TaskFull | null>(null);
  const t = task ?? data;
  if (!t) return <Loading error={error} />;
  const save = async (body: Parameters<typeof api.editTask>[1]) => setTask(await api.editTask(t.id, body));
  const mine = t.mine ?? [];
  const isConfirmed = Boolean(t.confirmed ?? t.origin === "manual");
  const canManageConfirm = (steward || Boolean(t.personal)) && t.origin === "llm";

  return (
    <>
      <EditableTitle task={t} onSave={(title) => save({ title })} />
      <div className="muted rec-head">
        <CourseTag course={t.course} /> <span className={`badge task-badge-${t.status}`}>{STATUS_LABEL[t.status]}</span>
        {isConfirmed ? (
          <span className="badge badge-confirmed" title="Защищено от удаления при сбросе нейронки">
            {t.origin === "manual" ? "✍ создано вручную" : "✓ подтверждено"}
          </span>
        ) : (
          <span className="badge badge-check">не подтверждено</span>
        )}
        {t.origin === "llm" && t.confidence !== null && (
          <span className="small"> · нейронка уверена на {Math.round(t.confidence * 100)}%</span>
        )}
        {t.edited.length > 0 && <span className="small"> · поправлено вручную</span>}
        {canManageConfirm && isConfirmed && (
          <>
            {" · "}
            <button type="button" className="link small" onClick={() => save({ confirmed: false })}>
              снять подтверждение
            </button>
          </>
        )}
      </div>

      {mine.length > 0 && <MineBanner task={t} onReset={() => save({ reset: mine })} />}
      <div className="task-actions">
        {t.status !== "done" && <button className="primary" onClick={() => save({ status: "done" })}>Сделано</button>}
        {canManageConfirm && !isConfirmed && t.status !== "dismissed" && (
          <button
            type="button"
            className="btn-confirm-strong"
            onClick={() => save({ confirmed: true, ...(t.status === "maybe" ? { status: "open" } : {}) })}
          >
            ✓ Подтвердить задание
          </button>
        )}
        {t.status === "maybe" && !canManageConfirm && (
          <button onClick={() => save({ status: "open" })}>Да, это задание</button>
        )}
        {t.status !== "dismissed" && <button onClick={() => save({ status: "dismissed" })}>Не задание</button>}
        {(t.status === "done" || t.status === "dismissed") && <button onClick={() => save({ status: "open" })}>Вернуть</button>}
        <Link
          to={`/chat?task=${t.id}&title=${encodeURIComponent(t.title)}&skill=homework-coach${t.course ? `&course=${t.course.id}` : ""}`}
          className="button-link"
        >
          ✦ Помощь агента с ДЗ
        </Link>
      </div>

      <DeadlineEdit task={t} onSave={save} />
      {t.submit && <p className="small">Как сдавать: {t.submit}</p>}
      <Description task={t} onSave={(description) => save({ description })} />

      <h3>Шаги</h3>
      <Steps task={t} onChange={setTask} />

      <HomeworkAuditPanel task={t} />

      <h3>Откуда найдено задание</h3>
      {t.official_deadline_source && (
        <div className="card">
          <div className="card-head">
            <span className="source-pill source-pill-elearn">🎓 Официальный срок eLearn</span>
            <strong>{t.official_deadline_source.title}</strong>
            <span className="muted small">
              {t.official_deadline_source.where} · до {dateTime(t.official_deadline_source.due_at)}
            </span>
            <OriginalLink url={t.official_deadline_source.url} />
          </div>
        </div>
      )}
      {t.sources.length === 0 && !t.official_deadline_source && (
        <p className="muted small">
          {t.origin === "manual" ? "✍ Добавлено вручную." : "✦ Создано нейронкой, привязка к исходному материалу не указана."}
        </p>
      )}
      {t.sources.map((s, i) => {
        if (s.kind === "post") {
          return (
            <div key={i} className="card">
              <div className="card-head">
                <span className={`source-pill source-pill-${s.channel ?? "post"}`}>{s.badge ?? "💬 Сообщение"}</span>
                <Link to={s.href ?? `/posts/${s.item_id}`}>открыть сообщение</Link>
                <span className="muted small">
                  {s.where} {s.author && `· ${s.author}`} {s.at && `· ${dateTime(s.at)}`}
                </span>
                <OriginalLink url={s.url} />
              </div>
              {s.quote && <blockquote className="small">{s.quote}</blockquote>}
            </div>
          );
        }
        if (s.kind === "document") {
          return (
            <div key={i} className="card">
              <div className="card-head">
                <span className={`source-pill source-pill-${s.channel ?? "document"}`}>{s.badge ?? `📄 ${s.file_type ?? "Файл"}`}</span>
                <Link to={s.href ?? `/documents/${s.artifact_id}`}>
                  {s.where ?? "Документ"}
                  {s.page ? ` (стр. ${s.page})` : s.slide ? ` (слайд ${s.slide})` : ""}
                </Link>
                {s.downloadable && (
                  <a href={fileUrl(s.artifact_id)} target="_blank" rel="noreferrer" className="small">
                    скачать оригинал
                  </a>
                )}
                {s.via_item_id && (
                  <Link to={`/posts/${s.via_item_id}`} className="small muted">
                    из сообщения →
                  </Link>
                )}
                {s.at && <span className="muted small">· {dateTime(s.at)}</span>}
              </div>
              {s.quote && <blockquote className="small">{s.quote}</blockquote>}
            </div>
          );
        }
        if (s.kind === "web") {
          return (
            <div key={i} className="card">
              <div className="card-head">
                <span className="source-pill source-pill-web">{s.badge ?? "🌐 Сайт"}</span>
                <Link to={s.href ?? `/documents/${s.artifact_id}`}>{s.where ?? "Веб-материал"}</Link>
                <OriginalLink url={s.url ?? null} />
                {s.via_item_id && (
                  <Link to={`/posts/${s.via_item_id}`} className="small muted">
                    из сообщения →
                  </Link>
                )}
              </div>
              {s.quote && <blockquote className="small">{s.quote}</blockquote>}
            </div>
          );
        }
        return (
          <div key={i} className="card">
            <div className="card-head">
              <span className="source-pill source-pill-recording">{s.badge ?? "🎬 Лекция"}</span>
              <Link to={s.href ?? `/recordings/${s.artifact_id}?t=${Math.floor(s.t ?? 0)}`}>
                {s.where ?? "Запись пары"} — таймкод {clock(s.t ?? 0)}
              </Link>
              {s.at && <span className="muted small">· {dateTime(s.at)}</span>}
            </div>
            {s.quote && <blockquote className="small">{s.quote}</blockquote>}
          </div>
        );
      })}
    </>
  );
}

function EditableTitle({ task, onSave }: { task: TaskFull; onSave: (title: string) => void }) {
  const [edit, setEdit] = useState(false);
  const [value, setValue] = useState(task.title);
  if (!edit)
    return (
      <h2>
        {task.title}{" "}
        <button className="link small" onClick={() => setEdit(true)}>
          изменить
        </button>
      </h2>
    );
  return (
    <form
      className="inline-form"
      onSubmit={(e) => {
        e.preventDefault();
        onSave(value);
        setEdit(false);
      }}
    >
      <input value={value} onChange={(e) => setValue(e.target.value)} autoFocus />
      <button type="submit">Сохранить</button>
    </form>
  );
}

const FROM: Record<string, string> = { elearn: "срок из eLearn", llm: "срок поняла нейронка", manual: "срок поставлен вручную" };

function DeadlineEdit({ task, onSave }: { task: TaskFull; onSave: (body: { deadline?: string; clear_deadline?: boolean }) => void }) {
  const [edit, setEdit] = useState(false);
  const [value, setValue] = useState(task.deadline ? isoToLocalInput(task.deadline) : "");
  return (
    <div className="task-deadline">
      {task.deadline ? (
        <span className={task.passed ? "muted" : ""}>
          ⏰ до {dayLabel(task.deadline).toLowerCase()}, {time(task.deadline)} · {relative(task.deadline)}
        </span>
      ) : (
        <span className="muted">Срок не назван</span>
      )}
      {task.deadline_text && <span className="muted small"> («{task.deadline_text}»)</span>}
      {task.deadline_from && <span className="muted small"> · {FROM[task.deadline_from]}</span>}{" "}
      {!edit ? (
        <button className="link small" onClick={() => setEdit(true)}>
          изменить срок
        </button>
      ) : (
        <form
          className="inline-form"
          onSubmit={(e) => {
            e.preventDefault();
            onSave(value ? { deadline: localInputToIso(value) } : { clear_deadline: true });
            setEdit(false);
          }}
        >
          <input type="datetime-local" value={value} onChange={(e) => setValue(e.target.value)} />
          <button type="submit">Сохранить</button>
          <button type="button" className="link" onClick={() => setEdit(false)}>
            отмена
          </button>
        </form>
      )}
    </div>
  );
}

function Description({ task, onSave }: { task: TaskFull; onSave: (text: string) => void }) {
  const [edit, setEdit] = useState(false);
  const [value, setValue] = useState(task.description ?? "");
  if (edit)
    return (
      <form
        onSubmit={(e) => {
          e.preventDefault();
          onSave(value);
          setEdit(false);
        }}
      >
        <textarea className="task-desc-edit" value={value} onChange={(e) => setValue(e.target.value)} rows={5} />
        <button type="submit">Сохранить</button>
      </form>
    );
  return (
    <div className="card-text">
      {task.description || <span className="muted">Без описания.</span>}{" "}
      <button className="link small" onClick={() => setEdit(true)}>
        изменить
      </button>
    </div>
  );
}

function Steps({ task, onChange }: { task: TaskFull; onChange: (t: TaskFull) => void }) {
  const [text, setText] = useState("");
  // Шаги общей задачи меняет ответственный; участник только отмечает их у себя
  const canEdit = useSteward() || !!task.personal;
  return (
    <div className="steps">
      {task.steps.length === 0 && <p className="muted small">Шагов нет.</p>}
      {task.steps.map((s) => (
        <label key={s.id} className={`step ${s.done ? "step-done" : ""}`}>
          <input type="checkbox" checked={s.done} onChange={async () => onChange(await api.editStep(s.id, { done: !s.done }))} />
          <span>{s.text}</span>
          {canEdit && (
            <button className="link small" onClick={async (e) => {
              e.preventDefault();
              onChange(await api.deleteStep(s.id));
            }}>
              ✕
            </button>
          )}
        </label>
      ))}
      {canEdit && <form
        className="inline-form"
        onSubmit={async (e) => {
          e.preventDefault();
          if (!text.trim()) return;
          onChange(await api.addStep(task.id, text));
          setText("");
        }}
      >
        <input placeholder="Добавить шаг" value={text} onChange={(e) => setText(e.target.value)} />
        <button type="submit">+</button>
      </form>}
    </div>
  );
}

const FIELD_NAME: Record<string, string> = { title: "название", description: "описание", deadline: "срок", status: "статус" };

// Участник поправил общую задачу у себя: видно что, можно вернуть как у группы или предложить группе
function MineBanner({ task, onReset }: { task: TaskFull; onReset: () => void }) {
  const steward = useSteward();
  const [sent, setSent] = useState(false);
  if (steward) return null;
  const fields: Record<string, unknown> = {};
  for (const key of task.mine ?? []) {
    if (key === "deadline") fields.deadline = task.deadline;
    else if (key === "status") fields.status = task.status;
    else if (key === "title") fields.title = task.title;
    else if (key === "description") fields.description = task.description;
  }
  return (
    <div className="banner-mine small">
      Изменено у вас: {(task.mine ?? []).map((k) => FIELD_NAME[k] ?? k).join(", ")}. Группа видит как было.{" "}
      <button className="link small" onClick={onReset}>
        вернуть как у группы
      </button>
      {sent ? (
        <span className="muted"> · отправлено ответственному</span>
      ) : (
        <button
          className="link small"
          onClick={async () => {
            await api.propose({ target: "task", target_id: task.id, fields });
            setSent(true);
          }}
        >
          предложить группе
        </button>
      )}
    </div>
  );
}

const REQ_BADGE: Record<"ok" | "partial" | "missing", string> = {
  ok: "✓ Выполнено",
  partial: "⚠ Частично",
  missing: "✗ Не найдено",
};

function HomeworkAuditPanel({ task }: { task: TaskFull }) {
  const [open, setOpen] = useState(false);
  const [file, setFile] = useState<File | null>(null);
  const [text, setText] = useState("");
  const [providers, setProviders] = useState<AgentProvider[]>([]);
  const [modelKey, setModelKey] = useState("");
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [report, setReport] = useState<HomeworkAuditReport | null>(null);

  useEffect(() => {
    if (!open || providers.length) return;
    api.agentProviders(true).then(setProviders).catch(() => undefined);
  }, [open, providers.length]);

  const modelChoices = useMemo(() => {
    const out: { key: string; label: string; providerId: string; model: string; online: boolean }[] = [];
    for (const p of providers) {
      for (const m of p.models) {
        out.push({ key: `${p.id}::${m}`, label: `${p.name} · ${m}`, providerId: p.id, model: m, online: Boolean(p.online) });
      }
    }
    return out;
  }, [providers]);

  useEffect(() => {
    if (modelKey || !modelChoices.length) return;
    const pro = modelChoices.find((m) => m.model === "deepseek-v4-pro" && m.online);
    const first = modelChoices.find((m) => m.online) ?? modelChoices[0];
    setModelKey((pro ?? first).key);
  }, [modelChoices, modelKey]);

  const runAudit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (running || (!file && text.trim().length < 20)) return;
    setRunning(true);
    setError(null);
    const chosen = modelChoices.find((m) => m.key === modelKey);
    try {
      const res = await api.auditTask(task.id, {
        file,
        text: text.trim() || undefined,
        provider_id: chosen?.providerId ?? null,
        model: chosen?.model ?? null,
      });
      setReport(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Ошибка верификации работы");
    } finally {
      setRunning(false);
    }
  };

  return (
    <section className="card audit-card">
      <div className="audit-head">
        <div>
          <h3>🧪 Верификация работы (В&amp;В по критериям курса)</h3>
          <p className="muted small">
            Загрузите черновик (.docx, .pdf, .md) или вставьте текст — агент сверит работу с требованиями задания и глоссарием курса (без оценки).
          </p>
        </div>
        <button type="button" className="small" onClick={() => setOpen((v) => !v)}>
          {open ? "Свернуть" : "Проверить черновик"}
        </button>
      </div>

      {open && (
        <form className="audit-form" onSubmit={runAudit}>
          <div className="mentor-disclaimer-bar">
            <span>
              🛡 <strong>Режим наставника (В&В):</strong> система проверяет <em>ваш собственный</em> черновик на полноту требований
              и корректность терминологии курса, но не пишет работу за студента и не выставляет оценок.
            </span>
          </div>
          <div className="audit-inputs">
            <label className="audit-file-label">
              <span>{file ? `📎 ${file.name}` : "Выбрать файл (.docx, .pdf, .md, .txt)"}</span>
              <input
                type="file"
                accept=".docx,.pdf,.md,.txt,.pptx,.xlsx"
                onChange={(e) => setFile(e.target.files?.[0] ?? null)}
              />
            </label>
            {modelChoices.length > 0 && (
              <select value={modelKey} onChange={(e) => setModelKey(e.target.value)}>
                {modelChoices.map((m) => (
                  <option key={m.key} value={m.key}>
                    {m.online ? "● " : "○ "}
                    {m.label}
                  </option>
                ))}
              </select>
            )}
          </div>
          <textarea
            rows={4}
            placeholder="Или вставьте фрагмент / текст черновика прямо сюда..."
            value={text}
            onChange={(e) => setText(e.target.value)}
            disabled={running}
          />
          {error && <p className="err small">{error}</p>}
          <div className="audit-actions">
            <button type="submit" className="primary" disabled={running || (!file && text.trim().length < 20)}>
              {running ? "Сверяю с требованиями и глоссарием..." : "Запустить проверку В&В"}
            </button>
            {file && (
              <button type="button" className="link small" onClick={() => setFile(null)}>
                убрать файл
              </button>
            )}
          </div>
        </form>
      )}

      {report && (
        <div className="audit-report">
          <div className="audit-report-head">
            <strong>Отчёт верификации: {report.filename}</strong>
            <span className="muted small">
              {report.draft_chars} симв. · {report.provider} · {report.model}
            </span>
          </div>
          {report.summary && <p>{report.summary}</p>}

          {report.requirements.length > 0 && (
            <div className="audit-table-wrap">
              <h4>Матрица соответствия требованиям</h4>
              <table className="audit-table">
                <thead>
                  <tr>
                    <th>Требование</th>
                    <th>Статус</th>
                    <th>Факт / рекомендация</th>
                  </tr>
                </thead>
                <tbody>
                  {report.requirements.map((r, i) => (
                    <tr key={i}>
                      <td>{r.criterion}</td>
                      <td>
                        <span className={`badge audit-st-${r.status}`}>{REQ_BADGE[r.status]}</span>
                      </td>
                      <td>
                        {r.evidence && <div>{r.evidence}</div>}
                        {r.advice && <div className="muted small">→ {r.advice}</div>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {report.terminology_checks.length > 0 && (
            <div className="audit-terms">
              <h4>Терминология курса</h4>
              {report.terminology_checks.map((tc, i) => (
                <div key={i} className="audit-term-item">
                  <span className={`badge audit-term-${tc.status}`}>{tc.status === "warning" ? "⚠" : "✓"} {tc.term}</span>
                  <span className="small">{tc.comment}</span>
                </div>
              ))}
            </div>
          )}

          {report.next_steps.length > 0 && (
            <div className="audit-next">
              <h4>Что поправить перед сдачей</h4>
              <ul>
                {report.next_steps.map((s, i) => (
                  <li key={i}>{s}</li>
                ))}
              </ul>
            </div>
          )}

          {report.citations.length > 0 && (
            <div className="exam-cites">
              <span className="muted small">Опора на материалы курса:</span>
              <div className="exam-cite-chips">
                {report.citations.map((c) => (
                  <Link key={c.id} to={c.url} className="cite-chip" title={c.snippet}>
                    [{c.id}] {c.title}
                  </Link>
                ))}
              </div>
            </div>
          )}

          <div className="audit-foot">
            <Link
              to={`/chat?task=${task.id}&title=${encodeURIComponent(task.title)}&skill=homework-coach${task.course ? `&course=${task.course.id}` : ""}&q=${encodeURIComponent(`По итогам проверки черновика «${report.filename}» по заданию «${task.title}» помоги доработать слабые пункты: ${report.next_steps.join("; ")}`)}`}
              className="button-link"
            >
              ✦ Доработать с агентом в чате
            </Link>
          </div>
        </div>
      )}
    </section>
  );
}
