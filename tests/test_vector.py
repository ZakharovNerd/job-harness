"""Проверки векторного пути (Qdrant в локальном режиме, эмбеддер hash без сети). Запуск: python tests/test_vector.py"""
import math
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from fixtures import write_fixture  # noqa: E402

_tmp = Path(tempfile.mkdtemp())
os.environ["HARNESS_FIXTURE"] = str(write_fixture(_tmp / "jobs.json"))
os.environ["HARNESS_EMBEDDER"] = "hash"
os.environ["HARNESS_DATA_DIR"] = str(_tmp / "data0")

import core  # noqa: E402
import vector  # noqa: E402

PROFILE = {
    "summary": "Оценка качества LLM, evals, без ответственности за прод.",
    "queries": ["llm evaluation"],
    "work_from_country": "Portugal",
    "seniority": ["Entry-level", "Mid-level"],
    "employment_types": ["Full Time"],
    "avoid_keywords": ["on-call"],
    "min_salary_usd_year": 50000,
}


def fresh(profile=PROFILE):
    core.DATA_DIR = Path(tempfile.mkdtemp()) / "data"
    core._set_index(None)
    core.save_profile(profile)


def cos(a, b):
    return sum(x * y for x, y in zip(a, b))


def test_filters_run_inside_qdrant():
    fresh(dict(PROFILE, seniority=["Mid-level"]))
    res = core.search(limit=15)
    st = res["stats"]
    assert st["index_size"] >= 5 and st["embedder"] == "hash-384"
    assert st["filter_pass_counts"]["seniority"] < st["index_size"]  # уровни Entry и Senior отсечены самим Qdrant
    for j in res["jobs"]:
        assert j["level"] == "Mid-level" and j["similarity"] is not None
        assert "Part" not in j["type"]
    assert st["tightest_filter"] in st["filter_pass_counts"]


def test_catalog_accumulates_across_queries():
    fresh()
    first = core.search(limit=15)
    n1 = first["stats"]["index_size"]
    core.save_profile({"queries": ["ai solutions architect"]})
    second = core.search(limit=15, include_seen=True)
    assert second["stats"]["index_size"] >= n1
    # вакансия из первого запроса остаётся доступной, хотя второй запрос её не искал
    assert {j["title"] for j in first["jobs"]} & {j["title"] for j in second["jobs"]}


def test_seen_excluded_then_included():
    fresh()
    a = core.search(limit=15)
    b = core.search(limit=15)
    assert a["jobs"] and not b["jobs"]
    c = core.search(limit=15, include_seen=True)
    assert len(c["jobs"]) == len(a["jobs"])


def test_feedback_moves_query_vector():
    fresh()
    res = core.search(limit=15)
    ix = core._index()
    target = res["jobs"][-1]
    v = ix.vectors_for([target["id"]])[target["id"]]
    before = cos(core._query_vector(ix, core.load_profile(), []), v)
    core.rate(target["id"], "dislike", "не то")
    after_dis = cos(core._query_vector(ix, core.load_profile(), core._read("feedback", [])), v)
    core.rate(target["id"], "like", "")
    after_like = cos(core._query_vector(ix, core.load_profile(), core._read("feedback", [])), v)
    assert after_dis < before < after_like, (after_dis, before, after_like)
    assert math.isclose(sum(x * x for x in core._query_vector(ix, core.load_profile(), [])), 1.0, rel_tol=1e-6)


def test_reindex_when_embedder_changes():
    fresh()
    core.search(limit=15)
    ix = core._index()
    n = ix.count()
    ix.client.close()
    old_name = vector.HashEmbedder.name
    vector.HashEmbedder.name = "hash-other"
    try:
        core._set_index(vector.JobIndex(core.DATA_DIR))
        assert core._index().count() == n  # пересчитали из сохранённого текста
        assert "hash-other" in (core.DATA_DIR / "index_meta.json").read_text()
    finally:
        vector.HashEmbedder.name = old_name


def test_fallback_note_when_model_missing():
    vector._EMB = None
    os.environ["HARNESS_EMBEDDER"] = "auto"
    vector.DEFAULT_MODEL = "no/such-model"
    try:
        e = vector.get_embedder()
        assert e.name == "hash-384" and "смысловая модель" in vector.embedder_note()
    finally:
        vector._EMB, vector._EMB_NOTE = None, ""
        os.environ["HARNESS_EMBEDDER"] = "hash"


if __name__ == "__main__":
    tests = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_")]
    for name, fn in tests:
        fn()
        print("ok ", name)
    print(f"Проверки векторного пути пройдены: {len(tests)}")
