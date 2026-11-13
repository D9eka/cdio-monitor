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
  edited_at: string | null;
  revisions?: number; // версий поста; больше 1 — его правили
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

export type RecordingSummary = ArtifactInfo & { start: string | null; duration_s: number | null };

export type CourseDetail = CourseRef & {
  teacher: string | null;
  status: CourseStatus;
  status_config: CourseStatus;
  pairs: Pair[];
  deadlines: Deadline[];
  recordings: RecordingSummary[];
  videos: RecordingSummary[]; // видео по ссылкам из постов
};

export type MaterialGroup = { group: string; files: ArtifactInfo[] };

export type Recording = RecordingSummary & {
  playback: string | null;
  videos: ArtifactInfo[];
  slides: { id: number; n: number; shown: [number, number][]; text_id: number | null }[];
  transcript: Transcript | null;
  external: { site: string; url: string; uploader: string | null; published: string | null; description: string; language: string | null } | null;
  thumbnail_id: number | null;
  save: { status: "queued" | "saving" | "done" | "failed"; requested_at?: string; error?: string } | null;
};

export type SourcesStatus = {
  sources: { id: number; type: string; name: string; status: string | null; last_synced_at: string | null; items: number }[];
  links: { kind: string; status: string; count: number }[];
  files: { origin: string; status: string; count: number }[];
  texts: { status: string; count: number }[];
  transcripts: { status: string; count: number; hours: number }[];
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

export const api = {
  today: () => request<Today>("/api/today"),
  courses: () => request<CourseSummary[]>("/api/courses"),
  course: (id: number) => request<CourseDetail>(`/api/courses/${id}`),
  feed: (id: number, offset: number) => request<{ total: number; items: Item[] }>(`/api/courses/${id}/feed?offset=${offset}`),
  materials: (id: number) => request<MaterialGroup[]>(`/api/courses/${id}/materials`),
  recording: (id: number) => request<Recording>(`/api/recordings/${id}`),
  schedule: (start: string, days = 7) => request<Week>(`/api/schedule?start=${start}&days=${days}`),
  saveVideo: (id: number) => post<{ save: Recording["save"]; started: boolean }>(`/api/recordings/${id}/save`),
  pair: (id: number) => request<Pair>(`/api/pairs/${id}`),
  setCourseStatus: (id: number, status: CourseStatus | null) =>
    post<{ status: CourseStatus }>(`/api/courses/${id}/status`, { status }),
  addDeadline: (body: { title: string; due_at: string; course_id?: number; url?: string }) =>
    post<{ id: number }>("/api/deadlines", body),
  digest: (before?: string, courseId?: number) =>
    request<{ days: DigestDay[]; next_before: string | null }>(
      `/api/digest?days=5${before ? `&before=${before}` : ""}${courseId ? `&course_id=${courseId}` : ""}`,
    ),
  sources: () => request<SourcesStatus>("/api/sources"),
  syncStatus: () => request<{ enabled: boolean; jobs: SyncJob[] }>("/api/sync"),
  syncNow: () => post<{ ok: boolean }>("/api/sync"),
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
};

export const fileUrl = (id: number, download = false) => `/api/files/${id}${download ? "?download=true" : ""}`;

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
  error: string | null;
  markers: { t: number; word: string; text: string }[];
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
