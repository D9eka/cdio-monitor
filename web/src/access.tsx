import { useEffect, useState } from "react";
import { api, type Access } from "./api";

const STATE: Record<Access["state"], string> = { ok: "работает", expired: "вход истёк", missing: "не задан" };

// Вход или ключ для одного доступа: окно браузера на этом компьютере или поле для ключа
function AccessAction({ a, onDone }: { a: Access; onDone: () => void }) {
  const [token, setToken] = useState("");
  const [lkCookies, setLkCookies] = useState("");
  const [vkUrl, setVkUrl] = useState("");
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
  if (a.method === "vk_login")
    return (
      <span className="inline-form">
        <input placeholder="ID приложения ВК" value={appId} onChange={(e) => setAppId(e.target.value)} inputMode="numeric" />
        <button
          className="primary"
          disabled={login.status === "running"}
          onClick={async () => {
            setError(null);
            if (!appId.trim()) {
              setError("Введите ID приложения ВК");
              return;
            }
            try {
              await api.setVkApp(appId);
              if (a.has_https_callback) {
                window.location.href = `/api/access/vk_user/start?app_id=${encodeURIComponent(appId.trim())}`;
              } else {
                setLogin(await api.login(a.kind));
              }
            } catch (err) {
              setError((err as Error).message);
            }
          }}
        >
          {login.status === "running" ? "Окно входа открыто…" : "Войти через ВК"}
        </button>
        {login.status === "running" && (
          <button
            type="button"
            className="link small"
            onClick={async () => {
              setLogin(await api.resetLogin(a.kind));
            }}
          >
            сбросить
          </button>
        )}
        {!a.has_https_callback && (
          <details className="small" style={{ margin: 0, padding: "2px 8px" }}>
            <summary>или в этом браузере</summary>
            <div style={{ marginTop: 6, display: "flex", flexDirection: "column", gap: 6 }}>
              <a
                href={`/api/access/vk_user/start?app_id=${encodeURIComponent(appId.trim())}`}
                target="_blank"
                rel="noreferrer"
              >
                ↗ Открыть вход ВК в новой вкладке
              </a>
              <span className="muted">
                После подтверждения ВК перекинет на <code>https://localhost/?code=…</code> (страница покажет ошибку — это нормально).
                Скопируйте адрес из адресной строки целиком и вставьте сюда:
              </span>
              <form
                className="inline-form"
                onSubmit={async (e) => {
                  e.preventDefault();
                  setError(null);
                  try {
                    await api.finishVkUrl(vkUrl);
                    setVkUrl("");
                    setSaved(true);
                    onDone();
                  } catch (err) {
                    setError((err as Error).message);
                  }
                }}
              >
                <input
                  placeholder="https://localhost/?code=..."
                  value={vkUrl}
                  onChange={(e) => setVkUrl(e.target.value)}
                  required
                />
                <button type="submit">Сохранить</button>
              </form>
              {saved && <span className="st-ok">Сохранено!</span>}
            </div>
          </details>
        )}
        {login.status === "failed" && <span className="error small">{login.error}</span>}
        {error && <span className="error small">{error}</span>}
      </span>
    );
  return (
    <span className="inline-form">
      <button
        className="primary"
        disabled={login.status === "running"}
        onClick={async () => {
          setError(null);
          try {
            setLogin(await api.login(a.kind));
          } catch (err) {
            setError((err as Error).message);
          }
        }}
      >
        {login.status === "running" ? "Окно входа открыто…" : "Войти"}
      </button>
      {login.status === "running" && (
        <button
          type="button"
          className="link small"
          onClick={async () => {
            setLogin(await api.resetLogin(a.kind));
          }}
        >
          сбросить
        </button>
      )}
      {a.kind === "lk" && (
        <details className="small" style={{ margin: 0, padding: "2px 8px" }}>
          <summary>или из этого браузера</summary>
          <div style={{ marginTop: 6, display: "flex", flexDirection: "column", gap: 6 }}>
            <a href="https://istudent.urfu.ru/student/keycloak-login" target="_blank" rel="noreferrer">
              ↗ Открыть ЛК УрФУ в новой вкладке
            </a>
            <span className="muted">
              Войдите в ЛК, затем нажмите F12 → «Приложение» (Application) → «Файлы cookie» (Cookies) → <code>https://istudent.urfu.ru</code> → скопируйте значение <code>keycloakAccessToken</code> и вставьте ниже:
            </span>
            <form
              className="inline-form"
              onSubmit={async (e) => {
                e.preventDefault();
                setError(null);
                try {
                  await api.setLkCookies(lkCookies);
                  setLkCookies("");
                  setSaved(true);
                  onDone();
                } catch (err) {
                  setError((err as Error).message);
                }
              }}
            >
              <input
                type="password"
                placeholder="keycloakAccessToken или строка Cookie"
                value={lkCookies}
                onChange={(e) => setLkCookies(e.target.value)}
                required
              />
              <button type="submit">Сохранить</button>
            </form>
            {saved && <span className="st-ok">Сохранено!</span>}
          </div>
        </details>
      )}
      {login.status === "failed" && <span className="error small">{login.error}</span>}
      {error && <span className="error small">{error}</span>}
    </span>
  );
}

function AccessNote({ a }: { a: Access }) {
  if (!a.note && !a.help_links?.length) return null;
  return (
    <div className="muted small access-note">
      {a.note && <div>{a.note}</div>}
      {a.help_links && a.help_links.length > 0 && (
        <div className="links" style={{ marginTop: 4 }}>
          {a.help_links.map((l) => (
            <a key={l.url} href={l.url} target="_blank" rel="noreferrer">
              ↗ {l.label}
            </a>
          ))}
        </div>
      )}
    </div>
  );
}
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
          {(a.state !== "ok" || a.note?.startsWith("Внимание")) && <AccessNote a={a} />}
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
            <AccessNote a={a} />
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
