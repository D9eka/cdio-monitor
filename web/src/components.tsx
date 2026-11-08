import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, fileUrl, type ArtifactInfo, type Item, type Pair } from "./api";
import { dateTime, isoToLocalInput, localInputToIso, size, time } from "./format";

// Загрузка данных страницы: состояние, ошибка, перезагрузка после правок
export function useLoad<T>(load: () => Promise<T>, deps: unknown[]) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const reload = useCallback(() => {
    load().then(setData, (e: Error) => setError(e.message));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);
  useEffect(reload, [reload]);
  return { data, error, reload };
}

export function Loading({ error }: { error: string | null }) {
  return error ? <p className="error">{error}</p> : <p className="muted">Загрузка…</p>;
}

export function CourseTag({ course }: { course: { id: number; short: string } | null }) {
  return course ? (
    <Link className="tag" to={`/courses/${course.id}`}>
      {course.short}
    </Link>
  ) : (
    <span className="tag tag-none">без курса</span>
  );
}

const STATUS: Record<Pair["status"], string> = {
  ok: "",
  cancelled: "отменена",
  removed: "нет в ЛК",
  conflict: "конфликт с ЛК",
};

// Пара в расписании; с editable — кнопки ручной правки
export function PairRow({ pair, editable, onChange }: { pair: Pair; editable?: boolean; onChange?: () => void }) {
  const [mode, setMode] = useState<"view" | "move">("view");
  const [start, setStart] = useState(isoToLocalInput(pair.starts_at));
  const [place, setPlace] = useState(pair.location ?? "");
  const [busy, setBusy] = useState(false);

  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await fn();
      setMode("view");
      onChange?.();
    } catch (e) {
      alert((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className={`pair pair-${pair.status}`}>
      <div className="pair-time">
        {time(pair.starts_at)}
        {pair.ends_at && <span className="muted">–{time(pair.ends_at)}</span>}
      </div>
      <div className="pair-body">
        <div className="pair-title">
          {pair.title} <CourseTag course={pair.course} />
          {pair.status !== "ok" && <span className={`badge badge-${pair.status}`}>{STATUS[pair.status]}</span>}
          {pair.edited && pair.status === "ok" && <span className="badge">правка</span>}
          {pair.manual && <span className="badge">вручную</span>}
        </div>
        <div className="muted">
          {pair.location ?? "место не указано"}
          {pair.teacher && ` · ${pair.teacher}`}
        </div>
        {editable && mode === "move" && (
          <div className="pair-form">
            <label>
              Начало <input type="datetime-local" value={start} onChange={(e) => setStart(e.target.value)} />
            </label>
            <label>
              Место <input value={place} onChange={(e) => setPlace(e.target.value)} />
            </label>
            <button
              disabled={busy}
              onClick={() =>
                act(() =>
                  api.move(pair.id, {
                    starts_at: start !== isoToLocalInput(pair.starts_at) ? localInputToIso(start) : undefined,
                    location: place !== (pair.location ?? "") ? place : undefined,
                  }),
                )
              }
            >
              Сохранить
            </button>
            <button className="link" onClick={() => setMode("view")}>
              Отмена
            </button>
          </div>
        )}
        {editable && mode === "view" && (
          <div className="pair-actions">
            {pair.status !== "cancelled" && !pair.manual && (
              <button className="link" disabled={busy} onClick={() => act(() => api.cancel(pair.id))}>
                отменить
              </button>
            )}
            {!pair.manual && (
              <button className="link" onClick={() => setMode("move")}>
                перенести
              </button>
            )}
            {(pair.edited || pair.manual) && (
              <button className="link" disabled={busy} onClick={() => act(() => api.undo(pair.id))}>
                {pair.manual ? "удалить" : "снять правку"}
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

// Сообщение, задание или объявление
export function ItemCard({ item, showCourse }: { item: Item; showCourse?: boolean }) {
  const [open, setOpen] = useState(false);
  const long = item.text.length > 400;
  const text = open || !long ? item.text : item.text.slice(0, 400) + "…";
  return (
    <article className="card">
      <div className="card-head">
        <span className={`kind kind-${item.kind}`}>{item.kind}</span>
        {showCourse && <CourseTag course={item.course} />}
        <span className="muted">
          {item.author ? `${item.author} · ` : ""}
          {dateTime(item.created_at)} · {item.source?.type === "telegram" ? "Telegram" : "eLearn"}
        </span>
        {item.url && (
          <a className="muted" href={item.url} target="_blank" rel="noreferrer">
            открыть
          </a>
        )}
      </div>
      <div className="card-text">{text || <span className="muted">без текста</span>}</div>
      {long && (
        <button className="link" onClick={() => setOpen(!open)}>
          {open ? "свернуть" : "показать полностью"}
        </button>
      )}
      {item.links.length > 0 && (
        <div className="links">
          {item.links.map((l) => (
            <a key={l.url} href={l.url} target="_blank" rel="noreferrer" title={l.url}>
              {l.kind}
            </a>
          ))}
        </div>
      )}
    </article>
  );
}

const KIND_ICON: Record<string, string> = { document: "📄", photo: "🖼", video: "🎬", audio: "🎧", voice: "🎤", archive: "🗜" };

export function FileRow({ file }: { file: ArtifactInfo }) {
  return (
    <div className={`file ${file.removed ? "file-removed" : ""}`}>
      <span>{KIND_ICON[file.kind] ?? "📄"}</span>
      {file.downloadable ? (
        <a href={fileUrl(file.id)} target="_blank" rel="noreferrer">
          {file.title}
        </a>
      ) : (
        <span>{file.title ?? "без имени"}</span>
      )}
      <span className="muted">
        {size(file.size)}
        {!file.downloadable && " · не скачано"}
        {file.removed && " · удалён в источнике"}
      </span>
    </div>
  );
}
