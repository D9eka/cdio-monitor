import { useEffect, useState } from "react";
import { api, type CourseSummary, type DigestDay } from "../api";
import { DayDigest, courseFull } from "../cards";
import { Loading } from "../components";

// Сводка по дням: сверху новые, подгрузка более ранних, фильтр по курсу
export default function DigestPage() {
  const [days, setDays] = useState<DigestDay[] | null>(null);
  const [next, setNext] = useState<string | null>(null);
  const [course, setCourse] = useState<number | undefined>();
  const [courses, setCourses] = useState<CourseSummary[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.courses().then((cs) => setCourses(cs.filter((c) => c.status === "active")));
  }, []);
  useEffect(() => {
    setDays(null);
    api.digest(undefined, course).then((r) => {
      setDays(r.days);
      setNext(r.next_before);
    }, (e: Error) => setError(e.message));
  }, [course]);

  const more = () =>
    next &&
    api.digest(next, course).then((r) => {
      setDays((prev) => [...(prev ?? []), ...r.days]);
      setNext(r.next_before);
    });

  return (
    <>
      <div className="section-head">
        <h2>Сводка по дням</h2>
        <select value={course ?? ""} onChange={(e) => setCourse(e.target.value ? Number(e.target.value) : undefined)}>
          <option value="">все курсы</option>
          {courses.map((c) => (
            <option key={c.id} value={c.id}>
              {courseFull(c)}
            </option>
          ))}
        </select>
      </div>
      <p className="muted small">
        Записи пар, задания, объявления, файлы и оповещения о парах из чатов. Пока это перечень по правилам; краткий
        пересказ дня своими словами появится вместе с LLM.
      </p>
      {!days ? <Loading error={error} /> : days.length === 0 && <p className="muted">Ничего не нашлось.</p>}
      {days?.map((d) => (
        <DayDigest key={d.day} digest={d} />
      ))}
      {next && <button onClick={more}>Раньше</button>}
    </>
  );
}
