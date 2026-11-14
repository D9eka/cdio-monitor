import { useEffect, useRef, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api, type ChangeReq } from "../api";
import { Loading, useLoad } from "../components";
import { dateTime } from "../format";
import { loginUrl, useMe } from "../session";

// Вход: только через ВКонтакте (VK ID)
export function LoginPage() {
  const error = useSearchParams()[0].get("error");
  return (
    <div className="center-page">
      <h2>Монитор</h2>
      <p className="muted">Задания, сроки, записи пар и материалы группы в одном месте.</p>
      <a className="button-link primary big" href={loginUrl(window.location.pathname === "/login" ? "/" : undefined)}>
        Войти через ВКонтакте
      </a>
      {error && <p className="error small">{error}</p>}
    </div>
  );
}

// Вошёл, но не в группе: попросить ссылку-приглашение у старосты
export function NoGroupPage() {
  const { me } = useMe();
  return (
    <div className="center-page">
      <h2>Вы ещё не в группе</h2>
      <p className="muted">
        {me?.user?.name}, попросите у старосты ссылку-приглашение и откройте её: после этого здесь появятся задания и
        расписание группы.
      </p>
      <LogoutButton />
    </div>
  );
}

// Переход по ссылке-приглашению
export function JoinPage() {
  const code = useParams().code ?? "";
  const { me, reload } = useMe();
  const navigate = useNavigate();
  const [error, setError] = useState<string | null>(null);
  const started = useRef(false);
  useEffect(() => {
    if (!me || started.current) return;
    if (me.public && !me.user) {
      window.location.href = loginUrl(`/join/${code}`);
      return;
    }
    started.current = true;
    api
      .join(code)
      .then(() => {
        reload();
        navigate("/");
      })
      .catch((e) => setError((e as Error).message));
  }, [me, code, navigate, reload]);
  return <div className="center-page">{error ? <p className="error">{error}</p> : <Loading error={null} />}</div>;
}

export function LogoutButton() {
  return (
    <button
      className="link"
      onClick={async () => {
        await api.logout();
        window.location.href = "/login";
      }}
    >
      выйти
    </button>
  );
}

const ROLE: Record<string, string> = { steward: "ответственный", student: "участник" };

// Группа: профиль, участники, приглашения и предложенные правки (для ответственного)
export default function GroupPage() {
  const { me, reload: reloadMe } = useMe();
  const { data, error, reload } = useLoad(api.group, []);
  if (!data) return <Loading error={error} />;
  const steward = data.role === "steward";
  return (
    <>
      <h2>{data.name}</h2>
      {steward && <RenameGroup name={data.name} onDone={reload} />}
      {me?.user && <Profile name={me.user.name} photo={me.user.photo} onDone={() => (reloadMe(), reload())} />}

      {steward && data.requests && (
        <section>
          <h3>Предложенные правки ({data.requests.length})</h3>
          {data.requests.length === 0 && <p className="muted small">Пока ничего не предложили.</p>}
          {data.requests.map((r) => (
            <RequestCard key={r.id} r={r} onDone={reload} />
          ))}
        </section>
      )}

      <section>
        <h3>Участники ({data.members.length})</h3>
        {data.members.map((m) => (
          <div key={m.id} className="member-row">
            {m.photo ? <img className="avatar" src={m.photo} alt="" /> : <span className="avatar avatar-empty">{m.name[0]}</span>}
            <span>
              {m.name}
              {m.id === data.me && <span className="muted"> (вы)</span>}
            </span>
            <span className="muted small">{ROLE[m.role]}</span>
            {steward && m.id !== data.me && (
              <span className="member-actions">
                <button className="link small" onClick={async () => (await api.setMemberRole(m.id, m.role === "steward" ? "student" : "steward"), reload())}>
                  {m.role === "steward" ? "сделать участником" : "сделать ответственным"}
                </button>
                <button
                  className="link small"
                  onClick={async () => {
                    if (confirm(`Убрать ${m.name} из группы?`)) {
                      await api.removeMember(m.id);
                      reload();
                    }
                  }}
                >
                  убрать
                </button>
              </span>
            )}
          </div>
        ))}
      </section>

      {steward && data.public && (
        <section>
          <div className="section-head">
            <h3>Приглашения</h3>
            <button className="button-link" onClick={async () => (await api.createInvite(), reload())}>
              + ссылка для группы
            </button>
          </div>
          <p className="muted small">Ссылка действует 14 дней. По ней одногруппник входит через ВКонтакте и попадает в группу.</p>
          {data.invites?.map((i) => (
            <div key={i.code} className="invite-row">
              <input readOnly value={i.url} onFocus={(e) => e.currentTarget.select()} />
              <button onClick={() => navigator.clipboard?.writeText(i.url)}>Копировать</button>
              <span className="muted small">
                {i.role === "steward" ? "ответственный · " : ""}до {dateTime(i.expires_at)} · вошли {i.uses}
              </span>
              <button className="link small" onClick={async () => (await api.revokeInvite(i.code), reload())}>
                отозвать
              </button>
            </div>
          ))}
        </section>
      )}
      {!data.public && (
        <p className="muted small">
          Сайт сейчас открыт только на этом компьютере. Чтобы пригласить группу, нужен доступ из интернета: см. README, раздел
          «Доступ для группы».
        </p>
      )}
      {data.public && <LogoutButton />}
    </>
  );
}

const FIELD: Record<string, string> = {
  title: "название",
  description: "описание",
  deadline: "срок",
  status: "статус",
  action: "действие",
  starts_at: "начало",
  location: "место",
};

function show(key: string, value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if ((key === "deadline" || key === "starts_at" || key === "ends_at") && typeof value === "string") return dateTime(value);
  if (key === "action") return value === "cancel" ? "отменить" : "изменить";
  return String(value);
}

function RequestCard({ r, onDone }: { r: ChangeReq; onDone: () => void }) {
  const [busy, setBusy] = useState(false);
  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await fn();
      onDone();
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="card">
      <div className="card-head">
        <strong>{r.title ?? (r.target === "task" ? "задача" : "пара")}</strong>
        <span className="muted small">
          {r.author?.name} · {dateTime(r.created_at)}
        </span>
      </div>
      <ul className="small">
        {Object.entries(r.fields)
          .filter(([k]) => k !== "ends_at")
          .map(([k, value]) => (
            <li key={k}>
              {FIELD[k] ?? k}: {k in r.base && <span className="muted">{show(k, r.base[k])} </span>}
              {k in r.base ? "стало " : ""}
              <strong>{show(k, value)}</strong>
            </li>
          ))}
      </ul>
      {r.note && <p className="small">{r.note}</p>}
      <div className="inline-form">
        <button className="primary" disabled={busy} onClick={() => act(() => api.acceptChange(r.id))}>
          Принять для всех
        </button>
        <button disabled={busy} onClick={() => act(() => api.rejectChange(r.id))}>
          Отклонить
        </button>
      </div>
    </div>
  );
}

function Profile({ name, photo, onDone }: { name: string; photo: string | null; onDone: () => void }) {
  const [value, setValue] = useState(name);
  const file = useRef<HTMLInputElement>(null);
  return (
    <section className="profile">
      {photo ? <img className="avatar avatar-big" src={photo} alt="" /> : <span className="avatar avatar-big avatar-empty">{name[0]}</span>}
      <form
        className="inline-form"
        onSubmit={async (e) => {
          e.preventDefault();
          await api.editMe(value);
          onDone();
        }}
      >
        <input value={value} onChange={(e) => setValue(e.target.value)} aria-label="Имя" />
        <button type="submit">Сохранить имя</button>
        <button type="button" onClick={() => file.current?.click()}>
          Сменить фото
        </button>
        <input
          ref={file}
          type="file"
          accept="image/*"
          hidden
          onChange={async (e) => {
            const f = e.target.files?.[0];
            e.target.value = "";
            if (f) {
              await api.uploadPhoto(f);
              onDone();
            }
          }}
        />
      </form>
    </section>
  );
}

function RenameGroup({ name, onDone }: { name: string; onDone: () => void }) {
  const [edit, setEdit] = useState(false);
  const [value, setValue] = useState(name);
  if (!edit)
    return (
      <button className="link small" onClick={() => setEdit(true)}>
        переименовать группу
      </button>
    );
  return (
    <form
      className="inline-form"
      onSubmit={async (e) => {
        e.preventDefault();
        await api.renameGroup(value);
        setEdit(false);
        onDone();
      }}
    >
      <input value={value} onChange={(e) => setValue(e.target.value)} />
      <button type="submit">Сохранить</button>
    </form>
  );
}
