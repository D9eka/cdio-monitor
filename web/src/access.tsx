import { useEffect, useState } from "react";
import { api, type Access } from "./api";

const STATE: Record<Access["state"], string> = { ok: "работает", expired: "вход истёк", missing: "не задан" };

// Вход или ключ для одного доступа: окно браузера на этом компьютере или поле для ключа
function AccessAction({ a, onDone }: { a: Access; onDone: () => void }) {
  const [token, setToken] = useState("");
  const [login, setLogin] = useState(a.login);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [appId, setAppId] = useState(a.app_id ?? "");
  // Пока окно входа открыто, раз в 2 секунды смотрим, чем кончилось
  useEffect(() => {
    if (login.status !== "running") return;
    const timer = setInterval(async () => {
      const fresh = (await api.access()).find((x) => x.kind === a.kind);
      if (fresh) setLogin(fresh.login);
      if (fresh?.login.status === "done") onDone();
    }, 2000);
    return () => clearInterval(timer);
  }, [login.status, a.kind, onDone]);

  if (a.method === "token")
    return (
      <form
        className="inline-form"
        onSubmit={async (e) => {
          e.preventDefault();
          setError(null);
          try {
            await api.setVkToken(token);
            setToken("");
            setSaved(true);
            onDone();
          } catch (err) {
            setError((err as Error).message);
          }
        }}
      >
        <input type="password" placeholder="Сервисный ключ" value={token} onChange={(e) => setToken(e.target.value)} required />
        <button type="submit">Сохранить</button>
        {saved && <span className="st-ok small">ключ сохранён, ВК его принял</span>}
        {error && <span className="error small">{error}</span>}
      </form>
    );
  if (a.method === "command") return <code className="small">monitor login</code>;
  return (
    <span className="inline-form">
      {a.method === "vk_login" && (
        <input placeholder="ID приложения ВК" value={appId} onChange={(e) => setAppId(e.target.value)} inputMode="numeric" />
      )}
      <button
        className="primary"
        disabled={login.status === "running"}
        onClick={async () => {
          setError(null);
          try {
            if (a.method === "vk_login") await api.setVkApp(appId);
            setLogin(await api.login(a.kind));
          } catch (err) {
            setError((err as Error).message);
          }
        }}
      >
        {login.status === "running" ? "Окно входа открыто…" : a.method === "vk_login" ? "Войти через ВК" : "Войти"}
      </button>
      {login.status === "failed" && <span className="error small">{login.error}</span>}
      {error && <span className="error small">{error}</span>}
    </span>
  );
}

// Все доступы на странице «Источники»
export function AccessBlock({ onChange }: { onChange?: () => void }) {
  const [list, setList] = useState<Access[] | null>(null);
  const load = () => api.access().then(setList);
  useEffect(() => {
    load();
  }, []);
  if (!list) return null;
  const done = () => {
    load();
    onChange?.();
  };
  return (
    <div className="access-list">
      {list.map((a) => (
        <div key={a.kind} className="access-row">
          <strong>{a.title}</strong>
          <span className={`small st-${a.state === "ok" ? "ok" : "error"}`}>{STATE[a.state]}</span>
          {a.state === "ok" && (a.method === "token" || a.method === "vk_login") ? (
            <details className="small">
              <summary>{a.method === "token" ? "заменить ключ" : "войти заново"}</summary>
              <AccessAction a={a} onDone={done} />
            </details>
          ) : a.state !== "ok" ? (
            <AccessAction a={a} onDone={done} />
          ) : null}
          {a.note && a.state !== "ok" && <div className="muted small access-note">{a.note}</div>}
        </div>
      ))}
    </div>
  );
}

const DISMISS_KEY = "access-dismissed";

// Окно «доступ истёк» поверх любой страницы: при запуске сайта и когда доступ упал во время работы
export function AccessDialog() {
  const [list, setList] = useState<Access[]>([]);
  const [dismissed, setDismissed] = useState(() => {
    try {
      return sessionStorage.getItem(DISMISS_KEY) === "1";
    } catch {
      return false;
    }
  });
  const load = () =>
    api
      .access()
      .then((all) => setList(all.filter((a) => a.state !== "ok" && a.needed)))
      .catch(() => undefined);
  useEffect(() => {
    load();
    const timer = setInterval(load, 60_000);
    return () => clearInterval(timer);
  }, []);
  if (dismissed || list.length === 0) return null;
  return (
    <div className="dialog-backdrop">
      <div className="dialog" role="dialog" aria-label="Доступ к источникам">
        <h3>Нужен вход</h3>
        <p className="muted small">Без этого новое из этих источников не приходит.</p>
        {list.map((a) => (
          <div key={a.kind} className="access-row">
            <strong>{a.title}</strong>
            <span className="small st-error">{STATE[a.state]}</span>
            <AccessAction a={a} onDone={load} />
            {a.note && <div className="muted small access-note">{a.note}</div>}
          </div>
        ))}
        <div className="inline-form">
          <button
            className="link"
            onClick={() => {
              try {
                sessionStorage.setItem(DISMISS_KEY, "1");
              } catch {
                /* без хранилища окно просто закроется до перезагрузки */
              }
              setDismissed(true);
            }}
          >
            Позже
          </button>
        </div>
      </div>
    </div>
  );
}
