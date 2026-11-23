import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import {
  api,
  fileUrl,
  transcriptUrl,
  VIDEO_CATEGORY_LABEL,
  type CourseSummary,
  type Pair,
  type Recording,
  type RecordingSummaryData,
  type TranscribeLanguage,
  type TranscribeState,
  type Transcript,
  type VideoCategory,
} from "../api";
import { CourseTag, Highlighted, Loading, useLoad } from "../components";
import { OriginButton, OriginalLink } from "../origin";
import { clock, dateTime, day, duration } from "../format";
import { useSteward } from "../session";

const STAGE_LABEL: Record<string, string> = {
  queued: "В очереди на обработку…",
  downloading: "Скачивание видео…",
  compressing: "Сжатие видео до 720p…",
  extracting: "Извлечение звуковой дорожки…",
  transcribing: "Расшифровка речи на видеокарте…",
  done: "Готово",
  failed: "Ошибка",
};

const CATEGORIES: VideoCategory[] = ["pair", "material", "consultation", "other"];

export default function RecordingPage() {
  const id = Number(useParams().id);
  const navigate = useNavigate();
  const steward = useSteward();
  const { data, error, reload } = useLoad(() => api.recording(id), [id]);
  const media = useRef<HTMLVideoElement | HTMLAudioElement>(null);
  const [videoIdx, setVideoIdx] = useState(0);
  const [now, setNow] = useState(0);
  const [tab, setTab] = useState<"transcript" | "summary" | "slides">("transcript");
  const [editing, setEditing] = useState(false);
  const [trError, setTrError] = useState<string | null>(null);
  // /recordings/5?t=812 — открыть на этой секунде (ссылка из поиска по слайдам или расшифровке)
  const start = Number(useSearchParams()[0].get("t")) || 0;

  const activeJob = data?.transcribing && (data.transcribing.status === "queued" || data.transcribing.status === "running");
  useEffect(() => {
    if (!activeJob) return;
    const timer = setInterval(reload, 2000);
    return () => clearInterval(timer);
  }, [activeJob, reload]);

  if (!data) return <Loading error={error} />;

  const current = data.videos[videoIdx];
  const seek = (t: number) => {
    if (!media.current) return;
    media.current.currentTime = t;
    media.current.play().catch(() => undefined);
  };
  // Слайд, который сейчас на экране по времени показа из shapes.svg
  const active = data.slides.find((s) => s.shown.some(([a, b]) => now >= a && now < b))?.id;

  const runTranscribe = async (lang: TranscribeLanguage) => {
    setTrError(null);
    try {
      await api.startTranscribe(data.id, lang);
      reload();
    } catch (e) {
      setTrError((e as Error).message);
    }
  };

  return (
    <>
      <div className="section-head">
        <h2>{data.title}</h2>
        <div className="inline-form">
          <Link
            to={`/chat?recording=${data.id}&title=${encodeURIComponent(data.title ?? "")}&skill=discuss-lecture${data.course ? `&course=${data.course.id}` : ""}`}
            className="button-link"
          >
            ✦ Обсудить с агентом
          </Link>
          {steward && (
            <>
              <button className="link small" onClick={() => setEditing(!editing)}>
                {editing ? "свернуть" : "править"}
              </button>
              {data.upload && (
                <button
                  className="link small error"
                  onClick={async () => {
                    if (!confirm(`Удалить загруженное видео «${data.title}»?`)) return;
                    await api.deleteRecording(data.id);
                    navigate(data.course ? `/courses/${data.course.id}` : "/sources");
                  }}
                >
                  удалить
                </button>
              )}
            </>
          )}
        </div>
      </div>
      <div className="muted rec-head">
        <CourseTag course={data.course} />
        {data.category && <span className="badge">{VIDEO_CATEGORY_LABEL[data.category]}</span>}{" "}
        {data.start && day(data.start)}
        {data.duration_s ? ` · ${duration(data.duration_s)}` : ""}
        {data.pair && ` · пара: ${dateTime(data.pair.starts_at)}`}
        {data.playback && " · "}
        <OriginalLink url={data.playback} />{" "}
        <OriginButton kind="artifact" id={data.id} />
      </div>

      {editing && steward && (
        <EditMetaForm
          data={data}
          onDone={() => {
            setEditing(false);
            reload();
          }}
        />
      )}

      {data.transcribing && (data.transcribing.status === "queued" || data.transcribing.status === "running") && (
        <TranscribeProgress job={data.transcribing} />
      )}
      {data.transcribing?.status === "failed" && data.transcribing.error && (
        <div className="banner-warn small">Ошибка обработки: {data.transcribing.error}</div>
      )}
      {trError && <p className="error small">{trError}</p>}

      {current ? (
        current.kind === "audio" ? (
          <audio
            ref={media as React.RefObject<HTMLAudioElement>}
            className="audio-player"
            src={fileUrl(current.id)}
            controls
            preload="metadata"
            onLoadedMetadata={(e) => {
              if (start) e.currentTarget.currentTime = start;
            }}
            onTimeUpdate={(e) => setNow(e.currentTarget.currentTime)}
          />
        ) : (
          <video
            ref={media as React.RefObject<HTMLVideoElement>}
            className="player"
            src={fileUrl(current.id)}
            controls
            preload="metadata"
            onLoadedMetadata={(e) => {
              if (start) e.currentTarget.currentTime = start;
            }}
            onTimeUpdate={(e) => setNow(e.currentTarget.currentTime)}
          />
        )
      ) : activeJob ? (
        <p className="muted">Медиафайл готовится — плеер появится сразу после обработки.</p>
      ) : data.external ? (
        <ExternalVideo data={data} />
      ) : (
        <p className="muted">Видео не скачано.</p>
      )}
      {data.external && <ExternalInfo data={data} />}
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
        <button
          className={tab === "summary" ? "active" : ""}
          disabled={!data.summary && data.transcript?.status !== "ok"}
          title={data.transcript?.status !== "ok" ? "Сначала нужна расшифровка записи" : "Конспект и таймкоды глав"}
          onClick={() => setTab("summary")}
        >
          Кратко{data.summary ? ` (${data.summary.chapters.length})` : ""}
        </button>
        <button className={tab === "slides" ? "active" : ""} onClick={() => setTab("slides")}>
          Слайды ({data.slides.length})
        </button>
      </div>

      {tab === "transcript" && (
        <TranscriptPanel
          recordingId={data.id}
          transcript={data.transcript}
          hasMedia={data.videos.length > 0}
          canTranscribe={steward && data.whisper_available && !activeJob}
          busy={!!activeJob}
          onTranscribe={runTranscribe}
          now={now}
          seek={seek}
        />
      )}
      {tab === "summary" && (
        <SummaryPanel
          recordingId={data.id}
          summary={data.summary}
          canGenerate={steward && data.llm_available && data.transcript?.status === "ok"}
          llmAvailable={data.llm_available}
          onUpdated={reload}
          seek={seek}
        />
      )}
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

function TranscribeProgress({ job }: { job: TranscribeState }) {
  const label = STAGE_LABEL[job.stage] ?? job.stage;
  return (
    <div className="card progress-card">
      <div className="section-head">
        <strong>{label}</strong>
        {job.progress != null && <span className="muted small">{job.progress}%</span>}
      </div>
      <div className="progress-bar">
        <div
          className={`progress-fill ${job.progress == null ? "progress-indeterminate" : ""}`}
          style={{ width: job.progress != null ? `${job.progress}%` : "40%" }}
        />
      </div>
    </div>
  );
}

function EditMetaForm({ data, onDone }: { data: Recording; onDone: () => void }) {
  const courses = useLoad(api.courses, []).data ?? [];
  const [title, setTitle] = useState(data.title ?? "");
  const [courseId, setCourseId] = useState(data.course ? String(data.course.id) : "");
  const [eventId, setEventId] = useState(data.event_id ? String(data.event_id) : "");
  const [category, setCategory] = useState<VideoCategory>(data.category ?? (data.external ? "material" : "pair"));
  const [pairs, setPairs] = useState<Pair[]>([]);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    if (!courseId) {
      setPairs([]);
      return;
    }
    let alive = true;
    api
      .course(Number(courseId))
      .then((c) => alive && setPairs(c.pairs))
      .catch(() => alive && setPairs([]));
    return () => {
      alive = false;
    };
  }, [courseId]);

  const sortedPairs = [...pairs]
    .filter((p) => p.status !== "cancelled" && p.status !== "removed")
    .sort((a, b) => b.starts_at.localeCompare(a.starts_at));

  const save = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setErr(null);
    try {
      await api.editRecording(data.id, {
        title: title.trim() || undefined,
        course_id: courseId ? Number(courseId) : undefined,
        clear_course: !courseId,
        event_id: eventId ? Number(eventId) : undefined,
        clear_event: !eventId,
        category,
      });
      onDone();
    } catch (ex) {
      setErr((ex as Error).message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <form className="card rec-edit" onSubmit={save}>
      <div className="video-form-grid">
        <label className="field">
          <span>Название</span>
          <input value={title} onChange={(e) => setTitle(e.target.value)} required />
        </label>
        <label className="field">
          <span>Категория</span>
          <select value={category} onChange={(e) => setCategory(e.target.value as VideoCategory)}>
            {CATEGORIES.map((c) => (
              <option key={c} value={c}>
                {VIDEO_CATEGORY_LABEL[c]}
              </option>
            ))}
          </select>
        </label>
        <label className="field">
          <span>Предмет</span>
          <select
            value={courseId}
            onChange={(e) => {
              setCourseId(e.target.value);
              setEventId("");
            }}
          >
            <option value="">без предмета</option>
            {courses
              .filter((c: CourseSummary) => c.status !== "ignore")
              .map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
          </select>
        </label>
        {sortedPairs.length > 0 && (
          <label className="field">
            <span>Пара</span>
            <select value={eventId} onChange={(e) => setEventId(e.target.value)}>
              <option value="">не привязана</option>
              {sortedPairs.map((p) => (
                <option key={p.id} value={p.id}>
                  {dateTime(p.starts_at)} — {p.title}
                </option>
              ))}
            </select>
          </label>
        )}
      </div>
      {err && <p className="error small">{err}</p>}
      <div className="inline-form">
        <button type="submit" className="primary" disabled={busy}>
          Сохранить
        </button>
      </div>
    </form>
  );
}

const TRANSCRIPT_STATUS: Record<string, string> = {
  empty: "Речи в записи не нашлось.",
  no_video: "У записи нет видео со звуком.",
  no_access: "Контур не отдал готовую расшифровку: нужен вход (monitor tolk login).",
  failed: "Расшифровать не удалось.",
};

// Текст пары под видео: клик по абзацу перематывает, текущий подсвечен и держится на виду
function TranscriptPanel({
  recordingId,
  transcript,
  hasMedia,
  canTranscribe,
  busy,
  onTranscribe,
  now,
  seek,
}: {
  recordingId: number;
  transcript: Transcript | null;
  hasMedia: boolean;
  canTranscribe: boolean;
  busy: boolean;
  onTranscribe: (lang: TranscribeLanguage) => Promise<void>;
  now: number;
  seek: (t: number) => void;
}) {
  const [filter, setFilter] = useState("");
  const [follow, setFollow] = useState(true);
  const [raw, setRaw] = useState(false);
  const [lang, setLang] = useState<TranscribeLanguage>((transcript?.language as TranscribeLanguage) || "ru");
  const [copied, setCopied] = useState<string | null>(null);
  const box = useRef<HTMLDivElement>(null);
  const segments = transcript?.segments ?? [];
  const current = segments.findIndex((s, i) => now >= s.t && now < (segments[i + 1]?.t ?? s.end ?? Infinity));

  useEffect(() => {
    if (!follow || current < 0 || filter) return;
    const el = box.current?.querySelector<HTMLElement>(`[data-i="${current}"]`);
    if (el && box.current) box.current.scrollTop = el.offsetTop - box.current.offsetTop - 40;
  }, [current, follow, filter]);

  const copyText = async (withTime: boolean) => {
    const text = withTime
      ? segments.map((s) => `[${clock(s.t)}] ${s.text}`).join("\n\n")
      : segments.map((s) => s.text).join("\n\n");
    await navigator.clipboard.writeText(text);
    const tag = withTime ? "ts" : "plain";
    setCopied(tag);
    setTimeout(() => setCopied((cur) => (cur === tag ? null : cur)), 2000);
  };

  const transcribeControl = (label: string) => (
    <div className="inline-form">
      <select value={lang} onChange={(e) => setLang(e.target.value as TranscribeLanguage)} disabled={busy}>
        <option value="ru">Русский</option>
        <option value="auto">Авто</option>
        <option value="en">Английский</option>
      </select>
      <button className="primary" disabled={!canTranscribe || !hasMedia || busy} onClick={() => onTranscribe(lang)}>
        {busy ? "Расшифровывается…" : label}
      </button>
    </div>
  );

  if (!transcript || transcript.status !== "ok") {
    return (
      <div className="transcript">
        <p className="muted">
          {transcript
            ? (TRANSCRIPT_STATUS[transcript.status] ?? transcript.status) + (transcript.error ? ` ${transcript.error}` : "")
            : "Расшифровки пока нет."}
        </p>
        {hasMedia && canTranscribe && transcribeControl("Расшифровать сейчас")}
      </div>
    );
  }
  const needle = filter.trim().toLowerCase();
  const shown = segments.map((s, i) => ({ ...s, i })).filter((s) => !needle || s.text.toLowerCase().includes(needle));
  return (
    <div className="transcript">
      {transcript.source === "site_subtitles" && (
        <div className="banner-warn small">
          Это {transcript.model}: их сделал сайт, мы их не проверяли.
          {hasMedia && canTranscribe ? (
            <div style={{ marginTop: 6 }}>{transcribeControl("Заменить расшифровкой Whisper")}</div>
          ) : (
            " Когда сохраните копию видео, их можно заменить расшифровкой Whisper."
          )}
        </div>
      )}
      {transcript.llm && (
        <div className="markers">
          <span className="muted small">{transcript.llm.length ? "Задания на паре:" : "Нейронка заданий на паре не нашла."}</span>
          {transcript.llm.map((m, i) => (
            <span key={`${m.t}-${m.task_id}-${i}`} className="marker-group">
              <button className={`marker ${m.confidence < 0.7 ? "marker-maybe" : ""}`} onClick={() => seek(m.t)} title={m.quote}>
                ⚑ {clock(m.t)} {m.title}
              </button>
              <Link to={`/tasks/${m.task_id}`} className="small">
                задача
              </Link>
            </span>
          ))}
          {transcript.markers.length > 0 && (
            <button className="link small" onClick={() => setRaw(!raw)}>
              {raw ? "скрыть слова-маркеры" : `слова-маркеры (${transcript.markers.length})`}
            </button>
          )}
        </div>
      )}
      {transcript.markers.length > 0 && (!transcript.llm || raw) && (
        <div className="markers">
          <span className="muted small">{transcript.llm ? "Слова-маркеры:" : "Возможно, задание:"}</span>
          {transcript.markers.map((m, i) => (
            <button key={`${m.t}-${i}`} className="marker" onClick={() => seek(m.t)} title={m.text}>
              ⚑ {clock(m.t)} {m.word}
            </button>
          ))}
        </div>
      )}
      <div className="transcript-export">
        <button onClick={() => copyText(false)}>{copied === "plain" ? "Скопировано ✓" : "Копировать текст"}</button>
        <button onClick={() => copyText(true)}>{copied === "ts" ? "Скопировано ✓" : "С таймкодами"}</button>
        <a className="button-link small" href={transcriptUrl(recordingId, "txt")}>
          Скачать .txt
        </a>
        <a className="button-link small" href={transcriptUrl(recordingId, "srt")}>
          Скачать .srt
        </a>
        {hasMedia && canTranscribe && (
          <details className="retranscribe-menu">
            <summary className="muted small">Перерасшифровать</summary>
            <div style={{ marginTop: 6 }}>{transcribeControl("Запустить Whisper")}</div>
          </details>
        )}
      </div>
      <div className="transcript-tools">
        <input type="search" placeholder="Найти в расшифровке" value={filter} onChange={(e) => setFilter(e.target.value)} />
        <label className="small muted">
          <input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} /> следить за видео
        </label>
        <span className="muted small">
          {transcript.source === "kontur" ? "расшифровка Контура" : transcript.source === "whisper" ? `расшифровано нами (${transcript.model})` : transcript.model}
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

// Вкладка «Кратко»: резюме, кликабельные таймкоды глав (YouTube-формат), тезисы и термины
function SummaryPanel({
  recordingId,
  summary,
  canGenerate,
  llmAvailable,
  onUpdated,
  seek,
}: {
  recordingId: number;
  summary: RecordingSummaryData | null;
  canGenerate: boolean;
  llmAvailable: boolean;
  onUpdated: () => void;
  seek: (t: number) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  const generate = async (force = false) => {
    setBusy(true);
    setErr(null);
    try {
      await api.summarizeRecording(recordingId, force);
      onUpdated();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  if (!summary) {
    return (
      <div className="card summary-box">
        <p className="muted">
          {llmAvailable
            ? "Нейронка сделает краткое резюме, таймкоды глав, тезисы и список терминов по расшифровке."
            : "Нейронка не настроена (впишите LLM_BASE_URL, LLM_API_KEY и LLM_MODEL в .env)."}
        </p>
        {err && <p className="error small">{err}</p>}
        {canGenerate && (
          <button className="primary" disabled={busy} onClick={() => generate(false)}>
            {busy ? "Делаю конспект…" : "Сделать конспект и таймкоды"}
          </button>
        )}
      </div>
    );
  }

  const copyChapters = async () => {
    const lines = summary.chapters.map((c) => `${clock(c.t)} ${c.title}`).join("\n");
    await navigator.clipboard.writeText(lines);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  return (
    <div className="card summary-box">
      <div className="section-head">
        <h3>О чём запись</h3>
        <span className="muted small">
          {summary.model}
          {canGenerate && (
            <>
              {" · "}
              <button className="link small" disabled={busy} onClick={() => generate(true)}>
                {busy ? "обновляю…" : "обновить"}
              </button>
            </>
          )}
        </span>
      </div>
      <p className="card-text">{summary.overview}</p>

      {summary.chapters.length > 0 && (
        <>
          <div className="section-head">
            <h3>Таймкоды глав</h3>
            <button className="small" onClick={copyChapters}>
              {copied ? "Скопировано ✓" : "Копировать таймкоды"}
            </button>
          </div>
          <div className="chapters">
            {summary.chapters.map((c, i) => (
              <button key={`${c.t}-${i}`} className="chapter-row" onClick={() => seek(c.t)}>
                <span className="transcript-t">{clock(c.t)}</span>
                <span>{c.title}</span>
              </button>
            ))}
          </div>
        </>
      )}

      {summary.key_points.length > 0 && (
        <>
          <h3>Главные тезисы</h3>
          <ul className="summary-points">
            {summary.key_points.map((p, i) => (
              <li key={i}>{p}</li>
            ))}
          </ul>
        </>
      )}

      {summary.terms.length > 0 && (
        <>
          <h3>Ключевые термины</h3>
          <div className="term-list">
            {summary.terms.map((t, i) => (
              <span key={i} className="tag">
                {t}
              </span>
            ))}
          </div>
        </>
      )}
      {err && <p className="error small">{err}</p>}
    </div>
  );
}

const SAVE_STATUS: Record<string, string> = {
  queued: "в очереди на скачивание",
  saving: "качается…",
  done: "копия сохранена",
  failed: "не удалось скачать",
};

// Видео по ссылке, копии которого ещё нет: превью и кнопка «Сохранить копию видео»
function ExternalVideo({ data }: { data: Recording }) {
  const [save, setSave] = useState(data.save);
  const [busy, setBusy] = useState(false);
  const status = save?.status;
  // Пока качается, раз в 5 секунд смотрим, не готово ли
  useEffect(() => {
    if (status !== "queued" && status !== "saving") return;
    const timer = setInterval(async () => {
      const fresh = await api.recording(data.id);
      setSave(fresh.save);
      if (fresh.save?.status === "done") window.location.reload();
    }, 5000);
    return () => clearInterval(timer);
  }, [status, data.id]);
  return (
    <div className="ext-video">
      {data.thumbnail_id ? <img src={fileUrl(data.thumbnail_id)} alt="превью" /> : <div className="ext-video-empty">▶</div>}
      <div className="ext-video-actions">
        <button
          className="button-link primary"
          disabled={busy || status === "queued" || status === "saving"}
          onClick={async () => {
            setBusy(true);
            try {
              setSave((await api.saveVideo(data.id)).save);
            } finally {
              setBusy(false);
            }
          }}
        >
          Сохранить копию видео
        </button>
        {status && <span className={status === "failed" ? "error small" : "muted small"}>{SAVE_STATUS[status] ?? status}</span>}
        {save?.error && <span className="error small">{save.error}</span>}
        {save?.by === "llm" && <span className="muted small">Копию попросила нейронка{save.reason ? `: ${save.reason}` : ""}</span>}
        <span className="muted small">Пока копии нет, смотреть можно в оригинале.</span>
      </div>
    </div>
  );
}

// Откуда видео: сайт, автор, дата публикации и описание
function ExternalInfo({ data }: { data: Recording }) {
  const [open, setOpen] = useState(false);
  const ext = data.external!;
  const long = ext.description.length > 300;
  return (
    <div className="ext-info small">
      <div className="muted">
        {ext.site}
        {ext.uploader && ` · ${ext.uploader}`}
        {ext.published && ` · опубликовано ${day(ext.published)}`}
      </div>
      {ext.description && (
        <div className="card-text">
          {open || !long ? ext.description : ext.description.slice(0, 300) + "…"}
          {long && (
            <button className="link" onClick={() => setOpen(!open)}>
              {open ? " свернуть" : " показать полностью"}
            </button>
          )}
        </div>
      )}
    </div>
  );
}
