import { useEffect, useState } from "react";
import { api } from "../api";
import { Loading, useLoad } from "../components";
import { dateTime, relative } from "../format";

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

export default function SourcesPage() {
  const { data, error } = useLoad(api.sources, []);
  if (!data) return <Loading error={error} />;
  return (
    <>
      <h2>Автообновление</h2>
      <AutoSyncBlock />

      <h2>Источники</h2>
      <table>
        <thead>
          <tr>
            <th>Источник</th>
            <th>Статус</th>
            <th>Синхронизация</th>
            <th>Записей</th>
          </tr>
        </thead>
        <tbody>
          {data.sources.map((s) => (
            <tr key={s.id}>
              <td>
                <span className="muted small">{s.type}</span> {s.name}
              </td>
              <td className={`st-${s.status}`}>{s.status ? STATUS[s.status] ?? s.status : "—"}</td>
              <td className="muted">{s.last_synced_at ? dateTime(s.last_synced_at) : "—"}</td>
              <td>{s.items}</td>
            </tr>
          ))}
        </tbody>
      </table>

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

      <h2>Расшифровка записей пар</h2>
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
      <p className="muted small">Расшифровать: monitor transcribe (видеокарта). Толк: monitor tolk login, затем monitor tolk transcripts.</p>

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
