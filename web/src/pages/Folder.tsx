import { Link, Navigate, useParams } from "react-router-dom";
import { api } from "../api";
import { CourseTag, FileRow, Loading, useLoad } from "../components";
import { OriginButton, OriginalLink } from "../origin";

// Наша копия папки: папка Диска, модуль eLearn, архив — со всем содержимым
export default function FolderPage() {
  const id = Number(useParams().id);
  const { data, error } = useLoad(() => api.folder(id), [id]);
  if (!data) return <Loading error={error} />;
  if (data.recording) return <Navigate to={`/recordings/${data.id}`} replace />;

  return (
    <>
      {data.path.length > 0 && (
        <div className="muted small folder-path">
          {data.path.map((p, i) => (
            <span key={p.id}>
              {i > 0 && " → "}
              <Link to={`/folders/${p.id}`}>{p.title}</Link>
            </span>
          ))}
        </div>
      )}
      <h2>
        {data.kind === "archive" ? "🗜" : "📁"} {data.title}
      </h2>
      <div className="post-actions">
        <CourseTag course={data.course} />
        <OriginalLink url={data.external_url} big />
        <OriginButton kind="artifact" id={data.id} />
      </div>
      {data.folders.length === 0 && data.files.length === 0 && <p className="muted">Папка пуста.</p>}
      {data.folders.map((f) => (
        <Link key={f.id} to={`/folders/${f.id}`} className="file">
          <span>📁</span>
          <span>{f.title}</span>
          <span className="muted">{f.count}</span>
        </Link>
      ))}
      {data.files.length > 0 && (
        <div className="attachments">
          {data.files.map((f) => (
            <FileRow key={f.id} file={f} />
          ))}
        </div>
      )}
    </>
  );
}
