"""Замер качества ранжирования: насколько порядок выдачи совпадает с разметкой «подходит / не подходит».

Два режима:
  job-harness-eval         размеченный набор resources/golden.json (синтетический, живёт в репозитории)
  job-harness-eval --mine  твои собственные оценки (👍/👎) из данных бота, с исключением оцениваемой
                           вакансии из обучающей выборки (leave-one-out), чтобы фидбек не «подсматривал»

Сравниваются варианты: случайный порядок, только ключевые слова, только смысл (эмбеддинги), полный
пайплайн (как в боте) и полный без жёстких фильтров. Метрики: nDCG@10, precision@5, MRR, ROC-AUC.
Работает без Qdrant и без сети: берёт тот же эмбеддер и те же формулы скоринга, что и поиск.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import random
import sys
import time
from pathlib import Path

from . import core, vector

GOLDEN = Path(__file__).parent / "resources" / "golden.json"
VARIANTS = ["random", "keywords", "vector", "full", "full_no_filters"]
NEG = float("-inf")


# ---------- данные ----------

def load_golden(path: Path = GOLDEN, now: float | None = None):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    now = now or time.time()
    jobs, labels = [], {}
    for r in data["jobs"]:
        raw = {k: v for k, v in r.items() if k not in ("label", "age_days", "expires_in_days")}
        raw["pubDate"] = int(now - r["age_days"] * 86400)
        raw["expiryDate"] = int(now + r.get("expires_in_days", 30) * 86400)
        job = core.normalize(raw)
        jobs.append(job)
        labels[job["id"]] = r["label"]
    return data["profile"], data.get("feedback", []), jobs, labels


def load_mine(min_each: int = 2):
    fb = core._read("feedback", [])
    store = core._read("jobs", {})
    rated = [e for e in fb if e["job_id"] in store]
    likes = sum(e["rating"] == "like" for e in rated)
    dislikes = sum(e["rating"] == "dislike" for e in rated)
    if likes < min_each or dislikes < min_each:
        raise SystemExit(f"Мало оценок для замера: 👍 {likes}, 👎 {dislikes}. Нужно хотя бы по {min_each} каждого вида.")
    labels = {e["job_id"]: 1 if e["rating"] == "like" else 0 for e in rated}
    jobs = [store[i] for i in labels]
    return core.load_profile(), rated, jobs, labels


# ---------- оценки вариантов ----------

def _dot(a, b) -> float:
    return sum(x * y for x, y in zip(a, b, strict=False))


def score_variants(profile: dict, feedback: list[dict], jobs: list[dict], now: float, emb, max_age_days: int = 30):
    """Вернуть {вариант: {job_id: score}}. Отфильтрованные вакансии получают -inf (в конец списка)."""
    vecs = dict(zip([j["id"] for j in jobs], emb.embed([vector.job_text(j) for j in jobs]), strict=False))
    base = emb.embed([core._profile_text(profile)])[0]
    out = {v: {} for v in VARIANTS if v != "random"}
    for j in jobs:
        fb = [e for e in feedback if e["job_id"] != j["id"]]  # leave-one-out
        likes = [vecs[e["job_id"]] for e in fb if e["rating"] == "like" and e["job_id"] in vecs]
        dislikes = [vecs[e["job_id"]] for e in fb if e["rating"] == "dislike" and e["job_id"] in vecs]
        sim = _dot(core._rocchio(base, likes, dislikes), vecs[j["id"]])
        kw = core._score(j, profile, core.token_weights(fb), now)[0]
        blocked = core._hard_filter(j, profile, now, max_age_days) is not None
        out["keywords"][j["id"]] = NEG if blocked else kw
        out["vector"][j["id"]] = NEG if blocked else sim
        out["full"][j["id"]] = NEG if blocked else kw + core.VECTOR_WEIGHT * sim
        out["full_no_filters"][j["id"]] = kw + core.VECTOR_WEIGHT * sim
    return out


# ---------- метрики ----------

def ranked_labels(scores: dict[str, float], labels: dict[str, int]) -> list[int]:
    order = sorted(scores, key=lambda i: -scores[i])  # sorted стабилен: -inf остаются в исходном порядке
    return [labels[i] for i in order]


def ndcg_at(rels: list[int], k: int = 10) -> float:
    def gain(r):
        return 2 ** r - 1
    dcg = sum(gain(r) / math.log2(i + 2) for i, r in enumerate(rels[:k]))
    ideal = sum(gain(r) / math.log2(i + 2) for i, r in enumerate(sorted(rels, reverse=True)[:k]))
    return dcg / ideal if ideal else 0.0


def precision_at(rels: list[int], k: int = 5) -> float:
    top = rels[:k]
    return sum(r >= 1 for r in top) / len(top) if top else 0.0


def mrr(rels: list[int]) -> float:
    for i, r in enumerate(rels):
        if r >= 1:
            return 1 / (i + 1)
    return 0.0


def auc(scores: dict[str, float], labels: dict[str, int]) -> float:
    pos = [scores[i] for i in scores if labels[i] >= 1]
    neg = [scores[i] for i in scores if labels[i] == 0]
    if not pos or not neg:
        return float("nan")
    wins = sum((p > n) + 0.5 * (p == n) for p in pos for n in neg)
    return wins / (len(pos) * len(neg))


def metrics(scores: dict[str, float], labels: dict[str, int]) -> dict[str, float]:
    rels = ranked_labels(scores, labels)
    return {"ndcg@10": ndcg_at(rels), "p@5": precision_at(rels), "mrr": mrr(rels), "auc": auc(scores, labels)}


def random_baseline(labels: dict[str, int], trials: int = 300, seed: int = 7) -> dict[str, float]:
    rnd = random.Random(seed)
    ids, acc = list(labels), []
    for _ in range(trials):
        scores = {i: rnd.random() for i in ids}
        acc.append(metrics(scores, labels))
    return {k: sum(m[k] for m in acc) / trials for k in acc[0]}


def evaluate(profile, feedback, jobs, labels, emb, now=None) -> dict:
    now = now or time.time()
    per = score_variants(profile, feedback, jobs, now, emb)
    res = {"random": random_baseline(labels)}
    for v in VARIANTS[1:]:
        res[v] = metrics(per[v], labels)
    return {"metrics": res, "embedder": emb.name, "semantic": emb.semantic, "jobs": len(jobs),
            "relevant": sum(1 for v in labels.values() if v >= 1)}


# ---------- отчёт ----------

NAMES = {"random": "случайный порядок", "keywords": "только ключевые слова", "vector": "только смысл (вектор)",
         "full": "полный пайплайн (как в боте)", "full_no_filters": "полный без жёстких фильтров"}


def run_golden() -> list[dict]:
    """Замер на золотом наборе строками для дашборда."""
    emb = vector.get_embedder()
    r = evaluate(*load_golden(), emb)
    return [{"variant": NAMES[v], "ndcg10": round(m["ndcg@10"], 3), "p5": round(m["p@5"], 3), "mrr": round(m["mrr"], 3),
             "auc": round(m["auc"], 3), "embedder": r["embedder"]} for v, m in r["metrics"].items()]


def report(r: dict, title: str) -> str:
    lines = [f"## {title}", "",
             f"Вакансий: {r['jobs']}, подходящих: {r['relevant']}. Эмбеддер: `{r['embedder']}`"
             + ("" if r["semantic"] else " (упрощённый, без смысловой модели: часть «только смысл» здесь слабая)"), "",
             "| Вариант | nDCG@10 | P@5 | MRR | ROC-AUC |", "|---|---|---|---|---|"]
    for v in VARIANTS:
        m = r["metrics"][v]
        lines.append(f"| {NAMES[v]} | {m['ndcg@10']:.2f} | {m['p@5']:.2f} | {m['mrr']:.2f} | {m['auc']:.2f} |")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mine", action="store_true", help="замер на твоих оценках из данных бота")
    ap.add_argument("--data", help="папка данных (по умолчанию HARNESS_DATA_DIR или ./data)")
    ap.add_argument("--user", type=int, help="id пользователя Telegram, чьи оценки считать (папка data-telegram/users/<id>)")
    ap.add_argument("--out", help="сохранить отчёт в Markdown-файл")
    a = ap.parse_args(argv)
    if a.data:
        core.DATA_DIR = Path(a.data).expanduser().resolve()
    emb = vector.get_embedder()
    if a.user:
        scope = core.user_context(a.user)
    else:
        scope = contextlib.nullcontext()
    with scope:
        return _run(a, emb)


def _run(a, emb) -> int:
    if a.mine:
        profile, fb, jobs, labels = load_mine()
        text = report(evaluate(profile, fb, jobs, labels, emb), "Замер на моих оценках (leave-one-out)")
    else:
        profile, fb, jobs, labels = load_golden()
        text = report(evaluate(profile, fb, jobs, labels, emb), "Замер на размеченном наборе (синтетика)")
    print(text)
    if a.out:
        Path(a.out).write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
