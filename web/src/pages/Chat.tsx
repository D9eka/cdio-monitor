import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import {
  api,
  streamChatMessage,
  type AgentProvider,
  type AgentSkill,
  type ChatArtifactRef,
  type ChatMessage,
  type ChatThread,
  type ChatToolCall,
  type ContextPickerData,
  type CourseSummary,
  type PinnedContext,
} from "../api";
import { AgentModal, type ModalKind } from "../chat/AgentModals";
import { ChatCanvas, type CanvasTarget } from "../chat/ChatCanvas";
import { MarkdownView } from "../chat/markdown";
import { dateTime } from "../format";

const CITE_ICON: Record<string, string> = {
  transcript: "🎙",
  slide: "🎬",
  document: "📄",
  item: "💬",
  task: "☑",
  course: "📚",
};

export default function ChatPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [threads, setThreads] = useState<ChatThread[]>([]);
  const [activeId, setActiveId] = useState<number | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [courses, setCourses] = useState<CourseSummary[]>([]);
  const [providers, setProviders] = useState<AgentProvider[]>([]);
  const [defaultChatModelKey, setDefaultChatModelKey] = useState<string>("");
  const [skills, setSkills] = useState<AgentSkill[]>([]);

  // Настройки текущего/нового чата
  const [courseId, setCourseId] = useState<number | null>(null);
  const [modelKey, setModelKey] = useState<string>(""); // "providerId::model"
  const [skillName, setSkillName] = useState<string | null>(null);
  const [pinned, setPinned] = useState<PinnedContext[]>([]);

  // Ввод и стриминг
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [liveText, setLiveText] = useState("");
  const [liveThinking, setLiveThinking] = useState("");
  const [liveTools, setLiveTools] = useState<{ name: string; label: string; done?: boolean; ok?: boolean }[]>([]);
  const [liveArtifacts, setLiveArtifacts] = useState<ChatArtifactRef[]>([]);
  const [chatError, setChatError] = useState<string | null>(null);

  // Панели UI
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [threadFilter, setThreadFilter] = useState("");
  const [canvasOpen, setCanvasOpen] = useState(false);
  const [canvasTarget, setCanvasTarget] = useState<CanvasTarget>(null);
  const [canvasRefresh, setCanvasRefresh] = useState(0);
  const [modal, setModal] = useState<ModalKind>(null);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [pickerData, setPickerData] = useState<ContextPickerData | null>(null);
  const [wikiStats, setWikiStats] = useState<{ lectures_done: number; lectures_total: number } | null>(null);

  const abortRef = useRef<AbortController | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const [stickToBottom, setStickToBottom] = useState(true);
  const [contextCompacted, setContextCompacted] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const initHandledRef = useRef(false);

  const modelChoices = useMemo(() => {
    const out: {
      key: string;
      label: string;
      providerId: string;
      model: string;
      online: boolean;
      isLocal: boolean;
      tools: boolean;
    }[] = [];
    for (const p of providers) {
      for (const m of p.models) {
        const tools = p.model_tools && m in p.model_tools ? p.model_tools[m] : p.supports_tools;
        out.push({
          key: `${p.id}::${m}`,
          label: `${p.name} · ${m}${tools ? "" : " (авто-RAG)"}`,
          providerId: p.id,
          model: m,
          online: Boolean(p.online),
          isLocal: Boolean(p.is_local),
          tools,
        });
      }
    }
    return out;
  }, [providers]);

  const localModelChoices = useMemo(() => modelChoices.filter((c) => c.isLocal), [modelChoices]);
  const cloudModelChoices = useMemo(() => modelChoices.filter((c) => !c.isLocal), [modelChoices]);
  const activeModelChoice = useMemo(() => modelChoices.find((c) => c.key === modelKey) ?? null, [modelChoices, modelKey]);

  const refreshProviders = () => {
    api.agentProviders(true).then(setProviders).catch(() => undefined);
  };

  const refreshMeta = () => {
    api.courses().then(setCourses).catch(() => undefined);
    refreshProviders();
    api
      .agentModelPrefs(false)
      .then((prefs) => {
        if (prefs.chat.provider_id && prefs.chat.model) {
          const k = `${prefs.chat.provider_id}::${prefs.chat.model}`;
          setDefaultChatModelKey(k);
          if (!activeId) setModelKey(k);
        }
      })
      .catch(() => undefined);
    api.agentSkills(false).then(setSkills).catch(() => undefined);
    api.agentDigest().then((d) => setWikiStats({ lectures_done: d.lectures_done, lectures_total: d.lectures_total })).catch(() => undefined);
  };

  const refreshThreads = () => api.chatThreads().then(setThreads).catch(() => undefined);

  useEffect(() => {
    refreshMeta();
    refreshThreads();
    const onFocus = () => refreshProviders();
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, []);

  useEffect(() => {
    if (modal === "wiki" || modal === "providers") {
      refreshProviders();
    }
  }, [modal]);

  // Выбор последней запомненной модели (localStorage / model_prefs.chat). Если пропала — «не выбрано» (без авто-отката на DeepSeek)
  useEffect(() => {
    if (!modelChoices.length) return;
    let last = "";
    try {
      last = localStorage.getItem("monitor.chat_last_model") || "";
    } catch {
      last = "";
    }
    const candidate = last || defaultChatModelKey;
    if (!modelKey) {
      if (candidate && modelChoices.some((m) => m.key === candidate)) {
        setModelKey(candidate);
      }
    } else if (!modelChoices.some((m) => m.key === modelKey)) {
      setModelKey("");
    }
  }, [modelChoices, modelKey, defaultChatModelKey]);

  // Загрузка сообщений при смене треда
  useEffect(() => {
    if (!activeId) {
      setMessages([]);
      return;
    }
    api
      .chatThread(activeId)
      .then((detail) => {
        setMessages(detail.messages);
        setCourseId(detail.course_id);
        setSkillName(detail.skill_name);
        setPinned(detail.pinned_context || []);
        if (detail.provider_id && detail.model) {
          setModelKey(`${detail.provider_id}::${detail.model}`);
        }
      })
      .catch(() => undefined);
  }, [activeId]);

  // Умная автопромотка: следует вниз, только если пользователь сам не прокрутил вверх
  useEffect(() => {
    if (!stickToBottom) return;
    bottomRef.current?.scrollIntoView({ behavior: "auto", block: "end" });
  }, [messages.length, liveText, liveTools.length, stickToBottom]);

  const handleChatScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
    setStickToBottom(distance <= 80);
  };

  const scrollToBottom = () => {
    setStickToBottom(true);
    bottomRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  };

  // Обработка переходов с других страниц (/chat?course=1&recording=42&document=10&task=5&q=...&skill=...)
  useEffect(() => {
    if (initHandledRef.current) return;
    const cParam = searchParams.get("course");
    const recParam = searchParams.get("recording");
    const docParam = searchParams.get("document");
    const taskParam = searchParams.get("task");
    const titleParam = searchParams.get("title") || "";
    const qParam = searchParams.get("q");
    const skParam = searchParams.get("skill");
    if (!cParam && !recParam && !docParam && !taskParam && !qParam && !skParam) return;
    initHandledRef.current = true;

    const newPins: PinnedContext[] = [];
    if (recParam) newPins.push({ kind: "recording", id: Number(recParam), title: titleParam || `Запись #${recParam}` });
    if (docParam) newPins.push({ kind: "document", id: Number(docParam), title: titleParam || `Документ #${docParam}` });
    if (taskParam) newPins.push({ kind: "task", id: Number(taskParam), title: titleParam || `Задача #${taskParam}` });

    setActiveId(null);
    setMessages([]);
    if (cParam) setCourseId(Number(cParam));
    if (skParam) setSkillName(skParam);
    if (newPins.length) setPinned(newPins);
    if (qParam) setInput(qParam);
    setSearchParams({}, { replace: true });
  }, [searchParams, setSearchParams]);

  const parsedModel = () => {
    const found = modelChoices.find((x) => x.key === modelKey);
    return { provider_id: found?.providerId ?? null, model: found?.model ?? null };
  };

  const startNewChat = (preset?: { skill?: string | null; prompt?: string }) => {
    if (streaming) abortRef.current?.abort();
    setActiveId(null);
    setMessages([]);
    setChatError(null);
    setPinned([]);
    if (preset && "skill" in preset) setSkillName(preset.skill ?? null);
    else setSkillName(null);
    if (preset?.prompt) setInput(preset.prompt);
  };

  const handleSend = async (overrideText?: string, overrideSkill?: string | null) => {
    const text = (overrideText ?? input).trim();
    if (!text || streaming) return;
    setChatError(null);
    if (overrideText === undefined) setInput("");

    const effSkill = overrideSkill !== undefined ? overrideSkill : skillName;
    if (overrideSkill !== undefined) setSkillName(overrideSkill);

    const { provider_id, model } = parsedModel();
    let tid = activeId;
    if (!tid) {
      try {
        const created = await api.createChatThread({
          course_id: courseId,
          provider_id,
          model,
          skill_name: effSkill,
          pinned_context: pinned,
        });
        tid = created.id;
        setActiveId(created.id);
        setThreads((prev) => [created, ...prev]);
      } catch (err) {
        setChatError((err as Error).message);
        return;
      }
    }

    const optimisticUser: ChatMessage = {
      id: -Date.now(),
      role: "user",
      content: text,
      thinking: null,
      citations: [],
      tool_calls: [],
      artifacts: [],
      model: null,
      usage: { prompt_tokens: 0, cached_tokens: 0, completion_tokens: 0 },
      created_at: new Date().toISOString(),
    };
    setMessages((prev) => [...prev, optimisticUser]);
    setStreaming(true);
    setLiveText("");
    setLiveThinking("");
    setLiveTools([]);
    setLiveArtifacts([]);

    const ctrl = new AbortController();
    abortRef.current = ctrl;

    try {
      await streamChatMessage(
        tid,
        { content: text, provider_id, model, skill_name: effSkill, course_id: courseId, set_course: true },
        {
          onDelta: (d) => setLiveText((prev) => prev + d),
          onThinking: (d) => setLiveThinking((prev) => prev + d),
          onToolStart: (ev) => setLiveTools((prev) => [...prev, { name: ev.name, label: ev.label, done: false }]),
          onToolEnd: (ev: ChatToolCall) =>
            setLiveTools((prev) => {
              const copy = [...prev];
              for (let i = copy.length - 1; i >= 0; i--) {
                if (copy[i].name === ev.name && !copy[i].done) {
                  copy[i] = { ...copy[i], done: true, ok: ev.ok };
                  break;
                }
              }
              return copy;
            }),
          onArtifact: (art) => {
            setLiveArtifacts((prev) => [...prev, art]);
            setCanvasRefresh((k) => k + 1);
            if (art.scope === "workspace") {
              setCanvasTarget({ scope: art.scope, path: art.path });
              setCanvasOpen(true);
            }
          },
          onDone: (ev) => {
            setMessages((prev) => [...prev, ev.message]);
            setLiveText("");
            setLiveThinking("");
            setLiveTools([]);
            setLiveArtifacts([]);
            setContextCompacted(Boolean(ev.context_compacted));
            setThreads((prev) =>
              prev.map((t) =>
                t.id === tid
                  ? { ...t, title: ev.thread_title, tag: ev.thread_tag ?? t.tag, updated_at: new Date().toISOString() }
                  : t,
              ),
            );
          },
          onError: (detail) => setChatError(detail),
        },
        ctrl.signal,
      );
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        setChatError((err as Error).message);
      }
    } finally {
      setStreaming(false);
      abortRef.current = null;
      refreshThreads();
    }
  };

  const openContextPicker = () => {
    setPickerOpen((o) => !o);
    if (!pickerOpen) {
      api.agentContextPicker(courseId).then(setPickerData).catch(() => undefined);
    }
  };

  const attachPin = async (pin: PinnedContext) => {
    const next = pinned.some((p) => p.kind === pin.kind && p.id === pin.id) ? pinned : [...pinned, pin];
    setPinned(next);
    setPickerOpen(false);
    if (activeId) {
      await api.patchChatThread(activeId, { pinned_context: next }).catch(() => undefined);
    }
  };

  const removePin = async (pin: PinnedContext) => {
    const next = pinned.filter((p) => !(p.kind === pin.kind && p.id === pin.id));
    setPinned(next);
    if (activeId) {
      await api.patchChatThread(activeId, { pinned_context: next }).catch(() => undefined);
    }
  };

  const handleUploadFile = async (file: File) => {
    let tid = activeId;
    if (!tid) {
      const { provider_id, model } = parsedModel();
      const created = await api.createChatThread({ course_id: courseId, provider_id, model, skill_name: skillName, pinned_context: pinned });
      tid = created.id;
      setActiveId(created.id);
      setThreads((prev) => [created, ...prev]);
    }
    const res = await api.uploadChatFile(tid, file);
    setPinned(res.pinned_context);
    setCanvasRefresh((k) => k + 1);
    setCanvasTarget({ scope: "workspace", path: res.file.path });
    setCanvasOpen(true);
  };

  const openCanvasFile = (scope: string, path: string) => {
    setCanvasTarget({ scope, path });
    setCanvasOpen(true);
  };

  const activeSkillObj = skills.find((s) => s.name === skillName) ?? null;
  const visibleThreads = threads.filter((t) => {
    const q = threadFilter.trim().toLowerCase();
    if (!q) return true;
    return t.title.toLowerCase().includes(q) || (t.tag ?? "").toLowerCase().includes(q);
  });
  const activeCourses = courses.filter((c) => c.status !== "ignore");

  return (
    <div className="chat-shell">
      {/* Левая панель (сайдбар в духе Gemini) */}
      <aside className={`chat-sidebar ${sidebarOpen ? "" : "collapsed"}`}>
        <div className="chat-sidebar-top">
          <button type="button" className="chat-new-btn" onClick={() => startNewChat()}>
            <span>＋</span> Новый чат
          </button>
          <input
            type="search"
            className="chat-search-input"
            placeholder="Поиск по чатам"
            value={threadFilter}
            onChange={(e) => setThreadFilter(e.target.value)}
          />
        </div>

        <div className="chat-thread-list">
          {visibleThreads.length === 0 ? (
            <p className="muted small" style={{ padding: "8px 12px" }}>
              История чатов пока пуста
            </p>
          ) : (
            visibleThreads.map((t) => (
              <div
                key={t.id}
                className={`chat-thread-item ${t.id === activeId ? "active" : ""}`}
                onClick={() => setActiveId(t.id)}
              >
                <div className="chat-thread-title" title={t.title}>
                  {t.title}
                </div>
                <div className="chat-thread-meta">
                  {t.tag && <span className="chat-thread-tag">{t.tag}</span>}
                  {t.course && <span className="tag">{t.course.short}</span>}
                  <span className="muted small">{dateTime(t.updated_at)}</span>
                </div>
                <button
                  type="button"
                  className="chat-thread-del"
                  title="Удалить чат"
                  onClick={async (e) => {
                    e.stopPropagation();
                    if (!confirm(`Удалить чат «${t.title}»?`)) return;
                    await api.deleteChatThread(t.id);
                    setThreads((prev) => prev.filter((x) => x.id !== t.id));
                    if (activeId === t.id) startNewChat();
                  }}
                >
                  ✕
                </button>
              </div>
            ))
          )}
        </div>

        <div className="chat-sidebar-foot">
          <button type="button" className="chat-nav-btn" onClick={() => setModal("wiki")}>
            <span>📚</span>
            <span>База знаний (Wiki)</span>
            {wikiStats && (
              <span className="badge">
                {wikiStats.lectures_done}/{wikiStats.lectures_total}
              </span>
            )}
          </button>
          <button
            type="button"
            className="chat-nav-btn"
            onClick={() => {
              setCanvasOpen(true);
            }}
          >
            <span>📁</span>
            <span>Файлы агента (Canvas)</span>
          </button>
          <button type="button" className="chat-nav-btn" onClick={() => setModal("skills")}>
            <span>⚡</span>
            <span>Навыки ({skills.length})</span>
          </button>
          <button type="button" className="chat-nav-btn" onClick={() => setModal("providers")}>
            <span>🤖</span>
            <span>Модели (облако + локалка)</span>
          </button>
          <button type="button" className="chat-nav-btn" onClick={() => setModal("mcp")}>
            <span>🔌</span>
            <span>MCP-серверы</span>
          </button>
        </div>
      </aside>

      {/* Центральная область чата */}
      <section className="chat-main">
        <div className="chat-topbar">
          <div className="chat-topbar-left">
            <button
              type="button"
              className="chat-icon-btn"
              title="Показать/скрыть меню чатов"
              onClick={() => setSidebarOpen((o) => !o)}
            >
              ☰
            </button>
            <select
              className="chat-pill-select"
              value={modelKey}
              onChange={(e) => {
                const val = e.target.value;
                setModelKey(val);
                try {
                  if (val) localStorage.setItem("monitor.chat_last_model", val);
                  else localStorage.removeItem("monitor.chat_last_model");
                } catch {
                  // ignore storage errors
                }
                const found = modelChoices.find((x) => x.key === val);
                if (activeId && found) {
                  api.patchChatThread(activeId, { provider_id: found.providerId, model: found.model }).catch(() => undefined);
                }
              }}
              title="Выбор облачной или локальной модели"
            >
              <option value="">— не выбрано —</option>
              {localModelChoices.length > 0 && (
                <optgroup label="🏠 Локальные (приватно)">
                  {localModelChoices.map((c) => (
                    <option key={c.key} value={c.key}>
                      {c.online ? "● " : "○ "}
                      {c.label}
                    </option>
                  ))}
                </optgroup>
              )}
              {cloudModelChoices.length > 0 && (
                <optgroup label="☁ Онлайн (внешний API)">
                  {cloudModelChoices.map((c) => (
                    <option key={c.key} value={c.key}>
                      {c.online ? "● " : "○ "}
                      {c.label}
                    </option>
                  ))}
                </optgroup>
              )}
            </select>
            {activeModelChoice && !activeModelChoice.isLocal && (
              <button
                type="button"
                className="chat-online-warn-pill"
                onClick={() => setModal("providers")}
                title="Внешний облачный API: данные диалога и фрагменты лекций уходят на сторонний сервер. Нажмите, чтобы переключить на локальную модель."
              >
                ⚠ Онлайн API · данные уходят в облако
              </button>
            )}
            {activeModelChoice && activeModelChoice.isLocal && (
              <button
                type="button"
                className="chat-local-pill"
                onClick={() => setModal("providers")}
                title="Локальная модель: данные не покидают ваш компьютер"
              >
                🏠 Локально
              </button>
            )}
            <select
              className="chat-pill-select"
              value={courseId ?? ""}
              onChange={(e) => {
                const next = e.target.value ? Number(e.target.value) : null;
                setCourseId(next);
                if (activeId) {
                  api.patchChatThread(activeId, next ? { course_id: next } : { clear_course: true }).catch(() => undefined);
                }
              }}
              title="Контекст курса"
            >
              <option value="">Все курсы</option>
              {activeCourses.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.short} — {c.name}
                </option>
              ))}
            </select>
            {activeSkillObj && (
              <span className="chat-skill-pill">
                {activeSkillObj.icon} {activeSkillObj.title}
                <button
                  type="button"
                  onClick={() => {
                    setSkillName(null);
                    if (activeId) api.patchChatThread(activeId, { clear_skill: true }).catch(() => undefined);
                  }}
                >
                  ✕
                </button>
              </span>
            )}
          </div>
          <div className="chat-topbar-right">
            <button type="button" className={`chat-pill-btn ${canvasOpen ? "active" : ""}`} onClick={() => setCanvasOpen((o) => !o)}>
              Canvas
            </button>
          </div>
        </div>

        {/* Лента сообщений или экран приветствия Gemini */}
        <div className="chat-scroll">
          {messages.length === 0 && !streaming ? (
            <div className="chat-welcome">
              <div className="chat-welcome-head">
                <h1>Чем займёмся сегодня?</h1>
                <p className="muted">
                  Учебный наставник читает ваши лекции, PDF, чаты, задачи и расписание, строит схемы и помогает разобраться в материале.
                </p>
                <p className="mentor-inline-note" role="note">
                  <strong>Режим наставника:</strong> ИИ не пишет эссе, отчёты, код ДЗ и готовые ответы на билеты за студента и не
                  выставляет оценки — только первоисточники с таймкодами <code>[S1..Sn]</code>, наводящие вопросы и проверка вашего
                  собственного черновика.
                </p>

                {wikiStats && wikiStats.lectures_done === 0 && wikiStats.lectures_total > 0 && (
                  <div className="chat-wiki-banner">
                    <span>
                      📚 В базе {wikiStats.lectures_total} расшифровок лекций ещё не «переварены» в Wiki — после переваривания агент отвечает в разы точнее.
                    </span>
                    <button type="button" className="primary" onClick={() => setModal("wiki")}>
                      Переварить базу знаний
                    </button>
                  </div>
                )}
              </div>

              <div className="chat-scenario-grid">
                {skills.map((s) => (
                  <button
                    key={s.name}
                    type="button"
                    className={`chat-scenario-card tone-${s.color}`}
                    onClick={() => {
                      setSkillName(s.name);
                      if (s.prompts[0]) setInput(s.prompts[0]);
                    }}
                  >
                    <div className="chat-scenario-icon">{s.icon}</div>
                    <div className="chat-scenario-title">{s.title}</div>
                    <div className="chat-scenario-desc">{s.description}</div>
                  </button>
                ))}
              </div>
            </div>
          ) : (
            <div className="chat-messages" ref={scrollRef} onScroll={handleChatScroll}>
              {messages.map((m, idx) => (
                <div key={m.id || idx} className={`chat-msg chat-msg-${m.role}`}>
                  <div className="chat-msg-avatar">{m.role === "user" ? "Я" : "✦"}</div>
                  <div className="chat-msg-body">
                    {m.thinking && (
                      <details className="chat-thinking">
                        <summary>Ход рассуждений</summary>
                        <pre>{m.thinking}</pre>
                      </details>
                    )}
                    {m.tool_calls && m.tool_calls.length > 0 && (
                      <details className="chat-steps">
                        <summary>Шаги агента ({m.tool_calls.length})</summary>
                        <ul>
                          {m.tool_calls.map((tc, i) => (
                            <li key={i}>
                              <span>{tc.ok ? "✓" : "✕"}</span> {tc.label}{" "}
                              <span className="muted small">({tc.took_ms} мс)</span>
                            </li>
                          ))}
                        </ul>
                      </details>
                    )}
                    {m.role === "user" ? (
                      <div className="chat-user-bubble">{m.content}</div>
                    ) : (
                      <MarkdownView
                        text={m.content}
                        citations={m.citations}
                        streaming={false}
                        onChoiceSelect={idx === messages.length - 1 && !streaming ? (ans) => handleSend(ans) : undefined}
                      />
                    )}
                    {m.artifacts && m.artifacts.length > 0 && (
                      <div className="chat-artifact-chips">
                        {m.artifacts.map((a, i) => (
                          <button
                            key={i}
                            type="button"
                            className="chat-artifact-chip"
                            onClick={() => openCanvasFile(a.scope, a.path)}
                          >
                            ✨ Открыть в Canvas: <code>{a.path}</code>
                          </button>
                        ))}
                      </div>
                    )}
                    {m.citations && m.citations.length > 0 && (
                      <div className="chat-sources-bar">
                        {m.citations.map((c) => (
                          <Link key={c.key} to={c.href} className="chat-source-chip" title={c.snippet || c.title}>
                            <span className="chat-source-key">{c.key}</span>
                            <span>{CITE_ICON[c.kind] ?? "📎"}</span>
                            <span className="chat-source-title">{c.title}</span>
                            {c.where && <span className="muted">{c.where}</span>}
                          </Link>
                        ))}
                      </div>
                    )}
                    {m.role === "assistant" && m.model && (
                      <div className="chat-msg-foot muted small">
                        {m.model}
                        {m.usage.prompt_tokens > 0 && ` · ${m.usage.prompt_tokens + m.usage.completion_tokens} ток.`}
                      </div>
                    )}
                  </div>
                </div>
              ))}

              {streaming && (
                <div className="chat-msg chat-msg-assistant">
                  <div className="chat-msg-avatar chat-avatar-pulse">✦</div>
                  <div className="chat-msg-body">
                    {liveThinking && (
                      <details className="chat-thinking" open>
                        <summary>Думаю…</summary>
                        <pre>{liveThinking}</pre>
                      </details>
                    )}
                    {liveTools.length > 0 && (
                      <div className="chat-live-tools">
                        {liveTools.map((tc, i) => (
                          <div key={i} className="chat-live-tool">
                            <span>{tc.done ? (tc.ok ? "✓" : "✕") : "⏳"}</span>
                            <span>{tc.label}</span>
                          </div>
                        ))}
                      </div>
                    )}
                    {liveText ? (
                      <MarkdownView text={liveText} streaming />
                    ) : (
                      <span className="muted small">Генерирую ответ…</span>
                    )}
                    {liveArtifacts.length > 0 && (
                      <div className="chat-artifact-chips">
                        {liveArtifacts.map((a, i) => (
                          <button key={i} type="button" className="chat-artifact-chip" onClick={() => openCanvasFile(a.scope, a.path)}>
                            ✨ Файл обновлён: <code>{a.path}</code>
                          </button>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              )}
              {chatError && <div className="chat-error-banner">{chatError}</div>}
              {contextCompacted && (
                <div className="muted small" style={{ textAlign: "center", padding: "4px 0" }}>
                  Контекст диалога автоматически сжат, чтобы уместиться в окно модели
                </div>
              )}
              <div ref={bottomRef} />
            </div>
          )}
        </div>

        {!stickToBottom && messages.length > 0 && (
          <button
            type="button"
            className="chat-scroll-bottom-btn"
            onClick={scrollToBottom}
            title="Прокрутить вниз и включить автопромотку"
          >
            ↓ Вниз
          </button>
        )}

        {/* Нижнее поле ввода в духе Gemini */}
        <div className="chat-composer-wrap">
          {pinned.length > 0 && (
            <div className="chat-pins">
              {pinned.map((p, i) => (
                <span key={i} className="chat-pin-chip">
                  {p.kind === "recording" ? "🎙" : p.kind === "document" ? "📄" : p.kind === "task" ? "☑" : "📎"} {p.title}
                  <button type="button" onClick={() => removePin(p)}>
                    ✕
                  </button>
                </span>
              ))}
            </div>
          )}

          {pickerOpen && pickerData && (
            <div className="chat-picker-popover">
              <div className="chat-picker-head">
                <strong>Прикрепить к диалогу</strong>
                <div className="inline-form">
                  <button type="button" className="small" onClick={() => fileInputRef.current?.click()}>
                    ⬆ Загрузить свой файл (PDF / DOCX / TXT)
                  </button>
                  <button type="button" className="link small" onClick={() => setPickerOpen(false)}>
                    ✕
                  </button>
                </div>
              </div>
              <div className="chat-picker-cols">
                <div>
                  <div className="muted small">Записи пар</div>
                  {pickerData.recordings.slice(0, 12).map((r) => (
                    <button
                      key={r.id}
                      type="button"
                      className="chat-picker-item"
                      onClick={() => attachPin({ kind: "recording", id: r.id, title: r.title })}
                    >
                      🎙 {r.title}
                    </button>
                  ))}
                </div>
                <div>
                  <div className="muted small">Документы и задачи</div>
                  {pickerData.documents.slice(0, 8).map((d) => (
                    <button
                      key={`d-${d.id}`}
                      type="button"
                      className="chat-picker-item"
                      onClick={() => attachPin({ kind: "document", id: d.id, title: d.title })}
                    >
                      📄 {d.title}
                    </button>
                  ))}
                  {pickerData.tasks.slice(0, 6).map((t) => (
                    <button
                      key={`t-${t.id}`}
                      type="button"
                      className="chat-picker-item"
                      onClick={() => attachPin({ kind: "task", id: t.id, title: t.title })}
                    >
                      ☑ {t.title}
                    </button>
                  ))}
                </div>
              </div>
            </div>
          )}

          <div className="chat-composer">
            <input
              ref={fileInputRef}
              type="file"
              hidden
              onChange={(e) => {
                const f = e.target.files?.[0];
                e.target.value = "";
                if (f) handleUploadFile(f);
              }}
            />
            <textarea
              rows={1}
              placeholder="Спроси про пару, билеты, дедлайны, термин или попроси провести тест…"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  handleSend();
                }
              }}
            />
            <div className="chat-composer-bar">
              <div className="inline-form">
                <button type="button" className="chat-tool-btn" onClick={openContextPicker} title="Прикрепить лекцию, файл или загрузить черновик">
                  ＋ Контекст
                </button>
                <select
                  className="chat-tool-select"
                  value={skillName ?? ""}
                  onChange={(e) => {
                    const next = e.target.value || null;
                    setSkillName(next);
                    if (activeId) {
                      api.patchChatThread(activeId, next ? { skill_name: next } : { clear_skill: true }).catch(() => undefined);
                    }
                  }}
                >
                  <option value="">Навык: авто</option>
                  {skills.map((s) => (
                    <option key={s.name} value={s.name}>
                      {s.icon} {s.title}
                    </option>
                  ))}
                </select>
              </div>
              {streaming ? (
                <button type="button" className="chat-stop-btn" onClick={() => abortRef.current?.abort()}>
                  ■ Стоп
                </button>
              ) : (
                <button type="button" className="chat-send-btn" disabled={!input.trim()} onClick={() => handleSend()}>
                  Отправить ↑
                </button>
              )}
            </div>
          </div>
        </div>
      </section>

      {/* Правая панель Canvas */}
      <ChatCanvas
        open={canvasOpen}
        target={canvasTarget}
        refreshKey={canvasRefresh}
        onSelect={setCanvasTarget}
        onClose={() => setCanvasOpen(false)}
      />

      {/* Модалки настроек: Wiki, Провайдеры, Навыки, MCP */}
      <AgentModal
        kind={modal}
        providers={providers}
        onClose={() => setModal(null)}
        onRefreshAll={refreshMeta}
        onRefreshProviders={refreshProviders}
        onOpenFile={openCanvasFile}
      />
    </div>
  );
}
