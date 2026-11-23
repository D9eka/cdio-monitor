import { useState } from "react";

type ChoiceSpec = {
  question?: string;
  mode?: "single" | "multi";
  options: string[];
};

export function ChoiceBlock({
  raw,
  disabled,
  onSelect,
}: {
  raw: string;
  disabled?: boolean;
  onSelect?: (answer: string) => void;
}) {
  const [selected, setSelected] = useState<string[]>([]);
  const [sent, setSent] = useState(false);

  let spec: ChoiceSpec | null = null;
  try {
    const obj = JSON.parse(raw);
    if (Array.isArray(obj.options) && obj.options.length > 0) {
      spec = {
        question: typeof obj.question === "string" ? obj.question : undefined,
        mode: obj.mode === "multi" ? "multi" : "single",
        options: obj.options.map((x: unknown) => String(x)),
      };
    }
  } catch {
    spec = null;
  }

  if (!spec) {
    return (
      <pre className="chat-code">
        <code>{raw}</code>
      </pre>
    );
  }

  const isMulti = spec.mode === "multi";
  const locked = Boolean(disabled || sent || !onSelect);

  const pickSingle = (opt: string) => {
    if (locked || !onSelect) return;
    setSelected([opt]);
    setSent(true);
    onSelect(opt);
  };

  const toggleMulti = (opt: string) => {
    if (locked) return;
    setSelected((prev) => (prev.includes(opt) ? prev.filter((x) => x !== opt) : [...prev, opt]));
  };

  const submitMulti = () => {
    if (locked || !selected.length || !onSelect) return;
    setSent(true);
    onSelect(selected.join("; "));
  };

  return (
    <div className="chat-choice-card">
      {spec.question && <div className="chat-choice-q">{spec.question}</div>}
      <div className="chat-choice-options">
        {spec.options.map((opt, idx) => {
          const active = selected.includes(opt);
          return (
            <button
              key={idx}
              type="button"
              className={`chat-choice-btn ${active ? "active" : ""}`}
              disabled={locked}
              onClick={() => (isMulti ? toggleMulti(opt) : pickSingle(opt))}
            >
              <span className="chat-choice-idx">{idx + 1}</span>
              <span>{opt}</span>
            </button>
          );
        })}
      </div>
      {isMulti && !sent && (
        <div style={{ marginTop: 8 }}>
          <button type="button" className="primary" disabled={locked || !selected.length} onClick={submitMulti}>
            Отправить выбранное ({selected.length})
          </button>
        </div>
      )}
    </div>
  );
}
