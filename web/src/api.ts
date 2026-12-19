// Типы ответов API (src/monitor/api/routes.py) и запросы к нему

export type CourseRef = { id: number; key: string | null; name: string; short: string };

export type Item = {
  id: number;
  kind: string;
  source: { type: string; name: string } | null;
  course: CourseRef | null;
  author: string | null;
  text: string;
  url: string | null;
  created_at: string;
  links: { url: string; kind: string; status: string }[];
  files: ArtifactInfo[];
  analysis?: Analysis | null;
  edited_at: string | null;
  revisions?: number; // версий поста; больше 1 — его правили
};

// Что поняла нейронка о посте
export type Analysis = {
  kind: "assignment" | "deadline" | "material" | "announcement" | "question" | "noise";
  summary: string | null;
  tasks: number[];
  course_guessed: boolean;
};

export const KIND_LABEL: Record<Analysis["kind"], string> = {
  assignment: "задание",
  deadline: "срок",
  material: "материал",
  announcement: "объявление",
  question: "вопрос",
  noise: "болтовня",
};

export type TaskStatus = "open" | "maybe" | "done" | "dismissed";

export type TaskSourceBadge = {
  kind: string;
  label: string;
  title: string;
  href: string | null;
};

export type TaskSourceRef =
  | {
      kind: "post";
      channel?: string;
      badge?: string;
      href?: string;
      item_id: number;
      quote: string | null;
      where: string | null;
      author: string | null;
      at: string | null;
      url: string | null;
    }
  | {
      kind: "recording";
      channel?: string;
      badge?: string;
      href?: string;
      artifact_id: number;
      t: number | null;
      quote: string | null;
      where: string | null;
      at: string | null;
    }
  | {
      kind: "document";
      channel?: string;
      file_type?: string;
      badge?: string;
      href?: string;
      artifact_id: number;
      page?: number | null;
      slide?: number | null;
      downloadable?: boolean;
      via_item_id?: number | null;
      quote: string | null;
      where: string | null;
      at: string | null;
    }
  | {
      kind: "web";
      channel?: string;
      badge?: string;
      href?: string;
      artifact_id: number;
      via_item_id?: number | null;
      quote: string | null;
      where: string | null;
      at: string | null;
      url?: string | null;
    };

// Кто вошёл и в какой группе (этап 12). public=false — сайт только для этого ПК, входа нет
export type UserRef = { id: number; name: string; photo: string | null };
export type Me = {
  user: UserRef | null;
  public: boolean;
  role?: "steward" | "student" | null;
  group?: { id: number; name: string } | null;
  login?: string;
};

export type ChangeReq = {
  id: number;
  target: "task" | "event";
  target_id: number;
  title: string | null;
  author: { id: number; name: string } | null;
  fields: Record<string, unknown>;
  base: Record<string, unknown>;
  note: string | null;
  status: "open" | "accepted" | "rejected";
  created_at: string;
};

export type GroupInfo = {
  id: number;
  name: string;
  role: "steward" | "student";
  me: number;
  public: boolean;
  members: (UserRef & { role: "steward" | "student"; joined_at: string })[];
  invites?: { code: string; url: string; role: string; expires_at: string; uses: number; max_uses: number }[];
  requests?: ChangeReq[];
};

export type Task = {
  id: number;
  title: string;
  status: TaskStatus;
  confidence: number | null;
  confirmed?: boolean;
  course: CourseRef | null;
  deadline: string | null;
  passed: boolean;
  deadline_text: string | null;
  deadline_from: "elearn" | "llm" | "manual" | "mine" | null;
  submit: string | null;
  edited: string[];
  origin: "llm" | "manual";
  steps_done: number;
  steps_total: number;
  created_at: string;
  source_badges?: TaskSourceBadge[];
  source_preview?: {
    kind: string;
    where: string | null;
    author: string | null;
    quote: string | null;
  } | null;
  personal?: boolean; // своя задача участника, группа её не видит
  mine?: string[]; // поля, поправленные у себя (поверх общей задачи группы)
  group_status?: TaskStatus;
  sources_count?: number;
  source_at?: string | null; // когда задачу дали: дата поста или пары
  first_source?:
    | { kind: "post"; item_id: number }
    | { kind: "recording"; artifact_id: number; t: number | null }
    | { kind: "document" | "web"; artifact_id: number }
    | null;
};

export type TaskFull = Task & {
  description: string | null;
  steps: { id: number; text: string; done: boolean }[];
  sources: TaskSourceRef[];
  official_deadline_source?: {
    title: string;
    where: string;
    url: string | null;
    due_at: string;
  } | null;
};

export type ArtifactInfo = {
  id: number;
  kind: string;
  title: string | null;
  size: number | null;
  status: string;
  removed: boolean;
  modified_at: string | null;
  downloadable: boolean;
  text_status?: string | null;
  course: CourseRef | null;
};

export type Pair = {
  id: number;
  title: string;
  location: string | null;
  teacher: string | null;
  manual: boolean;
  status: "ok" | "cancelled" | "removed" | "conflict";
  mine?: boolean; // правка только у вас
  starts_at: string;
  ends_at: string | null;
  course: CourseRef | null;
  edited: boolean;
  alert?: string | null;
  kind: "pair";
  state: "past" | "current" | "upcoming";
  online: boolean;
  recording: RecordingBrief | null;
  // Есть в подробностях пары (/api/pairs/{id}), у текущей пары и в расписании курса
  join_url?: string | null;
  summary?: Card[];
};

export type RecordingBrief = {
  id: number;
  title: string | null;
  start: string | null;
  duration_s: number | null;
  slides: number;
  transcript: boolean;
  markers: number;
};

export type Deadline = {
  kind: "deadline";
  id: number;
  title: string;
  due_at: string;
  course: CourseRef | null;
  url: string | null;
  status: Pair["status"];
  manual: boolean;
  edited: boolean;
  passed: boolean;
  moved_from: string | null;
  post_id: number | null; // наша копия задания, откуда срок
  task_id: number | null; // задача, к которой срок
  check: boolean; // срок поняла нейронка не уверенно: проверь
  mine?: boolean; // изменено у вас
  recording: { id: number; t: number | null } | null; // срок прозвучал на паре
};

export type CalendarEvent = Pair | Deadline;
export const eventTime = (e: CalendarEvent) => (e.kind === "pair" ? e.starts_at : e.due_at);

export type Week = { bells: { n: number; start: string; end: string }[]; pairs: Pair[]; deadlines: Deadline[] };

export type Card = {
  kind: "recording" | "assignment" | "assignment_changed" | "announcement" | "files" | "alert" | "teacher_message";
  at: string;
  day: string;
  course: CourseRef | null;
  courses?: CourseRef[];
  title: string;
  teacher: string | null;
  author?: string | null;
  text?: string;
  due?: string | null;
  changes?: { field: string; before?: string | null; after?: string | null }[];
  duration_s?: number | null;
  folder?: string | null;
  updated?: boolean;
  files?: { id: number; title: string; size: number | null }[];
  links?: { url: string; kind: string }[];
  target?: { type: "recording"; id: number } | { type: "post"; id: number; url: string | null } | { type: "url"; url: string | null };
};

export type DigestDay = { day: string; count: number; groups: { course: CourseRef | null; cards: Card[] }[] };

export type NowPair = Pair & { minutes_left: number; minutes_to_start: number };

export type Today = {
  now: {
    state: "current" | "next" | "done" | "deadlines" | "free";
    pair: NowPair | null;
    pairs_today: number;
    deadlines: Deadline[];
  };
  upcoming: CalendarEvent[];
  teachers: Card[];
  day: DigestDay | null;
  needs_login: { type: string; name: string; command: string | null }[];
  check: Task[]; // «возможно, задание»: проверь
};

export type CourseStatus = "active" | "archive" | "ignore";

export type CourseSummary = CourseRef & {
  teacher: string | null;
  status: CourseStatus;
  items: number;
  files: number;
  recordings: number;
  upcoming_pairs: number;
};

export type VideoCategory = "pair" | "material" | "consultation" | "other";

export const VIDEO_CATEGORY_LABEL: Record<VideoCategory, string> = {
  pair: "Запись пары",
  material: "Лекция / материал",
  consultation: "Консультация",
  other: "Другое",
};

export type TranscribeLanguage = "ru" | "auto" | "en";

export type TranscribeState = {
  folder_id: number;
  title: string;
  status: "queued" | "running" | "done" | "failed";
  stage: "queued" | "downloading" | "compressing" | "extracting" | "transcribing" | "done" | "failed";
  progress: number | null;
  language: string;
  error: string | null;
  updated_at: string;
};

export type RecordingSummaryData = {
  v: number;
  sha: string | null;
  model: string;
  overview: string;
  chapters: { t: number; title: string }[];
  key_points: string[];
  terms: string[];
  at: string;
};

export type RecordingSummary = ArtifactInfo & {
  start: string | null;
  duration_s: number | null;
  category?: VideoCategory | null;
  event_id?: number | null;
  transcript_status?: string | null;
  transcribing?: TranscribeState | null;
};

export type CourseDetail = CourseRef & {
  teacher: string | null;
  status: CourseStatus;
  status_config: CourseStatus;
  pairs: Pair[];
  deadlines: Deadline[];
  recordings: RecordingSummary[];
  videos: RecordingSummary[]; // видео по ссылкам и доп. видео курса
  tasks: Task[];
};

export type MaterialGroup = { group: string; files: ArtifactInfo[] };

export type Recording = RecordingSummary & {
  playback: string | null;
  videos: ArtifactInfo[];
  slides: { id: number; n: number; shown: [number, number][]; text_id: number | null }[];
  transcript: Transcript | null;
  summary: RecordingSummaryData | null;
  pair: { id: number; title: string; starts_at: string } | null;
  external: { site: string; url: string; uploader: string | null; published: string | null; description: string; language: string | null } | null;
  upload: { filename?: string; url?: string; uploaded_at: string; language?: string; size?: number } | null;
  thumbnail_id: number | null;
  save: { status: "queued" | "saving" | "done" | "failed"; requested_at?: string; error?: string; by?: "user" | "llm"; reason?: string } | null;
  whisper_available: boolean;
  llm_available: boolean;
};

export type SourceRow = {
  id: number;
  type: string;
  type_title: string;
  name: string;
  status: string | null;
  last_synced_at: string | null;
  items: number;
  courses: CourseRef[];
  topics: boolean; // курс задан по темам чата (в sources.yaml)
  origin: "site" | "config";
  paused: boolean;
  url: string | null;
  syncing: { status: "running" | "done" | "failed"; items?: number; error?: string | null } | null;
  note: string | null; // что источник не может забрать и почему
};

export type SourceType = {
  type: string;
  title: string;
  help: string;
  access: "browser" | "token" | "command" | null;
  fields: { name: string; title: string; description: string | null; required: boolean; type: "text" | "number" }[];
};

export type Access = {
  kind: "elearn" | "lk" | "kontur" | "vk" | "vk_user" | "telegram";
  title: string;
  state: "ok" | "expired" | "missing";
  method: "browser" | "token" | "command" | "vk_login";
  app_id?: string | null; // vk_user: ID приложения ВК
  has_https_callback?: boolean;
  help_links?: { label: string; url: string }[];
  note: string | null;
  needed: boolean; // есть источники, которым этот доступ нужен
  login: { status: "idle" | "running" | "done" | "failed"; error: string | null };
};

// Подпись источника записи
export const SOURCE_TITLE: Record<string, string> = { telegram: "Telegram", elearn: "eLearn", vk: "ВК", lk: "ЛК УрФУ", yadisk: "Яндекс.Диск" };

export type LlmJobState = {
  status: "running" | "done" | "failed";
  stage: "posts" | "documents" | "transcripts" | "consolidate" | "done" | "failed";
  done: number;
  total: number;
  posts_done: number;
  documents_done?: number;
  transcripts_done: number;
  tasks: number;
  merged_dropped?: number;
  assigned_courses?: number;
  dismissed?: number;
  failed: number;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
};

export type LlmResetPreview = {
  manual_tasks: number;
  confirmed_llm_tasks: number;
  kept_total: number;
  unconfirmed_llm_tasks: number;
  analyzed_items: number;
  analyzed_recordings: number;
  analyzed_documents: number;
  cached_runs: number;
};

export type LlmResetResult = {
  backup_path: string | null;
  deleted_tasks: number;
  kept_confirmed_tasks: number;
  kept_manual_tasks: number;
  reset_items: number;
  reset_recordings: number;
  reset_documents: number;
  deleted_llm_events: number;
  deleted_llm_runs: number;
};

export type LlmSummaryStatus = {
  configured: boolean;
  model: string | null;
  provider_id?: string | null;
  provider_name?: string | null;
  is_local?: boolean;
  last_checked_at: string | null;
  last_status: string | null;
  needs_run: boolean;
  pending_posts: number;
  pending_posts_meaningful: number;
  pending_transcripts: number;
  pending_documents?: number;
  new_items_since: number;
  new_artifacts_since: number;
  processed_posts: number;
  processed_transcripts: number;
  processed_documents?: number;
  reset_preview?: LlmResetPreview;
  wiki_updated_at: string | null;
  wiki_lectures_done: number;
  wiki_lectures_total: number;
  wiki_lectures_pending: number;
  job: LlmJobState | null;
};

export type LinksJobState = {
  status: "running" | "done" | "failed";
  stage: string;
  resolved: number;
  failed: number;
  skipped: number;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
};

export type LinksPrompt = {
  new_count: number;
  failed_count: number;
  auto_resolve_links: boolean;
  job: LinksJobState | null;
};

export type SourcesStatus = {
  llm_summary: LlmSummaryStatus;
  links_prompt?: LinksPrompt;
  sources: SourceRow[];
  links: { kind: string; status: string; count: number }[];
  files: { origin: string; status: string; count: number }[];
  texts: { status: string; count: number }[];
  transcripts: { status: string; count: number; hours: number }[];
  transcribe_queue: TranscribeState[];
  recent_uploads: RecordingSummary[];
  whisper_available: boolean;
};

export type SyncJob = {
  name: string;
  title: string;
  every_minutes: number;
  last_started: string | null;
  last_finished: string | null;
  ok: boolean | null;
  result: string | null;
  running: boolean;
  next_run: string | null;
};

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(path, init);
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({}));
    throw new Error(body.detail ?? `Ошибка ${resp.status}`);
  }
  return resp.json() as Promise<T>;
}

const post = <T>(path: string, body?: unknown) =>
  request<T>(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body ?? {}) });
const patch = <T>(path: string, body: unknown) =>
  request<T>(path, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

export const api = {
  me: () => request<Me>("/api/me"),
  editMe: (name: string) => patch<UserRef>("/api/me", { name }),
  uploadPhoto: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    return request<UserRef>("/api/me/photo", { method: "POST", body: form });
  },
  logout: () => request("/api/auth/logout", { method: "POST" }).catch(() => undefined),
  join: (code: string) => post<{ group_id: number; role: string }>(`/api/join/${code}`),
  group: () => request<GroupInfo>("/api/group"),
  renameGroup: (name: string) => patch("/api/group", { name }),
  createInvite: (role: "student" | "steward" = "student") => post<{ code: string }>("/api/group/invites", { role }),
  revokeInvite: (code: string) => request(`/api/group/invites/${code}`, { method: "DELETE" }),
  setMemberRole: (id: number, role: string) => patch(`/api/group/members/${id}`, { role }),
  removeMember: (id: number) => request(`/api/group/members/${id}`, { method: "DELETE" }),
  propose: (body: { target: "task" | "event"; target_id: number; fields: Record<string, unknown>; note?: string }) =>
    post<ChangeReq>("/api/changes", body),
  acceptChange: (id: number) => post<ChangeReq>(`/api/changes/${id}/accept`),
  rejectChange: (id: number) => post<ChangeReq>(`/api/changes/${id}/reject`),
  today: () => request<Today>("/api/today"),
  tasks: (courseId?: number) => request<Task[]>(`/api/tasks${courseId ? `?course_id=${courseId}` : ""}`),
  task: (id: number) => request<TaskFull>(`/api/tasks/${id}`),
  editTask: (
    id: number,
    body: Partial<{
      title: string;
      description: string;
      deadline: string;
      clear_deadline: boolean;
      status: TaskStatus;
      course_id: number;
      confirmed: boolean;
      reset: string[];
    }>,
  ) => patch<TaskFull>(`/api/tasks/${id}`, body),
  addTask: (body: { title: string; course_id?: number; deadline?: string; description?: string }) => post<TaskFull>("/api/tasks", body),
  addStep: (taskId: number, text: string) => post<TaskFull>(`/api/tasks/${taskId}/steps`, { text }),
  editStep: (id: number, body: { done?: boolean; text?: string }) => patch<TaskFull>(`/api/steps/${id}`, body),
  deleteStep: (id: number) => request<TaskFull>(`/api/steps/${id}`, { method: "DELETE" }),
  courses: () => request<CourseSummary[]>("/api/courses"),
  course: (id: number) => request<CourseDetail>(`/api/courses/${id}`),
  feed: (id: number, offset: number) => request<{ total: number; items: Item[] }>(`/api/courses/${id}/feed?offset=${offset}`),
  materials: (id: number) => request<MaterialGroup[]>(`/api/courses/${id}/materials`),
  recording: (id: number) => request<Recording>(`/api/recordings/${id}`),
  schedule: (start: string, days = 7) => request<Week>(`/api/schedule?start=${start}&days=${days}`),
  saveVideo: (id: number) => post<{ save: Recording["save"]; started: boolean }>(`/api/recordings/${id}/save`),
  uploadRecording: (
    file: File,
    opts: {
      title?: string;
      course_id?: number;
      event_id?: number;
      category?: VideoCategory;
      language?: TranscribeLanguage;
      compress?: boolean;
      transcribe_now?: boolean;
    },
    onProgress?: (pct: number) => void,
  ) =>
    new Promise<{ id: number; title: string; transcribing: TranscribeState }>((resolve, reject) => {
      const form = new FormData();
      form.append("file", file);
      if (opts.title) form.append("title", opts.title);
      if (opts.course_id != null) form.append("course_id", String(opts.course_id));
      if (opts.event_id != null) form.append("event_id", String(opts.event_id));
      if (opts.category) form.append("category", opts.category);
      if (opts.language) form.append("language", opts.language);
      form.append("compress", String(opts.compress ?? true));
      form.append("transcribe_now", String(opts.transcribe_now ?? true));
      const xhr = new XMLHttpRequest();
      xhr.open("POST", "/api/recordings/upload");
      xhr.upload.onprogress = (ev) => {
        if (onProgress && ev.lengthComputable && ev.total > 0) {
          onProgress(Math.min(100, Math.round((ev.loaded / ev.total) * 100)));
        }
      };
      xhr.onload = () => {
        try {
          const data = JSON.parse(xhr.responseText || "{}");
          if (xhr.status >= 200 && xhr.status < 300) resolve(data);
          else reject(new Error(data.detail ?? `Ошибка ${xhr.status}`));
        } catch {
          reject(new Error(`Ошибка ${xhr.status}`));
        }
      };
      xhr.onerror = () => reject(new Error("Ошибка сети при загрузке файла"));
      xhr.send(form);
    }),
  addRecordingFromUrl: (body: {
    url: string;
    title?: string;
    course_id?: number;
    event_id?: number;
    category?: VideoCategory;
    language?: TranscribeLanguage;
    compress?: boolean;
    transcribe_now?: boolean;
  }) => post<{ id: number; title: string; transcribing: TranscribeState }>("/api/recordings/from-url", body),
  editRecording: (
    id: number,
    body: {
      title?: string;
      course_id?: number;
      clear_course?: boolean;
      event_id?: number;
      clear_event?: boolean;
      category?: VideoCategory;
    },
  ) => patch<{ ok: boolean }>(`/api/recordings/${id}`, body),
  startTranscribe: (id: number, language: TranscribeLanguage = "ru") =>
    post<{ transcribing: TranscribeState }>(`/api/recordings/${id}/transcribe`, { language }),
  summarizeRecording: (id: number, force = false) =>
    post<{ summary: RecordingSummaryData }>(`/api/recordings/${id}/summarize`, { force }),
  deleteRecording: (id: number) => request<{ ok: boolean }>(`/api/recordings/${id}`, { method: "DELETE" }),
  pair: (id: number) => request<Pair>(`/api/pairs/${id}`),
  setCourseStatus: (id: number, status: CourseStatus | null) =>
    post<{ status: CourseStatus }>(`/api/courses/${id}/status`, { status }),
  mergeCourse: (id: number, target_id: number, status: "archive" | "ignore" = "ignore") =>
    post<{ ok: boolean; status: CourseStatus; moved: Record<string, number> }>(`/api/courses/${id}/merge`, { target_id, status }),
  addDeadline: (body: { title: string; due_at: string; course_id?: number; url?: string }) =>
    post<{ id: number }>("/api/deadlines", body),
  digest: (before?: string, courseId?: number) =>
    request<{ days: DigestDay[]; next_before: string | null }>(
      `/api/digest?days=5${before ? `&before=${before}` : ""}${courseId ? `&course_id=${courseId}` : ""}`,
    ),
  sources: () => request<SourcesStatus>("/api/sources"),
  syncStatus: () => request<{ enabled: boolean; jobs: SyncJob[] }>("/api/sync"),
  syncNow: () => post<{ ok: boolean }>("/api/sync"),
  sourceTypes: () => request<SourceType[]>("/api/source-types"),
  addSource: (body: { type: string; fields: Record<string, string | number>; course_id?: number }) =>
    post<{ id: number; name: string; info: Record<string, unknown> | null }>("/api/sources", body),
  editSource: (id: number, body: { course_id?: number; clear_course?: boolean; paused?: boolean }) => patch(`/api/sources/${id}`, body),
  deleteSource: (id: number) => request(`/api/sources/${id}`, { method: "DELETE" }),
  syncSource: (id: number) => post<SourceRow["syncing"]>(`/api/sources/${id}/sync`),
  uploadExport: async (id: number, files: File[]) => {
    const form = new FormData();
    // Папка экспорта целиком: путь файла внутри папки передаётся именем
    for (const f of files) form.append("files", f, (f as File & { webkitRelativePath?: string }).webkitRelativePath || f.name);
    return request<{ chat: string; messages: number; new: number; links: number; files: Record<string, number> }>(
      `/api/sources/${id}/telegram-export`,
      { method: "POST", body: form },
    );
  },
  access: () => request<Access[]>("/api/access"),
  login: (kind: string) => post<Access["login"]>(`/api/access/${kind}/login`),
  resetLogin: (kind: string) => post<Access["login"]>(`/api/access/${kind}/reset`),
  setLkCookies: (cookies: string) =>
    request("/api/access/lk", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ cookies }) }),
  setVkApp: (app_id: string) =>
    request(`/api/access/vk_user/app`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ app_id }) }),
  finishVkUrl: (url: string) => post<{ ok: boolean; user_id?: number; scope?: string }>("/api/access/vk_user/finish", { url }),
  setVkToken: (token: string) => request(`/api/access/vk`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token }) }),
  runLlmAnalyze: () => post<LlmJobState>("/api/llm/analyze"),
  resolveLinks: (body?: { kinds?: string[]; retry_failed?: boolean; recheck?: boolean }) =>
    post<LinksJobState>("/api/links/resolve", body ?? {}),
  skipLinks: (body?: { statuses?: string[]; kinds?: string[] }) =>
    post<{ skipped: number }>("/api/links/skip", body ?? {}),
  resetLlmAnalyze: (body?: { force_all_llm?: boolean; clear_cache?: boolean; make_backup?: boolean }) =>
    post<LlmResetResult>("/api/llm/reset", body ?? {}),
  post: (id: number) => request<Post>(`/api/items/${id}`),
  folder: (id: number) => request<Folder>(`/api/folders/${id}`),
  itemHistory: (id: number) => request<ItemHistory>(`/api/items/${id}/history`),
  itemOrigin: (id: number) => request<ItemOrigin>(`/api/items/${id}/origin`),
  artifactOrigin: (id: number) => request<ArtifactOrigin>(`/api/artifacts/${id}/origin`),
  document: (id: number) => request<DocumentText>(`/api/documents/${id}`),
  search: (q: string, courseId?: number) =>
    request<{ q: string; results: SearchHit[] }>(`/api/search?q=${encodeURIComponent(q)}${courseId ? `&course_id=${courseId}` : ""}`),
  cancel: (id: number, note?: string) => post(`/api/schedule/${id}/cancel`, { note }),
  move: (id: number, body: { starts_at?: string; location?: string; teacher?: string; note?: string }) =>
    post(`/api/schedule/${id}/move`, body),
  undo: (id: number) => post(`/api/schedule/${id}/undo`),
  add: (body: { title: string; starts_at: string; ends_at: string; location?: string; course_id?: number }) =>
    post<{ id: number }>("/api/schedule", body),

  // --- Чат с ИИ-агентом, Wiki, Workspace, Навыки, MCP ---
  chatThreads: () => request<ChatThread[]>("/api/chat/threads"),
  createChatThread: (body: {
    title?: string;
    course_id?: number | null;
    provider_id?: string | null;
    model?: string | null;
    skill_name?: string | null;
    pinned_context?: PinnedContext[];
  }) => post<ChatThread>("/api/chat/threads", body),
  chatThread: (id: number) => request<ChatThreadDetail>(`/api/chat/threads/${id}`),
  patchChatThread: (
    id: number,
    body: {
      title?: string;
      course_id?: number | null;
      clear_course?: boolean;
      provider_id?: string | null;
      model?: string | null;
      skill_name?: string | null;
      clear_skill?: boolean;
      pinned_context?: PinnedContext[];
    },
  ) => patch<ChatThread>(`/api/chat/threads/${id}`, body),
  deleteChatThread: (id: number) => request<{ ok: boolean }>(`/api/chat/threads/${id}`, { method: "DELETE" }),
  uploadChatFile: async (threadId: number, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return request<{ file: AgentFile; pinned_context: PinnedContext[] }>(`/api/chat/threads/${threadId}/upload`, {
      method: "POST",
      body: form,
    });
  },
  agentProviders: (probe = true) => request<AgentProvider[]>(`/api/agent/providers?probe=${probe}`),
  saveAgentProviders: (providers: CustomProviderInput[]) =>
    request<AgentProvider[]>("/api/agent/providers", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ providers }),
    }),
  hiddenAgentProviders: () => request<{ hidden: string[] }>("/api/agent/providers/hidden"),
  deleteAgentProvider: (providerId: string) =>
    request<{ mode: "deleted" | "hidden"; providers: AgentProvider[]; hidden: string[] }>(
      `/api/agent/providers/${encodeURIComponent(providerId)}`,
      { method: "DELETE" },
    ),
  restoreAgentProvider: (providerId: string) =>
    request<{ providers: AgentProvider[]; hidden: string[] }>(
      `/api/agent/providers/${encodeURIComponent(providerId)}/restore`,
      { method: "POST" },
    ),
  agentModelPrefs: (probe = true) => request<ModelPrefs>(`/api/agent/model-prefs?probe=${probe}`),
  saveAgentModelPrefs: (body: {
    chat?: { provider_id: string | null; model: string | null };
    processing?: { provider_id: string | null; model: string | null };
  }) =>
    request<ModelPrefs>("/api/agent/model-prefs", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  agentDigest: () => request<DigestOverview>("/api/agent/digest"),
  startAgentDigest: (body: { course_key?: string | null; provider_id?: string | null; model?: string | null; force?: boolean }) =>
    post<DigestJob>("/api/agent/digest", body),
  agentEmbeddings: () => request<EmbeddingOverview>("/api/agent/embeddings"),
  startAgentEmbeddings: (body: { model?: string | null; force?: boolean }) => post<EmbedJob>("/api/agent/embeddings", body),
  agentFiles: (scope?: string) => request<Record<string, AgentFile[]>>(`/api/agent/files${scope ? `?scope=${scope}` : ""}`),
  readAgentFile: (scope: string, path: string) =>
    request<{ scope: string; path: string; ext: string; content: string }>(`/api/agent/files/${scope}/${encodePath(path)}`),
  writeAgentFile: (scope: string, path: string, content: string) =>
    request<AgentFile>(`/api/agent/files/${scope}/${encodePath(path)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content }),
    }),
  deleteAgentFile: (scope: string, path: string) =>
    request<{ ok: boolean }>(`/api/agent/files/${scope}/${encodePath(path)}`, { method: "DELETE" }),
  agentSkills: (includeBody = false) => request<AgentSkill[]>(`/api/agent/skills?include_body=${includeBody}`),
  saveAgentSkill: (
    name: string,
    body: { title: string; description: string; instructions: string; icon?: string; color?: string; prompts?: string[] },
  ) =>
    request<AgentSkill>(`/api/agent/skills/${encodeURIComponent(name)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
  deleteAgentSkill: (name: string) => request<{ ok: boolean }>(`/api/agent/skills/${encodeURIComponent(name)}`, { method: "DELETE" }),
  agentMcp: () => request<{ servers: Record<string, McpServerCfg> }>("/api/agent/mcp"),
  saveAgentMcp: (servers: Record<string, McpServerCfg>) =>
    request<{ servers: Record<string, McpServerCfg> }>("/api/agent/mcp", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ servers }),
    }),
  testAgentMcp: (name: string) =>
    post<{ ok: boolean; server: string; error?: string; tools: { name: string; description: string }[] }>(
      `/api/agent/mcp/${encodeURIComponent(name)}/test`,
    ),
  agentContextPicker: (courseId?: number | null) =>
    request<ContextPickerData>(`/api/agent/context-picker${courseId ? `?course_id=${courseId}` : ""}`),

  // --- База знаний, граф онтологии, детектор пробелов, аудит ДЗ и тренажёр экзамена ---
  knowledgeOverview: () => request<KnowledgeOverview>("/api/knowledge/overview"),
  knowledgeGraph: (opts?: { course?: string | null; conflictsOnly?: boolean }) => {
    const q = new URLSearchParams();
    if (opts?.course) q.set("course", opts.course);
    if (opts?.conflictsOnly) q.set("conflicts_only", "true");
    const qs = q.toString();
    return request<OntologyGraph>(`/api/knowledge/graph${qs ? `?${qs}` : ""}`);
  },
  gaps: (recordingDays = 28, staleDays = 7) =>
    request<GapsReport>(`/api/gaps?recording_days=${recordingDays}&stale_days=${staleDays}`),
  auditTask: async (taskId: number, body: { file?: File | null; text?: string; provider_id?: string | null; model?: string | null }) => {
    const form = new FormData();
    if (body.file) form.append("file", body.file);
    if (body.text) form.append("text", body.text);
    if (body.provider_id) form.append("provider_id", body.provider_id);
    if (body.model) form.append("model", body.model);
    return request<HomeworkAuditReport>(`/api/tasks/${taskId}/audit`, { method: "POST", body: form });
  },
  examCourses: () => request<ExamCourse[]>("/api/exam/courses"),
  examQuestions: (courseId: number) => request<ExamCourseBundle>(`/api/exam/questions?course_id=${courseId}`),
  examProgress: (courseId: number) => request<ExamProgress>(`/api/exam/progress?course_id=${courseId}`),
  examEvaluate: (body: {
    course_id: number;
    question: string;
    topic: string;
    question_id?: string;
    answer: string;
    provider_id?: string | null;
    model?: string | null;
  }) => post<ExamEvaluation>("/api/exam/evaluate", body),
};

export const obsidianVaultDownloadUrl = () => "/api/knowledge/obsidian.zip";

function encodePath(path: string): string {
  return path.split("/").map(encodeURIComponent).join("/");
}

export const agentFileDownloadUrl = (scope: string, path: string) =>
  `/api/agent/files/${scope}/${encodePath(path)}?download=true`;

export async function streamChatMessage(
  threadId: number,
  body: {
    content: string;
    provider_id?: string | null;
    model?: string | null;
    skill_name?: string | null;
    course_id?: number | null;
    set_course?: boolean;
  },
  handlers: {
    onDelta?: (text: string) => void;
    onThinking?: (text: string) => void;
    onToolStart?: (ev: { name: string; label: string }) => void;
    onToolEnd?: (ev: ChatToolCall) => void;
    onArtifact?: (ev: ChatArtifactRef) => void;
    onDone?: (ev: { message: ChatMessage; thread_title: string; thread_tag?: string | null; context_compacted?: boolean }) => void;
    onError?: (detail: string) => void;
  },
  signal?: AbortSignal,
): Promise<void> {
  const resp = await fetch(`/api/chat/threads/${threadId}/messages`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (!resp.ok || !resp.body) {
    const text = await resp.text().catch(() => "");
    let detail = `Ошибка ${resp.status}`;
    try {
      const parsed = JSON.parse(text);
      if (parsed.detail) detail = parsed.detail;
    } catch {
      if (text) detail = text;
    }
    handlers.onError?.(detail);
    return;
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  let eventName = "message";
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx: number;
    while ((idx = buf.indexOf("\n\n")) !== -1) {
      const chunk = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      eventName = "message";
      const dataLines: string[] = [];
      for (const line of chunk.split(/\r?\n/)) {
        if (line.startsWith("event:")) eventName = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
      }
      if (!dataLines.length) continue;
      let data: Record<string, unknown>;
      try {
        data = JSON.parse(dataLines.join("\n"));
      } catch {
        continue;
      }
      if (eventName === "delta") handlers.onDelta?.(String(data.text ?? ""));
      else if (eventName === "thinking_delta") handlers.onThinking?.(String(data.text ?? ""));
      else if (eventName === "tool_start") handlers.onToolStart?.(data as { name: string; label: string });
      else if (eventName === "tool_end") handlers.onToolEnd?.(data as ChatToolCall);
      else if (eventName === "artifact_updated") handlers.onArtifact?.(data as ChatArtifactRef);
      else if (eventName === "done")
        handlers.onDone?.(
          data as { message: ChatMessage; thread_title: string; thread_tag?: string | null; context_compacted?: boolean },
        );
      else if (eventName === "error") handlers.onError?.(String(data.detail ?? "Ошибка агента"));
    }
  }
}

export type PinnedContext = { kind: "recording" | "document" | "task" | "workspace"; id: number | string; title: string };
export type ChatCitation = { key: string; kind: string; id: number; title: string; href: string; course: string | null; where: string | null; snippet: string | null };
export type ChatToolCall = { name: string; label: string; ok: boolean; took_ms: number };
export type ChatArtifactRef = { scope: string; path: string; action: string };

export type ChatMessage = {
  id: number;
  role: "user" | "assistant";
  content: string;
  thinking: string | null;
  citations: ChatCitation[];
  tool_calls: ChatToolCall[];
  artifacts: ChatArtifactRef[];
  model: string | null;
  usage: { prompt_tokens: number; cached_tokens: number; completion_tokens: number };
  created_at: string;
};

export type ChatThread = {
  id: number;
  title: string;
  tag?: string | null;
  course_id: number | null;
  course: CourseRef | null;
  provider_id: string | null;
  model: string | null;
  skill_name: string | null;
  pinned_context: PinnedContext[];
  message_count: number;
  created_at: string;
  updated_at: string;
};

export type ChatThreadDetail = ChatThread & { messages: ChatMessage[] };

export type AgentProvider = {
  id: string;
  name: string;
  kind: string;
  base_url: string;
  has_key: boolean;
  default_model: string;
  supports_tools: boolean;
  thinking: boolean | null;
  enabled: boolean;
  builtin: boolean;
  models: string[];
  embedding_models?: string[];
  model_tools?: Record<string, boolean>;
  is_local: boolean;
  online: boolean | null;
  error: string | null;
};

export type ModelSlot = {
  provider_id: string | null;
  model: string | null;
  provider_name: string | null;
  is_local: boolean;
};

export type ModelPrefs = {
  chat: ModelSlot;
  processing: ModelSlot;
  saved: {
    chat: { provider_id: string | null; model: string | null };
    processing: { provider_id: string | null; model: string | null };
  };
};

export type EmbedJob = {
  running: boolean;
  phase: string;
  done: number;
  total: number;
  model: string | null;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
};

export type EmbeddingOverview = {
  total_chunks: number;
  indexed_chunks: number;
  indexed_model: string | null;
  configured_model: string;
  dim: number;
  size_mb: number;
  server: { online: boolean; base_url: string; model: string; models: string[]; error: string | null };
  job: EmbedJob;
};

export type CustomProviderInput = {
  id: string;
  name: string;
  base_url: string;
  api_key?: string;
  default_model?: string;
  supports_tools?: boolean;
  enabled?: boolean;
};

export type DigestJob = {
  running: boolean;
  phase: string;
  current: string;
  done: number;
  total: number;
  provider_id: string | null;
  model: string | null;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  summary: Record<string, unknown>;
};

export type DigestOverview = {
  updated_at: string | null;
  lectures_total: number;
  lectures_done: number;
  courses_total: number;
  courses_done: number;
  conflicts_ready: boolean;
  courses: { id: number; key: string; name: string; short: string; status: string; lectures_total: number; lectures_done: number; overview_ready: boolean }[];
  job: DigestJob;
};

export type AgentFile = { scope: string; path: string; size: number; updated_at: string; ext: string };

export type AgentSkill = {
  name: string;
  title: string;
  description: string;
  icon: string;
  color: string;
  prompts: string[];
  builtin: boolean;
  instructions?: string;
  raw?: string;
};

export type McpServerCfg = {
  transport: "stdio" | "streamable-http" | "sse";
  enabled: boolean;
  command?: string;
  args?: string[];
  env?: Record<string, string>;
  url?: string;
  headers?: Record<string, string>;
};

export type ContextPickerData = {
  courses: { id: number; name: string; short: string; status: string }[];
  recordings: { id: number; title: string; course_id: number | null }[];
  documents: { id: number; title: string; course_id: number | null }[];
  tasks: { id: number; title: string; course_id: number | null }[];
  workspace_files: AgentFile[];
};

export const fileUrl = (id: number, download = false) => `/api/files/${id}${download ? "?download=true" : ""}`;
export const transcriptUrl = (id: number, format: "txt" | "plain" | "srt" | "md" = "txt") =>
  `/api/recordings/${id}/transcript?format=${format}&download=true`;

export type Locator = { page?: number; slide?: number; t?: number; sheet?: string; part?: number; chapter?: number };

export type DocumentText = {
  id: number;
  title: string | null;
  kind: string;
  mime: string | null;
  size: number | null;
  downloadable: boolean;
  removed: boolean;
  course: { id: number; name: string; short: string } | null;
  folder: string | null;
  recording_id: number | null;
  text_status: string | null;
  text_error: string | null;
  chunks: { position: number; locator: Locator; text: string }[];
  // Копия страницы по ссылке: статья или снимок формы
  web?: { url: string; kind: "page" | "form" | "file"; site: string | null; title: string | null; published: string | null; description: string | null; rendered?: boolean } | null;
  html?: string;
  captured_at?: string | null;
};

export type SearchHit = {
  type: "document" | "slide" | "transcript" | "item";
  id: number;
  title: string;
  course: { id: number; name: string; short: string; active: boolean } | null;
  snippet: string;
  locator: Locator | null;
  hits: number;
  extra: { recording_id?: number; kind?: string; folder?: string | null; url?: string | null; author?: string | null; source?: string | null; at?: string | null };
};

export type Transcript = {
  status: "ok" | "empty" | "no_video" | "no_access" | "failed";
  source: "whisper" | "kontur" | "site_subtitles" | null;
  model: string | null;
  language?: string | null;
  error: string | null;
  markers: { t: number; word: string; text: string }[];
  llm: { t: number; title: string; task_id: number; confidence: number; quote: string }[] | null; // задания по мнению нейронки
  segments: { t: number; end: number | null; text: string }[];
};

export type Change = { kind: "changed" | "added" | "removed"; before: string | null; after: string | null; label: string | null };

export type ItemHistory = {
  edited_at: string | null;
  versions: { id: number; created_at: string; text: string; changes: Change[]; summary: string | null }[];
};

export type ItemBrief = { id: number; author: string | null; created_at: string; url: string | null; text: string };

export type SourceRef = { id: number; type: string; name: string };

export type ItemOrigin = ItemBrief & {
  source: SourceRef | null;
  thread_id: string | null;
  course: { id: number; name: string; short: string } | null;
  why_course: string;
  fetched_at: string;
  edited_at: string | null;
  imported: boolean;
  reply_to: (ItemBrief & { missing?: undefined }) | { missing: true } | null;
  links: { url: string; kind: string; status: string; error: string | null; files: number }[];
};

export type ArtifactOrigin = {
  id: number;
  title: string | null;
  places: { source: SourceRef | null; seen_at: string; item: ItemBrief | null; link: { url: string; kind: string } | null }[];
  path: { id: number; title: string | null; kind: string; recording: boolean }[];
  copies: { id: number; title: string | null; removed: boolean; course: { id: number; short: string } | null }[];
  history: { kind: string; at: string; details: Record<string, unknown> }[];
  external_url: string | null;
  removed_at: string | null;
};

export type Post = Omit<Item, "links"> & {
  revisions: number;
  html: string | null; // очищенная разметка, ссылки уже ведут на наши копии
  links: { url: string; kind: string; status: string; local: { href: string; kind: string; title: string | null } | null }[];
};

export type Folder = ArtifactInfo & {
  recording: boolean;
  external_url: string | null;
  path: { id: number; title: string | null }[];
  folders: (ArtifactInfo & { count: number })[];
  files: ArtifactInfo[];
};

export type KnowledgeCourse = {
  slug: string;
  course_id: number | null;
  name: string;
  short: string;
  teacher: string | null;
  status: string;
  overview: string;
  topics: string[];
  exam_notes: string[];
  lectures_count: number;
  terms_count: number;
};

export type KnowledgeTerm = {
  term: string;
  norm: string;
  definition: string;
  source: string | null;
  course_slug: string;
  course_id: number | null;
  course_short: string;
  course_name: string;
  has_conflict: boolean;
};

export type KnowledgeConflict = {
  term: string;
  norm: string;
  kind: string;
  summary: string;
  by_course: { course: string; definition: string }[];
};

export type KnowledgeOverview = {
  courses: KnowledgeCourse[];
  terms: KnowledgeTerm[];
  conflicts: KnowledgeConflict[];
  stats: {
    courses: number;
    active_courses: number;
    lectures: number;
    terms: number;
    unique_terms: number;
    conflicts: number;
  };
};

export type OntologyNode = {
  id: string;
  kind: "course" | "conflict" | "term";
  label: string;
  full_name?: string;
  course_slug?: string | null;
  course_id?: number | null;
  teacher?: string | null;
  lectures_count?: number;
  terms_count?: number;
  conflict_kind?: string | null;
  summary?: string | null;
  courses?: string[];
  definitions?: { course: string; course_slug: string | null; course_id: number | null; definition: string; source: string | null }[];
};

export type OntologyGraph = {
  nodes: OntologyNode[];
  edges: { source: string; target: string; kind: "conflict" | "defines" }[];
  counts: { courses: number; terms: number; conflicts: number };
};

export type GapsReport = {
  summary: {
    incomplete_tasks: number;
    missing_recordings: number;
    unverified_tasks: number;
    stale_sources: number;
    total: number;
  };
  llm_pending?: {
    needs_run: boolean;
    pending_posts: number;
    pending_posts_meaningful: number;
    pending_transcripts: number;
    last_checked_at: string | null;
  };
  incomplete_tasks: {
    id: number;
    title: string;
    status: string;
    course: { id: number; key: string | null; name: string; short: string } | null;
    deadline: string | null;
    reasons: string[];
    severity: "high" | "medium";
  }[];
  missing_recordings: {
    id: number;
    title: string;
    starts_at: string | null;
    teacher: string | null;
    location: string | null;
    course: { id: number; key: string | null; name: string; short: string } | null;
  }[];
  unverified_tasks: {
    id: number;
    title: string;
    course: { id: number; key: string | null; name: string; short: string } | null;
    confidence: number | null;
    deadline: string | null;
  }[];
  stale_sources: {
    id: number;
    type: string;
    name: string;
    status: string | null;
    last_synced_at: string | null;
    reason: string;
  }[];
};

export type AuditCitation = {
  id: string;
  kind: string;
  title: string;
  url: string;
  snippet: string;
};

export type HomeworkAuditReport = {
  task_id: number;
  task_title: string;
  filename: string;
  draft_chars: number;
  provider: string;
  model: string;
  summary: string;
  requirements: { criterion: string; status: "ok" | "partial" | "missing"; evidence: string; advice: string }[];
  terminology_checks: { term: string; status: "ok" | "warning"; comment: string }[];
  next_steps: string[];
  citations: AuditCitation[];
};

export type ExamCourse = {
  id: number;
  key: string | null;
  name: string;
  short: string;
  teacher: string | null;
  questions_total: number;
  ticket_questions: number;
  answered_unique: number;
  attempts_total: number;
  avg_score: number;
};

export type ExamQuestion = {
  id: string;
  course_id: number;
  topic: string;
  kind: "ticket" | "form" | "wiki_topic" | "glossary" | "conflict";
  question: string;
  source_title: string;
  artifact_id: number | null;
};

export type ExamAttempt = {
  id: number;
  question_id: string;
  topic: string;
  question: string;
  answer: string;
  score: number;
  verdict: "strong" | "partial" | "weak";
  feedback: {
    summary?: string;
    correct_points?: string[];
    missing_points?: string[];
    study_hint?: string;
    model_answer?: string;
    citations?: AuditCitation[];
  };
  provider: string | null;
  model: string | null;
  created_at: string;
};

export type ExamProgress = {
  course_id: number;
  course_short: string;
  course_name: string;
  questions_total: number;
  answered_unique: number;
  attempts_total: number;
  avg_score: number;
  best_by_question: Record<string, number>;
  radar: {
    type: "radar";
    title: string;
    max: number;
    labels: string[];
    values: number[];
  };
  recent_attempts: ExamAttempt[];
};

export type ExamCourseBundle = {
  course: { id: number; name: string; short: string };
  questions: ExamQuestion[];
  progress: ExamProgress;
};

export type ExamEvaluation = {
  id: number;
  course_id: number;
  question_id: string;
  topic: string;
  question: string;
  score: number;
  verdict: "strong" | "partial" | "weak";
  provider: string;
  model: string;
  created_at: string;
  summary: string;
  correct_points: string[];
  missing_points: string[];
  study_hint?: string;
  model_answer: string;
  citations: AuditCitation[];
};
