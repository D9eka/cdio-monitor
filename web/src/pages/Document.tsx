import { useEffect } from "react";
import { Link, useLocation, useParams, useSearchParams } from "react-router-dom";
import { api, fileUrl } from "../api";
import { CourseTag, Highlighted, Loading, locatorAnchor, locatorLabel, useLoad } from "../components";
import { OriginButton } from "../origin";
import { size } from "../format";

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
