import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, type Deadline, type GapsReport, type NowPair, type Today } from "../api";
import { DayDigest, UpdateCard, courseFull } from "../cards";
import { CourseTag, DeadlineCard, EventsByDay, Loading, TaskRow, useLoad } from "../components";
import { dateTime, day, time } from "../format";

export default function TodayPage() {
  const { data, error, reload } = useLoad(api.today, []);
  // Раз в минуту: «осталось N минут» должно быть честным
  useEffect(() => {
    const timer = setInterval(reload, 60_000);
    return () => clearInterval(timer);
  }, [reload]);
  if (!data) return <Loading error={error} />;

  return (
    <>
      {data.needs_login.map((s) => (
        <div key={s.type} className="banner-warn">
          {s.name}: вход истёк, новое оттуда не приходит. <Link to="/sources">Войти</Link>
        </div>
      ))}

      <section>
        <h2>Сегодня</h2>
        <NowBlock now={data.now} />
      </section>

      <GapsBlock />

      {data.check.length > 0 && (
        <section>
          <div className="section-head">
            <h2>Возможно, задание: проверь</h2>
            <Link to="/tasks" className="button-link">
              Все задачи →
            </Link>
          </div>
          <p className="muted small">Нейронка не уверена, что это задание. Нажмите «✓ Подтвердить» или «✕» прямо в строке.</p>
          {data.check.map((t) => (
            <TaskRow key={t.id} task={t} onChange={reload} />
          ))}
        </section>
      )}

      <section>
        <h2>Ближайшие события</h2>
        {data.upcoming.length === 0 ? (
          <p className="muted">На неделю вперёд ни пар, ни сроков.</p>
        ) : (
          <EventsByDay events={data.upcoming} />
        )}
      </section>

      <section>
        <h2>Последнее от преподавателей</h2>
        {data.teachers.length === 0 && <p className="muted">За две недели ничего.</p>}
        {data.teachers.map((c, i) => (
          <div key={i} className="teacher-row">
            <div className="teacher-who">
              {/* У курсов, созданных из eLearn, преподаватель может быть неизвестен: тогда название курса */}
              <strong>{c.teacher ?? c.author ?? (c.course ? courseFull(c.course) : "Преподаватель")}</strong>
              <span className="muted small"> · {dateTime(c.at)}</span>
            </div>
            <UpdateCard card={c} />
          </div>
        ))}
      </section>

      <section>
        <div className="section-head">
          <h2>Сводка за {data.day ? day(data.day.day + "T12:00:00+05:00") : "день"}</h2>
          <Link to="/digest" className="button-link">
            Сводка по дням →
          </Link>
        </div>
        {data.day ? <DayDigest digest={data.day} /> : <p className="muted">Пока ничего не произошло.</p>}
      </section>
    </>
  );
}

// Только про сегодняшний день: что идёт, что дальше, или что пары кончились, или выходной
function NowBlock({ now }: { now: Today["now"] }) {
  if (now.state === "free") return <RestDay />;
  return (
    <>
      {now.pair && <NowCard pair={now.pair} state={now.state} />}
      {now.state === "done" && (
        <div className="day-over">
          <span className="day-over-icon">🌙</span>
          <div>
            <strong>Сегодня пар больше нет</strong>
            <div className="muted small">Было пар: {now.pairs_today}. Записи и сводки — в расписании и на страницах курсов.</div>
          </div>
        </div>
      )}
      {now.state === "deadlines" && <div className="muted">Пар сегодня нет, но есть сроки:</div>}
      <TodayDeadlines deadlines={now.deadlines} />
    </>
  );
}

function TodayDeadlines({ deadlines }: { deadlines: Deadline[] }) {
  if (deadlines.length === 0) return null;
  return (
    <div className="today-deadlines">
      {deadlines.map((d) => (
        <DeadlineCard key={d.id} deadline={d} />
      ))}
    </div>
  );
}

function RestDay() {
  return (
    <div className="rest-day">
      <div className="rest-day-emoji">🌿</div>
      <div>
        <div className="rest-day-title">День отдыха</div>
        <div className="rest-day-text">Сегодня ни пар, ни сроков. Можно выдохнуть.</div>
      </div>
    </div>
  );
}

type GapTab = "incomplete" | "recordings" | "unverified" | "sources";

function GapsBlock() {
  const { data } = useLoad(() => api.gaps(), []);
  const [open, setOpen] = useState(false);
  const [tab, setTab] = useState<GapTab>("incomplete");

  const llmPending = data?.llm_pending;
  if (!data || (data.summary.total === 0 && !llmPending?.needs_run)) return null;

  const s = data.summary;
  const pickTab = (t: GapTab) => {
    setTab(t);
    setOpen(true);
  };

  return (
    <section className="card gaps-card">
      <div className="gaps-head">
        <div>
          <h3>🛡 Детектор пробелов и рисков</h3>
          <p className="muted small">
            Система отслеживает неполные задания без деталей/срока, пары без записей и устаревшие каналы.
          </p>
        </div>
        {s.total > 0 && (
          <button type="button" className="small" onClick={() => setOpen((v) => !v)}>
            {open ? "Свернуть" : `Показать (${s.total})`}
          </button>
        )}
      </div>

      {llmPending?.needs_run && (
        <div className="gaps-llm-banner">
          <span>
            ✦ <strong>Нужен разбор нейронкой:</strong>{" "}
            {[
              llmPending.pending_posts_meaningful > 0 ? `новых постов: ${llmPending.pending_posts_meaningful}` : "",
              llmPending.pending_transcripts > 0 ? `расшифровок пар: ${llmPending.pending_transcripts}` : "",
            ]
              .filter(Boolean)
              .join(", ")}
            {llmPending.last_checked_at ? ` · последний раз чекала ${dateTime(llmPending.last_checked_at)}` : ""}
          </span>
          <Link to="/sources" className="button-link small">
            Запустить в Источниках →
          </Link>
        </div>
      )}

      <div className="gaps-pills">
        <button type="button" className={`gap-pill ${open && tab === "incomplete" ? "active" : ""}`} onClick={() => pickTab("incomplete")}>
          ⚠ Без деталей / срока: <strong>{s.incomplete_tasks}</strong>
        </button>
        <button type="button" className={`gap-pill ${open && tab === "recordings" ? "active" : ""}`} onClick={() => pickTab("recordings")}>
          🎬 Пары без записи: <strong>{s.missing_recordings}</strong>
        </button>
        <button type="button" className={`gap-pill ${open && tab === "unverified" ? "active" : ""}`} onClick={() => pickTab("unverified")}>
          ❓ Подтвердить: <strong>{s.unverified_tasks}</strong>
        </button>
        <button type="button" className={`gap-pill ${open && tab === "sources" ? "active" : ""}`} onClick={() => pickTab("sources")}>
          🔌 Каналы: <strong>{s.stale_sources}</strong>
        </button>
      </div>

      {open && <GapsDetails data={data} tab={tab} />}
    </section>
  );
}

function GapsDetails({ data, tab }: { data: GapsReport; tab: GapTab }) {
  if (tab === "incomplete") {
    return (
      <div className="gaps-list">
        {data.incomplete_tasks.length === 0 && <p className="muted small">У всех активных заданий есть срок и описание.</p>}
        {data.incomplete_tasks.map((t) => (
          <div key={t.id} className="gap-row">
            <div>
              <Link to={`/tasks/${t.id}`}>
                <strong>{t.title}</strong>
              </Link>
              <div className="gap-row-meta">
                {t.course && <span className="tag">{t.course.short}</span>}
                {t.reasons.map((r) => (
                  <span key={r} className={`badge gap-badge-${t.severity}`}>
                    {r}
                  </span>
                ))}
              </div>
            </div>
            <Link
              to={`/chat?task=${t.id}&title=${encodeURIComponent(t.title)}${t.course ? `&course=${t.course.id}` : ""}&q=${encodeURIComponent(`Помоги найти недостающие требования, срок или детали для задания «${t.title}» по всем материалам, постам и расшифровкам курса. Если данных нет — сформулируй короткий вежливый вопрос в чат группы или преподавателю.`)}`}
              className="button-link small"
            >
              ✦ Найти детали / вопрос в чат
            </Link>
          </div>
        ))}
      </div>
    );
  }

  if (tab === "recordings") {
    return (
      <div className="gaps-list">
        {data.missing_recordings.length === 0 && <p className="muted small">Для всех прошедших пар за 4 недели есть записи.</p>}
        {data.missing_recordings.map((ev) => (
          <div key={ev.id} className="gap-row">
            <div>
              <strong>{ev.title}</strong>
              <div className="gap-row-meta muted small">
                {ev.course && <span className="tag">{ev.course.short}</span>}
                {ev.starts_at && <span>{dateTime(ev.starts_at)}</span>}
                {ev.teacher && <span>· {ev.teacher}</span>}
              </div>
            </div>
            <Link to={ev.course ? `/courses/${ev.course.id}` : "/schedule"} className="button-link small">
              Загрузить запись →
            </Link>
          </div>
        ))}
      </div>
    );
  }

  if (tab === "unverified") {
    return (
      <div className="gaps-list">
        {data.unverified_tasks.length === 0 && <p className="muted small">Сомнительных находок нет.</p>}
        {data.unverified_tasks.map((t) => (
          <div key={t.id} className="gap-row">
            <div>
              <Link to={`/tasks/${t.id}`}>
                <strong>{t.title}</strong>
              </Link>
              <div className="gap-row-meta muted small">
                {t.course && <span className="tag">{t.course.short}</span>}
                {t.confidence !== null && <span>уверенность {Math.round(t.confidence * 100)}%</span>}
              </div>
            </div>
            <Link to={`/tasks/${t.id}`} className="button-link small">
              Проверить →
            </Link>
          </div>
        ))}
      </div>
    );
  }

  return (
    <div className="gaps-list">
      {data.stale_sources.length === 0 && <p className="muted small">Все источники актуальны.</p>}
      {data.stale_sources.map((src) => (
        <div key={src.id} className="gap-row">
          <div>
            <strong>{src.name}</strong>
            <div className="gap-row-meta muted small">
              <span className="tag">{src.type}</span>
              <span className="badge gap-badge-high">{src.reason}</span>
            </div>
          </div>
          <Link to="/sources" className="button-link small">
            Обновить →
          </Link>
        </div>
      ))}
    </div>
  );
}

function NowCard({ pair, state }: { pair: NowPair; state: string }) {
  return (
    <div className={`now now-${state}`}>
      <div className="now-when">
        {state === "current" ? `Идёт, осталось ${pair.minutes_left} мин` : `Через ${pair.minutes_to_start} мин, в ${time(pair.starts_at)}`}
      </div>
      <div className="now-title">
        {pair.title} <CourseTag course={pair.course} />
      </div>
      <div className="muted">
        {time(pair.starts_at)}–{pair.ends_at && time(pair.ends_at)} · {pair.location ?? "место не указано"}
        {pair.teacher && ` · ${pair.teacher}`}
      </div>
      {pair.alert && <div className="now-alert">🔔 {pair.alert}</div>}
      <div className="now-actions">
        {pair.join_url && (
          <a className="button-link primary" href={pair.join_url} target="_blank" rel="noreferrer">
            Подключиться
          </a>
        )}
        {pair.course && <Link to={`/courses/${pair.course.id}`}>Курс</Link>}
      </div>
    </div>
  );
}
