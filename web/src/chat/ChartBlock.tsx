// Лёгкий SVG-рендер графиков (radar, scale, bar, line) для профилей тестов и прогресса по билетам

type ChartItem = { label: string; value: number; note?: string; norm?: number };
type ChartSpec = {
  type?: "radar" | "scale" | "bar" | "line";
  title?: string;
  max?: number;
  unit?: string;
  items?: ChartItem[];
  labels?: string[];
  values?: number[];
};

function normalizeSpec(raw: string): ChartSpec | null {
  try {
    const obj = JSON.parse(raw) as ChartSpec;
    let items: ChartItem[] = [];
    if (Array.isArray(obj.items)) {
      items = obj.items
        .filter((x) => x && typeof x.label === "string" && typeof x.value === "number")
        .map((x) => ({ label: x.label, value: x.value, note: x.note, norm: x.norm }));
    } else if (Array.isArray(obj.labels) && Array.isArray(obj.values)) {
      items = obj.labels.map((l, i) => ({ label: String(l), value: Number(obj.values?.[i] ?? 0) }));
    }
    if (!items.length) return null;
    const maxVal = obj.max && obj.max > 0 ? obj.max : Math.max(1, ...items.map((x) => x.value));
    return { type: obj.type || "scale", title: obj.title, max: maxVal, unit: obj.unit || "", items };
  } catch {
    return null;
  }
}

export function ChartBlock({ raw }: { raw: string }) {
  const spec = normalizeSpec(raw);
  if (!spec || !spec.items) {
    return (
      <pre className="chat-code">
        <code>{raw}</code>
      </pre>
    );
  }
  const { items, max = 10, unit = "", title } = spec;
  const kind = spec.type === "radar" && items.length < 3 ? "scale" : spec.type;

  return (
    <div className="chat-visual-card">
      {title && (
        <div className="chat-visual-head">
          <strong>{title}</strong>
          <span className="muted small">макс. {max}{unit}</span>
        </div>
      )}
      {kind === "radar" && <RadarChart items={items} max={max} />}
      {kind === "bar" && <BarChart items={items} max={max} unit={unit} />}
      {kind === "line" && <LineChart items={items} max={max} unit={unit} />}
      {(kind === "scale" || !kind) && <ScaleChart items={items} max={max} unit={unit} />}
    </div>
  );
}

function ScaleChart({ items, max, unit }: { items: ChartItem[]; max: number; unit: string }) {
  return (
    <div className="chart-scales">
      {items.map((it, i) => {
        const pct = Math.max(0, Math.min(100, (it.value / max) * 100));
        const normPct = it.norm != null ? Math.max(0, Math.min(100, (it.norm / max) * 100)) : null;
        return (
          <div key={i} className="chart-scale-row">
            <div className="chart-scale-head">
              <span>{it.label}</span>
              <span className="chart-scale-val">
                {it.value}
                {unit} / {max}
                {unit}
                {it.note ? ` · ${it.note}` : ""}
              </span>
            </div>
            <div className="chart-scale-track">
              <div className="chart-scale-fill" style={{ width: `${pct}%` }} />
              {normPct !== null && <div className="chart-scale-norm" style={{ left: `${normPct}%` }} title={`Норма: ${it.norm}`} />}
            </div>
          </div>
        );
      })}
    </div>
  );
}

function RadarChart({ items, max }: { items: ChartItem[]; max: number }) {
  const size = 340;
  const cx = size / 2;
  const cy = size / 2;
  const r = 108;
  const n = items.length;
  const pt = (idx: number, ratio: number) => {
    const a = (Math.PI * 2 * idx) / n - Math.PI / 2;
    return [cx + Math.cos(a) * r * ratio, cy + Math.sin(a) * r * ratio] as const;
  };
  const rings = [0.25, 0.5, 0.75, 1];
  const poly = items.map((it, i) => pt(i, Math.max(0, Math.min(1, it.value / max))).join(",")).join(" ");

  return (
    <div className="chart-svg-wrap">
      <svg viewBox={`0 0 ${size} ${size}`} className="chart-radar-svg" role="img" aria-label="Радарная диаграмма">
        {rings.map((rg) => (
          <polygon
            key={rg}
            points={items.map((_, i) => pt(i, rg).join(",")).join(" ")}
            fill="none"
            stroke="var(--line)"
            strokeWidth="1"
          />
        ))}
        {items.map((it, i) => {
          const [x2, y2] = pt(i, 1);
          const [lx, ly] = pt(i, 1.24);
          return (
            <g key={i}>
              <line x1={cx} y1={cy} x2={x2} y2={y2} stroke="var(--line)" strokeWidth="1" />
              <text x={lx} y={ly} textAnchor="middle" dominantBaseline="middle" className="chart-label">
                {it.label.length > 16 ? it.label.slice(0, 15) + "…" : it.label} ({it.value})
              </text>
            </g>
          );
        })}
        <polygon points={poly} fill="color-mix(in srgb, var(--accent) 26%, transparent)" stroke="var(--accent)" strokeWidth="2.2" />
        {items.map((it, i) => {
          const [x, y] = pt(i, Math.max(0, Math.min(1, it.value / max)));
          return <circle key={i} cx={x} cy={y} r="4" fill="var(--accent)" />;
        })}
      </svg>
    </div>
  );
}

function BarChart({ items, max, unit }: { items: ChartItem[]; max: number; unit: string }) {
  const w = Math.max(360, items.length * 76);
  const h = 210;
  const padB = 40;
  const padT = 24;
  const usableH = h - padB - padT;
  const barW = Math.min(44, (w - 40) / items.length - 16);

  return (
    <div className="chart-svg-wrap">
      <svg viewBox={`0 0 ${w} ${h}`} style={{ width: "100%", maxWidth: w }} role="img" aria-label="Столбчатая диаграмма">
        <line x1="16" y1={h - padB} x2={w - 16} y2={h - padB} stroke="var(--line)" />
        {items.map((it, i) => {
          const x = 28 + i * ((w - 56) / items.length) + ((w - 56) / items.length - barW) / 2;
          const bh = Math.max(2, (Math.min(it.value, max) / max) * usableH);
          const y = h - padB - bh;
          return (
            <g key={i}>
              <rect x={x} y={y} width={barW} height={bh} rx="6" fill="var(--accent)" opacity="0.88" />
              <text x={x + barW / 2} y={y - 6} textAnchor="middle" className="chart-label">
                {it.value}{unit}
              </text>
              <text x={x + barW / 2} y={h - padB + 16} textAnchor="middle" className="chart-label">
                {it.label.length > 11 ? it.label.slice(0, 10) + "…" : it.label}
              </text>
            </g>
          );
        })}
      </svg>
    </div>
  );
}

function LineChart({ items, max, unit }: { items: ChartItem[]; max: number; unit: string }) {
  const w = Math.max(360, items.length * 72);
  const h = 200;
  const padX = 36;
  const padY = 28;
  const usableW = w - padX * 2;
  const usableH = h - padY * 2;
  const coords = items.map((it, i) => {
    const x = items.length === 1 ? w / 2 : padX + (i / (items.length - 1)) * usableW;
    const y = h - padY - (Math.min(it.value, max) / max) * usableH;
    return { x, y, it };
  });

  return (
    <div className="chart-svg-wrap">
      <svg viewBox={`0 0 ${w} ${h}`} style={{ width: "100%", maxWidth: w }} role="img" aria-label="Линейный график">
        <line x1={padX} y1={h - padY} x2={w - padX} y2={h - padY} stroke="var(--line)" />
        <polyline
          fill="none"
          stroke="var(--accent)"
          strokeWidth="2.5"
          points={coords.map((c) => `${c.x},${c.y}`).join(" ")}
        />
        {coords.map((c, i) => (
          <g key={i}>
            <circle cx={c.x} cy={c.y} r="4.5" fill="var(--accent)" />
            <text x={c.x} y={c.y - 9} textAnchor="middle" className="chart-label">
              {c.it.value}{unit}
            </text>
            <text x={c.x} y={h - 8} textAnchor="middle" className="chart-label">
              {c.it.label.length > 11 ? c.it.label.slice(0, 10) + "…" : c.it.label}
            </text>
          </g>
        ))}
      </svg>
    </div>
  );
}
