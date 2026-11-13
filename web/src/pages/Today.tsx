import { useEffect } from "react";
import { Link } from "react-router-dom";
import { api, type Deadline, type NowPair, type Today } from "../api";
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
          {s.name}: вход истёк, новое оттуда не приходит. Выполните <code>{s.command}</code>
        </div>
      ))}

      <section>
        <h2>Сегодня</h2>
        <NowBlock now={data.now} />
      </section>

      {data.check.length > 0 && (
        <section>
          <div className="section-head">
            <h2>Возможно, задание: проверь</h2>
            <Link to="/tasks" className="button-link">
              Все задачи →
            </Link>
          </div>
          <p className="muted small">Нейронка не уверена, что это задание. Откройте и отметьте «Задание» или «Не задание».</p>
          {data.check.map((t) => (
            <TaskRow key={t.id} task={t} />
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
