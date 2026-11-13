import { useState } from "react";
import { Link } from "react-router-dom";
import { fileUrl, type Card, type CourseRef, type DigestDay } from "./api";
import { CourseTag } from "./components";
import { OriginButton, OriginalLink } from "./origin";
import { dateTime, day, duration, time } from "./format";

const ICON: Record<Card["kind"], string> = {
  recording: "🎬",
  assignment: "📝",
  assignment_changed: "✏️",
  announcement: "📢",
  files: "📄",
  alert: "🔔",
  teacher_message: "💬",
};

const LABEL: Record<Card["kind"], string> = {
  recording: "Запись пары",
  assignment: "Новое задание",
  assignment_changed: "Задание изменилось",
  announcement: "Объявление",
  files: "Файлы",
  alert: "Оповещение",
  teacher_message: "Сообщение преподавателя",
};

export const courseFull = (c: CourseRef) => (c.short && c.short !== c.name ? `${c.name} (${c.short})` : c.name);

// Одна карточка «что произошло»
export function UpdateCard({ card, showCourse = true, showDay = false }: { card: Card; showCourse?: boolean; showDay?: boolean }) {
  const [open, setOpen] = useState(false);
  const when = showDay ? dateTime(card.at) : time(card.at);
  return (
    <article className={`ucard ucard-${card.kind}`}>
      <div className="ucard-head">
        <span className="ucard-icon">{ICON[card.kind]}</span>
        <span className="ucard-label">{LABEL[card.kind]}</span>
        {showCourse && card.kind === "alert" && card.courses
          ? card.courses.map((c) => <CourseTag key={c.id} course={c} />)
          : showCourse && card.course && <CourseTag course={card.course} />}
        <span className="muted small">{when}</span>
      </div>
      <div className="ucard-title">
        {card.target?.type === "recording" ? (
          <Link to={`/recordings/${card.target.id}`}>
            {card.title}, {day(card.at)}
          </Link>
        ) : card.target?.type === "post" ? (
          <>
            <Link to={`/posts/${card.target.id}`}>{card.title}</Link> <OriginalLink url={card.target.url} />
          </>
        ) : card.target?.type === "url" && card.target.url ? (
          <a href={card.target.url} target="_blank" rel="noreferrer">
            {card.title}
          </a>
        ) : (
          card.title
        )}
      </div>
      {card.kind === "recording" && card.duration_s && <div className="muted small">{duration(card.duration_s)}</div>}
      {card.due && <div className="small">Срок сдачи: {dateTime(card.due)}</div>}
      {card.changes?.map((ch, i) =>
        ch.field === "срок" ? (
          <div key={i} className="small warn">
            Срок перенесён: {ch.before ? dateTime(ch.before) : "не было"} → {ch.after ? dateTime(ch.after) : "убран"}
          </div>
        ) : (
          <div key={i} className="small warn">Изменилось {ch.field}</div>
        ),
      )}
      {card.text && <div className="ucard-text">{card.text}</div>}
      {card.author && card.kind !== "announcement" && <div className="muted small">{card.author}</div>}
      {card.kind === "files" && card.files && (
        <>
          {card.folder && <div className="muted small">{card.folder}</div>}
          {(card.files.length === 1 || open) &&
            card.files.map((f) => (
              <div key={f.id} className="small">
                <a href={fileUrl(f.id)} target="_blank" rel="noreferrer">
                  {f.title}
                </a>{" "}
                <OriginButton kind="artifact" id={f.id} />
              </div>
            ))}
          {card.files.length > 1 && (
            <button className="link small" onClick={() => setOpen(!open)}>
              {open ? "свернуть" : "показать файлы"}
            </button>
          )}
        </>
      )}
      {card.links && card.links.some((l) => l.kind === "bbb" || l.kind === "tolk") && (
        <div className="small">
          {card.links
            .filter((l) => l.kind === "bbb" || l.kind === "tolk")
            .map((l) => (
              <a key={l.url} href={l.url} target="_blank" rel="noreferrer">
                ссылка на встречу
              </a>
            ))}
        </div>
      )}
    </article>
  );
}

// Сводка одного дня: по курсам
export function DayDigest({ digest }: { digest: DigestDay }) {
  return (
    <section className="digest-day">
      <h3>
        {day(digest.day + "T12:00:00+05:00")} <span className="muted small">· событий {digest.count}</span>
      </h3>
      {digest.groups.map((g) => (
        <div key={g.course?.id ?? "none"} className="digest-group">
          <div className="digest-course">{g.course ? courseFull(g.course) : "Без курса"}</div>
          {g.cards.map((c, i) => (
            <UpdateCard key={i} card={c} showCourse={c.kind === "alert"} />
          ))}
        </div>
      ))}
    </section>
  );
}
