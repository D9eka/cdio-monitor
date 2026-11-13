import { useEffect, useRef, useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { api, fileUrl, type Transcript } from "../api";
import { CourseTag, Highlighted, Loading, useLoad } from "../components";
import { OriginButton } from "../origin";
import { clock, day, duration } from "../format";

export default function RecordingPage() {
  const id = Number(useParams().id);
  const { data, error } = useLoad(() => api.recording(id), [id]);
  const video = useRef<HTMLVideoElement>(null);
  const [videoIdx, setVideoIdx] = useState(0);
  const [now, setNow] = useState(0);
  const [tab, setTab] = useState<"transcript" | "slides">("transcript");
  // /recordings/5?t=812 — открыть на этой секунде (ссылка из поиска по слайдам, позже из расшифровки)
  const start = Number(useSearchParams()[0].get("t")) || 0;
  if (!data) return <Loading error={error} />;

  const current = data.videos[videoIdx];
  const seek = (t: number) => {
    if (!video.current) return;
    video.current.currentTime = t;
    video.current.play().catch(() => undefined);
  };
  // Слайд, который сейчас на экране по времени показа из shapes.svg
  const active = data.slides.find((s) => s.shown.some(([a, b]) => now >= a && now < b))?.id;

  return (
    <>
      <h2>{data.title}</h2>
      <div className="muted rec-head">
        <CourseTag course={data.course} /> {data.start && day(data.start)} · {duration(data.duration_s)}
        {data.playback && (
          <>
            {" · "}
            <a href={data.playback} target="_blank" rel="noreferrer">
              оригинал
            </a>
          </>
        )}{" "}
        <OriginButton kind="artifact" id={data.id} />
      </div>
      {current ? (
        <video
          ref={video}
          className="player"
          src={fileUrl(current.id)}
          controls
          preload="metadata"
          onLoadedMetadata={(e) => {
            if (start) e.currentTarget.currentTime = start;
          }}
          onTimeUpdate={(e) => setNow(e.currentTarget.currentTime)}
        />
      ) : (
        <p className="muted">Видео не скачано.</p>
      )}
      {data.videos.length > 1 && (
        <div className="tabs">
          {data.videos.map((v, i) => (
            <button key={v.id} className={i === videoIdx ? "active" : ""} onClick={() => setVideoIdx(i)}>
              {v.title}
            </button>
          ))}
        </div>
      )}
      <div className="tabs">
        <button className={tab === "transcript" ? "active" : ""} onClick={() => setTab("transcript")}>
          Расшифровка{data.transcript?.status === "ok" ? ` (${data.transcript.segments.length})` : ""}
        </button>
        <button className={tab === "slides" ? "active" : ""} onClick={() => setTab("slides")}>
          Слайды ({data.slides.length})
        </button>
        <button disabled title="Появится вместе с LLM (этап 11)">
          Кратко · скоро
        </button>
      </div>
      {tab === "transcript" && <TranscriptPanel transcript={data.transcript} now={now} seek={seek} />}
      {tab === "slides" && data.slides.length === 0 && <p className="muted">Слайдов у этой записи нет.</p>}
      {tab === "slides" && data.slides.length > 0 && (
        <>
          <p className="muted small">Нажмите на слайд, чтобы перейти к моменту, когда его показывали.</p>
          <div className="slides">
            {data.slides.map((s) => (
              <button
                key={s.id}
                className={`slide ${s.id === active ? "slide-active" : ""}`}
                onClick={() => s.shown[0] && seek(s.shown[0][0])}
                title={s.shown.map(([a]) => clock(a)).join(", ")}
              >
                <img src={fileUrl(s.id)} alt={`Слайд ${s.n}`} loading="lazy" />
                <span>
                  {s.n} · {s.shown[0] ? clock(s.shown[0][0]) : "—"}
                </span>
              </button>
            ))}
          </div>
        </>
      )}
    </>
  );
}

const TRANSCRIPT_STATUS: Record<string, string> = {
  empty: "Речи в записи не нашлось.",
  no_video: "У записи нет видео со звуком.",
  no_access: "Контур не отдал готовую расшифровку: нужен вход (monitor tolk login).",
  failed: "Расшифровать не удалось.",
};

// Текст пары под видео: клик по абзацу перематывает, текущий подсвечен и держится на виду
function TranscriptPanel({ transcript, now, seek }: { transcript: Transcript | null; now: number; seek: (t: number) => void }) {
  const [filter, setFilter] = useState("");
  const [follow, setFollow] = useState(true);
  const box = useRef<HTMLDivElement>(null);
  const segments = transcript?.segments ?? [];
  const current = segments.findIndex((s, i) => now >= s.t && now < (segments[i + 1]?.t ?? s.end ?? Infinity));

  useEffect(() => {
    if (!follow || current < 0 || filter) return;
    const el = box.current?.querySelector<HTMLElement>(`[data-i="${current}"]`);
    if (el && box.current) box.current.scrollTop = el.offsetTop - box.current.offsetTop - 40;
  }, [current, follow, filter]);

  if (!transcript || transcript.status !== "ok") {
    return (
      <p className="muted">
        {transcript
          ? (TRANSCRIPT_STATUS[transcript.status] ?? transcript.status) + (transcript.error ? ` ${transcript.error}` : "")
          : "Расшифровки пока нет: она появится после monitor transcribe."}
      </p>
    );
  }
  const needle = filter.trim().toLowerCase();
  const shown = segments.map((s, i) => ({ ...s, i })).filter((s) => !needle || s.text.toLowerCase().includes(needle));
  return (
    <div className="transcript">
      {transcript.markers.length > 0 && (
        <div className="markers">
          <span className="muted small">Возможно, задание:</span>
          {transcript.markers.map((m) => (
            <button key={m.t} className="marker" onClick={() => seek(m.t)} title={m.text}>
              ⚑ {clock(m.t)} {m.word}
            </button>
          ))}
        </div>
      )}
      <div className="transcript-tools">
        <input type="search" placeholder="Найти в расшифровке" value={filter} onChange={(e) => setFilter(e.target.value)} />
        <label className="small muted">
          <input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} /> следить за видео
        </label>
        <span className="muted small">
          {transcript.source === "kontur" ? "расшифровка Контура" : transcript.model}
        </span>
      </div>
      <div className="transcript-text" ref={box}>
        {shown.length === 0 && <p className="muted">Не нашлось.</p>}
        {shown.map((s) => (
          <p key={s.i} data-i={s.i} className={s.i === current ? "transcript-now" : ""} onClick={() => seek(s.t)}>
            <span className="transcript-t">{clock(s.t)}</span>
            {needle ? <Highlighted text={s.text} terms={[needle]} /> : s.text}
          </p>
        ))}
      </div>
    </div>
  );
}
