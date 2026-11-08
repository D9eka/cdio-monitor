import { api } from "../api";
import { Loading, useLoad } from "../components";
import { dateTime } from "../format";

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

export default function SourcesPage() {
  const { data, error } = useLoad(api.sources, []);
  if (!data) return <Loading error={error} />;
  return (
    <>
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
