import { useEffect, useId, useState } from "react";

let mermaidPromise: Promise<typeof import("mermaid")> | null = null;

function loadMermaid() {
  if (!mermaidPromise) {
    mermaidPromise = import("mermaid").then((mod) => {
      const dark = window.matchMedia?.("(prefers-color-scheme: dark)").matches;
      mod.default.initialize({
        startOnLoad: false,
        theme: dark ? "dark" : "default",
        securityLevel: "strict",
        fontFamily: 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif',
      });
      return mod;
    });
  }
  return mermaidPromise;
}

export function MermaidBlock({ code }: { code: string }) {
  const rawId = useId().replace(/[^a-zA-Z0-9]/g, "");
  const [svg, setSvg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    let cancelled = false;
    loadMermaid()
      .then((m) => m.default.render(`mmd_${rawId}_${Date.now()}`, code))
      .then((res) => {
        if (!cancelled) {
          setSvg(res.svg);
          setError(null);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setError(String(err?.message || err));
          setSvg(null);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [code, rawId]);

  const downloadSvg = () => {
    if (!svg) return;
    const blob = new Blob([svg], { type: "image/svg+xml;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "diagram.svg";
    a.click();
    URL.revokeObjectURL(url);
  };

  if (error) {
    return (
      <div className="chat-visual-card">
        <div className="chat-visual-head">
          <span>Схема (исходник Mermaid)</span>
          <span className="muted small">ошибка рендера</span>
        </div>
        <pre className="chat-code"><code>{code}</code></pre>
      </div>
    );
  }

  return (
    <>
      <div className="chat-visual-card">
        <div className="chat-visual-head">
          <span>Схема</span>
          <div className="inline-form">
            <button type="button" className="link small" onClick={() => setExpanded(true)}>
              Развернуть
            </button>
            {svg && (
              <button type="button" className="link small" onClick={downloadSvg}>
                Скачать SVG
              </button>
            )}
          </div>
        </div>
        <div className="chat-mermaid-body">
          {svg ? <div dangerouslySetInnerHTML={{ __html: svg }} /> : <span className="muted small">Рисую схему…</span>}
        </div>
      </div>
      {expanded && svg && (
        <div className="dialog-backdrop" onClick={() => setExpanded(false)}>
          <div className="dialog dialog-wide" onClick={(e) => e.stopPropagation()}>
            <div className="section-head" style={{ marginTop: 0 }}>
              <strong>Схема</strong>
              <div className="inline-form">
                <button type="button" onClick={downloadSvg}>Скачать SVG</button>
                <button type="button" onClick={() => setExpanded(false)}>Закрыть</button>
              </div>
            </div>
            <div className="chat-mermaid-body chat-mermaid-expanded" dangerouslySetInnerHTML={{ __html: svg }} />
          </div>
        </div>
      )}
    </>
  );
}
