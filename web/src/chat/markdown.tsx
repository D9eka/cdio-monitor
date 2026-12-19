import katex from "katex";
import "katex/dist/katex.min.css";
import { Fragment, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import type { ChatCitation } from "../api";
import { ChartBlock } from "./ChartBlock";
import { ChoiceBlock } from "./ChoiceBlock";
import { MermaidBlock } from "./MermaidBlock";

// Безопасный рендер Markdown + Mermaid + Chart + Choice + кликабельные цитаты [S1]

type Block =
  | { kind: "code"; lang: string; text: string }
  | { kind: "math"; text: string }
  | { kind: "heading"; level: number; text: string }
  | { kind: "ul"; items: string[] }
  | { kind: "ol"; items: string[] }
  | { kind: "quote"; lines: string[] }
  | { kind: "table"; headers: string[]; rows: string[][] }
  | { kind: "hr" }
  | { kind: "p"; text: string };

function parseBlocks(src: string): Block[] {
  const lines = src.replace(/\r\n/g, "\n").split("\n");
  const blocks: Block[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i++;
      continue;
    }

    // Fenced code block (```lang ... ```)
    const fence = line.match(/^```([\w-]*)\s*$/);
    if (fence) {
      const lang = (fence[1] || "").toLowerCase();
      const buf: string[] = [];
      i++;
      while (i < lines.length && !/^```\s*$/.test(lines[i])) {
        buf.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      blocks.push({ kind: "code", lang, text: buf.join("\n") });
      continue;
    }

    // Display math block ($$ ... $$ or \[ ... \])
    const dmOpen = line.trim();
    if (dmOpen.startsWith("$$") || dmOpen.startsWith("\\[")) {
      const endTok = dmOpen.startsWith("$$") ? "$$" : "\\]";
      const innerFirst = dmOpen.slice(2);
      if (innerFirst.endsWith(endTok) && innerFirst.length >= 2) {
        blocks.push({ kind: "math", text: innerFirst.slice(0, -2).trim() });
        i++;
        continue;
      }
      const buf: string[] = [];
      if (innerFirst.trim()) buf.push(innerFirst);
      i++;
      while (i < lines.length) {
        const cur = lines[i];
        if (cur.trim().endsWith(endTok)) {
          const tail = cur.trim().slice(0, -2).trim();
          if (tail) buf.push(tail);
          i++;
          break;
        }
        buf.push(cur);
        i++;
      }
      blocks.push({ kind: "math", text: buf.join("\n").trim() });
      continue;
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
      blocks.push({ kind: "hr" });
      i++;
      continue;
    }

    // Heading
    const h = line.match(/^(#{1,4})\s+(.+)$/);
    if (h) {
      blocks.push({ kind: "heading", level: h[1].length, text: h[2].trim() });
      i++;
      continue;
    }

    // Table
    if (line.includes("|") && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
      const splitRow = (r: string) =>
        r
          .trim()
          .replace(/^\|/, "")
          .replace(/\|$/, "")
          .split("|")
          .map((c) => c.trim());
      const headers = splitRow(line);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
        rows.push(splitRow(lines[i]));
        i++;
      }
      blocks.push({ kind: "table", headers, rows });
      continue;
    }

    // Blockquote
    if (/^>\s?/.test(line)) {
      const ql: string[] = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) {
        ql.push(lines[i].replace(/^>\s?/, ""));
        i++;
      }
      blocks.push({ kind: "quote", lines: ql });
      continue;
    }

    // Unordered list
    if (/^\s*[-*•]\s+/.test(line)) {
      const items: string[] = [];
      while (i < lines.length && /^\s*[-*•]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*[-*•]\s+/, ""));
        i++;
      }
      blocks.push({ kind: "ul", items });
      continue;
    }

    // Ordered list
    if (/^\s*\d+[.)]\s+/.test(line)) {
      const items: string[] = [];
      while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*\d+[.)]\s+/, ""));
        i++;
      }
      blocks.push({ kind: "ol", items });
      continue;
    }

    // Paragraph
    const pLines: string[] = [line];
    i++;
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^```/.test(lines[i]) &&
      !/^#{1,4}\s/.test(lines[i]) &&
      !/^\s*[-*•]\s+/.test(lines[i]) &&
      !/^\s*\d+[.)]\s+/.test(lines[i]) &&
      !/^>\s?/.test(lines[i])
    ) {
      pLines.push(lines[i]);
      i++;
    }
    blocks.push({ kind: "p", text: pLines.join("\n") });
  }
  return blocks;
}

const SIMPLE_LATEX_MAP: Record<string, string> = {
  to: "→",
  rightarrow: "→",
  Rightarrow: "⇒",
  implies: "⇒",
  leftarrow: "←",
  leftrightarrow: "↔",
  le: "≤",
  leq: "≤",
  ge: "≥",
  geq: "≥",
  ne: "≠",
  neq: "≠",
  approx: "≈",
  times: "×",
  cdot: "·",
  pm: "±",
  in: "∈",
  notin: "∉",
  infty: "∞",
};

function normalizeInlineMathGlyphs(raw: string): string {
  return raw.replace(/\$\\([A-Za-z]+)\$/g, (full, cmd: string) => SIMPLE_LATEX_MAP[cmd] ?? full);
}

function renderKatex(expr: string, displayMode: boolean): string {
  try {
    return katex.renderToString(expr, { displayMode, throwOnError: false, strict: false });
  } catch {
    return expr;
  }
}

const INLINE_RE =
  /(`[^`]+`|\$\$[^$]+\$\$|\$(?!\s)[^$\n]+?(?<!\s)\$|\\\([^)]+\\\)|\*\*[^*\n]+\*\*|\*[^*\n]+\*|\[([^\]]+)\]\(([^)\s]+)\)|\[(S\d+(?:\s*,\s*S\d+)*)\])/g;

function renderInline(text: string, citeMap: Map<string, ChatCitation>): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  let m: RegExpExecArray | null;
  const re = new RegExp(INLINE_RE.source, "g");
  let idx = 0;

  while ((m = re.exec(text)) !== null) {
    if (m.index > last) out.push(text.slice(last, m.index));
    const tok = m[0];
    if (tok.startsWith("`")) {
      out.push(<code key={idx++}>{normalizeInlineMathGlyphs(tok.slice(1, -1))}</code>);
    } else if (tok.startsWith("$$") && tok.endsWith("$$")) {
      const html = renderKatex(tok.slice(2, -2).trim(), false);
      out.push(<span key={idx++} className="chat-math-inline" dangerouslySetInnerHTML={{ __html: html }} />);
    } else if (tok.startsWith("$") && tok.endsWith("$")) {
      const html = renderKatex(tok.slice(1, -1).trim(), false);
      out.push(<span key={idx++} className="chat-math-inline" dangerouslySetInnerHTML={{ __html: html }} />);
    } else if (tok.startsWith("\\(") && tok.endsWith("\\)")) {
      const html = renderKatex(tok.slice(2, -2).trim(), false);
      out.push(<span key={idx++} className="chat-math-inline" dangerouslySetInnerHTML={{ __html: html }} />);
    } else if (tok.startsWith("**")) {
      out.push(<strong key={idx++}>{renderInline(tok.slice(2, -2), citeMap)}</strong>);
    } else if (tok.startsWith("*")) {
      out.push(<em key={idx++}>{renderInline(tok.slice(1, -1), citeMap)}</em>);
    } else if (m[4]) {
      // [S1] или [S1, S2]
      const keys = m[4].split(",").map((k) => k.trim());
      out.push(
        <Fragment key={idx++}>
          {keys.map((k, ki) => {
            const c = citeMap.get(k);
            if (!c) return <span key={ki} className="chat-cite-plain">[{k}]</span>;
            return (
              <Link
                key={ki}
                to={c.href}
                className="chat-cite"
                title={`${c.title}${c.where ? ` (${c.where})` : ""}`}
              >
                {k}
              </Link>
            );
          })}
        </Fragment>,
      );
    } else if (m[2] && m[3]) {
      const href = m[3];
      if (href.startsWith("/")) {
        out.push(<Link key={idx++} to={href}>{m[2]}</Link>);
      } else if (/^https?:\/\//i.test(href)) {
        out.push(
          <a key={idx++} href={href} target="_blank" rel="noreferrer">
            {m[2]}
          </a>,
        );
      } else {
        out.push(tok);
      }
    }
    last = re.lastIndex;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

function CodeBlock({ lang, text }: { lang: string; text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="chat-code-wrap">
      <div className="chat-code-head">
        <span>{lang || "код"}</span>
        <button
          type="button"
          className="link small"
          onClick={() => {
            navigator.clipboard?.writeText(text);
            setCopied(true);
            setTimeout(() => setCopied(false), 1500);
          }}
        >
          {copied ? "Скопировано" : "Копировать"}
        </button>
      </div>
      <pre className="chat-code">
        <code>{text}</code>
      </pre>
    </div>
  );
}

export function MarkdownView({
  text,
  citations = [],
  streaming = false,
  onChoiceSelect,
}: {
  text: string;
  citations?: ChatCitation[];
  streaming?: boolean;
  onChoiceSelect?: (answer: string) => void;
}) {
  const citeMap = new Map(citations.map((c) => [c.key, c]));
  const blocks = parseBlocks(text);

  return (
    <div className="chat-md">
      {blocks.map((b, i) => {
        if (b.kind === "code") {
          if (b.lang === "mermaid" && !streaming) return <MermaidBlock key={i} code={b.text} />;
          if (b.lang === "chart" && !streaming) return <ChartBlock key={i} raw={b.text} />;
          if (b.lang === "choice")
            return <ChoiceBlock key={i} raw={b.text} disabled={streaming} onSelect={onChoiceSelect} />;
          return <CodeBlock key={i} lang={b.lang} text={b.text} />;
        }
        if (b.kind === "math") {
          return (
            <div
              key={i}
              className="chat-math-block"
              dangerouslySetInnerHTML={{ __html: renderKatex(b.text, true) }}
            />
          );
        }
        if (b.kind === "heading") {
          const Tag = (`h${Math.min(b.level + 1, 5)}` as unknown) as "h2" | "h3" | "h4" | "h5";
          return <Tag key={i}>{renderInline(b.text, citeMap)}</Tag>;
        }
        if (b.kind === "hr") return <hr key={i} />;
        if (b.kind === "quote")
          return (
            <blockquote key={i}>
              {b.lines.map((l, j) => (
                <div key={j}>{renderInline(l, citeMap)}</div>
              ))}
            </blockquote>
          );
        if (b.kind === "ul")
          return (
            <ul key={i}>
              {b.items.map((it, j) => (
                <li key={j}>{renderInline(it, citeMap)}</li>
              ))}
            </ul>
          );
        if (b.kind === "ol")
          return (
            <ol key={i}>
              {b.items.map((it, j) => (
                <li key={j}>{renderInline(it, citeMap)}</li>
              ))}
            </ol>
          );
        if (b.kind === "table")
          return (
            <div key={i} className="chat-table-wrap">
              <table>
                <thead>
                  <tr>
                    {b.headers.map((h, j) => (
                      <th key={j}>{renderInline(h, citeMap)}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {b.rows.map((r, ri) => (
                    <tr key={ri}>
                      {b.headers.map((_, ci) => (
                        <td key={ci}>{renderInline(r[ci] ?? "", citeMap)}</td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          );
        return (
          <p key={i}>
            {b.text.split("\n").map((line, j) => (
              <Fragment key={j}>
                {j > 0 && <br />}
                {renderInline(line, citeMap)}
              </Fragment>
            ))}
          </p>
        );
      })}
    </div>
  );
}
