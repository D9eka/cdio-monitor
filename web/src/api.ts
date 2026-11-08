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
};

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
  target?: { type: "recording"; id: number } | { type: "url"; url: string | null };
};

export type DigestDay = { day: string; count: number; groups: { course: CourseRef | null; cards: Card[] }[] };

export type NowPair = {
  id: number;
  title: string;
  starts_at: string;
  ends_at: string | null;
  location: string | null;
  teacher: string | null;
  course: CourseRef | null;
  status: string;
  minutes_left?: number;
  minutes_to_start?: number;
  alerts?: { title: string; at: string }[];
  join_url?: string | null;
  online?: boolean;
  last_recording?: { id: number; start: string | null } | null;
};

export type Today = {
  now: { state: "current" | "soon" | "none"; pair: NowPair | null; next_day: { day: string; pairs: NowPair[] } | null };
  teachers: Card[];
  day: DigestDay | null;
};

export type CourseSummary = CourseRef & {
  teacher: string | null;
  status: string;
  items: number;
  files: number;
  recordings: number;
  upcoming_pairs: number;
};

export type RecordingSummary = ArtifactInfo & { start: string | null; duration_s: number | null };

export type CourseDetail = CourseRef & {
  teacher: string | null;
  status: string;
  pairs: Pair[];
  recordings: RecordingSummary[];
};

export type MaterialGroup = { group: string; files: ArtifactInfo[] };

export type Recording = RecordingSummary & {
  playback: string | null;
  videos: ArtifactInfo[];
  slides: { id: number; n: number; shown: [number, number][]; text_id: number | null }[];
};

export type SourcesStatus = {
  sources: { id: number; type: string; name: string; status: string | null; last_synced_at: string | null; items: number }[];
  links: { kind: string; status: string; count: number }[];
  files: { origin: string; status: string; count: number }[];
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
  schedule: (start: string, days = 7) => request<Pair[]>(`/api/schedule?start=${start}&days=${days}`),
  digest: (before?: string, courseId?: number) =>
    request<{ days: DigestDay[]; next_before: string | null }>(
      `/api/digest?days=5${before ? `&before=${before}` : ""}${courseId ? `&course_id=${courseId}` : ""}`,
    ),
  sources: () => request<SourcesStatus>("/api/sources"),
  cancel: (id: number, note?: string) => post(`/api/schedule/${id}/cancel`, { note }),
  move: (id: number, body: { starts_at?: string; location?: string; teacher?: string; note?: string }) =>
    post(`/api/schedule/${id}/move`, body),
  undo: (id: number) => post(`/api/schedule/${id}/undo`),
  add: (body: { title: string; starts_at: string; ends_at: string; location?: string; course_id?: number }) =>
    post<{ id: number }>("/api/schedule", body),
};

export const fileUrl = (id: number, download = false) => `/api/files/${id}${download ? "?download=true" : ""}`;
