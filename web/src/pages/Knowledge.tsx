import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import {
  api,
  obsidianVaultDownloadUrl,
  type KnowledgeOverview,
  type OntologyGraph,
  type OntologyNode,
} from "../api";
import { Loading, useLoad } from "../components";
import { useSteward } from "../session";

type Tab = "conflicts" | "graph" | "glossary" | "courses";

export default function KnowledgePage() {
  const { data, error, reload } = useLoad(api.knowledgeOverview, []);
  const steward = useSteward();
  const tabsRef = useRef<HTMLDivElement>(null);
  const [tab, setTab] = useState<Tab>("conflicts");
  const [courseFilter, setCourseFilter] = useState<string>("");
  const [conflictsOnly, setConflictsOnly] = useState<boolean>(false);
  const [query, setQuery] = useState("");
  const [graph, setGraph] = useState<OntologyGraph | null>(null);
  const [selectedNode, setSelectedNode] = useState<OntologyNode | null>(null);

  const jumpToTab = (next: Tab) => {
    setTab(next);
    tabsRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  useEffect(() => {
    if (tab !== "graph") return;
    api
      .knowledgeGraph({ course: courseFilter || null, conflictsOnly })
      .then((g) => {
        setGraph(g);
        setSelectedNode((prev) => (prev ? g.nodes.find((n) => n.id === prev.id) ?? null : g.nodes.find((n) => n.kind === "conflict") ?? g.nodes[0] ?? null));
      })
      .catch(() => undefined);
  }, [tab, courseFilter, conflictsOnly]);

  if (!data) return <Loading error={error} />;

  return (
    <div className="kb-page">
      <div className="section-head">
        <div>
          <h2>База знаний и онтология</h2>
          <p className="muted small">
            Термины из 43 расшифровок лекций, межкурсовые расхождения определений и выгрузка в Obsidian Vault.
          </p>
        </div>
        <div className="kb-head-actions">
          <Link to="/exam" className="button-link">
            🎓 Тренажёр к экзамену
          </Link>
          <a href={obsidianVaultDownloadUrl()} className="button-link primary-link" download="monitor-obsidian-vault.zip">
            ⬇ Экспорт Obsidian Vault (.zip)
          </a>
        </div>
      </div>

      <div className="kb-stats">
        <button
          type="button"
          className={`kb-stat kb-stat-btn ${tab === "courses" ? "kb-stat-active" : ""}`}
          onClick={() => jumpToTab("courses")}
          title="Открыть список курсов (скрытие и объединение)"
        >
          <strong>{data.stats.active_courses}</strong>
          <span>активных курсов</span>
        </button>
        <button
          type="button"
          className={`kb-stat kb-stat-btn ${tab === "courses" ? "kb-stat-active" : ""}`}
          onClick={() => jumpToTab("courses")}
          title="Посмотреть распределение лекций в Wiki по курсам"
        >
          <strong>{data.stats.lectures}</strong>
          <span>лекций в Wiki</span>
        </button>
        <button
          type="button"
          className={`kb-stat kb-stat-btn ${tab === "glossary" ? "kb-stat-active" : ""}`}
          onClick={() => jumpToTab("glossary")}
          title="Открыть глоссарий терминов"
        >
          <strong>{data.stats.terms}</strong>
          <span>терминов в глоссарии</span>
        </button>
        <button
          type="button"
          className={`kb-stat kb-stat-btn kb-stat-warn ${tab === "conflicts" ? "kb-stat-active" : ""}`}
          onClick={() => jumpToTab("conflicts")}
          title="Открыть межкурсовые конфликты определений"
        >
          <strong>{data.stats.conflicts}</strong>
          <span>конфликтов определений</span>
        </button>
      </div>

      <div className="tabs" ref={tabsRef}>
        <button className={tab === "conflicts" ? "active" : ""} onClick={() => setTab("conflicts")}>
          ⚡ Конфликты терминов ({data.conflicts.length})
        </button>
        <button className={tab === "graph" ? "active" : ""} onClick={() => setTab("graph")}>
          🕸 Граф онтологии
        </button>
        <button className={tab === "glossary" ? "active" : ""} onClick={() => setTab("glossary")}>
          📖 Глоссарий ({data.terms.length})
        </button>
        <button className={tab === "courses" ? "active" : ""} onClick={() => setTab("courses")}>
          📚 Курсы ({data.stats.active_courses})
        </button>
      </div>

      {tab === "conflicts" && <ConflictsTab data={data} />}
      {tab === "courses" && <CoursesTab data={data} steward={steward} onChange={reload} />}

      {tab === "graph" && (
        <section className="kb-graph-section">
          <div className="kb-graph-controls">
            <label className="kb-toggle">
              <input
                type="checkbox"
                checked={conflictsOnly}
                onChange={(e) => setConflictsOnly(e.target.checked)}
              />
              Только межкурсовые конфликты и общие понятия
            </label>
            <select value={courseFilter} onChange={(e) => setCourseFilter(e.target.value)}>
              <option value="">Все курсы</option>
              {data.courses
                .filter((c) => c.terms_count > 0)
                .map((c) => (
                  <option key={c.slug} value={c.slug}>
                    {c.short} — {c.name}
                  </option>
                ))}
            </select>
            {graph && (
              <span className="muted small">
                Узлов: {graph.nodes.length} (курсов: {graph.counts.courses}, конфликтов: {graph.counts.conflicts}, терминов: {graph.counts.terms})
              </span>
            )}
          </div>

          <div className="kb-graph-layout">
            <OntologyGraphView graph={graph} selectedId={selectedNode?.id ?? null} onSelect={setSelectedNode} />
            <NodeInspector node={selectedNode} />
          </div>
        </section>
      )}

      {tab === "glossary" && (
        <GlossaryTab
          data={data}
          courseFilter={courseFilter}
          setCourseFilter={setCourseFilter}
          query={query}
          setQuery={setQuery}
        />
      )}
    </div>
  );
}

function CoursesTab({
  data,
  steward,
  onChange,
}: {
  data: KnowledgeOverview;
  steward: boolean;
  onChange: () => void;
}) {
  const [showHidden, setShowHidden] = useState(false);
  const [busyId, setBusyId] = useState<number | null>(null);
  const [mergeTargets, setMergeTargets] = useState<Record<number, string>>({});
  const [msg, setMsg] = useState<string | null>(null);

  const active = data.courses.filter((c) => c.status === "active");
  const hidden = data.courses.filter((c) => c.status !== "active");
  const visible = showHidden ? [...active, ...hidden] : active;

  const setStatus = async (courseId: number, status: "active" | "archive" | "ignore") => {
    setBusyId(courseId);
    setMsg(null);
    try {
      await api.setCourseStatus(courseId, status);
      setMsg(status === "active" ? "Курс возвращён в активные" : status === "archive" ? "Курс отправлен в архив" : "Курс скрыт");
      onChange();
    } finally {
      setBusyId(null);
    }
  };

  const mergeInto = async (courseId: number) => {
    const targetId = Number(mergeTargets[courseId] || 0);
    if (!targetId) return;
    setBusyId(courseId);
    setMsg(null);
    try {
      const res = await api.mergeCourse(courseId, targetId, "ignore");
      setMsg(`Перенесено: задач ${res.moved.tasks ?? 0}, постов ${res.moved.items ?? 0}, событий ${res.moved.events ?? 0}`);
      onChange();
    } finally {
      setBusyId(null);
    }
  };

  return (
    <section style={{ display: "flex", flexDirection: "column", gap: 10, marginTop: 12 }}>
      <div className="section-head" style={{ marginTop: 0 }}>
        <p className="muted small" style={{ margin: 0 }}>
          Активные курсы в базе знаний. Лишние можно убрать в архив/скрыть, а дубли — объединить с основным курсом.
        </p>
        {hidden.length > 0 && (
          <button type="button" className="link small" onClick={() => setShowHidden(!showHidden)}>
            {showHidden ? "скрыть архив" : `показать архив и скрытые (${hidden.length})`}
          </button>
        )}
      </div>
      {msg && <p className="st-ok small" style={{ margin: 0 }}>✓ {msg}</p>}
      <div className="provider-cards">
        {visible.map((c) => {
          const cid = c.course_id;
          const isActive = c.status === "active";
          return (
            <div key={c.slug} className="provider-card">
              <div className="provider-card-head">
                <div className="provider-card-title">
                  {cid ? (
                    <Link to={`/courses/${cid}`}>
                      <strong>{c.short} — {c.name}</strong>
                    </Link>
                  ) : (
                    <strong>{c.short} — {c.name}</strong>
                  )}
                  <span className="badge">{isActive ? "активный" : c.status}</span>
                </div>
                <span className="muted small">
                  лекций: {c.lectures_count} · терминов: {c.terms_count}
                </span>
              </div>
              {steward && cid && (
                <div className="inline-form" style={{ flexWrap: "wrap" }}>
                  {isActive ? (
                    <>
                      <button type="button" disabled={busyId === cid} onClick={() => void setStatus(cid, "archive")}>
                        В архив
                      </button>
                      <button type="button" disabled={busyId === cid} onClick={() => void setStatus(cid, "ignore")}>
                        Скрыть
                      </button>
                      <select
                        value={mergeTargets[cid] ?? ""}
                        onChange={(e) => setMergeTargets((prev) => ({ ...prev, [cid]: e.target.value }))}
                        style={{ maxWidth: 240 }}
                      >
                        <option value="">Объединить в…</option>
                        {active
                          .filter((x) => x.course_id && x.course_id !== cid)
                          .map((x) => (
                            <option key={x.slug} value={String(x.course_id)}>
                              {x.short} — {x.name}
                            </option>
                          ))}
                      </select>
                      {mergeTargets[cid] && (
                        <button type="button" className="primary" disabled={busyId === cid} onClick={() => void mergeInto(cid)}>
                          Перенести
                        </button>
                      )}
                    </>
                  ) : (
                    <button type="button" disabled={busyId === cid} onClick={() => void setStatus(cid, "active")}>
                      Вернуть в активные
                    </button>
                  )}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </section>
  );
}

function ConflictsTab({ data }: { data: KnowledgeOverview }) {
  if (!data.conflicts.length) {
    return (
      <p className="muted">
        Конфликты терминов ещё не собраны. Запустите переваривание базы знаний в разделе <Link to="/chat">Агент</Link>.
      </p>
    );
  }
  return (
    <div className="kb-conflict-grid">
      {data.conflicts.map((cf) => {
        const prompt = `Сравни определения термина «${cf.term}» между курсами (${cf.by_course.map((b) => b.course).join(", ")}), объясни причину расхождений и как формулировать на экзамене каждого курса.`;
        return (
          <article key={cf.norm} className="card kb-conflict-card">
            <div className="kb-conflict-head">
              <h3>{cf.term}</h3>
              <span className="badge kb-badge-conflict">{cf.kind}</span>
            </div>
            {cf.summary && <p className="small muted kb-conflict-sum">{cf.summary}</p>}
            <div className="kb-conflict-cols">
              {cf.by_course.map((item) => (
                <div key={item.course} className="kb-conflict-item">
                  <strong>{item.course}</strong>
                  <p>{item.definition}</p>
                </div>
              ))}
            </div>
            <div className="kb-conflict-foot">
              <Link
                to={`/chat?skill=compare-terms&q=${encodeURIComponent(prompt)}`}
                className="button-link"
              >
                ✦ Разобрать спор с агентом
              </Link>
              <Link to={`/search?q=${encodeURIComponent(cf.term)}`} className="small">
                Найти в лекциях →
              </Link>
            </div>
          </article>
        );
      })}
    </div>
  );
}

function GlossaryTab({
  data,
  courseFilter,
  setCourseFilter,
  query,
  setQuery,
}: {
  data: KnowledgeOverview;
  courseFilter: string;
  setCourseFilter: (v: string) => void;
  query: string;
  setQuery: (v: string) => void;
}) {
  const q = query.trim().toLowerCase();
  const filtered = data.terms.filter((t) => {
    if (courseFilter && t.course_slug !== courseFilter) return false;
    if (!q) return true;
    return (
      t.term.toLowerCase().includes(q) ||
      t.definition.toLowerCase().includes(q) ||
      t.course_short.toLowerCase().includes(q)
    );
  });

  return (
    <section>
      <div className="kb-filter-row">
        <input
          type="search"
          placeholder="Поиск термина или определения..."
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <select value={courseFilter} onChange={(e) => setCourseFilter(e.target.value)}>
          <option value="">Все курсы ({data.terms.length})</option>
          {data.courses
            .filter((c) => c.terms_count > 0)
            .map((c) => (
              <option key={c.slug} value={c.slug}>
                {c.short} ({c.terms_count})
              </option>
            ))}
        </select>
      </div>
      <div className="kb-glossary-list">
        {filtered.map((t, idx) => (
          <div key={`${t.course_slug}-${t.norm}-${idx}`} className="card kb-term-row">
            <div className="kb-term-head">
              <strong>{t.term}</strong>
              <span className="tag">{t.course_short}</span>
              {t.has_conflict && <span className="badge kb-badge-conflict">⚡ есть расхождение</span>}
            </div>
            <p className="small">{t.definition}</p>
            <div className="kb-term-foot muted small">
              <span>{t.source || t.course_name}</span>
              <Link
                to={`/chat?q=${encodeURIComponent(`Объясни подробно термин «${t.term}» в контексте курса ${t.course_short} с примером.`)}&skill=deep-explain${t.course_id ? `&course=${t.course_id}` : ""}`}
              >
                ✦ Спросить агента
              </Link>
            </div>
          </div>
        ))}
        {filtered.length === 0 && <p className="muted">По запросу термины не найдены.</p>}
      </div>
    </section>
  );
}

// Интерактивный SVG-граф онтологии в стиле Obsidian Graph View (без тяжёлых зависимостей)
function OntologyGraphView({
  graph,
  selectedId,
  onSelect,
}: {
  graph: OntologyGraph | null;
  selectedId: string | null;
  onSelect: (n: OntologyNode) => void;
}) {
  const [zoom, setZoom] = useState(1);

  const layout = useMemo(() => {
    if (!graph) return { pos: new Map<string, { x: number; y: number }>(), width: 820, height: 540 };
    const width = 820;
    const height = 540;
    const cx = width / 2;
    const cy = height / 2;
    const pos = new Map<string, { x: number; y: number }>();

    const courses = graph.nodes.filter((n) => n.kind === "course");
    const conflicts = graph.nodes.filter((n) => n.kind === "conflict");
    const regular = graph.nodes.filter((n) => n.kind === "term");

    // 1. Курсы — по внешней окружности (или средней, если много обычных терминов)
    const courseR = regular.length > 0 ? 165 : 220;
    courses.forEach((c, i) => {
      const a = (2 * Math.PI * i) / Math.max(1, courses.length) - Math.PI / 2;
      pos.set(c.id, { x: cx + courseR * Math.cos(a), y: cy + courseR * Math.sin(a) });
    });

    // 2. Конфликтные/общие термины — во внутреннем кольце с притяжением к своим курсам
    const innerR = regular.length > 0 ? 86 : 112;
    conflicts.forEach((n, i) => {
      const a = (2 * Math.PI * i) / Math.max(1, conflicts.length) - Math.PI / 3;
      const linked = (n.courses || [])
        .map((c) => pos.get(`course:${c}`))
        .filter((p): p is { x: number; y: number } => Boolean(p));
      let x = cx + innerR * Math.cos(a);
      let y = cy + innerR * Math.sin(a);
      if (linked.length > 0) {
        const avgX = linked.reduce((s, p) => s + p.x, 0) / linked.length;
        const avgY = linked.reduce((s, p) => s + p.y, 0) / linked.length;
        x = x * 0.55 + avgX * 0.45;
        y = y * 0.55 + avgY * 0.45;
      }
      pos.set(n.id, { x, y });
    });

    // 3. Обычные термины — аккуратным внешним венцом вокруг своего курса
    const byCourse = new Map<string, OntologyNode[]>();
    for (const t of regular) {
      const c = t.courses?.[0] ?? "";
      if (!byCourse.has(c)) byCourse.set(c, []);
      byCourse.get(c)!.push(t);
    }
    courses.forEach((c, ci) => {
      const list = byCourse.get(c.label) ?? [];
      if (!list.length) return;
      const baseAngle = (2 * Math.PI * ci) / Math.max(1, courses.length) - Math.PI / 2;
      const spread = Math.min(1.15, (2 * Math.PI) / Math.max(1, courses.length) * 0.82);
      list.forEach((t, ti) => {
        const frac = list.length === 1 ? 0 : ti / (list.length - 1) - 0.5;
        const a = baseAngle + frac * spread;
        const r = 225 + (ti % 2) * 28;
        pos.set(t.id, { x: cx + r * Math.cos(a), y: cy + r * Math.sin(a) });
      });
    });

    // Отталкивание конфликтов друг от друга, чтобы подписи не слипались
    for (let step = 0; step < 30; step++) {
      for (let i = 0; i < conflicts.length; i++) {
        for (let j = i + 1; j < conflicts.length; j++) {
          const p1 = pos.get(conflicts[i].id)!;
          const p2 = pos.get(conflicts[j].id)!;
          const dx = p2.x - p1.x;
          const dy = p2.y - p1.y;
          const dist = Math.hypot(dx, dy) || 1;
          const minDist = 86;
          if (dist < minDist) {
            const push = (minDist - dist) / 2;
            const ux = dx / dist;
            const uy = dy / dist;
            p1.x -= ux * push;
            p1.y -= uy * push;
            p2.x += ux * push;
            p2.y += uy * push;
          }
        }
      }
    }

    return { pos, width, height };
  }, [graph]);

  if (!graph) return <div className="kb-graph-canvas muted">Загрузка графа...</div>;

  const connectedToSelected = new Set<string>();
  if (selectedId) {
    connectedToSelected.add(selectedId);
    for (const e of graph.edges) {
      if (e.source === selectedId) connectedToSelected.add(e.target);
      if (e.target === selectedId) connectedToSelected.add(e.source);
    }
  }

  return (
    <div className="kb-graph-canvas">
      <div className="kb-graph-toolbar">
        <span className="kb-legend">
          <i className="dot dot-course" /> Курс
          <i className="dot dot-conflict" /> Конфликт / общий термин
          <i className="dot dot-term" /> Термин курса
        </span>
        <div className="kb-zoom-btns">
          <button type="button" className="small" onClick={() => setZoom((z) => Math.max(0.7, +(z - 0.15).toFixed(2)))}>
            −
          </button>
          <button type="button" className="small" onClick={() => setZoom(1)}>
            100%
          </button>
          <button type="button" className="small" onClick={() => setZoom((z) => Math.min(1.8, +(z + 0.15).toFixed(2)))}>
            +
          </button>
        </div>
      </div>

      <svg
        viewBox={`0 0 ${layout.width} ${layout.height}`}
        className="kb-svg"
        role="img"
        aria-label="Граф онтологии курсов и терминов"
      >
        <g transform={`translate(${layout.width / 2} ${layout.height / 2}) scale(${zoom}) translate(${-layout.width / 2} ${-layout.height / 2})`}>
          {graph.edges.map((e, i) => {
            const p1 = layout.pos.get(e.source);
            const p2 = layout.pos.get(e.target);
            if (!p1 || !p2) return null;
            const hi = !selectedId || (e.source === selectedId || e.target === selectedId);
            return (
              <line
                key={i}
                x1={p1.x}
                y1={p1.y}
                x2={p2.x}
                y2={p2.y}
                className={`kb-edge kb-edge-${e.kind} ${hi ? "hi" : "dim"}`}
              />
            );
          })}

          {graph.nodes.map((n) => {
            const p = layout.pos.get(n.id);
            if (!p) return null;
            const isSel = n.id === selectedId;
            const isHi = !selectedId || connectedToSelected.has(n.id);
            const r = n.kind === "course" ? 24 : n.kind === "conflict" ? 13 : 6;
            const showLabel = n.kind !== "term" || isSel || graph.nodes.length <= 35;
            return (
              <g
                key={n.id}
                transform={`translate(${p.x} ${p.y})`}
                className={`kb-node kb-node-${n.kind} ${isSel ? "selected" : ""} ${isHi ? "hi" : "dim"}`}
                onClick={() => onSelect(n)}
              >
                <circle r={r} />
                {showLabel && (
                  <text y={n.kind === "course" ? 4 : r + 13} textAnchor="middle">
                    {n.label.length > 22 ? n.label.slice(0, 20) + "…" : n.label}
                  </text>
                )}
              </g>
            );
          })}
        </g>
      </svg>
    </div>
  );
}

function NodeInspector({ node }: { node: OntologyNode | null }) {
  if (!node) {
    return (
      <aside className="card kb-inspector">
        <p className="muted small">Кликните по любому узлу на графе, чтобы увидеть определения и источники.</p>
      </aside>
    );
  }

  if (node.kind === "course") {
    return (
      <aside className="card kb-inspector">
        <span className="tag">Курс</span>
        <h3>{node.full_name || node.label}</h3>
        {node.teacher && <p className="muted small">{node.teacher}</p>}
        <p className="small">
          Лекций в Wiki: <strong>{node.lectures_count ?? 0}</strong> · Терминов: <strong>{node.terms_count ?? 0}</strong>
        </p>
        <div className="kb-insp-actions">
          {node.course_id && (
            <Link to={`/courses/${node.course_id}`} className="button-link">
              Открыть курс
            </Link>
          )}
          {node.course_id && (
            <Link to={`/exam?course=${node.course_id}`} className="button-link">
              🎓 Тренажёр по курсу
            </Link>
          )}
        </div>
      </aside>
    );
  }

  const prompt = `Объясни термин «${node.label}» по материалам курсов (${(node.courses || []).join(", ")}) и укажи ключевые различия.`;
  return (
    <aside className="card kb-inspector">
      <div className="kb-conflict-head">
        <h3>{node.label}</h3>
        {node.kind === "conflict" && <span className="badge kb-badge-conflict">{node.conflict_kind || "конфликт"}</span>}
      </div>
      {node.summary && <p className="small muted">{node.summary}</p>}
      <div className="kb-insp-defs">
        {(node.definitions || []).map((d, i) => (
          <div key={i} className="kb-conflict-item">
            <strong>{d.course}</strong>
            <p>{d.definition}</p>
            {d.source && <span className="muted small">{d.source}</span>}
          </div>
        ))}
      </div>
      <div className="kb-insp-actions">
        <Link to={`/chat?skill=compare-terms&q=${encodeURIComponent(prompt)}`} className="button-link">
          ✦ Разобрать с агентом
        </Link>
        <Link to={`/search?q=${encodeURIComponent(node.label)}`} className="small">
          Найти в лекциях →
        </Link>
      </div>
    </aside>
  );
}
