import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, type Item } from "../api";
import { FileRow, ItemCard, Loading, PairRow, useLoad } from "../components";
import { day, duration } from "../format";

type Tab = "feed" | "materials" | "recordings" | "schedule";

export default function CoursePage() {
  const id = Number(useParams().id);
  const [tab, setTab] = useState<Tab>("feed");
  const { data, error, reload } = useLoad(() => api.course(id), [id]);
  if (!data) return <Loading error={error} />;

  return (
    <>
      <h2>
        {data.name}
        {data.short && data.short !== data.name && <span className="muted"> ({data.short})</span>}{" "}
        {data.status !== "active" && <span className="badge">{data.status}</span>}
      </h2>
      {data.teacher && <p className="muted">{data.teacher}</p>}
      <div className="tabs">
        {(
          [
            ["feed", "Лента"],
            ["materials", "Материалы"],
            ["recordings", `Записи пар (${data.recordings.length})`],
            ["schedule", `Расписание (${data.pairs.length})`],
          ] as [Tab, string][]
        ).map(([key, label]) => (
          <button key={key} className={tab === key ? "active" : ""} onClick={() => setTab(key)}>
            {label}
          </button>
        ))}
      </div>
      {tab === "feed" && <Feed id={id} />}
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
        </div>
      )}
      {tab === "schedule" && (
        <div>
          {data.pairs.length === 0 && <p className="muted">Пар в ближайшие 4 недели нет.</p>}
          {data.pairs.map((p) => (
            <div key={p.id}>
              <div className="muted small">{day(p.starts_at)}</div>
              <PairRow pair={p} editable onChange={reload} />
            </div>
          ))}
        </div>
      )}
    </>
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
