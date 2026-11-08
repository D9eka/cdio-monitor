import { useState } from "react";
import { api } from "../api";
import { Loading, PairRow, useLoad } from "../components";
import { day, dayKey, localInputToIso } from "../format";

export default function SchedulePage() {
  const [days, setDays] = useState(14);
  const { data, error, reload } = useLoad(() => api.schedule(days), [days]);
  const [adding, setAdding] = useState(false);
  if (!data) return <Loading error={error} />;

  const byDay = new Map<string, typeof data>();
  data.forEach((p) => byDay.set(dayKey(p.starts_at), [...(byDay.get(dayKey(p.starts_at)) ?? []), p]));

  return (
    <>
      <h2>Расписание</h2>
      <p className="muted small">
        Из ЛК, с вашими правками поверх. Правки не теряются при обновлении из ЛК; если ЛК изменит пару иначе, будет
        пометка «конфликт».
      </p>
      <div className="toolbar">
        <button onClick={() => setAdding(!adding)}>{adding ? "Закрыть" : "Добавить пару"}</button>
        <select value={days} onChange={(e) => setDays(Number(e.target.value))}>
          <option value={7}>неделя</option>
          <option value={14}>2 недели</option>
          <option value={35}>5 недель</option>
        </select>
      </div>
      {adding && <AddPair onDone={() => (setAdding(false), reload())} />}
      {data.length === 0 && <p className="muted">Пар нет. Забрать из ЛК: monitor schedule sync</p>}
      {[...byDay.values()].map((pairs) => (
        <div key={pairs[0].starts_at}>
          <h3>{day(pairs[0].starts_at)}</h3>
          {pairs.map((p) => (
            <PairRow key={p.id} pair={p} editable onChange={reload} />
          ))}
        </div>
      ))}
    </>
  );
}

function AddPair({ onDone }: { onDone: () => void }) {
  const [title, setTitle] = useState("");
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [place, setPlace] = useState("");
  const save = async () => {
    if (!title || !start || !end) return alert("Нужны название, начало и конец");
    await api.add({ title, starts_at: localInputToIso(start), ends_at: localInputToIso(end), location: place || undefined });
    onDone();
  };
  return (
    <div className="card pair-form">
      <label>
        Название <input value={title} onChange={(e) => setTitle(e.target.value)} />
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
