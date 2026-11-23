"""Локальный векторный индекс и гибридный поиск (FTS5 + эмбеддинги RRF).

- Векторы хранятся отдельно в data/agent/embeddings.db (float16, L2-нормализованные:
  28 863 чанка × 1024 dim ≈ 57 МБ на диске, без раздувания monitor.db).
- Поиск выполняется в памяти через NumPy (`matrix @ query_vec`) за ~5–15 мс.
- Объединение с SQLite FTS5 идёт через Reciprocal Rank Fusion (RRF):
  точные термины и имена (BM25) + смысловое сходство (bge-m3 / qwen3-embedding).
- Если индекс пуст или локальный сервер эмбеддингов (LM Studio / Ollama) сейчас выключен —
  векторная ветка тихо пропускается, поиск без ошибок работает на FTS5.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker

from monitor.config import Settings
from monitor.models import Artifact, Chunk, Item
from monitor.search import fts_query
from monitor.search_index import FTS_TABLE

EMBED_DB_NAME = "embeddings.db"
MAX_CHUNK_CHARS = 4500  # с запасом помещается в 8192 токена bge-m3 даже на плотном тексте
DEFAULT_BATCH = 48
RRF_K = 60.0


@dataclass
class EmbedStatus:
    running: bool = False
    phase: str = "idle"
    done: int = 0
    total: int = 0
    model: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "phase": self.phase,
            "done": self.done,
            "total": self.total,
            "model": self.model,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
        }


EMBED_STATUS = EmbedStatus()
_EMBED_LOCK = threading.Lock()


class _VectorCache:
    """Кэш матрицы нормализованных векторов в RAM для мгновенного косинусного поиска."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sig: tuple[str, int, int] | None = None
        self.model: str | None = None
        self.dim: int = 0
        self.chunk_ids: np.ndarray = np.empty(0, dtype=np.int64)
        self.matrix: np.ndarray = np.empty((0, 0), dtype=np.float32)

    def invalidate(self) -> None:
        with self._lock:
            self._sig = None

    def load(self, db_path: Path) -> tuple[np.ndarray, np.ndarray, str | None]:
        if not db_path.exists():
            return np.empty(0, dtype=np.int64), np.empty((0, 0), dtype=np.float32), None
        st = db_path.stat()
        sig = (str(db_path), st.st_mtime_ns, st.st_size)
        with self._lock:
            if self._sig == sig:
                return self.chunk_ids, self.matrix, self.model
            conn = _open_db(db_path)
            try:
                rows = conn.execute(
                    "SELECT chunk_id, model, dim, vec FROM chunk_vectors ORDER BY chunk_id"
                ).fetchall()
            finally:
                conn.close()
            if not rows:
                self._sig = sig
                self.model = None
                self.dim = 0
                self.chunk_ids = np.empty(0, dtype=np.int64)
                self.matrix = np.empty((0, 0), dtype=np.float32)
                return self.chunk_ids, self.matrix, None

            # Берём доминирующую модель/размерность (если вдруг в базе смешались старые записи)
            first_model = rows[0][1]
            first_dim = int(rows[0][2])
            ids: list[int] = []
            vecs: list[np.ndarray] = []
            for cid, mdl, dim, blob in rows:
                if mdl != first_model or int(dim) != first_dim or not blob:
                    continue
                arr = np.frombuffer(blob, dtype=np.float16)
                if arr.size == first_dim:
                    ids.append(int(cid))
                    vecs.append(arr)
            if not ids:
                self.chunk_ids = np.empty(0, dtype=np.int64)
                self.matrix = np.empty((0, 0), dtype=np.float32)
                self.model = None
                self.dim = 0
            else:
                self.chunk_ids = np.array(ids, dtype=np.int64)
                self.matrix = np.vstack(vecs).astype(np.float32, copy=False)
                self.model = first_model
                self.dim = first_dim
            self._sig = sig
            return self.chunk_ids, self.matrix, self.model


_CACHE = _VectorCache()


def embed_db_path(settings: Settings) -> Path:
    return settings.agent_dir / EMBED_DB_NAME


def embedding_endpoint(settings: Settings) -> tuple[str, str, str]:
    base = (settings.embedding_base_url or settings.lmstudio_url).rstrip("/")
    model = (settings.embedding_model or "text-embedding-bge-m3").strip()
    key = settings.embedding_api_key or "lm-studio"
    return base, model, key


def _open_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS chunk_vectors ("
        "chunk_id INTEGER PRIMARY KEY, "
        "text_sha TEXT NOT NULL, "
        "model TEXT NOT NULL, "
        "dim INTEGER NOT NULL, "
        "vec BLOB NOT NULL)"
    )
    return conn


def _sha(text_val: str) -> str:
    return hashlib.sha256(text_val.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _normalize(arr: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(arr, axis=-1, keepdims=True)
    norms = np.where(norms > 1e-12, norms, 1.0)
    return arr / norms


def embed_texts(
    texts: list[str],
    settings: Settings,
    *,
    model: str | None = None,
    base_url: str | None = None,
    timeout: float = 60.0,
    http: httpx.Client | None = None,
) -> np.ndarray:
    """Получает L2-нормализованные векторы float32 через OpenAI-совместимый /v1/embeddings."""
    default_base, default_model, api_key = embedding_endpoint(settings)
    base = (base_url or default_base).rstrip("/")
    mdl = (model or default_model).strip()
    cleaned = [(t.strip()[:MAX_CHUNK_CHARS] or " ") for t in texts]
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    own = http is None
    client = http or httpx.Client(timeout=timeout)
    try:
        resp = client.post(
            f"{base}/embeddings",
            headers=headers,
            json={"model": mdl, "input": cleaned},
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        data = sorted(payload.get("data") or [], key=lambda x: x.get("index", 0))
        if len(data) != len(cleaned):
            raise RuntimeError(f"Ожидалось {len(cleaned)} векторов, получено {len(data)}")
        mat = np.array([row["embedding"] for row in data], dtype=np.float32)
        return _normalize(mat)
    finally:
        if own:
            client.close()


def probe_embedding_server(settings: Settings, model: str | None = None) -> dict[str, Any]:
    """Проверяет доступность сервера эмбеддингов и список доступных embedding-моделей."""
    base, default_model, api_key = embedding_endpoint(settings)
    mdl = (model or default_model).strip()
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        r = httpx.get(f"{base}/models", headers=headers, timeout=1.5)
        if r.status_code >= 400:
            return {"online": False, "base_url": base, "model": mdl, "models": [], "error": f"HTTP {r.status_code}"}
        payload = r.json()
        emb_models: list[str] = []
        for entry in payload.get("data") or payload.get("models") or []:
            mid = entry.get("id") or entry.get("name") or ""
            mtype = str(entry.get("type") or "").lower()
            if not mid:
                continue
            if "embed" in mid.lower() or mtype == "embeddings":
                if mid not in emb_models:
                    emb_models.append(mid)
        return {"online": True, "base_url": base, "model": mdl, "models": emb_models, "error": None}
    except Exception as exc:
        return {"online": False, "base_url": base, "model": mdl, "models": [], "error": type(exc).__name__}


def embedding_stats(session: Session, settings: Settings) -> dict[str, Any]:
    total_chunks = int(session.scalar(select(func.count(Chunk.id))) or 0)
    db_path = embed_db_path(settings)
    indexed = 0
    indexed_model: str | None = None
    dim = 0
    size_mb = 0.0
    if db_path.exists():
        size_mb = round(db_path.stat().st_size / (1024 * 1024), 1)
        conn = _open_db(db_path)
        try:
            row = conn.execute("SELECT COUNT(*), MAX(model), MAX(dim) FROM chunk_vectors").fetchone()
            if row:
                indexed = int(row[0] or 0)
                indexed_model = row[1]
                dim = int(row[2] or 0)
        finally:
            conn.close()
    probe = probe_embedding_server(settings)
    return {
        "total_chunks": total_chunks,
        "indexed_chunks": indexed,
        "indexed_model": indexed_model,
        "configured_model": settings.embedding_model,
        "dim": dim,
        "size_mb": size_mb,
        "server": probe,
        "job": EMBED_STATUS.to_dict(),
    }


def index_chunks(
    session_factory: sessionmaker[Session],
    settings: Settings,
    *,
    model: str | None = None,
    force: bool = False,
    batch_size: int = DEFAULT_BATCH,
    embed_fn=None,
) -> dict[str, Any]:
    """Инкрементально индексирует все чанки из monitor.db в data/agent/embeddings.db."""
    _, default_model, _ = embedding_endpoint(settings)
    mdl = (model or default_model).strip()
    db_path = embed_db_path(settings)
    fn = embed_fn or (lambda texts, http: embed_texts(texts, settings, model=mdl, timeout=120.0, http=http))

    EMBED_STATUS.running = True
    EMBED_STATUS.phase = "scanning"
    EMBED_STATUS.model = mdl
    EMBED_STATUS.started_at = datetime.now(UTC).isoformat()
    EMBED_STATUS.finished_at = None
    EMBED_STATUS.error = None

    try:
        # 1. Забираем список всех чанков и их хеши из monitor.db в коротком чтении
        with session_factory() as s:
            rows = list(s.execute(select(Chunk.id, Chunk.text).order_by(Chunk.id)).all())

        conn = _open_db(db_path)
        try:
            if force:
                conn.execute("DELETE FROM chunk_vectors")
                conn.commit()
                existing: dict[int, tuple[str, str]] = {}
            else:
                existing = {
                    int(cid): (sha, m)
                    for cid, sha, m in conn.execute("SELECT chunk_id, text_sha, model FROM chunk_vectors").fetchall()
                }

            live_ids = {int(cid) for cid, _ in rows}
            stale_ids = [cid for cid in existing if cid not in live_ids]
            if stale_ids:
                conn.executemany("DELETE FROM chunk_vectors WHERE chunk_id = ?", [(cid,) for cid in stale_ids])
                conn.commit()

            todo: list[tuple[int, str, str]] = []
            for cid, txt in rows:
                clean = (txt or "").strip()
                if not clean:
                    continue
                h = _sha(clean)
                prev = existing.get(int(cid))
                if prev is not None and prev == (h, mdl):
                    continue
                todo.append((int(cid), h, clean))

            EMBED_STATUS.phase = "embedding"
            EMBED_STATUS.done = 0
            EMBED_STATUS.total = len(todo)
            indexed_now = 0

            with httpx.Client(timeout=120.0) as http:
                for start in range(0, len(todo), batch_size):
                    batch = todo[start : start + batch_size]
                    texts = [x[2] for x in batch]
                    try:
                        vecs = fn(texts, http)
                    except Exception:
                        # Если один чанк сломал пачку (например, редкий токен/длина) — бьём по одному
                        single_vecs: list[np.ndarray] = []
                        ok_items: list[tuple[int, str, str]] = []
                        for item in batch:
                            try:
                                v = fn([item[2][:2000]], http)
                                single_vecs.append(v[0])
                                ok_items.append(item)
                            except Exception:
                                continue
                        if not ok_items:
                            EMBED_STATUS.done = min(len(todo), start + len(batch))
                            continue
                        batch = ok_items
                        vecs = np.vstack(single_vecs)

                    dim = int(vecs.shape[1])
                    f16 = vecs.astype(np.float16)
                    records = [
                        (cid, sha, mdl, dim, f16[i].tobytes())
                        for i, (cid, sha, _) in enumerate(batch)
                    ]
                    conn.executemany(
                        "INSERT OR REPLACE INTO chunk_vectors (chunk_id, text_sha, model, dim, vec) VALUES (?, ?, ?, ?, ?)",
                        records,
                    )
                    conn.commit()
                    indexed_now += len(records)
                    EMBED_STATUS.done = min(len(todo), start + batch_size)

            total_in_db = int(conn.execute("SELECT COUNT(*) FROM chunk_vectors").fetchone()[0])
        finally:
            conn.close()

        _CACHE.invalidate()
        EMBED_STATUS.phase = "done"
        EMBED_STATUS.finished_at = datetime.now(UTC).isoformat()
        return {
            "model": mdl,
            "indexed_now": indexed_now,
            "skipped": len(rows) - len(todo),
            "total_indexed": total_in_db,
        }
    except Exception as exc:
        EMBED_STATUS.phase = "failed"
        EMBED_STATUS.error = f"{type(exc).__name__}: {exc}"
        EMBED_STATUS.finished_at = datetime.now(UTC).isoformat()
        raise
    finally:
        EMBED_STATUS.running = False


def start_embedding_background(
    session_factory: sessionmaker[Session],
    settings: Settings,
    *,
    model: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    with _EMBED_LOCK:
        if EMBED_STATUS.running:
            return EMBED_STATUS.to_dict()
        EMBED_STATUS.running = True
        EMBED_STATUS.phase = "starting"
        EMBED_STATUS.error = None

    def _run() -> None:
        try:
            index_chunks(session_factory, settings, model=model, force=force)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()
    return EMBED_STATUS.to_dict()


def vector_search_chunks(
    settings: Settings,
    query: str,
    *,
    top_k: int = 80,
    min_score: float = 0.25,
    embed_fn=None,
) -> list[tuple[int, float]]:
    """Возвращает [(chunk_id, cosine_score)] по локальному векторному индексу; при недоступности — []."""
    q = (query or "").strip()
    if not q:
        return []
    ids, mat, indexed_model = _CACHE.load(embed_db_path(settings))
    if ids.size == 0 or not indexed_model:
        return []
    try:
        if embed_fn is not None:
            q_vec = embed_fn([q])[0]
        else:
            q_vec = embed_texts([q], settings, model=indexed_model, timeout=3.0)[0]
    except Exception:
        return []
    if q_vec.shape[0] != mat.shape[1]:
        return []

    scores = mat @ q_vec.astype(np.float32, copy=False)
    k = min(top_k, scores.size)
    if k <= 0:
        return []
    if k < scores.size:
        part = np.argpartition(scores, -k)[-k:]
        top_idx = part[np.argsort(scores[part])[::-1]]
    else:
        top_idx = np.argsort(scores)[::-1]

    return [(int(ids[i]), float(scores[i])) for i in top_idx if float(scores[i]) >= min_score]


def _fts_or_query(q: str) -> str | None:
    base = fts_query(q)
    if not base:
        return None
    parts = base.split()
    return " OR ".join(parts) if len(parts) > 1 else base


def hybrid_search_chunks(
    session: Session,
    settings: Settings,
    query: str,
    *,
    limit: int = 120,
    use_vectors: bool = True,
    embed_fn=None,
) -> list[tuple[int, float, str]]:
    """Гибридный поиск по чанкам: FTS5 (BM25) + локальные векторы через RRF.

    Возвращает [(chunk_id, rrf_score, source)], где source in ('hybrid', 'fts', 'vector').
    """
    fts_ranks: dict[int, int] = {}
    if session.bind.dialect.name == "sqlite":
        expr = fts_query(query)
        rows: list[Any] = []
        if expr:
            rows = list(
                session.execute(
                    text(
                        f"SELECT c.id FROM {FTS_TABLE} JOIN chunks c ON c.id = {FTS_TABLE}.rowid "
                        f"WHERE {FTS_TABLE} MATCH :q ORDER BY bm25({FTS_TABLE}) LIMIT 160"
                    ),
                    {"q": expr},
                ).all()
            )
        if len(rows) < 5:
            or_expr = _fts_or_query(query)
            if or_expr and or_expr != expr:
                extra_rows = list(
                    session.execute(
                        text(
                            f"SELECT c.id FROM {FTS_TABLE} JOIN chunks c ON c.id = {FTS_TABLE}.rowid "
                            f"WHERE {FTS_TABLE} MATCH :q ORDER BY bm25({FTS_TABLE}) LIMIT 120"
                        ),
                        {"q": or_expr},
                    ).all()
                )
                seen = {r[0] for r in rows}
                rows.extend(r for r in extra_rows if r[0] not in seen)
        for rank, (cid,) in enumerate(rows, start=1):
            fts_ranks[int(cid)] = rank

    vec_ranks: dict[int, int] = {}
    if use_vectors:
        vec_hits = vector_search_chunks(settings, query, top_k=100, embed_fn=embed_fn)
        for rank, (cid, _score) in enumerate(vec_hits, start=1):
            vec_ranks[cid] = rank

    all_ids = set(fts_ranks) | set(vec_ranks)
    if not all_ids:
        return []

    scored: list[tuple[int, float, str]] = []
    for cid in all_ids:
        rf = fts_ranks.get(cid)
        rv = vec_ranks.get(cid)
        score = (1.0 / (RRF_K + rf) if rf is not None else 0.0) + (1.2 / (RRF_K + rv) if rv is not None else 0.0)
        src = "hybrid" if (rf is not None and rv is not None) else ("fts" if rf is not None else "vector")
        scored.append((cid, score, src))

    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:limit]
