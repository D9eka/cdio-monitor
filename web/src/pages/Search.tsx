import { useEffect, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api, type CourseSummary, type SearchHit } from "../api";
import { CourseTag, Loading, Snippet, locatorAnchor, locatorLabel } from "../components";
import { OriginButton, OriginalLink } from "../origin";
import { clock, dateTime } from "../format";

const TYPE: Record<SearchHit["type"], string> = { document: "📄", slide: "🎬", transcript: "🎙", item: "💬" };

// Поиск по документам, слайдам записей, сообщениям и заданиям
export default function SearchPage() {
  const [params, setParams] = useSearchParams();
  const q = params.get("q") ?? "";
  const course = params.get("course") ? Number(params.get("course")) : undefined;
  const [results, setResults] = useState<SearchHit[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [courses, setCourses] = useState<CourseSummary[]>([]);

  useEffect(() => {
    api.courses().then(setCourses);
  }, []);
  useEffect(() => {
    if (!q.trim()) return setResults([]);
    setResults(null);
    api.search(q, course).then((r) => setResults(r.results), (e: Error) => setError(e.message));
  }, [q, course]);

  return (
    <>
      <div className="section-head">
        <h2>Поиск</h2>
        <select
          value={course ?? ""}
          onChange={(e) => {
            const next = new URLSearchParams(params);
            if (e.target.value) next.set("course", e.target.value);
            else next.delete("course");
            setParams(next);
          }}
        >
          <option value="">все курсы</option>
          {courses.map((c) => (
            <option key={c.id} value={c.id}>
              {c.short}
            </option>
          ))}
        </select>
      </div>
      <SearchBox initial={q} big />
      {q.trim() && (
        <div style={{ margin: "8px 0 12px" }}>
          <Link
            to={`/chat?q=${encodeURIComponent(q)}${course ? `&course=${course}` : ""}`}
            className="button-link"
          >
            ✦ Спросить агента про «{q.slice(0, 48)}»
          </Link>
        </div>
      )}
      {!q.trim() ? (
        <p className="muted">Ищет по тексту документов (и по картинкам через OCR), слайдам записей пар, заданиям и сообщениям.</p>
      ) : results === null ? (
        <Loading error={error} />
      ) : results.length === 0 ? (
        <p className="muted">Ничего не нашлось.</p>
      ) : (
        <div>
          {results.map((h) => (
            <ResultCard key={`${h.type}${h.id}`} hit={h} q={q} />
          ))}
        </div>
      )}
    </>
  );
}

function hitLink(h: SearchHit, q: string): { to?: string; href?: string } {
  if ((h.type === "slide" || h.type === "transcript") && h.extra.recording_id)
    return { to: `/recordings/${h.extra.recording_id}${h.locator?.t != null ? `?t=${Math.floor(h.locator.t)}` : ""}` };
  if (h.type === "document") return { to: `/documents/${h.id}?q=${encodeURIComponent(q)}#${locatorAnchor(h.locator)}` };
  if (h.type === "item") return { to: `/posts/${h.id}` }; // наша копия поста, оригинал — кнопкой
  return h.extra.url ? { href: h.extra.url } : {};
}

function ResultCard({ hit, q }: { hit: SearchHit; q: string }) {
  const link = hitLink(hit, q);
  const title = link.to ? (
    <Link to={link.to}>{hit.title}</Link>
  ) : link.href ? (
    <a href={link.href} target="_blank" rel="noreferrer">
      {hit.title}
    </a>
  ) : (
    hit.title
  );
  const where = [
    locatorLabel(hit.locator),
    hit.type === "transcript" && hit.locator?.t != null ? `на ${clock(hit.locator.t)}` : null,
    hit.extra.folder,
    hit.type === "item" ? ({ telegram: "Telegram", elearn: "eLearn", vk: "ВК" } as Record<string, string>)[hit.extra.source ?? ""] ?? hit.extra.source : null,
    hit.extra.author,
    hit.extra.at ? dateTime(hit.extra.at) : null,
    hit.hits > 1 ? `совпадений ${hit.hits}` : null,
  ].filter(Boolean);
  return (
    <article className={`card search-hit ${hit.course && !hit.course.active ? "search-hit-archived" : ""}`}>
      <div className="card-head">
        <span>{TYPE[hit.type]}</span>
        <strong>{title}</strong>
        {hit.course && <CourseTag course={hit.course} />}
        <OriginButton kind={hit.type === "item" ? "item" : "artifact"} id={hit.id} />
        {hit.type === "item" && <OriginalLink url={hit.extra.url} />}
      </div>
      {where.length > 0 && <div className="muted small">{where.join(" · ")}</div>}
      <div className="search-snippet">
        <Snippet text={hit.snippet} />
      </div>
    </article>
  );
}

// Поле поиска: в шапке и на странице поиска
export function SearchBox({ initial = "", big = false }: { initial?: string; big?: boolean }) {
  const [value, setValue] = useState(initial);
  const navigate = useNavigate();
  useEffect(() => setValue(initial), [initial]);
  return (
    <form
      className={`search-box ${big ? "search-box-big" : ""}`}
      onSubmit={(e) => {
        e.preventDefault();
        if (value.trim()) navigate(`/search?q=${encodeURIComponent(value.trim())}`);
      }}
    >
      <input type="search" placeholder="Поиск по материалам" value={value} onChange={(e) => setValue(e.target.value)} />
    </form>
  );
}
