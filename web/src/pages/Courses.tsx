import { useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { Loading, useLoad } from "../components";

export default function CoursesPage() {
  const { data, error } = useLoad(api.courses, []);
  const [showArchive, setShowArchive] = useState(false);
  if (!data) return <Loading error={error} />;
  const active = data.filter((c) => c.status === "active");
  const other = data.filter((c) => c.status !== "active");

  const list = (courses: typeof data) => (
    <div className="grid">
      {courses.map((c) => (
        <Link key={c.id} to={`/courses/${c.id}`} className={`tile ${c.status !== "active" ? "tile-archived" : ""}`}>
          <strong>
            {c.name}
            {c.short && c.short !== c.name && <span className="muted"> ({c.short})</span>}
          </strong>
          {c.teacher && <span className="muted">{c.teacher}</span>}
          <span className="muted small">
            сообщений {c.items} · файлов {c.files} · записей пар {c.recordings}
            {c.upcoming_pairs > 0 && ` · впереди пар ${c.upcoming_pairs}`}
            {c.status === "ignore" && " · игнор"}
          </span>
        </Link>
      ))}
    </div>
  );

  return (
    <>
      <h2>Курсы семестра</h2>
      {list(active)}
      {other.length > 0 && (
        <div className="archive-toggle">
          <button onClick={() => setShowArchive(!showArchive)}>
            {showArchive ? "Скрыть архив" : `Показать архив (${other.length})`}
          </button>
          <span className="muted small"> Перенести курс в архив или вернуть — на странице курса.</span>
        </div>
      )}
      {showArchive && list(other)}
    </>
  );
}
