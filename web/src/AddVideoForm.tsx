import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  api,
  VIDEO_CATEGORY_LABEL,
  type CourseSummary,
  type Pair,
  type TranscribeLanguage,
  type VideoCategory,
} from "./api";
import { dateTime } from "./format";

type Props = {
  fixedCourseId?: number;
  courses?: CourseSummary[];
  pairs?: Pair[];
  onAdded?: (id: number) => void;
};

const CATEGORIES: VideoCategory[] = ["pair", "material", "consultation", "other"];

export function AddVideoForm({ fixedCourseId, courses = [], pairs: initialPairs, onAdded }: Props) {
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState<"file" | "url">("file");
  const [file, setFile] = useState<File | null>(null);
  const [drag, setDrag] = useState(false);
  const [url, setUrl] = useState("");
  const [title, setTitle] = useState("");
  const [courseId, setCourseId] = useState<string>(fixedCourseId ? String(fixedCourseId) : "");
  const [eventId, setEventId] = useState<string>("");
  const [category, setCategory] = useState<VideoCategory>(fixedCourseId ? "pair" : "material");
  const [language, setLanguage] = useState<TranscribeLanguage>("ru");
  const [compress, setCompress] = useState(true);
  const [pairs, setPairs] = useState<Pair[]>(initialPairs ?? []);
  const [uploadPct, setUploadPct] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  // Если форма открыта на странице «Источники» и выбран курс — подгружаем его пары для привязки
  useEffect(() => {
    if (initialPairs) {
      setPairs(initialPairs);
      return;
    }
    if (!courseId) {
      setPairs([]);
      setEventId("");
      return;
    }
    let alive = true;
    api
      .course(Number(courseId))
      .then((c) => {
        if (alive) setPairs(c.pairs);
      })
      .catch(() => {
        if (alive) setPairs([]);
      });
    return () => {
      alive = false;
    };
  }, [courseId, initialPairs]);

  const pickFile = (picked: File | null) => {
    setFile(picked);
    if (picked && !title.trim()) {
      setTitle(picked.name.replace(/\.[^.]+$/, ""));
    }
  };

  if (!open) {
    return (
      <button className="button-link" onClick={() => setOpen(true)}>
        + Добавить видео
      </button>
    );
  }

  const sortedPairs = [...pairs]
    .filter((p) => p.status !== "cancelled" && p.status !== "removed")
    .sort((a, b) => b.starts_at.localeCompare(a.starts_at));

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    if (mode === "file" && !file) {
      setError("Выберите видео или аудио файл");
      return;
    }
    if (mode === "url" && !url.trim()) {
      setError("Вставьте ссылку на видео");
      return;
    }
    setBusy(true);
    setUploadPct(mode === "file" ? 0 : null);
    try {
      const cid = fixedCourseId ?? (courseId ? Number(courseId) : undefined);
      const eid = eventId ? Number(eventId) : undefined;
      const res =
        mode === "file"
          ? await api.uploadRecording(
              file!,
              {
                title: title.trim() || undefined,
                course_id: cid,
                event_id: eid,
                category,
                language,
                compress,
                transcribe_now: true,
              },
              (pct) => setUploadPct(pct),
            )
          : await api.addRecordingFromUrl({
              url: url.trim(),
              title: title.trim() || undefined,
              course_id: cid,
              event_id: eid,
              category,
              language,
              compress,
              transcribe_now: true,
            });
      setOpen(false);
      setFile(null);
      setUrl("");
      setTitle("");
      setEventId("");
      onAdded?.(res.id);
      navigate(`/recordings/${res.id}`);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
      setUploadPct(null);
    }
  };

  return (
    <form className="add-source add-video" onSubmit={submit}>
      <div className="tabs">
        <button type="button" className={mode === "file" ? "active" : ""} onClick={() => setMode("file")} disabled={busy}>
          Файл с диска
        </button>
        <button type="button" className={mode === "url" ? "active" : ""} onClick={() => setMode("url")} disabled={busy}>
          По ссылке
        </button>
      </div>

      {mode === "file" ? (
        <div
          className={`dropzone ${drag ? "dropzone-over" : ""}`}
          onDragOver={(e) => {
            e.preventDefault();
            setDrag(true);
          }}
          onDragLeave={() => setDrag(false)}
          onDrop={(e) => {
            e.preventDefault();
            setDrag(false);
            const f = e.dataTransfer.files?.[0];
            if (f) pickFile(f);
          }}
          onClick={() => !busy && inputRef.current?.click()}
        >
          <input
            ref={inputRef}
            type="file"
            hidden
            accept="video/*,audio/*,.mkv,.ts,.m4v,.webm,.mp4,.mov,.avi,.mp3,.m4a,.wav,.ogg,.flac"
            onChange={(e) => {
              const f = e.target.files?.[0] ?? null;
              e.target.value = "";
              if (f) pickFile(f);
            }}
          />
          {file ? (
            <div>
              <strong>{file.name}</strong>{" "}
              <span className="muted small">({(file.size / 1024 / 1024).toFixed(1)} МБ)</span>
            </div>
          ) : (
            <div className="muted">Перетащите видео или аудио сюда, либо нажмите для выбора файла</div>
          )}
        </div>
      ) : (
        <label className="field">
          <span>Ссылка на видео (YouTube, RuTube, VK…)</span>
          <input
            type="url"
            placeholder="https://..."
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            disabled={busy}
            required
          />
        </label>
      )}

      <div className="video-form-grid">
        <label className="field">
          <span>Название</span>
          <input
            type="text"
            placeholder="По умолчанию — имя файла"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            disabled={busy}
          />
        </label>

        <label className="field">
          <span>Категория</span>
          <select value={category} onChange={(e) => setCategory(e.target.value as VideoCategory)} disabled={busy}>
            {CATEGORIES.map((c) => (
              <option key={c} value={c}>
                {VIDEO_CATEGORY_LABEL[c]}
              </option>
            ))}
          </select>
        </label>

        {!fixedCourseId && (
          <label className="field">
            <span>Предмет</span>
            <select
              value={courseId}
              onChange={(e) => {
                setCourseId(e.target.value);
                setEventId("");
              }}
              disabled={busy}
            >
              <option value="">без предмета</option>
              {courses.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
            </select>
          </label>
        )}

        {sortedPairs.length > 0 && (
          <label className="field">
            <span>Привязать к паре (необязательно)</span>
            <select
              value={eventId}
              onChange={(e) => {
                setEventId(e.target.value);
                if (e.target.value) setCategory("pair");
              }}
              disabled={busy}
            >
              <option value="">не привязывать к паре</option>
              {sortedPairs.map((p) => (
                <option key={p.id} value={p.id}>
                  {dateTime(p.starts_at)} — {p.title}
                </option>
              ))}
            </select>
          </label>
        )}

        <label className="field">
          <span>Язык речи</span>
          <select value={language} onChange={(e) => setLanguage(e.target.value as TranscribeLanguage)} disabled={busy}>
            <option value="ru">Русский</option>
            <option value="auto">Автоопределение</option>
            <option value="en">Английский</option>
          </select>
        </label>
      </div>

      <label className="small muted inline-check">
        <input type="checkbox" checked={compress} onChange={(e) => setCompress(e.target.checked)} disabled={busy} />{" "}
        Сжать тяжёлое видео до 720p (экономит место на диске, качество слайдов сохраняется)
      </label>

      {uploadPct !== null && (
        <div className="progress-wrap">
          <div className="progress-bar">
            <div className="progress-fill" style={{ width: `${uploadPct}%` }} />
          </div>
          <span className="muted small">Загрузка файла: {uploadPct}%</span>
        </div>
      )}

      {error && <p className="error small">{error}</p>}

      <div className="inline-form">
        <button type="submit" className="primary" disabled={busy}>
          {busy ? "Загружаю…" : "Добавить и расшифровать"}
        </button>
        <button type="button" className="link" onClick={() => setOpen(false)} disabled={busy}>
          отмена
        </button>
      </div>
    </form>
  );
}
