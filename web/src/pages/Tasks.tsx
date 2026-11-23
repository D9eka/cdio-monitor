import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, type Task, type TaskFull, type TaskStatus } from "../api";
import { CourseTag, Loading, TaskRow, useLoad } from "../components";
import { OriginalLink } from "../origin";
import { useSteward } from "../session";
import { clock, dateTime, dayLabel, isoToLocalInput, localInputToIso, relative, time } from "../format";

// Список задач по группам: проверить, впереди, без срока, прошло, сделано
export default function TasksPage() {
  const { data, error, reload } = useLoad(() => api.tasks(), []);
  const [course, setCourse] = useState<number | null>(null);
  const [showOld, setShowOld] = useState(false);
  if (!data) return <Loading error={error} />;
  const list = data.filter((t) => course === null || t.course?.id === course);
  const courses = [...new Map(data.filter((t) => t.course).map((t) => [t.course!.id, t.course!])).values()];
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
        Задачи нашла нейронка в постах и на парах. Сроки задач видны в расписании. Поправленное вручную повторный разбор не трогает.
      </p>
      {courses.length > 1 && (
        <div className="tabs">
          <button className={course === null ? "active" : ""} onClick={() => setCourse(null)}>
            все
          </button>
          {courses.map((c) => (
            <button key={c.id} className={course === c.id ? "active" : ""} onClick={() => setCourse(c.id)}>
              {c.short}
            </button>
          ))}
        </div>
      )}
      {list.length === 0 && <p className="muted">Задач нет. Их найдёт нейронка: monitor llm posts.</p>}
      {groups.map(
        ([title, tasks]) =>
          tasks.length > 0 && (
            <section key={title}>
              <h3>
                {title} <span className="muted">({tasks.length})</span>
              </h3>
              {tasks.map((t) => (
                <TaskRow key={t.id} task={t} showCourse={course === null} />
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
            <TaskRow key={t.id} task={t} showCourse={course === null} />
          ))}
          {done.length > 0 && <h3>Сделано</h3>}
          {done.map((t) => (
            <TaskRow key={t.id} task={t} showCourse={course === null} />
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
  const { data, error } = useLoad(() => api.task(id), [id]);
  const [task, setTask] = useState<TaskFull | null>(null);
  const t = task ?? data;
  if (!t) return <Loading error={error} />;
  const save = async (body: Parameters<typeof api.editTask>[1]) => setTask(await api.editTask(t.id, body));
  const mine = t.mine ?? [];

  return (
    <>
      <EditableTitle task={t} onSave={(title) => save({ title })} />
      <div className="muted rec-head">
        <CourseTag course={t.course} /> <span className={`badge task-badge-${t.status}`}>{STATUS_LABEL[t.status]}</span>
        {t.origin === "llm" && t.confidence !== null && (
          <span className="small"> · нейронка уверена на {Math.round(t.confidence * 100)}%</span>
        )}
        {t.edited.length > 0 && <span className="small"> · поправлено вручную</span>}
      </div>

      {mine.length > 0 && <MineBanner task={t} onReset={() => save({ reset: mine })} />}
      <div className="task-actions">
        {t.status !== "done" && <button className="primary" onClick={() => save({ status: "done" })}>Сделано</button>}
        {t.status === "maybe" && <button onClick={() => save({ status: "open" })}>Да, это задание</button>}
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

      <h3>Откуда</h3>
      {t.sources.length === 0 && <p className="muted small">Добавлено вручную.</p>}
      {t.sources.map((s, i) =>
        s.kind === "post" ? (
          <div key={i} className="card">
            <div className="card-head">
              <Link to={`/posts/${s.item_id}`}>пост</Link>
              <span className="muted small">
                {s.where} {s.author && `· ${s.author}`} {s.at && `· ${dateTime(s.at)}`}
              </span>
              <OriginalLink url={s.url} />
            </div>
            {s.quote && <blockquote className="small">{s.quote}</blockquote>}
          </div>
        ) : (
          <div key={i} className="card">
            <div className="card-head">
              <Link to={`/recordings/${s.artifact_id}?t=${Math.floor(s.t ?? 0)}`}>
                🎬 на паре, {clock(s.t ?? 0)}
              </Link>
              <span className="muted small">
                {s.where} {s.at && `· ${dateTime(s.at)}`}
              </span>
            </div>
            {s.quote && <blockquote className="small">{s.quote}</blockquote>}
          </div>
        ),
      )}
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
