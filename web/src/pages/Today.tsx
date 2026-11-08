import { useEffect } from "react";
import { Link } from "react-router-dom";
import { api, type NowPair } from "../api";
import { DayDigest, UpdateCard, courseFull } from "../cards";
import { CourseTag, Loading, useLoad } from "../components";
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
      <section>
        <h2>Прямо сейчас</h2>
        {data.now.pair ? (
          <NowCard pair={data.now.pair} state={data.now.state} />
        ) : data.now.next_day ? (
          <div className="card">
            <div className="muted small">Сегодня пар больше нет. {day(data.now.next_day.pairs[0].starts_at)}:</div>
            {data.now.next_day.pairs.map((p) => (
              <div key={p.id}>
                <strong>{time(p.starts_at)}</strong> {p.title} <CourseTag course={p.course} />
                <span className="muted"> · {p.location ?? "место не указано"}</span>
              </div>
            ))}
          </div>
        ) : (
          <p className="muted">Пар в расписании нет.</p>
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

function NowCard({ pair, state }: { pair: NowPair; state: string }) {
  return (
    <div className={`now now-${state}`}>
      <div className="now-when">
        {state === "current"
          ? `Идёт, осталось ${pair.minutes_left} мин`
          : `Через ${pair.minutes_to_start} мин, в ${time(pair.starts_at)}`}
      </div>
      <div className="now-title">
        {pair.title} <CourseTag course={pair.course} />
      </div>
      <div className="muted">
        {time(pair.starts_at)}–{pair.ends_at && time(pair.ends_at)} · {pair.location ?? "место не указано"}
        {pair.teacher && ` · ${pair.teacher}`}
      </div>
      {pair.alerts?.map((a, i) => (
        <div key={i} className="now-alert">
          🔔 {a.title}
        </div>
      ))}
      <div className="now-actions">
        {pair.join_url && (
          <a className="button-link primary" href={pair.join_url} target="_blank" rel="noreferrer">
            Подключиться
          </a>
        )}
        {pair.course && <Link to={`/courses/${pair.course.id}`}>Курс</Link>}
        {pair.last_recording && (
          <Link to={`/recordings/${pair.last_recording.id}`}>
            Прошлая запись{pair.last_recording.start && `, ${day(pair.last_recording.start)}`}
          </Link>
        )}
      </div>
    </div>
  );
}
