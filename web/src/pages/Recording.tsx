import { useRef, useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { api, fileUrl } from "../api";
import { CourseTag, Loading, useLoad } from "../components";
import { clock, day, duration } from "../format";

export default function RecordingPage() {
  const id = Number(useParams().id);
  const { data, error } = useLoad(() => api.recording(id), [id]);
  const video = useRef<HTMLVideoElement>(null);
  const [videoIdx, setVideoIdx] = useState(0);
  const [now, setNow] = useState(0);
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
      <p className="muted">
        <CourseTag course={data.course} /> {data.start && day(data.start)} · {duration(data.duration_s)}
        {data.playback && (
          <>
            {" · "}
            <a href={data.playback} target="_blank" rel="noreferrer">
              оригинал
            </a>
          </>
        )}
      </p>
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
        <button className="active">Слайды ({data.slides.length})</button>
        <button disabled title="Появится с расшифровкой (этап 10)">
          Расшифровка · скоро
        </button>
        <button disabled title="Появится вместе с LLM (этап 11)">
          Кратко · скоро
        </button>
      </div>
      {data.slides.length === 0 && <p className="muted">Слайдов у этой записи нет.</p>}
      {data.slides.length > 0 && (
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
