import { useEffect, useState } from "react";
import { agentFileDownloadUrl, api, type AgentFile } from "../api";
import { MarkdownView } from "./markdown";

export type CanvasTarget = { scope: string; path: string } | null;

export function ChatCanvas({
  open,
  target,
  refreshKey,
  onSelect,
  onClose,
}: {
  open: boolean;
  target: CanvasTarget;
  refreshKey: number;
  onSelect: (t: CanvasTarget) => void;
  onClose: () => void;
}) {
  const [scope, setScope] = useState<"workspace" | "knowledge" | "memory">(
    (target?.scope as "workspace" | "knowledge" | "memory") || "workspace",
  );
  const [files, setFiles] = useState<Record<string, AgentFile[]>>({ workspace: [], knowledge: [], memory: [] });
  const [content, setContent] = useState("");
  const [ext, setExt] = useState(".md");
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [loading, setLoading] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);

  useEffect(() => {
    if (target?.scope === "workspace" || target?.scope === "knowledge" || target?.scope === "memory") {
      setScope(target.scope);
    }
  }, [target]);

  const loadList = () => {
    api.agentFiles().then(setFiles).catch(() => undefined);
  };

  useEffect(() => {
    if (!open) return;
    loadList();
  }, [open, refreshKey]);

  useEffect(() => {
    if (!open || !target) return;
    setLoading(true);
    setMsg(null);
    setEditing(false);
    api
      .readAgentFile(target.scope, target.path)
      .then((res) => {
        setContent(res.content);
        setDraft(res.content);
        setExt(res.ext);
      })
      .catch((err) => setMsg((err as Error).message))
      .finally(() => setLoading(false));
  }, [open, target?.scope, target?.path, refreshKey]);

  if (!open) return null;

  const list = files[scope] || [];
  const isHtml = ext === ".html" || ext === ".htm";
  const isDb = ext === ".db" || ext === ".sqlite" || ext === ".sqlite3";

  return (
    <aside className="chat-canvas">
      <div className="chat-canvas-head">
        <div className="chat-canvas-tabs">
          <button
            type="button"
            className={scope === "workspace" ? "active" : ""}
            onClick={() => {
              setScope("workspace");
              onSelect(null);
            }}
          >
            Файлы ({(files.workspace || []).length})
          </button>
          <button
            type="button"
            className={scope === "knowledge" ? "active" : ""}
            onClick={() => {
              setScope("knowledge");
              onSelect(null);
            }}
          >
            Wiki ({(files.knowledge || []).length})
          </button>
          <button
            type="button"
            className={scope === "memory" ? "active" : ""}
            onClick={() => {
              setScope("memory");
              onSelect(null);
            }}
          >
            Память ({(files.memory || []).length})
          </button>
        </div>
        <button type="button" className="chat-icon-btn" onClick={onClose} title="Закрыть панель Canvas">
          ✕
        </button>
      </div>

      {!target ? (
        <div className="chat-canvas-list">
          {list.length === 0 ? (
            <p className="muted small" style={{ padding: 16 }}>
              {scope === "workspace"
                ? "Здесь появятся билеты, конспекты, таблицы, HTML-виджеты и базы SQLite, которые создаст агент."
                : scope === "knowledge"
                  ? "База знаний пока пуста. Нажми «База знаний (Wiki)» в левом меню и запусти переваривание."
                  : "Память агента пока пуста — он запишет сюда важные предпочтения и прогресс."}
            </p>
          ) : (
            list.map((f) => (
              <button
                key={f.path}
                type="button"
                className="chat-file-row"
                onClick={() => onSelect({ scope: f.scope, path: f.path })}
              >
                <span className="chat-file-icon">
                  {f.ext === ".html" ? "✨" : f.ext === ".db" ? "🗄" : f.ext === ".json" || f.ext === ".csv" ? "📊" : "📄"}
                </span>
                <span className="chat-file-path">{f.path}</span>
                <span className="muted small">{Math.max(1, Math.round(f.size / 1024))} КБ</span>
              </button>
            ))
          )}
        </div>
      ) : (
        <div className="chat-canvas-viewer">
          <div className="chat-canvas-bar">
            <button type="button" className="link small" onClick={() => onSelect(null)}>
              ← Все файлы
            </button>
            <span className="chat-canvas-filename" title={`${target.scope}/${target.path}`}>
              {target.path}
            </span>
            <div className="inline-form">
              {!isDb && (
                <button type="button" className="small" onClick={() => setEditing(!editing)}>
                  {editing ? "Просмотр" : "Править"}
                </button>
              )}
              <a className="small" href={agentFileDownloadUrl(target.scope, target.path)}>
                Скачать
              </a>
              {target.scope !== "knowledge" && (
                <button
                  type="button"
                  className="link small"
                  onClick={async () => {
                    if (!confirm(`Удалить ${target.path}?`)) return;
                    await api.deleteAgentFile(target.scope, target.path);
                    onSelect(null);
                    loadList();
                  }}
                >
                  Удалить
                </button>
              )}
            </div>
          </div>
          {msg && <p className="error small" style={{ padding: "0 14px" }}>{msg}</p>}
          {loading ? (
            <p className="muted small" style={{ padding: 16 }}>Загрузка…</p>
          ) : editing ? (
            <div className="chat-canvas-editor">
              <textarea value={draft} onChange={(e) => setDraft(e.target.value)} />
              <div className="inline-form" style={{ padding: "8px 14px" }}>
                <button
                  type="button"
                  className="primary"
                  onClick={async () => {
                    await api.writeAgentFile(target.scope, target.path, draft);
                    setContent(draft);
                    setEditing(false);
                    loadList();
                  }}
                >
                  Сохранить
                </button>
                <button type="button" onClick={() => setEditing(false)}>
                  Отмена
                </button>
              </div>
            </div>
          ) : isHtml ? (
            <iframe
              className="chat-canvas-iframe"
              title={target.path}
              sandbox="allow-scripts"
              srcDoc={content}
            />
          ) : ext === ".json" || ext === ".csv" ? (
            <pre className="chat-code" style={{ margin: 14, flex: 1, overflow: "auto" }}>
              <code>{content}</code>
            </pre>
          ) : (
            <div className="chat-canvas-md">
              <MarkdownView text={content} />
            </div>
          )}
        </div>
      )}
    </aside>
  );
}
