import { Link } from "react-router-dom";
import { api, fileUrl } from "../api";
import { CourseTag, ItemCard, Loading, PairRow, useLoad } from "../components";
import { dateTime, day, dayKey } from "../format";

const CHANGE: Record<string, string> = {
  added: "новый",
  updated: "обновлён",
  renamed: "переименован",
  removed: "удалён",
  restored: "вернулся",
};

export default function TodayPage() {
  const { data, error, reload } = useLoad(api.today, []);
  if (!data) return <Loading error={error} />;

  const byDay = new Map<string, typeof data.pairs>();
  data.pairs.forEach((p) => byDay.set(dayKey(p.starts_at), [...(byDay.get(dayKey(p.starts_at)) ?? []), p]));

  return (
    <>
      <section>
        <h2>Пары</h2>
        {data.pairs.length === 0 && <p className="muted">Сегодня и завтра пар нет.</p>}
        {[...byDay.values()].map((pairs) => (
          <div key={pairs[0].starts_at}>
            <h3>{day(pairs[0].starts_at)}</h3>
            {pairs.map((p) => (
              <PairRow key={p.id} pair={p} editable onChange={reload} />
            ))}
          </div>
        ))}
      </section>

      <section>
        <h2>Что изменилось за две недели</h2>
        {data.changes.length === 0 && <p className="muted">Изменений нет.</p>}
        {data.changes.map((c, i) => (
          <div className="change" key={i}>
            <span className={`badge badge-${c.kind}`}>{c.recording ? "запись пары" : CHANGE[c.kind] ?? c.kind}</span>
            <CourseTag course={c.artifact.course} />
            {c.recording ? (
              // У записей BBB одно название на все пары, различает их дата
              <Link to={`/recordings/${c.artifact.id}`}>
                {c.artifact.title}
                {c.start && `, ${day(c.start)}`}
              </Link>
            ) : c.artifact.downloadable ? (
              <a href={fileUrl(c.artifact.id)} target="_blank" rel="noreferrer">
                {c.artifact.title}
              </a>
            ) : (
              <span>{c.artifact.title}</span>
            )}
            <span className="muted">{c.recording ? "скачана " : ""}{dateTime(c.at)}</span>
          </div>
        ))}
      </section>

      <section>
        <h2>Новое в чатах и eLearn</h2>
        {data.news.map((item) => (
          <ItemCard key={item.id} item={item} showCourse />
        ))}
      </section>
    </>
  );
}
