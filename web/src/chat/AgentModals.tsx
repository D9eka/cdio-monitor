import { useEffect, useMemo, useState } from "react";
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
  onRefreshProviders,
  onOpenFile,
}: {
  kind: ModalKind;
  providers: AgentProvider[];
  onClose: () => void;
  onRefreshAll: () => void;
  onRefreshProviders?: () => void;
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
            onRefreshProviders={onRefreshProviders ?? onRefreshAll}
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

/** Самостоятельное окно настройки моделей — можно открывать со страниц /sources, /exam и др. */
export function ModelsSettingsModal({ open, onClose, onSaved }: { open: boolean; onClose: () => void; onSaved?: () => void }) {
  const [providers, setProviders] = useState<AgentProvider[]>([]);
  const [loading, setLoading] = useState(false);

  const reload = () => {
    setLoading(true);
    api
      .agentProviders(true)
      .then(setProviders)
      .catch(() => undefined)
      .finally(() => setLoading(false));
  };

  useEffect(() => {
    if (open) reload();
  }, [open]);

  if (!open) return null;
  return (
    <div className="dialog-backdrop" onClick={onClose}>
      <div className="dialog dialog-wide" role="dialog" onClick={(e) => e.stopPropagation()}>
        <div className="section-head" style={{ marginTop: 0 }}>
          <h3>Настройка моделей (Чат и обработка данных)</h3>
          <button type="button" className="chat-icon-btn" onClick={onClose}>
            ✕
          </button>
        </div>
        {loading && providers.length === 0 ? (
          <p className="muted small">Ищу локальные и облачные модели…</p>
        ) : (
          <ProvidersPanel
            providers={providers}
            onSaved={() => {
              reload();
              onSaved?.();
            }}
          />
        )}
      </div>
    </div>
  );
}

const WIKI_MODEL_STORAGE_KEY = "monitor.wiki_model";

function WikiPanel({
  providers,
  onRefreshProviders,
  onOpenFile,
}: {
  providers: AgentProvider[];
  onRefreshProviders: () => void;
  onOpenFile: (path: string) => void;
}) {
  const [data, setData] = useState<DigestOverview | null>(null);
  const [emb, setEmb] = useState<EmbeddingOverview | null>(null);
  const [embModel, setEmbModel] = useState("");
  const [rememberedKey, setRememberedKey] = useState<string>(() => {
    try {
      return localStorage.getItem(WIKI_MODEL_STORAGE_KEY) || "";
    } catch {
      return "";
    }
  });
  const [selected, setSelected] = useState("");
  const [refreshing, setRefreshing] = useState(false);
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
    // Выставляем только последний запомненный выбор; если его нет среди доступных моделей — «не выбрано»
    if (rememberedKey && modelChoices.some((x) => x.key === rememberedKey)) {
      setSelected(rememberedKey);
    } else if (selected && !modelChoices.some((x) => x.key === selected)) {
      setSelected("");
    } else if (!rememberedKey) {
      setSelected("");
    }
  }, [providers, rememberedKey]);

  const onSelectModel = (val: string) => {
    setSelected(val);
    setRememberedKey(val);
    try {
      if (val) localStorage.setItem(WIKI_MODEL_STORAGE_KEY, val);
      else localStorage.removeItem(WIKI_MODEL_STORAGE_KEY);
    } catch {
      // ignore storage errors
    }
  };

  const hasLocalOnline = providers.some((p) => p.is_local && p.online && p.models.length > 0);
  const refreshModels = () => {
    setRefreshing(true);
    onRefreshProviders();
    setTimeout(() => setRefreshing(false), 600);
  };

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
        <select value={selected} onChange={(e) => onSelectModel(e.target.value)}>
          <option value="">— не выбрано —</option>
          {modelChoices.map((c) => (
            <option key={c.key} value={c.key}>
              {c.label}
            </option>
          ))}
        </select>
        <button
          type="button"
          onClick={refreshModels}
          disabled={refreshing}
          title="Перепроверить запущенные локальные модели (NightRig, LM Studio, Ollama)"
        >
          {refreshing ? "…" : "↻"}
        </button>
        <button type="button" className="primary" disabled={job.running || !selected} onClick={() => start(undefined, false)}>
          {job.running ? `Перевариваю… ${pct}%` : "Переварить новое"}
        </button>
        <button type="button" disabled={job.running || !selected} onClick={() => start(undefined, true)}>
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
      {!hasLocalOnline && (
        <p className="muted small" style={{ margin: 0 }}>
          Локальная LLM не обнаружена: проверьте NightRig (:8787), LM Studio (:1234) или Ollama (:11434) и нажмите ↻.
        </p>
      )}
      {!selected && rememberedKey && (
        <p className="muted small" style={{ margin: 0 }}>
          Последняя выбранная модель <code>{rememberedKey}</code> сейчас недоступна — выставлено «не выбрано».
        </p>
      )}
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

export function ProvidersPanel({ providers, onSaved }: { providers: AgentProvider[]; onSaved: () => void }) {
  const [savedChatKey, setSavedChatKey] = useState("");
  const [savedProcKey, setSavedProcKey] = useState("");
  const [chatKey, setChatKey] = useState("");
  const [procKey, setProcKey] = useState("");
  const [hiddenIds, setHiddenIds] = useState<string[]>([]);
  const [savingPrefs, setSavingPrefs] = useState(false);
  const [prefsSavedMsg, setPrefsSavedMsg] = useState<string | null>(null);
  const [prefsErr, setPrefsErr] = useState<string | null>(null);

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

  useEffect(() => {
    setCustoms(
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
  }, [providers]);

  useEffect(() => {
    api
      .agentModelPrefs(false)
      .then((p) => {
        const sChat = p.saved.chat.provider_id && p.saved.chat.model ? `${p.saved.chat.provider_id}::${p.saved.chat.model}` : "";
        const sProc =
          p.saved.processing.provider_id && p.saved.processing.model
            ? `${p.saved.processing.provider_id}::${p.saved.processing.model}`
            : "";
        setSavedChatKey(sChat);
        setSavedProcKey(sProc);
      })
      .catch(() => undefined);
    api
      .hiddenAgentProviders()
      .then((r) => setHiddenIds(r.hidden || []))
      .catch(() => undefined);
  }, [providers]);

  const choices = useMemo(() => {
    const out: {
      key: string;
      providerId: string;
      providerName: string;
      model: string;
      isLocal: boolean;
      online: boolean;
      tools: boolean;
      label: string;
    }[] = [];
    for (const p of providers) {
      const models = p.models.length ? p.models : p.default_model ? [p.default_model] : [];
      for (const m of models) {
        const tools = p.model_tools && m in p.model_tools ? p.model_tools[m] : p.supports_tools;
        out.push({
          key: `${p.id}::${m}`,
          providerId: p.id,
          providerName: p.name,
          model: m,
          isLocal: Boolean(p.is_local),
          online: Boolean(p.online),
          tools,
          label: `${p.online ? "● " : "○ "}${p.name} · ${m}${tools ? "" : " (авто-RAG)"}`,
        });
      }
    }
    return out;
  }, [providers]);

  const localChoices = useMemo(() => choices.filter((c) => c.isLocal), [choices]);
  const cloudChoices = useMemo(() => choices.filter((c) => !c.isLocal), [choices]);

  useEffect(() => {
    setChatKey(savedChatKey && choices.some((c) => c.key === savedChatKey) ? savedChatKey : "");
  }, [savedChatKey, choices]);

  useEffect(() => {
    setProcKey(savedProcKey && choices.some((c) => c.key === savedProcKey) ? savedProcKey : "");
  }, [savedProcKey, choices]);

  const selectedChat = choices.find((c) => c.key === chatKey) ?? null;
  const selectedProc = choices.find((c) => c.key === procKey) ?? null;
  const chatIsCloud = selectedChat ? !selectedChat.isLocal : false;
  const procIsCloud = selectedProc ? !selectedProc.isLocal : false;
  const anyCloudSelected = chatIsCloud || procIsCloud;

  const parseKey = (k: string) => {
    const idx = k.indexOf("::");
    if (idx < 0) return { provider_id: null, model: null };
    return { provider_id: k.slice(0, idx), model: k.slice(idx + 2) };
  };

  const savePrefs = async (nextChatKey = chatKey, nextProcKey = procKey) => {
    setSavingPrefs(true);
    setPrefsSavedMsg(null);
    setPrefsErr(null);
    try {
      const updated = await api.saveAgentModelPrefs({
        chat: nextChatKey ? parseKey(nextChatKey) : { provider_id: null, model: null },
        processing: nextProcKey ? parseKey(nextProcKey) : { provider_id: null, model: null },
      });
      setSavedChatKey(
        updated.saved.chat.provider_id && updated.saved.chat.model
          ? `${updated.saved.chat.provider_id}::${updated.saved.chat.model}`
          : "",
      );
      setSavedProcKey(
        updated.saved.processing.provider_id && updated.saved.processing.model
          ? `${updated.saved.processing.provider_id}::${updated.saved.processing.model}`
          : "",
      );
      setPrefsSavedMsg("Сохранено и применено");
      onSaved();
    } catch (e) {
      setPrefsErr((e as Error).message);
    } finally {
      setSavingPrefs(false);
    }
  };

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

  const removeProvider = async (id: string) => {
    setSaving(true);
    setPrefsErr(null);
    try {
      const res = await api.deleteAgentProvider(id);
      setHiddenIds(res.hidden || []);
      if (chatKey.startsWith(`${id}::`)) setChatKey("");
      if (procKey.startsWith(`${id}::`)) setProcKey("");
      setPrefsSavedMsg(res.mode === "hidden" ? "Провайдер скрыт" : "Провайдер удалён");
      onSaved();
    } catch (e) {
      setPrefsErr((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const restoreProvider = async (id: string) => {
    setSaving(true);
    setPrefsErr(null);
    try {
      const res = await api.restoreAgentProvider(id);
      setHiddenIds(res.hidden || []);
      setPrefsSavedMsg("Провайдер возвращён");
      onSaved();
    } catch (e) {
      setPrefsErr((e as Error).message);
    } finally {
      setSaving(false);
    }
  };

  const renderOptions = () => (
    <>
      <option value="">— не выбрано —</option>
      {localChoices.length > 0 && (
        <optgroup label="🏠 Локальные (приватно, данные не уходят наружу)">
          {localChoices.map((c) => (
            <option key={c.key} value={c.key}>
              {c.label}
            </option>
          ))}
        </optgroup>
      )}
      {cloudChoices.length > 0 && (
        <optgroup label="☁ Онлайн / облачные (внешний API — осторожно с приватностью)">
          {cloudChoices.map((c) => (
            <option key={c.key} value={c.key}>
              {c.label}
            </option>
          ))}
        </optgroup>
      )}
    </>
  );

  return (
    <div className="models-modal-body">
      {/* Блок 1: Выбор текущих моделей для чата и для обработки данных */}
      <div className="models-role-grid">
        <div className={`models-role-card ${selectedChat ? (chatIsCloud ? "models-role-cloud" : "models-role-local") : ""}`}>
          <div className="models-role-head">
            <strong>💬 Текущая модель для чата</strong>
            {selectedChat ? (
              <span className={`badge ${chatIsCloud ? "badge-cloud" : "badge-local"}`}>
                {chatIsCloud ? "☁ Онлайн API" : "🏠 Локально"}
              </span>
            ) : (
              <span className="badge">не выбрано</span>
            )}
          </div>
          <p className="muted small">
            Используется по умолчанию в чате с наставником, тренажёре к экзамену и проверке черновиков ДЗ.
          </p>
          <select
            className="models-select"
            value={chatKey}
            disabled={savingPrefs}
            onChange={(e) => {
              const next = e.target.value;
              setChatKey(next);
              void savePrefs(next, procKey);
            }}
          >
            {renderOptions()}
          </select>
          {!selectedChat && savedChatKey && (
            <p className="muted small" style={{ margin: 0 }}>
              Последняя сохранённая модель <code>{savedChatKey}</code> сейчас недоступна.
            </p>
          )}
        </div>

        <div className={`models-role-card ${selectedProc ? (procIsCloud ? "models-role-cloud" : "models-role-local") : ""}`}>
          <div className="models-role-head">
            <strong>⚙ Текущая модель для обработки данных</strong>
            {selectedProc ? (
              <span className={`badge ${procIsCloud ? "badge-cloud" : "badge-local"}`}>
                {procIsCloud ? "☁ Онлайн API" : "🏠 Локально"}
              </span>
            ) : (
              <span className="badge">не выбрано</span>
            )}
          </div>
          <p className="muted small">
            Разбирает новые посты из чатов/eLearn, ищет задания в расшифровках пар и строит краткие конспекты.
          </p>
          <select
            className="models-select"
            value={procKey}
            disabled={savingPrefs}
            onChange={(e) => {
              const next = e.target.value;
              setProcKey(next);
              void savePrefs(chatKey, next);
            }}
          >
            {renderOptions()}
          </select>
          {!selectedProc && savedProcKey && (
            <p className="muted small" style={{ margin: 0 }}>
              Последняя сохранённая модель <code>{savedProcKey}</code> сейчас недоступна.
            </p>
          )}
        </div>
      </div>

      {/* Дисклеймер о рисках приватности при выборе онлайн-модели */}
      {anyCloudSelected ? (
        <div className="models-privacy-warn" role="alert">
          <div className="models-privacy-title">⚠ Осторожно: выбрана внешняя онлайн-модель (облачный API)</div>
          <p>
            При использовании облачной модели тексты учебных чатов, расшифровки лекций преподавателей, файлы курсов и ваши
            черновики отправляются на сторонние серверы и расходуют баланс внешнего API.
            {localChoices.length > 0
              ? " Для полной приватности переключитесь на локальную модель в списке выше."
              : " Чтобы данные не покидали компьютер, запустите локальную модель и обновите список."}
          </p>
        </div>
      ) : selectedChat || selectedProc ? (
        <div className="models-privacy-safe">
          <strong>🏠 Полностью локальный режим:</strong> выбранные модели работают на вашем компьютере — учебные материалы
          и переписки не передаются на сторонние серверы.
        </div>
      ) : (
        <p className="muted small" style={{ margin: 0 }}>
          Модели не выбраны — выберите локальный или облачный вариант выше (применится сразу).
        </p>
      )}

      <div className="models-save-bar">
        <button type="button" onClick={onSaved}>
          ↻ Обновить список моделей
        </button>
        {savingPrefs && <span className="muted small">Сохраняю…</span>}
        {!savingPrefs && prefsSavedMsg && <span className="st-ok small">✓ {prefsSavedMsg}</span>}
        {prefsErr && <span className="error small">{prefsErr}</span>}
      </div>

      {/* Блок 2: Карточки подключённых провайдеров */}
      <div className="models-section-head">
        <h4>Подключённые провайдеры ({providers.length})</h4>
        <span className="muted small">Клик по модели сразу назначает её без подтверждения</span>
      </div>
      <div className="provider-cards">
        {providers.map((p) => (
          <div key={p.id} className="provider-card">
            <div className="provider-card-head">
              <div className="provider-card-title">
                <strong>{p.name}</strong>
                <span className={`badge ${p.is_local ? "badge-local" : "badge-cloud"}`}>
                  {p.is_local ? "🏠 локальный" : "☁ онлайн"}
                </span>
                <span className={`small ${p.online ? "st-ok" : "muted"}`}>
                  {p.online ? "● онлайн" : `○ офлайн${p.error ? ` (${p.error})` : ""}`}
                </span>
              </div>
              <button
                type="button"
                className="link small error"
                disabled={saving}
                title={p.builtin ? "Скрыть встроенный провайдер (можно вернуть ниже)" : "Удалить провайдер"}
                onClick={() => void removeProvider(p.id)}
              >
                удалить
              </button>
            </div>
            <div className="muted small provider-url">{p.base_url}</div>
            {p.models.length > 0 ? (
              <div className="provider-models-chips">
                {p.models.map((m) => {
                  const key = `${p.id}::${m}`;
                  const isChat = key === chatKey;
                  const isProc = key === procKey;
                  return (
                    <div key={m} className={`provider-model-chip ${isChat || isProc ? "active" : ""}`}>
                      <span>{m}</span>
                      <button
                        type="button"
                        className={`chip-assign ${isChat ? "on" : ""}`}
                        title="Назначить моделью для чата"
                        disabled={savingPrefs}
                        onClick={() => {
                          setChatKey(key);
                          void savePrefs(key, procKey);
                        }}
                      >
                        Чат
                      </button>
                      <button
                        type="button"
                        className={`chip-assign ${isProc ? "on" : ""}`}
                        title="Назначить моделью для обработки данных"
                        disabled={savingPrefs}
                        onClick={() => {
                          setProcKey(key);
                          void savePrefs(chatKey, key);
                        }}
                      >
                        Обработка
                      </button>
                    </div>
                  );
                })}
              </div>
            ) : (
              <div className="muted small">Моделей не обнаружено — запустите сервер или загрузите модель.</div>
            )}
          </div>
        ))}
      </div>

      {hiddenIds.length > 0 && (
        <details className="provider-add-details">
          <summary>Скрытые встроенные провайдеры ({hiddenIds.length})</summary>
          <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: 8 }}>
            {hiddenIds.map((hid) => (
              <div key={hid} style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                <code className="small">{hid}</code>
                <button type="button" className="link small" disabled={saving} onClick={() => void restoreProvider(hid)}>
                  Вернуть
                </button>
              </div>
            ))}
          </div>
        </details>
      )}

      {/* Блок 3: Добавление своего OpenAI-совместимого провайдера (свёрнуто по умолчанию) */}
      <details className="provider-add-details">
        <summary>＋ Добавить OpenAI-совместимый провайдер (vLLM / OpenRouter / llama.cpp / другой локальный)</summary>
        <div className="provider-add-grid">
          <label>
            <span>ID (латиница)</span>
            <input placeholder="openrouter" value={newId} onChange={(e) => setNewId(e.target.value)} />
          </label>
          <label>
            <span>Название</span>
            <input placeholder="OpenRouter" value={newName} onChange={(e) => setNewName(e.target.value)} />
          </label>
          <label>
            <span>Base URL</span>
            <input placeholder="http://127.0.0.1:8080/v1" value={newUrl} onChange={(e) => setNewUrl(e.target.value)} />
          </label>
          <label>
            <span>Модель по умолчанию (если нет /models)</span>
            <input placeholder="qwen3-8b" value={newModel} onChange={(e) => setNewModel(e.target.value)} />
          </label>
          <label>
            <span>API Key (необязательно для локалки)</span>
            <input type="password" value={newKey} onChange={(e) => setNewKey(e.target.value)} />
          </label>
          <div className="provider-add-btn-wrap">
            <button type="button" className="primary" disabled={saving || !newId.trim() || !newUrl.trim()} onClick={addCustom}>
              {saving ? "Добавляю…" : "Добавить провайдер"}
            </button>
          </div>
        </div>
      </details>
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
