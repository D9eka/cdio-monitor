import { useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api } from "../api";
import { CourseTag, FileRow, Loading, useLoad } from "../components";
import { dateTime } from "../format";
import { OriginButton, OriginalLink, RevisionHistory } from "../origin";

const LOCAL_KIND: Record<string, string> = {
  post: "пост",
  recording: "запись пары",
  folder: "папка",
  document: "документ",
  file: "файл",
};
const SOURCE: Record<string, string> = { telegram: "Telegram", elearn: "eLearn", vk: "ВК" };

// Полная копия поста: разметка, картинки, вложения; ссылки ведут на наши копии, оригинал — отдельной кнопкой
export default function PostPage() {
  const id = Number(useParams().id);
  const { data, error } = useLoad(() => api.post(id), [id]);
  const [showHistory, setShowHistory] = useState(false);
  const navigate = useNavigate();
  if (!data) return <Loading error={error} />;

  // Наши ссылки внутри разметки открываются без перезагрузки страницы
  const onClick = (e: React.MouseEvent) => {
    const a = (e.target as HTMLElement).closest("a");
    const href = a?.getAttribute("href");
    if (a && href && a.dataset.local && href.startsWith("/") && !href.startsWith("/api/")) {
      e.preventDefault();
      navigate(href);
    }
  };

  return (
    <article className="post">
      <div className="post-head">
        <span className={`kind kind-${data.kind}`}>{data.kind}</span>
        <CourseTag course={data.course} />
        <span className="muted small">
          {data.author ? `${data.author} · ` : ""}
          {dateTime(data.created_at)} · {SOURCE[data.source?.type ?? ""] ?? data.source?.name}
        </span>
        <OriginButton kind="item" id={data.id} />
      </div>
      <div className="post-actions">
        <OriginalLink url={data.url} big />
        {data.revisions > 1 && (
          <button className="badge badge-updated badge-btn" onClick={() => setShowHistory(!showHistory)}>
            изменено, версий {data.revisions} · {showHistory ? "скрыть" : "что изменилось"}
          </button>
        )}
        {data.edited_at && data.revisions <= 1 && (
          <span className="muted small">отредактировано в источнике {dateTime(data.edited_at)}</span>
        )}
      </div>
      {showHistory && <RevisionHistory id={data.id} />}

      {data.html ? (
        <div className="post-body" onClick={onClick} dangerouslySetInnerHTML={{ __html: data.html }} />
      ) : (
        <div className="post-body card-text">{data.text || <span className="muted">без текста</span>}</div>
      )}

      {data.files.length > 0 && (
        <section>
          <h3>Вложения</h3>
          <div className="attachments">
            {data.files.map((f) => (
              <FileRow key={f.id} file={f} />
            ))}
          </div>
        </section>
      )}

      {data.links.length > 0 && (
        <section>
          <h3>Ссылки из поста</h3>
          {data.links.map((l) => (
            <div key={l.url} className="post-link">
              {l.local ? (
                l.local.href.startsWith("/api/") ? (
                  <a href={l.local.href} target="_blank" rel="noreferrer">
                    {l.local.title ?? "файл"}
                  </a>
                ) : (
                  <Link to={l.local.href}>{l.local.title ?? LOCAL_KIND[l.local.kind]}</Link>
                )
              ) : (
                <span className="muted">у нас копии нет</span>
              )}
              {l.local && <span className="muted small"> · {LOCAL_KIND[l.local.kind] ?? l.local.kind} у нас</span>}
              <OriginalLink url={l.url} />
            </div>
          ))}
        </section>
      )}
    </article>
  );
}
