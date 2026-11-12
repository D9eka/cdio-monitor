import { useEffect, useMemo, useState } from "react";
import { api, type CourseSummary, type Deadline, type Pair, type Week } from "../api";
import { DeadlineCard, Loading, PairCard, PairRow, useLoad } from "../components";
import { dayKey, isoToLocalInput, localInputToIso, time } from "../format";

const WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
const TZ_OFFSET_MS = 5 * 3600 * 1000; // Екатеринбург
const SLOT_PX = 92; // одна пара (1,5 часа)

// Дата по Екатеринбургу в виде «2026-11-09» и сдвиги по дням
const addDays = (iso: string, n: number) => {
  const d = new Date(iso + "T12:00:00Z");
  d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
};
const todayIso = () => new Date(Date.now() + TZ_OFFSET_MS).toISOString().slice(0, 10);
const mondayOf = (iso: string) => addDays(iso, -((new Date(iso + "T12:00:00Z").getUTCDay() + 6) % 7));
const minutesOfDay = (iso: string) => {
  const d = new Date(new Date(iso).getTime() + TZ_OFFSET_MS);
  return d.getUTCHours() * 60 + d.getUTCMinutes();
};
const hhmm = (s: string) => Number(s.slice(0, 2)) * 60 + Number(s.slice(3, 5));
// Цвет курса стабилен: из id
const hue = (p: Pair) => ((p.course?.id ?? 0) * 67) % 360;

// Шкала времени по звонкам: пара — строка фиксированной высоты, перемена — узкая полоса
type Segment = { from: number; to: number; top: number; px: number; slot?: number };
function buildScale(bells: Week["bells"]) {
  const segments: Segment[] = [];
  let top = 0;
  bells.forEach((b, i) => {
    const from = hhmm(b.start);
    const to = hhmm(b.end);
    if (i > 0) {
      const prevEnd = hhmm(bells[i - 1].end);
      const px = Math.min(28, Math.max(10, (from - prevEnd) * 0.6));
      segments.push({ from: prevEnd, to: from, top, px });
      top += px;
    }
    segments.push({ from, to, top, px: SLOT_PX, slot: b.n });
    top += SLOT_PX;
  });
  const y = (minutes: number) => {
    if (!segments.length) return 0;
    if (minutes <= segments[0].from) return 0;
    for (const s of segments) if (minutes <= s.to) return s.top + ((minutes - s.from) / (s.to - s.from)) * s.px;
    return top;
  };
  return { segments, height: top, y };
}

function useNarrow() {
  const query = "(max-width: 700px)";
  const [narrow, setNarrow] = useState(() => window.matchMedia(query).matches);
  useEffect(() => {
    const mq = window.matchMedia(query);
    const on = () => setNarrow(mq.matches);
    mq.addEventListener("change", on);
    return () => mq.removeEventListener("change", on);
  }, []);
  return narrow;
}

type Open = { type: "pair"; id: number } | { type: "deadline"; deadline: Deadline } | { type: "add-pair" } | { type: "add-deadline" };

export default function SchedulePage() {
  const [week, setWeek] = useState(mondayOf(todayIso()));
  const [selectedDay, setSelectedDay] = useState(todayIso());
  const [open, setOpen] = useState<Open | null>(null);
  const narrow = useNarrow();
  const { data, error, reload } = useLoad(() => api.schedule(week, 7), [week]);
  const scale = useMemo(() => buildScale(data?.bells ?? []), [data]);

  const days = WEEKDAYS.map((_, i) => addDays(week, i));
  const pairsOf = (d: string) => (data?.pairs ?? []).filter((p) => dayKey(p.starts_at) === d);
  const deadlinesOf = (d: string) => (data?.deadlines ?? []).filter((x) => dayKey(x.due_at) === d);
  const go = (n: number) => {
    setWeek(addDays(week, 7 * n));
    setSelectedDay(addDays(selectedDay, 7 * n));
  };
  const label = (d: string) =>
    new Date(d + "T12:00:00Z").toLocaleDateString("ru-RU", { day: "numeric", month: "short", timeZone: "UTC" });
  const close = (changed?: boolean) => {
    setOpen(null);
    if (changed) reload();
  };
  const anyDeadlines = (data?.deadlines.length ?? 0) > 0;

  return (
    <>
      <div className="section-head">
        <h2>Расписание</h2>
        <div className="toolbar">
          <button onClick={() => go(-1)}>←</button>
          <button
            onClick={() => {
              setWeek(mondayOf(todayIso()));
              setSelectedDay(todayIso());
            }}
          >
            Сегодня
          </button>
          <button onClick={() => go(1)}>→</button>
          <span className="muted small">
            {label(days[0])} – {label(days[6])}
          </span>
          <button onClick={() => setOpen({ type: "add-pair" })}>+ пара</button>
          <button onClick={() => setOpen({ type: "add-deadline" })}>+ срок</button>
        </div>
      </div>
      <p className="muted small">
        Пары из ЛК с вашими правками поверх, сроки из всех источников. Нажмите на пару: подключиться, запись и сводка или
        правка. 🔔 — в чате было оповещение про эту пару.
      </p>

      {!data && <Loading error={error} />}

      {data && narrow && (
        <>
          <div className="day-strip">
            {days.map((d, i) => (
              <button key={d} className={d === selectedDay ? "active" : ""} onClick={() => setSelectedDay(d)}>
                <span>{WEEKDAYS[i]}</span>
                <strong>{Number(d.slice(8))}</strong>
                <span className="dots">
                  {pairsOf(d).length > 0 && <i className="dot" />}
                  {deadlinesOf(d).length > 0 && <i className="dot dot-deadline" />}
                </span>
              </button>
            ))}
          </div>
          {pairsOf(selectedDay).length === 0 && deadlinesOf(selectedDay).length === 0 && (
            <p className="muted">В этот день ни пар, ни сроков.</p>
          )}
          {deadlinesOf(selectedDay).map((d) => (
            <DeadlineCard key={d.id} deadline={d} onClick={() => setOpen({ type: "deadline", deadline: d })} />
          ))}
          {pairsOf(selectedDay).map((p) => (
            <div key={p.id} className={`pair-tap pair-tap-${p.state}`} onClick={() => setOpen({ type: "pair", id: p.id })}>
              {p.alert && <div className="now-alert">🔔 {p.alert}</div>}
              <PairRow pair={p} />
            </div>
          ))}
        </>
      )}

      {data && !narrow && (
        <div className="week">
          <div className="week-hours">
            <div className="week-head" />
            {anyDeadlines && <div className="week-deadlines week-deadlines-label">сроки</div>}
            <div className="week-body" style={{ height: scale.height }}>
              {scale.segments.map((s) =>
                s.slot ? (
                  <div key={s.from} className="week-slot-label" style={{ top: s.top, height: s.px }}>
                    <strong>{s.slot}</strong>
                    <span>
                      {Math.floor(s.from / 60)}:{String(s.from % 60).padStart(2, "0")}
                    </span>
                    <span>
                      {Math.floor(s.to / 60)}:{String(s.to % 60).padStart(2, "0")}
                    </span>
                  </div>
                ) : null,
              )}
            </div>
          </div>
          {days.map((d, i) => (
            <div key={d} className={`week-day ${d === todayIso() ? "week-today" : ""}`}>
              <div className="week-head">
                {WEEKDAYS[i]} <span className="muted">{label(d)}</span>
              </div>
              {anyDeadlines && (
                <div className="week-deadlines">
                  {deadlinesOf(d).map((x) => (
                    <button
                      key={x.id}
                      className={`week-deadline ${x.passed ? "past" : ""} pair-${x.status}`}
                      onClick={() => setOpen({ type: "deadline", deadline: x })}
                      title={x.title}
                    >
                      ⏰ {time(x.due_at)} {x.course?.short ?? ""} {x.title}
                    </button>
                  ))}
                </div>
              )}
              <div className="week-body" style={{ height: scale.height }}>
                {scale.segments.map((s) => (
                  <div key={s.from} className={s.slot ? "week-slot" : "week-break"} style={{ top: s.top, height: s.px }} />
                ))}
                {pairsOf(d).map((p) => {
                  const start = minutesOfDay(p.starts_at);
                  const end = p.ends_at ? minutesOfDay(p.ends_at) : start + 90;
                  const top = scale.y(start);
                  const height = Math.max(30, scale.y(end) - top - 3);
                  return (
                    <button
                      key={p.id}
                      className={`week-pair pair-${p.status} week-pair-${p.state}`}
                      style={{ top: top + 1, height, ["--h" as string]: hue(p) }}
                      onClick={() => setOpen({ type: "pair", id: p.id })}
                      title={p.title}
                    >
                      <strong>
                        {time(p.starts_at)} {p.course?.short ?? ""} {p.alert && "🔔"}
                        {p.edited && " ✎"}
                        {p.state === "current" && " ●"}
                        {p.recording && " ▶"}
                      </strong>
                      <span>{p.title}</span>
                      <span className="muted">{p.location}</span>
                    </button>
                  );
                })}
              </div>
            </div>
          ))}
        </div>
      )}

      {open?.type === "pair" && (
        <Modal onClose={() => close()}>
          <PairDetails id={open.id} onChange={() => close(true)} />
        </Modal>
      )}
      {open?.type === "deadline" && (
        <Modal onClose={() => close()}>
          <DeadlineDetails deadline={open.deadline} onChange={() => close(true)} />
        </Modal>
      )}
      {open?.type === "add-pair" && (
        <Modal onClose={() => close()}>
          <AddPair day={selectedDay} onDone={() => close(true)} />
        </Modal>
      )}
      {open?.type === "add-deadline" && (
        <Modal onClose={() => close()}>
          <AddDeadline day={selectedDay} onDone={() => close(true)} />
        </Modal>
      )}
    </>
  );
}

function PairDetails({ id, onChange }: { id: number; onChange: () => void }) {
  const { data, error } = useLoad(() => api.pair(id), [id]);
  if (!data) return <Loading error={error} />;
  return <PairCard pair={data} editable onChange={onChange} />;
}

// Срок: перенести, отменить, снять правку — те же правки, что у пар
function DeadlineDetails({ deadline, onChange }: { deadline: Deadline; onChange: () => void }) {
  const [due, setDue] = useState(isoToLocalInput(deadline.due_at));
  const act = async (fn: () => Promise<unknown>) => {
    try {
      await fn();
      onChange();
    } catch (e) {
      alert((e as Error).message);
    }
  };
  return (
    <div>
      <DeadlineCard deadline={deadline} />
      <div className="pair-form">
        <label>
          Срок <input type="datetime-local" value={due} onChange={(e) => setDue(e.target.value)} />
        </label>
        <button onClick={() => act(() => api.move(deadline.id, { starts_at: localInputToIso(due) }))}>Перенести</button>
        {deadline.status !== "cancelled" && !deadline.manual && (
          <button className="link" onClick={() => act(() => api.cancel(deadline.id))}>
            отменить
          </button>
        )}
        {(deadline.edited || deadline.manual) && (
          <button className="link" onClick={() => act(() => api.undo(deadline.id))}>
            {deadline.manual ? "удалить" : "снять правку"}
          </button>
        )}
      </div>
    </div>
  );
}

function Modal({ children, onClose }: { children: React.ReactNode; onClose: () => void }) {
  return (
    <div className="modal-back" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <button className="link modal-close" onClick={onClose}>
          закрыть
        </button>
        {children}
      </div>
    </div>
  );
}

function AddPair({ day, onDone }: { day: string; onDone: () => void }) {
  const [title, setTitle] = useState("");
  const [start, setStart] = useState(`${day}T10:15`);
  const [end, setEnd] = useState(`${day}T11:45`);
  const [place, setPlace] = useState("");
  const save = async () => {
    if (!title) return alert("Нужно название");
    await api.add({ title, starts_at: localInputToIso(start), ends_at: localInputToIso(end), location: place || undefined });
    onDone();
  };
  return (
    <div className="pair-form">
      <h3>Пара, которой нет в ЛК</h3>
      <label>
        Название <input value={title} onChange={(e) => setTitle(e.target.value)} autoFocus />
      </label>
      <label>
        Начало <input type="datetime-local" value={start} onChange={(e) => setStart(e.target.value)} />
      </label>
      <label>
        Конец <input type="datetime-local" value={end} onChange={(e) => setEnd(e.target.value)} />
      </label>
      <label>
        Место <input value={place} onChange={(e) => setPlace(e.target.value)} />
      </label>
      <button onClick={save}>Добавить</button>
    </div>
  );
}

function AddDeadline({ day, onDone }: { day: string; onDone: () => void }) {
  const [title, setTitle] = useState("");
  const [due, setDue] = useState(`${day}T23:59`);
  const [course, setCourse] = useState<number | "">("");
  const [courses, setCourses] = useState<CourseSummary[]>([]);
  useEffect(() => {
    api.courses().then((cs) => setCourses(cs.filter((c) => c.status === "active")));
  }, []);
  const save = async () => {
    if (!title) return alert("Нужно название");
    await api.addDeadline({ title, due_at: localInputToIso(due), course_id: course === "" ? undefined : course });
    onDone();
  };
  return (
    <div className="pair-form">
      <h3>Срок, которого нет в источниках</h3>
      <label>
        Что сдать <input value={title} onChange={(e) => setTitle(e.target.value)} autoFocus />
      </label>
      <label>
        До <input type="datetime-local" value={due} onChange={(e) => setDue(e.target.value)} />
      </label>
      <label>
        Курс
        <select value={course} onChange={(e) => setCourse(e.target.value === "" ? "" : Number(e.target.value))}>
          <option value="">без курса</option>
          {courses.map((c) => (
            <option key={c.id} value={c.id}>
              {c.short}
            </option>
          ))}
        </select>
      </label>
      <button onClick={save}>Добавить</button>
    </div>
  );
}
