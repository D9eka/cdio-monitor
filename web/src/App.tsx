import { Link, NavLink, Route, Routes, useLocation } from "react-router-dom";
import CoursePage from "./pages/Course";
import CoursesPage from "./pages/Courses";
import ChatPage from "./pages/Chat";
import DocumentPage from "./pages/Document";
import ExamPage from "./pages/Exam";
import FolderPage from "./pages/Folder";
import KnowledgePage from "./pages/Knowledge";
import PostPage from "./pages/Post";
import DigestPage from "./pages/Digest";
import RecordingPage from "./pages/Recording";
import SearchPage, { SearchBox } from "./pages/Search";
import SchedulePage from "./pages/Schedule";
import SourcesPage from "./pages/Sources";
import TodayPage from "./pages/Today";
import TasksPage, { TaskPage } from "./pages/Tasks";
import GroupPage, { JoinPage, LoginPage, NoGroupPage } from "./pages/Group";
import { AccessDialog } from "./access";
import { Loading } from "./components";
import { MeProvider, useMe, useSteward } from "./session";

const NAV = [
  { to: "/", label: "Сегодня" },
  { to: "/tasks", label: "Задачи" },
  { to: "/courses", label: "Курсы" },
  { to: "/schedule", label: "Расписание" },
  { to: "/knowledge", label: "Знания" },
  { to: "/exam", label: "Экзамен" },
  { to: "/chat", label: "Агент" },
];

export default function App() {
  return (
    <MeProvider>
      <Shell />
    </MeProvider>
  );
}

// Сайт для группы: без входа — страница входа, без группы — «попросите приглашение»
function Shell() {
  const { me } = useMe();
  const path = useLocation().pathname;
  if (!me) return <Loading error={null} />;
  if (path.startsWith("/join/")) return <JoinPage />;
  if (me.public && !me.user) return <LoginPage />;
  if (me.public && !me.group) return <NoGroupPage />;
  return <Site />;
}

function Site() {
  const { me } = useMe();
  const steward = useSteward();
  const isChat = useLocation().pathname.startsWith("/chat");
  return (
    <div className={`app ${isChat ? "app-chat" : ""}`}>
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
        {me?.public && me.user && (
          <Link to="/group" className="me-chip" title={me.group?.name}>
            {me.user.photo ? <img className="avatar" src={me.user.photo} alt="" /> : <span className="avatar avatar-empty">{me.user.name[0]}</span>}
            <span className="me-name">{me.user.name}</span>
          </Link>
        )}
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
          <Route path="/knowledge" element={<KnowledgePage />} />
          <Route path="/exam" element={<ExamPage />} />
          <Route path="/chat" element={<ChatPage />} />
          <Route path="/documents/:id" element={<DocumentPage />} />
          <Route path="/posts/:id" element={<PostPage />} />
          <Route path="/folders/:id" element={<FolderPage />} />
          <Route path="/search" element={<SearchPage />} />
          <Route path="/sources" element={<SourcesPage />} />
          <Route path="/group" element={<GroupPage />} />
          <Route path="/login" element={<LoginPage />} />
          <Route path="*" element={<p className="muted">Такой страницы нет.</p>} />
        </Routes>
      </main>
      {!isChat && (
        <footer className="foot">
          <Link to="/sources">{steward ? "Источники и доступы" : "Источники"}</Link>
          {" · "}
          <Link to="/group">Группа</Link>
        </footer>
      )}
      {steward && <AccessDialog />}
    </div>
  );
}
