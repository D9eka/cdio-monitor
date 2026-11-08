// Даты и размеры по-русски, время по Екатеринбургу (как в расписании ЛК)

const TZ = "Asia/Yekaterinburg";

export const time = (iso: string) =>
  new Date(iso).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", timeZone: TZ });

// Год показываем, только если он не текущий: записи прошлых лет иначе выглядят как будущие
const year = (d: Date) => (d.getFullYear() !== new Date().getFullYear() ? "numeric" : undefined);

export const day = (iso: string) => {
  const d = new Date(iso);
  return d.toLocaleDateString("ru-RU", { weekday: "short", day: "numeric", month: "long", year: year(d), timeZone: TZ });
};

export const dateTime = (iso: string) => {
  const d = new Date(iso);
  return d.toLocaleString("ru-RU", { day: "numeric", month: "short", year: year(d), hour: "2-digit", minute: "2-digit", timeZone: TZ });
};

export const dayKey = (iso: string) => new Date(iso).toLocaleDateString("sv-SE", { timeZone: TZ });

export const size = (bytes: number | null) => {
  if (bytes == null) return "";
  if (bytes < 1024) return `${bytes} Б`;
  if (bytes < 1024 ** 2) return `${Math.round(bytes / 1024)} КБ`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} МБ`;
  return `${(bytes / 1024 ** 3).toFixed(1)} ГБ`;
};

export const duration = (seconds: number | null) => {
  if (!seconds) return "";
  const h = Math.floor(seconds / 3600);
  const m = Math.round((seconds % 3600) / 60);
  return h ? `${h} ч ${m} мин` : `${m} мин`;
};

export const clock = (seconds: number) => {
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = Math.floor(seconds % 60);
  const mm = String(m).padStart(2, "0");
  const ss = String(s).padStart(2, "0");
  return h ? `${h}:${mm}:${ss}` : `${m}:${ss}`;
};

// «2026-11-14T10:15» из поля ввода → ISO с поясом Екатеринбурга
export const localInputToIso = (value: string) => `${value}:00+05:00`;

export const isoToLocalInput = (iso: string) => {
  const d = new Date(new Date(iso).getTime() + 5 * 3600 * 1000);
  return d.toISOString().slice(0, 16);
};
