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
};

export type Today = {
  pairs: Pair[];
  changes: { kind: string; at: string; artifact: ArtifactInfo; recording: boolean; start: string | null }[];
  news: Item[];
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
  schedule: (days = 14, back = 0) => request<Pair[]>(`/api/schedule?days=${days}&back=${back}`),
  sources: () => request<SourcesStatus>("/api/sources"),
  cancel: (id: number, note?: string) => post(`/api/schedule/${id}/cancel`, { note }),
  move: (id: number, body: { starts_at?: string; location?: string; teacher?: string; note?: string }) =>
    post(`/api/schedule/${id}/move`, body),
  undo: (id: number) => post(`/api/schedule/${id}/undo`),
  add: (body: { title: string; starts_at: string; ends_at: string; location?: string; course_id?: number }) =>
    post<{ id: number }>("/api/schedule", body),
};

export const fileUrl = (id: number, download = false) => `/api/files/${id}${download ? "?download=true" : ""}`;
