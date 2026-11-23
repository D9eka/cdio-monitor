import { useEffect, useState } from "react";
import {
  api,
  type AgentProvider,
  type AgentSkill,
  type CustomProviderInput,
  type DigestOverview,
  type EmbeddingOverview,
  type McpServerCfg,
} from "../api";

export type ModalKind = "wiki" | "providers" | "skills" | "mcp" | null;

export function AgentModal({
  kind,
  providers,
  onClose,
  onRefreshAll,
  onOpenFile,
}: {
  kind: ModalKind;
  providers: AgentProvider[];
  onClose: () => void;
  onRefreshAll: () => void;
  onOpenFile: (scope: string, path: string) => void;
}) {
  if (!kind) return null;
  return (
    <div className="dialog-backdrop" onClick={onClose}>
      <div className="dialog dialog-wide" role="dialog" onClick={(e) => e.stopPropagation()}>
        <div className="section-head" style={{ marginTop: 0 }}>
          <h3>
            {kind === "wiki" && "База знаний (Wiki) — «переваривание» курсов"}
            {kind === "providers" && "Модели и провайдеры (Облако + Локалка)"}
            {kind === "skills" && "Навыки агента (SKILL.md)"}
            {kind === "mcp" && "MCP-серверы (внешние инструменты)"}
          </h3>
          <button type="button" className="chat-icon-btn" onClick={onClose}>
            ✕
          </button>
        </div>
        {kind === "wiki" && (
          <WikiPanel
            providers={providers}
            onOpenFile={(p) => {
              onOpenFile("knowledge", p);
              onClose();
            }}
          />
        )}
        {kind === "providers" && <ProvidersPanel providers={providers} onSaved={onRefreshAll} />}
        {kind === "skills" && <SkillsPanel onSaved={onRefreshAll} />}
        {kind === "mcp" && <McpPanel />}
      </div>
    </div>
  );
}

function WikiPanel({
  providers,
  onOpenFile,
}: {
  providers: AgentProvider[];
  onOpenFile: (path: string) => void;
}) {
  const [data, setData] = useState<DigestOverview | null>(null);
  const [emb, setEmb] = useState<EmbeddingOverview | null>(null);
  const [embModel, setEmbModel] = useState("");
  const [selected, setSelected] = useState("");
  const [error, setError] = useState<string | null>(null);

  const load = () => {
    api.agentDigest().then(setData, (e: Error) => setError(e.message));
    api.agentEmbeddings().then((r) => {
      setEmb(r);
      setEmbModel((prev) => prev || r.indexed_model || r.server.models[0] || r.configured_model);
    }, () => undefined);
  };
  useEffect(() => {
    load();
  }, []);

  useEffect(() => {
    if (!data?.job.running && !emb?.job.running) return;
    const t = setInterval(load, 2000);
    return () => clearInterval(t);
  }, [data?.job.running, emb?.job.running]);

  const modelChoices: { key: string; label: string; providerId: string; model: string }[] = [];
  for (const p of providers) {
    for (const m of p.models) {
      modelChoices.push({ key: `${p.id}::${m}`, label: `${p.name} — ${m}`, providerId: p.id, model: m });
    }
  }

  useEffect(() => {
    if (!selected && modelChoices.length) {
      const pro = modelChoices.find((x) => x.model === "deepseek-v4-pro") ?? modelChoices[0];
      setSelected(pro.key);
    }
  }, [providers.length]);

  const start = async (courseKey?: string, force = false) => {
    setError(null);
    const picked = modelChoices.find((x) => x.key === selected);
    try {
      await api.startAgentDigest({
        course_key: courseKey || null,
        provider_id: picked?.providerId || null,
        model: picked?.model || null,
        force,
      });
      load();
    } catch (e) {
      setError((e as Error).message);
    }
  };

  if (!data) return <p className="muted small">{error || "Загрузка…"}</p>;
  const job = data.job;
  const pct = job.total > 0 ? Math.round((job.done / job.total) * 100) : 0;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      <p className="muted small" style={{ margin: 0 }}>
        Агент заранее переваривает расшифровки лекций, материалы и задачи в структурированную Wiki (<code>data/agent/knowledge/</code>):
        обзоры курсов, конспекты с таймкодами, глоссарии и таблицу расхождений терминов.
      </p>
      <div className="inline-form" style={{ flexWrap: "wrap" }}>
        <select value={selected} onChange={(e) => setSelected(e.target.value)}>
          {modelChoices.map((c) => (
            <option key={c.key} value={c.key}>
              {c.label}
            </option>
          ))}
        </select>
        <button type="button" className="primary" disabled={job.running} onClick={() => start(undefined, false)}>
          {job.running ? `Перевариваю… ${pct}%` : "Переварить новое"}
        </button>
        <button type="button" disabled={job.running} onClick={() => start(undefined, true)}>
          Пересобрать всё
        </button>
        {data.conflicts_ready && (
          <button type="button" className="link small" onClick={() => onOpenFile("glossary_conflicts.md")}>
            ↗ Конфликты терминов
          </button>
        )}
      </div>

      {job.running && (
        <div className="chat-progress">
          <div className="chat-progress-bar" style={{ width: `${pct}%` }} />
          <div className="small muted" style={{ marginTop: 4 }}>
            {job.current || job.phase} ({job.done}/{job.total}) · {job.model}
          </div>
        </div>
      )}
      {job.error && <p className="error small">{job.error}</p>}
      {error && <p className="error small">{error}</p>}

      <table>
        <thead>
          <tr>
            <th>Курс</th>
            <th>Лекций в Wiki</th>
            <th>Обзор</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {data.courses.map((c) => (
            <tr key={c.id}>
              <td>
                <strong>{c.short}</strong> <span className="muted small">{c.name}</span>
              </td>
              <td>
                {c.lectures_done} / {c.lectures_total}
              </td>
              <td className={c.overview_ready ? "st-ok" : "muted"}>{c.overview_ready ? "готов" : "—"}</td>
              <td>
                <div className="inline-form">
                  {c.overview_ready && (
                    <button type="button" className="link small" onClick={() => onOpenFile(`courses/${c.key}/overview.md`)}>
                      открыть
                    </button>
                  )}
                  <button type="button" className="link small" disabled={job.running} onClick={() => start(c.key, false)}>
                    обновить
                  </button>
                </div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>

      {emb && (
        <div className="card" style={{ marginTop: 6 }}>
          <div className="card-head">
            <strong>Векторный поиск (локальные эмбеддинги)</strong>
            <span className={`small ${emb.server.online ? "st-ok" : "muted"}`}>
              {emb.server.online ? "сервер онлайн" : "LM Studio офлайн"}
            </span>
          </div>
          <p className="muted small" style={{ margin: "4px 0 8px" }}>
            Проиндексировано: <strong>{emb.indexed_chunks}</strong> / {emb.total_chunks} чанков
            {emb.indexed_model ? ` · ${emb.indexed_model} (${emb.dim}d, ${emb.size_mb} МБ)` : ""}
          </p>
          <div className="inline-form" style={{ flexWrap: "wrap" }}>
            <input
              value={embModel}
              onChange={(e) => setEmbModel(e.target.value)}
              placeholder="text-embedding-bge-m3"
              style={{ minWidth: 220 }}
            />
            <button
              type="button"
              className="primary"
              disabled={emb.job.running}
              onClick={async () => {
                await api.startAgentEmbeddings({ model: embModel || null, force: false });
                load();
              }}
            >
              {emb.job.running
                ? `Индексирую… ${emb.job.total ? Math.round((emb.job.done / emb.job.total) * 100) : 0}%`
                : "Проиндексировать новое"}
            </button>
            <button
              type="button"
              disabled={emb.job.running}
              onClick={async () => {
                await api.startAgentEmbeddings({ model: embModel || null, force: true });
                load();
              }}
            >
              Переиндексировать всё
            </button>
          </div>
          {emb.job.running && emb.job.total > 0 && (
            <div className="chat-progress" style={{ marginTop: 8 }}>
              <div className="chat-progress-bar" style={{ width: `${Math.round((emb.job.done / emb.job.total) * 100)}%` }} />
              <div className="muted small" style={{ marginTop: 4 }}>
                {emb.job.done} / {emb.job.total} чанков ({emb.job.model})
              </div>
            </div>
          )}
          {emb.job.error && <p className="error small">{emb.job.error}</p>}
        </div>
      )}
    </div>
  );
}

function ProvidersPanel({ providers, onSaved }: { providers: AgentProvider[]; onSaved: () => void }) {
  const [customs, setCustoms] = useState<CustomProviderInput[]>(() =>
    providers
      .filter((p) => !p.builtin)
      .map((p) => ({
        id: p.id,
        name: p.name,
        base_url: p.base_url,
        default_model: p.default_model,
        supports_tools: p.supports_tools,
        enabled: p.enabled,
      })),
  );
  const [newId, setNewId] = useState("");
  const [newName, setNewName] = useState("");
  const [newUrl, setNewUrl] = useState("");
  const [newKey, setNewKey] = useState("");
  const [newModel, setNewModel] = useState("");
  const [saving, setSaving] = useState(false);

  const addCustom = async () => {
    if (!newId.trim() || !newUrl.trim()) return;
    setSaving(true);
    try {
      const next = [
        ...customs,
        {
          id: newId.trim(),
          name: newName.trim() || newId.trim(),
          base_url: newUrl.trim(),
          api_key: newKey.trim(),
          default_model: newModel.trim(),
          supports_tools: true,
          enabled: true,
        },
      ];
      await api.saveAgentProviders(next);
      setCustoms(next);
      setNewId("");
      setNewName("");
      setNewUrl("");
      setNewKey("");
      setNewModel("");
      onSaved();
    } finally {
      setSaving(false);
    }
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      <table>
        <thead>
          <tr>
            <th>Провайдер</th>
            <th>Статус</th>
            <th>Адрес</th>
            <th>Модели</th>
          </tr>
        </thead>
        <tbody>
          {providers.map((p) => (
            <tr key={p.id}>
              <td>
                <strong>{p.name}</strong>
              </td>
              <td className={p.online ? "st-ok" : "muted"}>{p.online ? "онлайн" : "офлайн"}</td>
              <td className="small muted">{p.base_url}</td>
              <td className="small">{p.models.join(", ") || "—"}</td>
            </tr>
          ))}
        </tbody>
      </table>

      <h4>Добавить OpenAI-совместимый провайдер (vLLM / OpenRouter / llama.cpp / другой локальный)</h4>
      <div className="pair-form">
        <label>
          ID
          <input placeholder="openrouter" value={newId} onChange={(e) => setNewId(e.target.value)} />
        </label>
        <label>
          Название
          <input placeholder="OpenRouter" value={newName} onChange={(e) => setNewName(e.target.value)} />
        </label>
        <label>
          Base URL
          <input placeholder="http://127.0.0.1:8080/v1" value={newUrl} onChange={(e) => setNewUrl(e.target.value)} />
        </label>
        <label>
          Модель (если нет /models)
          <input placeholder="qwen2.5-14b" value={newModel} onChange={(e) => setNewModel(e.target.value)} />
        </label>
        <label>
          API Key (необязательно)
          <input type="password" value={newKey} onChange={(e) => setNewKey(e.target.value)} />
        </label>
        <button type="button" className="primary" disabled={saving} onClick={addCustom}>
          Добавить
        </button>
      </div>
    </div>
  );
}

function SkillsPanel({ onSaved }: { onSaved: () => void }) {
  const [skills, setSkills] = useState<AgentSkill[]>([]);
  const [editing, setEditing] = useState<AgentSkill | null>(null);
  const [name, setName] = useState("");
  const [title, setTitle] = useState("");
  const [desc, setDesc] = useState("");
  const [icon, setIcon] = useState("⚡");
  const [body, setBody] = useState("");
  const [err, setErr] = useState<string | null>(null);

  const load = () => api.agentSkills(true).then(setSkills);
  useEffect(() => {
    load();
  }, []);

  const openEdit = (s?: AgentSkill) => {
    setErr(null);
    if (s) {
      setEditing(s);
      setName(s.name);
      setTitle(s.title);
      setDesc(s.description);
      setIcon(s.icon);
      setBody(s.instructions || "");
    } else {
      setEditing({ name: "", title: "", description: "", icon: "⚡", color: "blue", prompts: [], builtin: false });
      setName("");
      setTitle("");
      setDesc("");
      setIcon("⚡");
      setBody("");
    }
  };

  if (editing) {
    return (
      <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
        <div className="pair-form">
          <label>
            Имя (латиница)
            <input value={name} onChange={(e) => setName(e.target.value)} disabled={!!editing.name} placeholder="my-skill" />
          </label>
          <label>
            Название
            <input value={title} onChange={(e) => setTitle(e.target.value)} placeholder="Разбор кейсов" />
          </label>
          <label>
            Иконка
            <input value={icon} onChange={(e) => setIcon(e.target.value)} style={{ width: 64 }} />
          </label>
        </div>
        <label className="field">
          <span>Краткое описание</span>
          <input value={desc} onChange={(e) => setDesc(e.target.value)} />
        </label>
        <label className="field">
          <span>Инструкция навыка (Markdown)</span>
          <textarea rows={10} value={body} onChange={(e) => setBody(e.target.value)} />
        </label>
        {err && <p className="error small">{err}</p>}
        <div className="inline-form">
          <button
            type="button"
            className="primary"
            onClick={async () => {
              try {
                await api.saveAgentSkill(name, { title, description: desc, instructions: body, icon });
                setEditing(null);
                load();
                onSaved();
              } catch (e) {
                setErr((e as Error).message);
              }
            }}
          >
            Сохранить навык
          </button>
          <button type="button" onClick={() => setEditing(null)}>
            Назад
          </button>
        </div>
      </div>
    );
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
      <div className="section-head" style={{ marginTop: 0 }}>
        <span className="muted small">Хранятся в формате <code>SKILL.md</code>. Агент также может сам создавать новые навыки.</span>
        <button type="button" className="primary" onClick={() => openEdit()}>
          + Новый навык
        </button>
      </div>
      <div className="grid">
        {skills.map((s) => (
          <div key={s.name} className="card" style={{ marginBottom: 0 }}>
            <div className="card-head">
              <span>{s.icon}</span>
              <strong>{s.title}</strong>
              <span className="badge">{s.builtin ? "встроенный" : "свой"}</span>
            </div>
            <p className="muted small" style={{ margin: "4px 0 8px" }}>
              {s.description}
            </p>
            <div className="inline-form">
              <button type="button" className="link small" onClick={() => openEdit(s)}>
                Редактировать
              </button>
              {!s.builtin && (
                <button
                  type="button"
                  className="link small"
                  onClick={async () => {
                    await api.deleteAgentSkill(s.name);
                    load();
                    onSaved();
                  }}
                >
                  Удалить
                </button>
              )}
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}

function McpPanel() {
  const [servers, setServers] = useState<Record<string, McpServerCfg>>({});
  const [name, setName] = useState("");
  const [transport, setTransport] = useState<"stdio" | "streamable-http" | "sse">("stdio");
  const [command, setCommand] = useState("");
  const [args, setArgs] = useState("");
  const [url, setUrl] = useState("");
  const [testRes, setTestRes] = useState<Record<string, string>>({});

  useEffect(() => {
    api.agentMcp().then((r) => setServers(r.servers));
  }, []);

  const save = async (next: Record<string, McpServerCfg>) => {
    const res = await api.saveAgentMcp(next);
    setServers(res.servers);
  };

  const add = async () => {
    const key = name.trim();
    if (!key) return;
    const entry: McpServerCfg =
      transport === "stdio"
        ? { transport, enabled: true, command: command.trim(), args: args.trim() ? args.trim().split(/\s+/) : [] }
        : { transport, enabled: true, url: url.trim() };
    await save({ ...servers, [key]: entry });
    setName("");
    setCommand("");
    setArgs("");
    setUrl("");
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      <p className="muted small" style={{ margin: 0 }}>
        Подключай любые внешние MCP-серверы (<code>data/agent/mcp.json</code>): их инструменты автоматически появятся у агента.
      </p>
      {Object.keys(servers).length === 0 ? (
        <p className="muted small">MCP-серверы пока не добавлены.</p>
      ) : (
        <table>
          <thead>
            <tr>
              <th>Сервер</th>
              <th>Транспорт</th>
              <th>Команда / URL</th>
              <th>Действия</th>
            </tr>
          </thead>
          <tbody>
            {Object.entries(servers).map(([k, v]) => (
              <tr key={k}>
                <td>
                  <strong>{k}</strong>
                </td>
                <td className="small">{v.transport}</td>
                <td className="small muted">
                  {v.transport === "stdio" ? `${v.command ?? ""} ${(v.args ?? []).join(" ")}` : v.url}
                  {testRes[k] && <div className="small">{testRes[k]}</div>}
                </td>
                <td>
                  <div className="inline-form">
                    <button
                      type="button"
                      className="small"
                      onClick={() => save({ ...servers, [k]: { ...v, enabled: !v.enabled } })}
                    >
                      {v.enabled ? "Выкл" : "Вкл"}
                    </button>
                    <button
                      type="button"
                      className="small"
                      onClick={async () => {
                        setTestRes((prev) => ({ ...prev, [k]: "Проверяю…" }));
                        const r = await api.testAgentMcp(k);
                        setTestRes((prev) => ({
                          ...prev,
                          [k]: r.ok ? `✓ инструментов: ${r.tools.length} (${r.tools.map((t) => t.name).slice(0, 5).join(", ")})` : `✕ ${r.error}`,
                        }));
                      }}
                    >
                      Проверить
                    </button>
                    <button
                      type="button"
                      className="link small"
                      onClick={() => {
                        const copy = { ...servers };
                        delete copy[k];
                        save(copy);
                      }}
                    >
                      Удалить
                    </button>
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <h4>Добавить MCP-сервер</h4>
      <div className="pair-form">
        <label>
          Имя
          <input placeholder="fetch" value={name} onChange={(e) => setName(e.target.value)} />
        </label>
        <label>
          Транспорт
          <select value={transport} onChange={(e) => setTransport(e.target.value as "stdio" | "streamable-http" | "sse")}>
            <option value="stdio">stdio (локальный)</option>
            <option value="streamable-http">Streamable HTTP</option>
            <option value="sse">SSE</option>
          </select>
        </label>
        {transport === "stdio" ? (
          <>
            <label>
              Команда
              <input placeholder="uvx" value={command} onChange={(e) => setCommand(e.target.value)} />
            </label>
            <label>
              Аргументы (через пробел)
              <input placeholder="mcp-server-fetch" value={args} onChange={(e) => setArgs(e.target.value)} />
            </label>
          </>
        ) : (
          <label>
            URL
            <input placeholder="http://127.0.0.1:8080/mcp" value={url} onChange={(e) => setUrl(e.target.value)} />
          </label>
        )}
        <button type="button" className="primary" onClick={add}>
          Добавить
        </button>
      </div>
    </div>
  );
}
