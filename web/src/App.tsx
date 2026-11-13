import { Link, NavLink, Route, Routes } from "react-router-dom";
import CoursePage from "./pages/Course";
import CoursesPage from "./pages/Courses";
import DocumentPage from "./pages/Document";
import FolderPage from "./pages/Folder";
import PostPage from "./pages/Post";
import DigestPage from "./pages/Digest";
import RecordingPage from "./pages/Recording";
import SearchPage, { SearchBox } from "./pages/Search";
import SchedulePage from "./pages/Schedule";
import SourcesPage from "./pages/Sources";
import TodayPage from "./pages/Today";
import TasksPage, { TaskPage } from "./pages/Tasks";
import { AccessDialog } from "./access";

const NAV = [
  { to: "/", label: "Сегодня" },
  { to: "/tasks", label: "Задачи" },
  { to: "/courses", label: "Курсы" },
  { to: "/schedule", label: "Расписание" },
];

export default function App() {
  return (
    <div className="app">
      <header className="top">
        <Link to="/" className="brand">
          Монитор
        </Link>
        <nav>
          {NAV.map((n) => (
            <NavLink key={n.to} to={n.to} end={n.to === "/"}>
              {n.label}
            </NavLink>
          ))}
        </nav>
        <SearchBox />
      </header>
      <main>
        <Routes>
          <Route path="/" element={<TodayPage />} />
          <Route path="/digest" element={<DigestPage />} />
          <Route path="/tasks" element={<TasksPage />} />
          <Route path="/tasks/:id" element={<TaskPage />} />
          <Route path="/courses" element={<CoursesPage />} />
          <Route path="/courses/:id" element={<CoursePage />} />
          <Route path="/recordings/:id" element={<RecordingPage />} />
          <Route path="/schedule" element={<SchedulePage />} />
          <Route path="/documents/:id" element={<DocumentPage />} />
          <Route path="/posts/:id" element={<PostPage />} />
          <Route path="/folders/:id" element={<FolderPage />} />
          <Route path="/search" element={<SearchPage />} />
          <Route path="/sources" element={<SourcesPage />} />
          <Route path="*" element={<p className="muted">Такой страницы нет.</p>} />
        </Routes>
      </main>
      <footer className="foot">
        <Link to="/sources">Источники и доступы</Link>
      </footer>
      <AccessDialog />
    </div>
  );
}
