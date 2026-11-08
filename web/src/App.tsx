import { Link, NavLink, Route, Routes } from "react-router-dom";
import CoursePage from "./pages/Course";
import CoursesPage from "./pages/Courses";
import DigestPage from "./pages/Digest";
import RecordingPage from "./pages/Recording";
import SchedulePage from "./pages/Schedule";
import SourcesPage from "./pages/Sources";
import TodayPage from "./pages/Today";

const NAV = [
  { to: "/", label: "Сегодня" },
  { to: "/courses", label: "Курсы" },
  { to: "/schedule", label: "Расписание" },
];

export default function App() {
  return (
    <div className="app">
      <header className="top">
        <span className="brand">Монитор</span>
        <nav>
          {NAV.map((n) => (
            <NavLink key={n.to} to={n.to} end={n.to === "/"}>
              {n.label}
            </NavLink>
          ))}
        </nav>
      </header>
      <main>
        <Routes>
          <Route path="/" element={<TodayPage />} />
          <Route path="/digest" element={<DigestPage />} />
          <Route path="/courses" element={<CoursesPage />} />
          <Route path="/courses/:id" element={<CoursePage />} />
          <Route path="/recordings/:id" element={<RecordingPage />} />
          <Route path="/schedule" element={<SchedulePage />} />
          <Route path="/sources" element={<SourcesPage />} />
          <Route path="*" element={<p className="muted">Такой страницы нет.</p>} />
        </Routes>
      </main>
      <footer className="foot">
        <Link to="/sources">Состояние источников</Link>
      </footer>
    </div>
  );
}
