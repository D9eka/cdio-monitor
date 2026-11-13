import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, eventTime, type CalendarEvent, type CourseDetail, type CourseStatus, type Item } from "../api";
import { DeadlineCard, FileRow, ItemCard, Loading, PairCard, TaskRow, useLoad } from "../components";
import { day, dayKey, dayLabel, duration } from "../format";

type Tab = "feed" | "tasks" | "materials" | "recordings" | "schedule";

const STATUS_LABEL: Record<CourseStatus, string> = { active: "Активный", archive: "В архиве", ignore: "Игнор" };

export default function CoursePage() {
  const id = Number(useParams().id);
  const [tab, setTab] = useState<Tab>("feed");
  const { data, error, reload } = useLoad(() => api.course(id), [id]);
  if (!data) return <Loading error={error} />;
  const ahead = data.pairs.filter((p) => p.state !== "past").length + data.deadlines.filter((d) => !d.passed).length;

  return (
    <>
      <h2>
        {data.name}
        {data.short && data.short !== data.name && <span className="muted"> ({data.short})</span>}{" "}
        {data.status !== "active" && <span className="badge">{STATUS_LABEL[data.status]}</span>}
      </h2>
      {data.teacher && <p className="muted">{data.teacher}</p>}
      <StatusSwitch course={data} onChange={reload} />
      <div className="tabs">
        {(
          [
            ["feed", "Лента"],
            ["tasks", `Задачи (${data.tasks.filter((t) => t.status === "open" || t.status === "maybe").length})`],
            ["materials", "Материалы"],
            ["recordings", `Записи пар (${data.recordings.length})`],
            ["schedule", `Расписание (${ahead})`],
          ] as [Tab, string][]
        ).map(([key, label]) => (
          <button key={key} className={tab === key ? "active" : ""} onClick={() => setTab(key)}>
            {label}
          </button>
        ))}
      </div>
      {tab === "feed" && <Feed id={id} />}
      {tab === "tasks" && (
        <div>
          {data.tasks.length === 0 && <p className="muted">Задач нет.</p>}
          {data.tasks
            .filter((t) => t.status !== "dismissed")
            .map((t) => (
              <TaskRow key={t.id} task={t} showCourse={false} />
            ))}
        </div>
      )}
      {tab === "materials" && <Materials id={id} />}
      {tab === "recordings" && (
        <div>
          {data.recordings.length === 0 && <p className="muted">Записей пар нет.</p>}
          {data.recordings.map((r) => (
            <Link key={r.id} to={`/recordings/${r.id}`} className="file">
              <span>🎬</span>
              <span>{r.title}</span>
              <span className="muted">
                {r.start && day(r.start)} {duration(r.duration_s)}
              </span>
            </Link>
          ))}
          {data.videos.length > 0 && (
            <>
              <h3>Видео по ссылкам из постов</h3>
              {data.videos.map((v) => (
                <Link key={v.id} to={`/recordings/${v.id}`} className="file">
                  <span>📺</span>
                  <span>{v.title}</span>
                  <span className="muted">{duration(v.duration_s)}</span>
                </Link>
              ))}
            </>
          )}
        </div>
      )}
      {tab === "schedule" && <CourseSchedule course={data} onChange={reload} />}
    </>
  );
}

// Активный / архив / игнор; «как в sources.yaml» снимает ручной выбор
function StatusSwitch({ course, onChange }: { course: CourseDetail; onChange: () => void }) {
  const set = async (status: CourseStatus | null) => {
    await api.setCourseStatus(course.id, status);
    onChange();
  };
  return (
    <div className="status-switch">
      {(Object.keys(STATUS_LABEL) as CourseStatus[]).map((s) => (
        <button key={s} className={course.status === s ? "active" : ""} onClick={() => set(s === course.status_config ? null : s)}>
          {STATUS_LABEL[s]}
        </button>
      ))}
      <span className="muted small">
        {course.status === "active" ? "курс виден на главной и в сводках" : "курс скрыт с главной и из сводок"}
      </span>
    </div>
  );
}

// Пары и сроки курса по дням: сначала то, что впереди, потом прошедшие (свежие сверху)
function CourseSchedule({ course, onChange }: { course: CourseDetail; onChange: () => void }) {
  const events: CalendarEvent[] = [...course.pairs, ...course.deadlines];
  const isAhead = (e: CalendarEvent) => (e.kind === "pair" ? e.state !== "past" : !e.passed);
  const ahead = events.filter(isAhead).sort((a, b) => eventTime(a).localeCompare(eventTime(b)));
  const past = events.filter((e) => !isAhead(e)).sort((a, b) => eventTime(b).localeCompare(eventTime(a)));
  const render = (list: CalendarEvent[]) => {
    const out: React.ReactNode[] = [];
    let last = "";
    for (const e of list) {
      const key = dayKey(eventTime(e));
      if (key !== last) out.push(<h3 key={`h${key}`}>{dayLabel(eventTime(e))}</h3>);
      last = key;
      out.push(
        e.kind === "pair" ? (
          <PairCard key={`p${e.id}`} pair={e} editable onChange={onChange} />
        ) : (
          <DeadlineCard key={`d${e.id}`} deadline={e} />
        ),
      );
    }
    return out;
  };
  return (
    <div>
      {ahead.length === 0 ? <p className="muted">Впереди на 4 недели ни пар, ни сроков.</p> : render(ahead)}
      {past.length > 0 && (
        <>
          <h2>Прошедшие</h2>
          {render(past)}
        </>
      )}
    </div>
  );
}

function Feed({ id }: { id: number }) {
  const [items, setItems] = useState<Item[]>([]);
  const [total, setTotal] = useState<number | null>(null);
  const load = (offset: number) =>
    api.feed(id, offset).then((r) => {
      setTotal(r.total);
      setItems((prev) => (offset === 0 ? r.items : [...prev, ...r.items]));
    });
  useEffect(() => {
    load(0);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);
  if (total === null) return <Loading error={null} />;
  return (
    <div>
      {total === 0 && <p className="muted">Записей нет.</p>}
      {items.map((item) => (
        <ItemCard key={item.id} item={item} />
      ))}
      {items.length < total && (
        <button onClick={() => load(items.length)}>Ещё ({total - items.length})</button>
      )}
    </div>
  );
}

function Materials({ id }: { id: number }) {
  const { data, error } = useLoad(() => api.materials(id), [id]);
  if (!data) return <Loading error={error} />;
  if (data.length === 0) return <p className="muted">Файлов нет.</p>;
  return (
    <div>
      {data.map((g) => (
        <details key={g.group} open={data.length <= 6}>
          <summary>
            {g.group} <span className="muted">({g.files.length})</span>
          </summary>
          {g.files.map((f) => (
            <FileRow key={f.id} file={f} />
          ))}
        </details>
      ))}
    </div>
  );
}
