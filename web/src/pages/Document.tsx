import { useEffect, useRef, useState } from "react";
import { Link, useLocation, useParams, useSearchParams } from "react-router-dom";
import { api, fileUrl, type DocumentText } from "../api";
import { CourseTag, Highlighted, Loading, locatorAnchor, locatorLabel, useLoad } from "../components";
import { OriginButton, OriginalLink } from "../origin";
import { dateTime, size } from "../format";

const STATUS: Record<string, string> = {
  empty: "Текста в файле нет.",
  no_ocr: "Это картинка или скан: нужен OCR (Tesseract).",
  unsupported: "Этот формат пока не разбирается.",
  not_text: "В этом файле нет текста (видео, SVG, архив).",
  failed: "Не удалось достать текст.",
};

// Текст документа по страницам и слайдам; из поиска приходим с ?q= и якорем на нужный кусок
export default function DocumentPage() {
  const id = Number(useParams().id);
  const [params] = useSearchParams();
  const { hash } = useLocation();
  const { data, error } = useLoad(() => api.document(id), [id]);
  const q = params.get("q") ?? "";
  const terms = q.split(/\s+/).filter((w) => w.length > 2).map((w) => (w.length > 5 ? w.slice(0, -2) : w));

  useEffect(() => {
    if (data && hash) document.getElementById(hash.slice(1))?.scrollIntoView({ block: "start" });
  }, [data, hash]);

  if (!data) return <Loading error={error} />;
  if (data.web && data.html) return <WebCopy data={data} />;
  return (
    <>
      <h2>{data.title ?? "Документ"}</h2>
      <div className="doc-head muted small">
        <CourseTag course={data.course} />
        {data.folder && <span>{data.folder}</span>}
        <span>{size(data.size)}</span>
        <OriginButton kind="artifact" id={data.id} />
        {data.downloadable && (
          <>
            <a href={fileUrl(data.id)} target="_blank" rel="noreferrer">
              открыть файл
            </a>
            <a href={fileUrl(data.id, true)}>скачать</a>
          </>
        )}
        {data.recording_id && <Link to={`/recordings/${data.recording_id}`}>запись пары</Link>}
        <Link
          to={`/chat?document=${data.id}&title=${encodeURIComponent(data.title ?? "Документ")}${data.course ? `&course=${data.course.id}` : ""}`}
        >
          ✦ обсудить с агентом
        </Link>
      </div>
      {data.chunks.length === 0 && (
        <p className="muted">
          {STATUS[data.text_status ?? ""] ?? "Текст ещё не достан: он появится после разбора (monitor normalize)."}
          {data.text_error && <span className="small"> {data.text_error}</span>}
        </p>
      )}
      <div className="doc-text">
        {data.chunks.map((c) => {
          const label = locatorLabel(c.locator);
          return (
            <section key={c.position} id={locatorAnchor(c.locator)} className="doc-chunk">
              {label && <div className="doc-loc">{label}</div>}
              <div className="card-text">
                <Highlighted text={c.text} terms={terms} />
              </div>
            </section>
          );
        })}
      </div>
    </>
  );
}

// Копия страницы по ссылке из поста: упрощённый режим чтения (Reader Mode), без меню и рекламы
function WebCopy({ data }: { data: DocumentText }) {
  const web = data.web!;
  const [plainMode, setPlainMode] = useState(false);
  const bodyRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const root = bodyRef.current;
    if (!root) return;
    // Прячем битые внешние картинки (403/hotlink/таймаут), чтобы не торчали сломанные иконки
    root.querySelectorAll("img").forEach((img) => {
      img.loading = "lazy";
      img.onerror = () => {
        img.style.display = "none";
      };
    });
  }, [data.html, plainMode]);

  const onClick = (e: React.MouseEvent) => {
    const a = (e.target as HTMLElement).closest("a");
    const href = a?.getAttribute("href");
    if (href && /^https?:/.test(href)) {
      e.preventDefault();
      window.open(href, "_blank", "noopener");
    }
  };

  return (
    <article className="web-reader">
      <header className="web-reader-head">
        <div className="web-reader-meta">
          <CourseTag course={data.course} />
          <span className="badge">{web.kind === "form" ? "Снимок формы" : "Упрощённая страница"}</span>
          {web.site && <span className="muted small">{web.site}</span>}
          {web.published && <span className="muted small">· {web.published}</span>}
          {data.captured_at && <span className="muted small">· копия от {dateTime(data.captured_at)}</span>}
        </div>
        <h2>{web.title || data.title}</h2>
        {web.description && <p className="web-reader-desc">{web.description}</p>}
        <div className="post-actions">
          <OriginalLink url={web.url} big />
          <Link
            to={`/chat?document=${data.id}&title=${encodeURIComponent(web.title || data.title || "Страница")}${data.course ? `&course=${data.course.id}` : ""}`}
            className="button-link"
          >
            ✦ Обсудить с агентом
          </Link>
          {data.chunks.length > 0 && (
            <button type="button" className="small" onClick={() => setPlainMode((v) => !v)}>
              {plainMode ? "С разметкой" : "Только текст"}
            </button>
          )}
          <OriginButton kind="artifact" id={data.id} />
        </div>
      </header>

      {web.kind === "form" && (
        <div className="banner-warn">
          Снимок вопросов формы{data.captured_at && ` от ${dateTime(data.captured_at)}`}. Отправлять ответы нужно в оригинале.
        </div>
      )}

      {plainMode ? (
        <div className="web-reader-plain">
          {data.chunks.map((c) => (
            <p key={c.position}>{c.text}</p>
          ))}
        </div>
      ) : (
        <div ref={bodyRef} className="web-reader-body" onClick={onClick} dangerouslySetInnerHTML={{ __html: data.html! }} />
      )}
    </article>
  );
}
