import { useState } from "react";
import { Link } from "react-router-dom";
import { api, type ItemBrief, type SourceRef } from "./api";
import { Loading, useLoad } from "./components";
import { dateTime } from "./format";

// Откуда взят пост или файл и история изменений поста

const SOURCE_TYPE: Record<string, string> = { telegram: "Telegram", elearn: "eLearn", vk: "ВКонтакте", lk: "ЛК УрФУ", yadisk: "Яндекс.Диск" };
const LINK_KIND: Record<string, string> = { yadisk: "Яндекс.Диск", elearn: "eLearn", bbb: "BBB", tolk: "Контур.Толк", video: "видео" };
const LINK_STATUS: Record<string, string> = {
  resolved: "раскрыто",
  no_access: "нет доступа",
  skipped: "комната, не запись",
  failed: "ошибка",
  new: "ещё не раскрыто",
};
const EVENT: Record<string, string> = {
  added: "появился",
  updated: "обновился (новая версия)",
  renamed: "переименован",
  removed: "удалён в источнике",
  restored: "вернулся",
};

const sourceLabel = (s: SourceRef | null) => (s ? `${SOURCE_TYPE[s.type] ?? s.type} · ${s.name}` : "источник неизвестен");

function ItemQuote({ item }: { item: ItemBrief }) {
  return (
    <div className="origin-quote">
      <span className="muted small">
        {item.author ? `${item.author}, ` : ""}
        {dateTime(item.created_at)}
      </span>{" "}
      «{item.text || "без текста"}»
      {item.url && (
        <a href={item.url} target="_blank" rel="noreferrer" className="small">
          {" "}
          открыть
        </a>
      )}
    </div>
  );
}

// Маленькая кнопка «откуда»: по клику подгружает и показывает происхождение поста или файла
export function OriginButton({ kind, id }: { kind: "item" | "artifact"; id: number }) {
  const [open, setOpen] = useState(false);
  return (
    <span className="origin">
      <button className="origin-btn" title="Откуда это взято" onClick={() => setOpen(!open)} aria-expanded={open}>
        ⓘ
      </button>
      {open && (
        <div className="origin-panel">
          {kind === "item" ? <ItemOriginPanel id={id} /> : <ArtifactOriginPanel id={id} />}
        </div>
      )}
    </span>
  );
}

function ItemOriginPanel({ id }: { id: number }) {
  const { data, error } = useLoad(() => api.itemOrigin(id), [id]);
  if (!data) return <Loading error={error} />;
  const reply = data.reply_to;
  return (
    <>
      <div>
        <strong>Откуда:</strong> {sourceLabel(data.source)}
        {data.thread_id && data.source?.type === "telegram" && <span className="muted"> · тема №{data.thread_id}</span>}
      </div>
      <div className="muted small">
        {data.author ? `${data.author}, ` : ""}
        {dateTime(data.created_at)}
        {data.url && (
          <>
            {" · "}
            <a href={data.url} target="_blank" rel="noreferrer">
              открыть оригинал
            </a>
          </>
        )}
      </div>
      <div className="small">
        Курс: {data.course ? data.course.short : "—"} <span className="muted">({data.why_course})</span>
      </div>
      {reply && "missing" in reply && reply.missing && (
        <div className="muted small">Ответ на сообщение, которого нет в собранном</div>
      )}
      {reply && !("missing" in reply && reply.missing) && (
        <div className="small">
          Ответ на: <ItemQuote item={reply as ItemBrief} />
        </div>
      )}
      {data.links.length > 0 && (
        <div className="small">
          Ссылки:
          {data.links.map((l) => (
            <div key={l.url} className="origin-link">
              <a href={l.url} target="_blank" rel="noreferrer" title={l.url}>
                {LINK_KIND[l.kind] ?? l.kind}
              </a>{" "}
              <span className="muted">
                {LINK_STATUS[l.status] ?? l.status}
                {l.files > 0 && ` · файлов ${l.files}`}
              </span>
            </div>
          ))}
        </div>
      )}
      <div className="muted small">
        Собрано {dateTime(data.fetched_at)}
        {data.imported && " из файла экспорта Telegram Desktop"}
        {data.edited_at && ` · в источнике отредактировано ${dateTime(data.edited_at)}`}
      </div>
    </>
  );
}

function ArtifactOriginPanel({ id }: { id: number }) {
  const { data, error } = useLoad(() => api.artifactOrigin(id), [id]);
  if (!data) return <Loading error={error} />;
  return (
    <>
      {data.places.length === 0 && <div className="muted">Откуда пришёл, не записано.</div>}
      {data.places.map((p, i) => (
        <div key={i} className="origin-place">
          <div>
            <strong>{i === 0 ? "Откуда:" : "И ещё:"}</strong> {sourceLabel(p.source)}
            {p.link && (
              <>
                {" · по ссылке "}
                <a href={p.link.url} target="_blank" rel="noreferrer" title={p.link.url}>
                  {LINK_KIND[p.link.kind] ?? p.link.kind}
                </a>
              </>
            )}
          </div>
          {p.item && <ItemQuote item={p.item} />}
          <div className="muted small">скачано {dateTime(p.seen_at)}</div>
        </div>
      ))}
      {data.path.length > 0 && (
        <div className="small">
          Где лежит:{" "}
          {data.path.map((n, i) => (
            <span key={n.id}>
              {i > 0 && " → "}
              {n.recording ? <Link to={`/recordings/${n.id}`}>{n.title}</Link> : n.title}
              {n.kind === "archive" && " (архив)"}
            </span>
          ))}
        </div>
      )}
      {data.external_url && (
        <div className="small">
          <a href={data.external_url} target="_blank" rel="noreferrer">
            открыть в источнике
          </a>
        </div>
      )}
      {data.copies.length > 0 && (
        <div className="small">
          Этот же файл ещё здесь:{" "}
          {data.copies.map((c, i) => (
            <span key={c.id}>
              {i > 0 && ", "}
              {c.title}
              {c.course && ` (${c.course.short})`}
              {c.removed && " — удалён"}
            </span>
          ))}
        </div>
      )}
      {data.history.length > 0 && (
        <div className="small">
          История файла:
          {data.history.map((e, i) => (
            <div key={i} className="muted">
              {dateTime(e.at)} — {EVENT[e.kind] ?? e.kind}
              {e.kind === "renamed" && typeof e.details.old_title === "string" && ` (было «${e.details.old_title}»)`}
            </div>
          ))}
        </div>
      )}
    </>
  );
}

// История изменений поста: по каждой версии — что изменилось по сравнению с предыдущей
export function RevisionHistory({ id }: { id: number }) {
  const { data, error } = useLoad(() => api.itemHistory(id), [id]);
  if (!data) return <Loading error={error} />;
  const versions = [...data.versions].reverse(); // новые сверху
  return (
    <div className="history">
      {versions.map((v, i) => (
        <div key={v.id} className="history-version">
          <div className="small">
            <strong>{i === 0 ? "Сейчас" : `Версия ${versions.length - i}`}</strong>{" "}
            <span className="muted">{dateTime(v.created_at)}</span>
            {v.summary && <span className="warn"> · {v.summary}</span>}
            {i === versions.length - 1 && <span className="muted"> · первая версия</span>}
          </div>
          {v.changes.map((c, j) => (
            <div key={j} className={`diff diff-${c.kind}`}>
              {c.before !== null && <del>{c.before}</del>}
              {c.after !== null && <ins>{c.after}</ins>}
            </div>
          ))}
        </div>
      ))}
    </div>
  );
}

// Куда ведёт оригинал: подпись по адресу, без знания источников в остальном коде
const ORIGINAL: [RegExp, string][] = [
  [/elearn\./, "eLearn"],
  [/(^|\.)t\.me$|telegram/, "Telegram"],
  [/(^|\.)vk\.(com|ru)$|vkvideo/, "ВК"],
  [/bbb/, "BBB"],
  [/ktalk|kontur/, "Контур.Толк"],
  [/disk\.yandex|yadi\.sk/, "Яндекс.Диск"],
  [/urfu\.ru/, "УрФУ"],
];

export function originalName(url: string): string {
  let host = "";
  try {
    host = new URL(url).hostname;
  } catch {
    return "источник";
  }
  return ORIGINAL.find(([re]) => re.test(host))?.[1] ?? host;
}

// Кнопка перехода на оригинал: наша копия открывается на сайте, а это — то же место в источнике
export function OriginalLink({ url, big = false }: { url: string | null | undefined; big?: boolean }) {
  if (!url) return null;
  return (
    <a className={big ? "button-link original-big" : "original"} href={url} target="_blank" rel="noreferrer" title={url}>
      ↗ {big ? `Открыть оригинал в ${originalName(url)}` : originalName(url)}
    </a>
  );
}
