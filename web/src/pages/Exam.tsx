import { useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import {
  api,
  type AgentProvider,
  type ExamCourseBundle,
  type ExamEvaluation,
  type ExamQuestion,
} from "../api";
import { ChartBlock } from "../chat/ChartBlock";
import { Loading, useLoad } from "../components";
import { dateTime } from "../format";

const KIND_LABEL: Record<ExamQuestion["kind"], string> = {
  ticket: "Билет / файл курса",
  form: "Яндекс.Форма",
  wiki_topic: "Тема к экзамену",
  conflict: "Конфликт терминов",
  glossary: "Глоссарий",
};

const VERDICT_LABEL: Record<ExamEvaluation["verdict"], string> = {
  strong: "Уверенно",
  partial: "Есть пробелы",
  weak: "Нужно повторить",
};

export default function ExamPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const { data: courses, error: coursesError } = useLoad(api.examCourses, []);
  const [providers, setProviders] = useState<AgentProvider[]>([]);
  const [defaultChatModelKey, setDefaultChatModelKey] = useState("");
  const [modelKey, setModelKey] = useState("");

  const [courseId, setCourseId] = useState<number | null>(null);
  const [bundle, setBundle] = useState<ExamCourseBundle | null>(null);
  const [loadingCourse, setLoadingCourse] = useState(false);

  const [activeQ, setActiveQ] = useState<ExamQuestion | null>(null);
  const [customQ, setCustomQ] = useState("");
  const [answer, setAnswer] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [evalError, setEvalError] = useState<string | null>(null);
  const [result, setResult] = useState<ExamEvaluation | null>(null);
  const [showList, setShowList] = useState(false);
  const [kindFilter, setKindFilter] = useState<string>("all");

  useEffect(() => {
    api.agentProviders(true).then(setProviders).catch(() => undefined);
    api
      .agentModelPrefs(false)
      .then((prefs) => {
        if (prefs.chat.provider_id && prefs.chat.model) {
          setDefaultChatModelKey(`${prefs.chat.provider_id}::${prefs.chat.model}`);
        }
      })
      .catch(() => undefined);
  }, []);

  const modelChoices = useMemo(() => {
    const out: { key: string; label: string; providerId: string; model: string; online: boolean }[] = [];
    for (const p of providers) {
      for (const m of p.models) {
        out.push({ key: `${p.id}::${m}`, label: `${p.name} · ${m}`, providerId: p.id, model: m, online: Boolean(p.online) });
      }
    }
    return out;
  }, [providers]);

  useEffect(() => {
    if (modelKey || !modelChoices.length) return;
    if (defaultChatModelKey && modelChoices.some((m) => m.key === defaultChatModelKey)) {
      setModelKey(defaultChatModelKey);
      return;
    }
    const pro = modelChoices.find((m) => m.model === "deepseek-v4-pro" && m.online);
    const first = modelChoices.find((m) => m.online) ?? modelChoices[0];
    setModelKey((pro ?? first).key);
  }, [modelChoices, modelKey, defaultChatModelKey]);

  // Выбор курса из ?course=... или первого с вопросами
  useEffect(() => {
    if (!courses?.length || courseId !== null) return;
    const fromUrl = Number(searchParams.get("course"));
    const match = courses.find((c) => c.id === fromUrl) ?? courses.find((c) => c.ticket_questions > 0) ?? courses[0];
    if (match) setCourseId(match.id);
  }, [courses, courseId, searchParams]);

  const loadBundle = (cid: number, pickFirst = true) => {
    setLoadingCourse(true);
    api
      .examQuestions(cid)
      .then((b) => {
        setBundle(b);
        if (pickFirst) {
          const first = b.questions.find((q) => q.kind === "ticket" || q.kind === "form") ?? b.questions[0] ?? null;
          setActiveQ(first);
          setResult(null);
          setAnswer("");
        }
      })
      .finally(() => setLoadingCourse(false));
  };

  useEffect(() => {
    if (courseId !== null) loadBundle(courseId, true);
  }, [courseId]);

  if (!courses) return <Loading error={coursesError} />;

  const pickQuestion = (mode: "random" | "weak") => {
    if (!bundle?.questions.length) return;
    const best = bundle.progress.best_by_question;
    let pool = bundle.questions;
    if (mode === "weak") {
      const weak = pool.filter((q) => (best[q.id] ?? 0) < 70);
      if (weak.length) pool = weak;
    }
    const others = pool.filter((q) => q.id !== activeQ?.id);
    const list = others.length ? others : pool;
    const chosen = list[Math.floor(Math.random() * list.length)];
    setActiveQ(chosen);
    setCustomQ("");
    setAnswer("");
    setResult(null);
    setEvalError(null);
  };

  const handleEvaluate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!courseId || submitting) return;
    const questionText = (customQ.trim() || activeQ?.question || "").trim();
    if (!questionText) return;
    setSubmitting(true);
    setEvalError(null);
    const chosenModel = modelChoices.find((m) => m.key === modelKey);
    try {
      const ev = await api.examEvaluate({
        course_id: courseId,
        question: questionText,
        topic: customQ.trim() ? "Свой вопрос" : activeQ?.topic || "Общие вопросы",
        question_id: customQ.trim() ? undefined : activeQ?.id,
        answer,
        provider_id: chosenModel?.providerId ?? null,
        model: chosenModel?.model ?? null,
      });
      setResult(ev);
      const updated = await api.examQuestions(courseId);
      setBundle(updated);
    } catch (err) {
      setEvalError(err instanceof Error ? err.message : "Ошибка проверки ответа");
    } finally {
      setSubmitting(false);
    }
  };

  const filteredQuestions = (bundle?.questions ?? []).filter(
    (q) => kindFilter === "all" || q.kind === kindFilter,
  );

  return (
    <div className="exam-page">
      <div className="section-head">
        <div>
          <h2>Тренажёр к экзамену и коллоквиуму</h2>
          <p className="muted small">
            Реальные билеты, формы и темы курсов. Проверка строго по лекциям преподавателя с цитатами на таймкоды и радаром готовности.
          </p>
        </div>
        <Link to="/knowledge" className="button-link">
          ← База знаний и онтология
        </Link>
      </div>

      <div className="mentor-disclaimer-bar mentor-disclaimer-block">
        <span>
          🛡 <strong>Академический режим наставника:</strong> тренажёр проверяет <em>ваш собственный</em> ответ по лекциям курса и
          даёт наводящие подсказки со ссылками на таймкоды <code>[S1..Sn]</code>, но не генерирует готовые шпаргалки «под копирку» и
          не заменяет оценку преподавателя.
        </span>
      </div>

      <div className="exam-courses">
        {courses.map((c) => (
          <button
            key={c.id}
            type="button"
            className={`exam-course-pill ${c.id === courseId ? "active" : ""}`}
            onClick={() => {
              setCourseId(c.id);
              setSearchParams({ course: String(c.id) }, { replace: true });
            }}
          >
            <strong>{c.short}</strong>
            <span>
              {c.questions_total} вопр.
              {c.attempts_total > 0 ? ` · ${c.avg_score}%` : ""}
            </span>
          </button>
        ))}
      </div>

      {loadingCourse && !bundle && <Loading error={null} />}

      {bundle && (
        <div className="exam-grid">
          <div className="exam-main">
            <div className="card exam-q-card">
              <div className="exam-q-bar">
                <div className="exam-q-actions">
                  <button type="button" onClick={() => pickQuestion("random")}>
                    🎲 Случайный билет
                  </button>
                  <button type="button" onClick={() => pickQuestion("weak")}>
                    🎯 Слабые темы
                  </button>
                  <button type="button" onClick={() => setShowList((v) => !v)}>
                    {showList ? "Скрыть список" : `📋 Все вопросы (${bundle.questions.length})`}
                  </button>
                </div>
                {modelChoices.length > 0 && (
                  <select className="exam-model-sel" value={modelKey} onChange={(e) => setModelKey(e.target.value)}>
                    {modelChoices.map((m) => (
                      <option key={m.key} value={m.key}>
                        {m.online ? "● " : "○ "}
                        {m.label}
                      </option>
                    ))}
                  </select>
                )}
              </div>

              {showList && (
                <div className="exam-q-list-wrap">
                  <div className="tabs">
                    {["all", "ticket", "form", "wiki_topic", "conflict", "glossary"].map((k) => (
                      <button
                        key={k}
                        type="button"
                        className={kindFilter === k ? "active" : ""}
                        onClick={() => setKindFilter(k)}
                      >
                        {k === "all" ? `Все (${bundle.questions.length})` : KIND_LABEL[k as ExamQuestion["kind"]]}
                      </button>
                    ))}
                  </div>
                  <div className="exam-q-list">
                    {filteredQuestions.map((q) => {
                      const best = bundle.progress.best_by_question[q.id];
                      return (
                        <button
                          key={q.id}
                          type="button"
                          className={`exam-q-item ${activeQ?.id === q.id ? "active" : ""}`}
                          onClick={() => {
                            setActiveQ(q);
                            setCustomQ("");
                            setResult(null);
                            setShowList(false);
                          }}
                        >
                          <span className="exam-q-item-text">{q.question}</span>
                          <span className="muted small">
                            {KIND_LABEL[q.kind]}
                            {best !== undefined ? ` · лучший: ${best}%` : ""}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}

              {activeQ && !customQ.trim() && (
                <div className="exam-prompt">
                  <div className="exam-prompt-meta">
                    <span className="badge">{KIND_LABEL[activeQ.kind]}</span>
                    <span className="tag">{activeQ.topic}</span>
                    {activeQ.artifact_id ? (
                      <Link to={`/documents/${activeQ.artifact_id}`} className="small muted">
                        Источник: {activeQ.source_title} ↗
                      </Link>
                    ) : (
                      <span className="small muted">{activeQ.source_title}</span>
                    )}
                  </div>
                  <h3>{activeQ.question}</h3>
                </div>
              )}

              <details className="exam-custom">
                <summary className="small muted">Или введите свой вопрос билета вручную</summary>
                <input
                  type="text"
                  placeholder="Например: В чём разница между чёрным и белым ящиком системы?"
                  value={customQ}
                  onChange={(e) => setCustomQ(e.target.value)}
                />
              </details>

              <form onSubmit={handleEvaluate} className="exam-form">
                <textarea
                  rows={5}
                  placeholder="Напишите свой ответ своими словами — агент проверит его по лекциям и глоссарию курса..."
                  value={answer}
                  onChange={(e) => setAnswer(e.target.value)}
                  disabled={submitting}
                  required
                />
                {evalError && <p className="err small">{evalError}</p>}
                <div className="exam-form-foot">
                  <button type="submit" className="primary" disabled={submitting || answer.trim().length < 10}>
                    {submitting ? "Проверяю по лекциям курса..." : "Проверить ответ"}
                  </button>
                  {activeQ && (
                    <Link
                      to={`/chat?course=${courseId}&skill=exam-prep&q=${encodeURIComponent(`Помоги разобрать экзаменационный вопрос: «${customQ.trim() || activeQ.question}»`)}`}
                      className="button-link"
                    >
                      ✦ Разобрать с агентом
                    </Link>
                  )}
                </div>
              </form>
            </div>

            {result && (
              <div className={`card exam-result exam-verdict-${result.verdict}`}>
                <div className="exam-res-head">
                  <div>
                    <span className={`badge exam-badge-${result.verdict}`}>{VERDICT_LABEL[result.verdict]}</span>
                    <strong className="exam-score">{result.score}%</strong>
                  </div>
                  <span className="muted small">
                    {result.provider} · {result.model}
                  </span>
                </div>
                {result.summary && <p>{result.summary}</p>}
                {result.correct_points.length > 0 && (
                  <div className="exam-points">
                    <h4>✓ Сказано верно</h4>
                    <ul>
                      {result.correct_points.map((p, i) => (
                        <li key={i}>{p}</li>
                      ))}
                    </ul>
                  </div>
                )}
                {result.missing_points.length > 0 && (
                  <div className="exam-points">
                    <h4>✗ Упущено или неточно</h4>
                    <ul>
                      {result.missing_points.map((p, i) => (
                        <li key={i}>{p}</li>
                      ))}
                    </ul>
                  </div>
                )}
                {(result.study_hint || result.model_answer) && (
                  <div className="exam-model-ans">
                    <h4>🧭 Наводящая подсказка и что повторить в лекциях</h4>
                    <p>{result.study_hint || result.model_answer}</p>
                  </div>
                )}
                {result.citations.length > 0 && (
                  <div className="exam-cites">
                    <span className="muted small">Источники из курса:</span>
                    <div className="exam-cite-chips">
                      {result.citations.map((c) => (
                        <Link key={c.id} to={c.url} className="cite-chip" title={c.snippet}>
                          [{c.id}] {c.title}
                        </Link>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>

          <aside className="exam-side">
            <div className="card">
              <h3>Прогресс: {bundle.progress.course_short}</h3>
              <div className="exam-kpis">
                <div>
                  <strong>{bundle.progress.answered_unique}</strong>
                  <span>из {bundle.progress.questions_total}</span>
                </div>
                <div>
                  <strong>{bundle.progress.attempts_total}</strong>
                  <span>попыток</span>
                </div>
                <div>
                  <strong>{bundle.progress.avg_score}%</strong>
                  <span>средний балл</span>
                </div>
              </div>
              {bundle.progress.radar.labels.length >= 3 && (
                <div className="exam-radar-wrap">
                  <ChartBlock raw={JSON.stringify(bundle.progress.radar)} />
                </div>
              )}
              <p className="muted small">
                Прогресс хранится в SQLite-базе агента (<code>data/agent/workspace/exam_progress.db</code>).
              </p>
            </div>

            {bundle.progress.recent_attempts.length > 0 && (
              <div className="card">
                <h3>Недавние ответы</h3>
                <div className="exam-history">
                  {bundle.progress.recent_attempts.slice(0, 6).map((a) => (
                    <div key={a.id} className="exam-hist-row">
                      <div className="exam-hist-top">
                        <span className={`badge exam-badge-${a.verdict}`}>{a.score}%</span>
                        <span className="muted small">{dateTime(a.created_at)}</span>
                      </div>
                      <p className="small">{a.question}</p>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </aside>
        </div>
      )}
    </div>
  );
}
