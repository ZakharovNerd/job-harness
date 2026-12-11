"""Векторный слой: эмбеддинги + Qdrant (локальный режим без сервера или HARNESS_QDRANT_URL).

Роль слоя из архитектуры: каталог вакансий живёт в одном месте. Структурные фильтры (уровень, страна,
доход, тип занятости, свежесть) идут payload-фильтрами внутри Qdrant, смысл ищется по вектору, а лайки и
дизлайки сдвигают запросный вектор (Rocchio). SQL-каталог не нужен.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import uuid
from pathlib import Path

DIM_HASH = 384
DEFAULT_MODEL = os.environ.get("HARNESS_EMBED_MODEL", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
COLLECTION = "jobs"


class IndexLocked(RuntimeError):
    """Локальную базу Qdrant уже держит другой процесс (второй бот или MCP-сервер на той же папке данных)."""


def available() -> bool:
    if os.environ.get("HARNESS_VECTOR", "1") == "0":
        return False
    try:
        import qdrant_client  # noqa: F401
        return True
    except ImportError:
        return False


# ---------- эмбеддеры ----------

class HashEmbedder:
    """Запасной вариант без модели: хеширование слов и биграмм. Ловит только лексическое сходство.
    Нужен для тестов и для случая, когда модель не скачалась. Качество смысловой близости низкое."""
    name = "hash-384"
    dim = DIM_HASH
    semantic = False

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * self.dim
            words = re.findall(r"[a-zа-я0-9+#]+", (t or "").lower())
            grams = words + [a + "_" + b for a, b in zip(words, words[1:], strict=False)]
            for g in grams:
                h = int(hashlib.md5(g.encode()).hexdigest(), 16)
                v[h % self.dim] += 1.0 if (h >> 64) & 1 else -1.0
            out.append(_unit(v))
        return out


class FastEmbedder:
    semantic = True

    def __init__(self, model: str):
        from fastembed import TextEmbedding
        self._m = TextEmbedding(model)
        self.name = model
        self.dim = len(next(iter(self._m.embed(["probe"]))))

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [_unit([float(x) for x in v]) for v in self._m.embed(texts)]


_EMB = None
_EMB_NOTE = ""


def get_embedder():
    """HARNESS_EMBEDDER=hash|fastembed. По умолчанию пробуем модель, при неудаче остаёмся на hash."""
    global _EMB, _EMB_NOTE
    if _EMB is not None:
        return _EMB
    mode = os.environ.get("HARNESS_EMBEDDER", "auto")
    if mode != "hash":
        try:
            _EMB = FastEmbedder(DEFAULT_MODEL)
            return _EMB
        except Exception as e:  # нет пакета, нет сети, модель не скачалась
            if mode == "fastembed":
                raise
            _EMB_NOTE = f"смысловая модель не загрузилась ({type(e).__name__}), используется упрощённый поиск по словам"
    _EMB = HashEmbedder()
    return _EMB


def embedder_note() -> str:
    return _EMB_NOTE


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _combine(parts: list[tuple[float, list[float]]]) -> list[float]:
    dim = len(parts[0][1])
    out = [0.0] * dim
    for w, v in parts:
        for i in range(dim):
            out[i] += w * v[i]
    return _unit(out)


# ---------- текст вакансии и payload ----------

def job_text(job: dict) -> str:
    cats = ", ".join(job.get("categories") or [])
    body = (job.get("description") or job.get("excerpt") or "")[:1200]
    return f"{job['title']}. {job['company']}. {cats}. {body}".strip()


def _uid(job_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "job-harness/" + job_id))


def _salary_usd_year(job: dict):
    if job.get("currency") == "USD" and (job.get("salary_period") or "annual") in ("annual", "year", "yearly"):
        return job.get("max_salary") or job.get("min_salary") or None
    return None


def payload(job: dict) -> dict:
    return {
        "job_id": job["id"], "title": job["title"], "company": job["company"],
        "seniority_l": [s.lower() for s in job.get("seniority") or []],
        "locations_l": [x.lower() for x in job.get("locations") or []],
        "employment_l": (job.get("employment_type") or "").lower(),
        "salary_usd_year": _salary_usd_year(job),
        "pub_ts": job.get("pub_ts") or 0,
        "expiry_ts": job.get("expiry_ts") or 0,
        "embed_text": job_text(job),
        "job": {k: v for k, v in job.items() if k != "description"},  # карточка без полного текста
    }


# ---------- индекс ----------

class JobIndex:
    def __init__(self, data_dir: Path):
        from qdrant_client import QdrantClient
        self.emb = get_embedder()
        url = os.environ.get("HARNESS_QDRANT_URL")
        data_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.client = QdrantClient(url=url) if url else QdrantClient(path=str(data_dir / "qdrant"))
        except RuntimeError as e:
            if "already accessed" in str(e):
                raise IndexLocked(f"База вакансий {data_dir / 'qdrant'} занята другим запущенным процессом") from None
            raise
        import atexit
        atexit.register(self.client.close)  # иначе при выходе Qdrant ругается в stderr
        self.meta_path = data_dir / "index_meta.json"
        self._ensure_collection()

    def _ensure_collection(self):
        from qdrant_client import models as m
        meta = json.loads(self.meta_path.read_text()) if self.meta_path.exists() else {}
        exists = self.client.collection_exists(COLLECTION)
        if exists and meta.get("embedder") == self.emb.name and meta.get("dim") == self.emb.dim:
            return
        old = []
        if exists:  # другая модель: пересчитаем векторы из сохранённого текста
            pts, off = [], None
            while True:
                batch, off = self.client.scroll(COLLECTION, limit=256, offset=off, with_payload=True)
                pts += batch
                if off is None:
                    break
            old = [p.payload for p in pts]
            self.client.delete_collection(COLLECTION)
        self.client.create_collection(COLLECTION, vectors_config=m.VectorParams(size=self.emb.dim, distance=m.Distance.COSINE))
        self.meta_path.write_text(json.dumps({"embedder": self.emb.name, "dim": self.emb.dim}))
        if old:
            self._upsert_payloads(old)

    def _upsert_payloads(self, payloads: list[dict]):
        from qdrant_client import models as m
        for i in range(0, len(payloads), 64):
            chunk = payloads[i:i + 64]
            vecs = self.emb.embed([p["embed_text"] for p in chunk])
            self.client.upsert(COLLECTION, points=[
                m.PointStruct(id=_uid(p["job_id"]), vector=v, payload=p) for p, v in zip(chunk, vecs, strict=False)])

    def upsert(self, jobs: list[dict]):
        self._upsert_payloads([payload(j) for j in jobs])

    def count(self) -> int:
        return self.client.count(COLLECTION, exact=True).count

    def vectors_for(self, job_ids: list[str]) -> dict[str, list[float]]:
        if not job_ids:
            return {}
        pts = self.client.retrieve(COLLECTION, ids=[_uid(j) for j in job_ids], with_vectors=True, with_payload=True)
        return {p.payload["job_id"]: list(p.vector) for p in pts}

    # --- фильтры ---
    def conditions(self, profile: dict, now: float, max_age_days: int, seen_ids: list[str]) -> dict:
        """Именованные условия: по ним же считаем, какой фильтр сужает выдачу сильнее всего."""
        from qdrant_client import models as m
        F, C = m.Filter, m.FieldCondition
        conds: dict = {}
        conds["fresh"] = F(should=[C(key="pub_ts", range=m.Range(gte=now - max_age_days * 86400)),
                                   C(key="pub_ts", match=m.MatchValue(value=0))])
        conds["not_expired"] = F(should=[C(key="expiry_ts", range=m.Range(gt=now)),
                                         C(key="expiry_ts", match=m.MatchValue(value=0))])
        want = [s.lower() for s in profile.get("seniority", [])]
        if want:
            conds["seniority"] = F(should=[C(key="seniority_l", match=m.MatchAny(any=want)),
                                           m.IsEmptyCondition(is_empty=m.PayloadField(key="seniority_l"))])
        country = (profile.get("work_from_country") or "").strip().lower()
        if country:
            conds["location"] = F(should=[C(key="locations_l", match=m.MatchAny(any=[country])),
                                          m.IsEmptyCondition(is_empty=m.PayloadField(key="locations_l"))])
        et = [e.lower() for e in profile.get("employment_types", [])]
        if et:
            conds["employment_type"] = F(should=[C(key="employment_l", match=m.MatchAny(any=et + [""]))])
        floor = profile.get("min_salary_usd_year")
        if floor:
            conds["salary"] = F(should=[m.IsNullCondition(is_null=m.PayloadField(key="salary_usd_year")),
                                        C(key="salary_usd_year", range=m.Range(gte=floor))])
        return conds

    def count_with(self, flt) -> int:
        return self.client.count(COLLECTION, count_filter=flt, exact=True).count

    def search(self, qvec: list[float], conds: dict, seen_ids: list[str], limit: int):
        from qdrant_client import models as m
        flt = m.Filter(must=list(conds.values()),
                       must_not=[m.HasIdCondition(has_id=[_uid(j) for j in seen_ids])] if seen_ids else None)
        res = self.client.query_points(COLLECTION, query=qvec, query_filter=flt, limit=limit, with_payload=True)
        return res.points
