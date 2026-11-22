import { useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, VIDEO_CATEGORY_LABEL, type CourseSummary, type SourceRow, type SourceType } from "../api";
import { AddVideoForm } from "../AddVideoForm";
import { CourseTag, Loading, useLoad } from "../components";
import { AccessBlock } from "../access";
import { useSteward } from "../session";
import { dateTime, duration, relative } from "../format";

const STATUS: Record<string, string> = {
  ok: "работает",
  auth_expired: "нужен вход",
  no_access: "нет доступа",
  error: "ошибка",
  resolved: "раскрыто",
  new: "не раскрыто",
  failed: "ошибка",
  skipped: "комната, не запись",
  stored: "скачано",
  pending: "не скачано",
  too_large: "слишком большой",
  needs_password: "нужен пароль",
  unsupported: "формат не поддержан",
};

const TEXT_STATUS: Record<string, string> = {
  ok: "текст есть",
  empty: "текста нет",
  pending: "ещё не разобрано",
  no_ocr: "нужен OCR",
  unsupported: "формат не разбирается (DOC, PPT…)",
  not_text: "не текст (видео, SVG, архивы)",
  failed: "ошибка",
};

const TRANSCRIPT_STATUS: Record<string, string> = {
  ok: "расшифровано",
  pending: "ждёт расшифровки",
  empty: "речи нет",
  no_video: "нет видео",
  no_access: "Контур не отдал",
  failed: "ошибка",
};

const STAGE_LABEL: Record<string, string> = {
  queued: "в очереди",
  downloading: "скачивается",
  compressing: "сжатие 720p",
  extracting: "извлечение звука",
  transcribing: "расшифровка GPU",
  done: "готово",
  failed: "ошибка",
};

export default function SourcesPage() {
  const { data, error, reload } = useLoad(api.sources, []);
  const courses = useLoad(api.courses, []).data ?? [];
  const steward = useSteward();
  const [searchParams, setSearchParams] = useSearchParams();
  const vkOk = searchParams.get("vk") === "ok";
  const vkError = searchParams.get("vk_error");
  const clearVkNotice = () => {
    const next = new URLSearchParams(searchParams);
    next.delete("vk");
    next.delete("vk_error");
    setSearchParams(next, { replace: true });
  };
  const syncing = data?.sources.some((s) => s.syncing?.status === "running") ?? false;
  const transcribing = data?.transcribe_queue.some((t) => t.status === "queued" || t.status === "running") ?? false;
  // Пока источник обновляется или идёт расшифровка, список подтягивается сам
  useEffect(() => {
    if (!syncing && !transcribing) return;
    const timer = setInterval(reload, 2500);
    return () => clearInterval(timer);
  }, [syncing, transcribing, reload]);
  if (!data) return <Loading error={error} />;
  const active = courses.filter((c) => c.status !== "ignore");
  return (
    <>
      {steward && (
        <>
          <h2>Доступы</h2>
          {vkOk && (
            <p className="st-ok small">
              Вход через ВКонтакте выполнен, ключ сохранён и будет продлеваться автоматически.{" "}
              <button type="button" className="link small" onClick={clearVkNotice}>
                скрыть
              </button>
            </p>
          )}
          {vkError && (
            <p className="error small">
              Ошибка входа ВКонтакте: {vkError}{" "}
              <button type="button" className="link small" onClick={clearVkNotice}>
                скрыть
              </button>
            </p>
          )}
          <AccessBlock onChange={reload} />
        </>
      )}

      <div className="section-head">
        <h2>Источники</h2>
        {steward && <AddSource courses={active} onAdded={reload} />}
      </div>
      {!steward && <p className="muted small">Источники подключает и чинит ответственный за группу.</p>}
      <div className="source-list">
        {data.sources.map((s) =>
          steward ? (
            <SourceCard key={s.id} source={s} courses={active} onChange={reload} />
          ) : (
            <div key={s.id} className="source-card">
              <div className="source-head">
                <span className="badge">{s.type_title}</span>
                <strong>{s.name}</strong>
                <span className={`small st-${s.status}`}>{s.paused ? "на паузе" : s.status ? STATUS[s.status] ?? s.status : "—"}</span>
              </div>
              <div className="muted small">{s.last_synced_at ? `обновлён ${dateTime(s.last_synced_at)}` : "ещё не обновлялся"}</div>
            </div>
          ),
        )}
      </div>

      {steward && (
        <>
          <h2>Автообновление</h2>
          <AutoSyncBlock />
        </>
      )}

      <h2>Ссылки из сообщений</h2>
      <table>
        <tbody>
          {data.links.map((l) => (
            <tr key={l.kind + l.status}>
              <td>{l.kind}</td>
              <td>{STATUS[l.status] ?? l.status}</td>
              <td>{l.count}</td>
            </tr>
          ))}
        </tbody>
      </table>

      <div className="section-head">
        <h2>Расшифровка записей пар</h2>
        {steward && <AddVideoForm courses={active} onAdded={reload} />}
      </div>
      {data.transcribe_queue.length > 0 && (
        <div className="queue-list">
          {data.transcribe_queue.map((t) => (
            <Link key={t.folder_id} to={`/recordings/${t.folder_id}`} className="file">
              <span>{t.status === "done" ? "✓" : t.status === "failed" ? "✕" : "⏳"}</span>
              <span>{t.title}</span>
              <span className={`small ${t.status === "failed" ? "error" : t.status === "done" ? "st-ok" : "muted"}`}>
                {STAGE_LABEL[t.stage] ?? t.stage}
                {t.progress != null && t.status === "running" ? ` ${t.progress}%` : ""}
                {t.error ? `: ${t.error}` : ""}
              </span>
            </Link>
          ))}
        </div>
      )}
      {data.recent_uploads.length > 0 && (
        <>
          <h3>Добавленные видео</h3>
          <div className="queue-list">
            {data.recent_uploads.map((r) => (
              <Link key={r.id} to={`/recordings/${r.id}`} className="file">
                <span>🎬</span>
                <span>{r.title}</span>
                {r.course && <CourseTag course={r.course} />}
                {r.category && <span className="badge">{VIDEO_CATEGORY_LABEL[r.category]}</span>}
                <span className="muted small">
                  {duration(r.duration_s)}
                  {r.transcript_status ? ` · ${TRANSCRIPT_STATUS[r.transcript_status] ?? r.transcript_status}` : ""}
                </span>
              </Link>
            ))}
          </div>
        </>
      )}
      <table>
        <tbody>
          {data.transcripts.map((t) => (
            <tr key={t.status}>
              <td>{TRANSCRIPT_STATUS[t.status] ?? t.status}</td>
              <td>{t.count}</td>
              <td className="muted">{t.hours} ч</td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="muted small">
        Пакетно: monitor transcribe (видеокарта), один файл: monitor transcribe-file путь. Толк: monitor tolk login, затем monitor tolk transcripts.
      </p>

      <h2>Текст из файлов</h2>
      <table>
        <tbody>
          {data.texts.map((t) => (
            <tr key={t.status}>
              <td>{TEXT_STATUS[t.status] ?? t.status}</td>
              <td>{t.count}</td>
            </tr>
          ))}
        </tbody>
      </table>

      <h2>Файлы</h2>
      <table>
        <tbody>
          {data.files.map((f) => (
            <tr key={f.origin + f.status}>
              <td>{f.origin}</td>
              <td>{STATUS[f.status] ?? f.status}</td>
              <td>{f.count}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

// Автообновление: что и когда забиралось, «Обновить сейчас»
function AutoSyncBlock() {
  const { data, error, reload } = useLoad(api.syncStatus, []);
  const [asked, setAsked] = useState(false);
  const running = data?.jobs.some((j) => j.running) ?? false;
  // Пока идёт обновление, состояние подтягивается само
  useEffect(() => {
    if (!running && !asked) return;
    const timer = setInterval(reload, 3000);
    return () => clearInterval(timer);
  }, [running, asked, reload]);
  if (!data) return <Loading error={error} />;
  if (!data.enabled)
    return <p className="muted">Автообновление выключено (AUTO_SYNC_MINUTES=0 в .env). Источники обновляются командами monitor.</p>;
  return (
    <>
      <div className="section-head">
        <p className="muted small">Пока сайт открыт на этом компьютере, источники обновляются сами.</p>
        <button
          disabled={running || asked}
          onClick={async () => {
            await api.syncNow();
            setAsked(true);
            setTimeout(() => setAsked(false), 6000); // задачи успеют стартовать, дальше видно по running
            reload();
          }}
        >
          {running || asked ? "Обновляется…" : "Обновить сейчас"}
        </button>
      </div>
      <table>
        <tbody>
          {data.jobs.map((j) => (
            <tr key={j.name}>
              <td>
                {j.title}
                <div className="muted small">раз в {j.every_minutes >= 60 ? `${j.every_minutes / 60} ч` : `${j.every_minutes} мин`}</div>
              </td>
              <td className={j.running ? "" : j.ok === false ? "st-error" : j.ok ? "st-ok" : "muted"}>
                {j.running ? "идёт…" : j.ok === null ? "ещё не запускалось" : j.result}
              </td>
              <td className="muted small">
                {j.last_finished && <>было {dateTime(j.last_finished)}</>}
                {j.next_run && (
                  <div>
                    дальше {relative(j.next_run)}
                  </div>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

// Источник: курс, статус, обновить, пауза, удалить; у чата Telegram — загрузка экспорта
function SourceCard({ source, courses, onChange }: { source: SourceRow; courses: CourseSummary[]; onChange: () => void }) {
  const [busy, setBusy] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const folder = useRef<HTMLInputElement>(null);
  const run = async (what: string, action: () => Promise<unknown>) => {
    setBusy(what);
    setMsg(null);
    try {
      await action();
      onChange();
    } catch (e) {
      setMsg((e as Error).message);
    } finally {
      setBusy(null);
    }
  };
  const sync = source.syncing;
  const course = source.courses[0];
  return (
    <div className={`source-card ${source.paused ? "source-paused" : ""}`}>
      <div className="source-head">
        <span className="badge">{source.type_title}</span>
        <strong>{source.name}</strong>
        {source.url && (
          <a href={source.url} target="_blank" rel="noreferrer" className="small">
            ↗
          </a>
        )}
        <span className={`small st-${source.status}`}>
          {source.paused ? "на паузе" : source.status ? STATUS[source.status] ?? source.status : "ещё не обновлялся"}
        </span>
      </div>
      <div className="muted small">
        записей {source.items}
        {source.last_synced_at && ` · обновлён ${dateTime(source.last_synced_at)}`}
        {source.origin === "config" && source.type !== "elearn" && " · из sources.yaml"}
        {sync?.status === "running" && " · обновляется…"}
        {sync?.status === "done" && ` · новых ${sync.items ?? 0}`}
        {sync?.status === "failed" && <span className="error"> · {sync.error}</span>}
      </div>
      <div className="source-actions">
        {source.type !== "elearn" && (
          <label className="small">
            курс{" "}
            {source.topics ? (
              <span className="muted">по темам чата</span>
            ) : (
              <select
                value={course?.id ?? ""}
                onChange={(e) =>
                  run("course", () =>
                    api.editSource(source.id, e.target.value ? { course_id: Number(e.target.value) } : { clear_course: true }),
                  )
                }
              >
                <option value="">без курса (определит нейронка)</option>
                {courses.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.short}
                  </option>
                ))}
              </select>
            )}
          </label>
        )}
        {source.type === "elearn" && course && <CourseTag course={course} />}
        {source.type === "telegram" ? (
          <>
            <button disabled={!!busy} onClick={() => folder.current?.click()}>
              {busy === "upload" ? "Загружается…" : "Загрузить экспорт"}
            </button>
            <input
              ref={folder}
              type="file"
              hidden
              multiple
              // Папка экспорта Telegram Desktop целиком: result.json и файлы рядом
              {...({ webkitdirectory: "" } as Record<string, string>)}
              onChange={(e) => {
                const files = [...(e.target.files ?? [])];
                e.target.value = "";
                if (files.length)
                  run("upload", async () => {
                    const r = await api.uploadExport(source.id, files);
                    setMsg(`«${r.chat}»: сообщений ${r.messages}, новых ${r.new}`);
                  });
              }}
            />
          </>
        ) : (
          <button disabled={!!busy || sync?.status === "running"} onClick={() => run("sync", () => api.syncSource(source.id))}>
            Обновить
          </button>
        )}
        <button disabled={!!busy} onClick={() => run("pause", () => api.editSource(source.id, { paused: !source.paused }))}>
          {source.paused ? "Включить" : "Пауза"}
        </button>
        {source.origin === "site" && (
          <button
            className="link small"
            disabled={!!busy}
            onClick={() => {
              if (confirm(`Удалить источник «${source.name}»? Уже собранное останется в курсах и поиске.`))
                run("delete", () => api.deleteSource(source.id));
            }}
          >
            удалить
          </button>
        )}
      </div>
      {source.type === "telegram" && (
        <p className="muted small">
          Telegram Desktop → чат → ⋮ → «Экспорт истории чата», формат JSON. Потом «Загрузить экспорт» и выберите папку экспорта.
        </p>
      )}
      {source.note && <p className="muted small">{source.note}</p>}
      {msg && <p className="small">{msg}</p>}
    </div>
  );
}

// «Добавить источник»: тип, поля из коннектора, курс
function AddSource({ courses, onAdded }: { courses: CourseSummary[]; onAdded: () => void }) {
  const [open, setOpen] = useState(false);
  const types = useLoad(api.sourceTypes, []).data ?? [];
  const [type, setType] = useState<SourceType | null>(null);
  const [values, setValues] = useState<Record<string, string>>({});
  const [course, setCourse] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  if (!open)
    return (
      <button className="button-link" onClick={() => setOpen(true)}>
        + источник
      </button>
    );
  const chosen = type ?? types[0] ?? null;
  return (
    <form
      className="add-source"
      onSubmit={async (e) => {
        e.preventDefault();
        if (!chosen) return;
        setBusy(true);
        setError(null);
        try {
          const fields: Record<string, string | number> = {};
          for (const f of chosen.fields)
            if (values[f.name]) fields[f.name] = f.type === "number" ? Number(values[f.name]) : values[f.name];
          await api.addSource({ type: chosen.type, fields, course_id: course ? Number(course) : undefined });
          setOpen(false);
          setValues({});
          onAdded();
        } catch (err) {
          setError((err as Error).message);
        } finally {
          setBusy(false);
        }
      }}
    >
      <div className="tabs">
        {types.map((t) => (
          <button type="button" key={t.type} className={chosen?.type === t.type ? "active" : ""} onClick={() => setType(t)}>
            {t.title}
          </button>
        ))}
      </div>
      {chosen && (
        <p className="muted small">
          {chosen.help}
          {chosen.access === "token" && " Нужен ключ в «Доступах»."}
        </p>
      )}
      {chosen?.fields.map((f) => (
        <label key={f.name} className="field">
          <span>
            {f.title}
            {!f.required && <span className="muted"> (необязательно)</span>}
          </span>
          <input
            type={f.type === "number" ? "number" : "text"}
            placeholder={f.description ?? ""}
            required={f.required}
            value={values[f.name] ?? ""}
            onChange={(e) => setValues({ ...values, [f.name]: e.target.value })}
          />
        </label>
      ))}
      <label className="field">
        <span>Курс</span>
        <select value={course} onChange={(e) => setCourse(e.target.value)}>
          <option value="">без курса (определит нейронка)</option>
          {courses.map((c) => (
            <option key={c.id} value={c.id}>
              {c.name}
            </option>
          ))}
        </select>
      </label>
      {error && <p className="error small">{error}</p>}
      <div className="inline-form">
        <button type="submit" className="primary" disabled={busy}>
          {busy ? "Проверяю…" : "Добавить"}
        </button>
        <button type="button" className="link" onClick={() => setOpen(false)}>
          отмена
        </button>
      </div>
    </form>
  );
}
