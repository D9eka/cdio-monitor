import { useEffect, useState } from "react";
import { api, type Pair } from "../api";
import { Loading, PairRow, useLoad } from "../components";
import { dayKey, localInputToIso, time } from "../format";

const HOURS = { from: 8, to: 22 };
const HOUR_PX = 48;
const WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
const TZ_OFFSET_MS = 5 * 3600 * 1000; // Екатеринбург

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
// Цвет курса стабилен: из id
const hue = (p: Pair) => ((p.course?.id ?? 0) * 67) % 360;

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

export default function SchedulePage() {
  const [week, setWeek] = useState(mondayOf(todayIso()));
  const [selectedDay, setSelectedDay] = useState(todayIso());
  const [open, setOpen] = useState<Pair | null>(null);
  const [adding, setAdding] = useState(false);
  const narrow = useNarrow();
  const { data, error, reload } = useLoad(() => api.schedule(week, 7), [week]);

  const days = WEEKDAYS.map((_, i) => addDays(week, i));
  const byDay = (d: string) => (data ?? []).filter((p) => dayKey(p.starts_at) === d);
  const go = (n: number) => {
    setWeek(addDays(week, 7 * n));
    setSelectedDay(addDays(selectedDay, 7 * n));
  };
  const label = (d: string) =>
    new Date(d + "T12:00:00Z").toLocaleDateString("ru-RU", { day: "numeric", month: "short", timeZone: "UTC" });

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
          <button onClick={() => setAdding(true)}>+ пара</button>
        </div>
      </div>
      <p className="muted small">
        Из ЛК, с вашими правками поверх. Нажмите на пару, чтобы отменить, перенести или снять правку. 🔔 — в чате было
        оповещение про эту пару.
      </p>

      {!data && <Loading error={error} />}

      {data && narrow && (
        <>
          <div className="day-strip">
            {days.map((d, i) => (
              <button key={d} className={d === selectedDay ? "active" : ""} onClick={() => setSelectedDay(d)}>
                <span>{WEEKDAYS[i]}</span>
                <strong>{Number(d.slice(8))}</strong>
                {byDay(d).length > 0 && <i className="dot" />}
              </button>
            ))}
          </div>
          {byDay(selectedDay).length === 0 && <p className="muted">В этот день пар нет.</p>}
          {byDay(selectedDay).map((p) => (
            <div key={p.id}>
              {p.alert && <div className="now-alert">🔔 {p.alert}</div>}
              <PairRow pair={p} editable onChange={reload} />
            </div>
          ))}
        </>
      )}

      {data && !narrow && (
        <div className="week">
          <div className="week-hours">
            <div className="week-head" />
            {Array.from({ length: HOURS.to - HOURS.from }, (_, i) => (
              <div key={i} className="week-hour" style={{ height: HOUR_PX }}>
                {HOURS.from + i}:00
              </div>
            ))}
          </div>
          {days.map((d, i) => (
            <div key={d} className={`week-day ${d === todayIso() ? "week-today" : ""}`}>
              <div className="week-head">
                {WEEKDAYS[i]} <span className="muted">{label(d)}</span>
              </div>
              <div className="week-body" style={{ height: HOUR_PX * (HOURS.to - HOURS.from) }}>
                {byDay(d).map((p) => {
                  const top = ((minutesOfDay(p.starts_at) - HOURS.from * 60) / 60) * HOUR_PX;
                  const end = p.ends_at ? minutesOfDay(p.ends_at) : minutesOfDay(p.starts_at) + 90;
                  const height = Math.max(28, ((end - minutesOfDay(p.starts_at)) / 60) * HOUR_PX - 2);
                  return (
                    <button
                      key={p.id}
                      className={`week-pair pair-${p.status}`}
                      style={{ top, height, ["--h" as string]: hue(p) }}
                      onClick={() => setOpen(p)}
                      title={p.title}
                    >
                      <strong>
                        {time(p.starts_at)} {p.course?.short ?? ""} {p.alert && "🔔"}
                        {p.edited && " ✎"}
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

      {open && (
        <Modal onClose={() => setOpen(null)}>
          {open.alert && <div className="now-alert">🔔 {open.alert}</div>}
          <PairRow
            pair={open}
            editable
            onChange={() => {
              setOpen(null);
              reload();
            }}
          />
        </Modal>
      )}
      {adding && (
        <Modal onClose={() => setAdding(false)}>
          <AddPair
            day={selectedDay}
            onDone={() => {
              setAdding(false);
              reload();
            }}
          />
        </Modal>
      )}
    </>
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
