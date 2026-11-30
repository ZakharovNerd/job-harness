"""Проверки замера качества (eval.py). Запуск: python tests/test_eval.py"""
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_tmp = Path(tempfile.mkdtemp())
os.environ.update(HARNESS_EMBEDDER="hash", HARNESS_DATA_DIR=str(_tmp / "d"))

import core  # noqa: E402
import eval as ev  # noqa: E402
import vector  # noqa: E402


def test_metrics_known_values():
    assert abs(ev.ndcg_at([2, 1, 0]) - 1.0) < 1e-9
    assert ev.ndcg_at([0, 1, 2]) < 0.7
    assert ev.precision_at([1, 0, 2, 0, 0], 5) == 0.4
    assert ev.mrr([0, 0, 1]) == 1 / 3 and ev.mrr([0, 0]) == 0.0
    labels = {"a": 1, "b": 0, "c": 1, "d": 0}
    assert ev.auc({"a": 4, "c": 3, "b": 2, "d": 1}, labels) == 1.0
    assert ev.auc({"a": 1, "c": 1, "b": 1, "d": 1}, labels) == 0.5   # все равны: ничья
    assert ev.auc({"a": 1, "c": 2, "b": 3, "d": 4}, labels) == 0.0


def test_golden_set_is_well_formed():
    profile, fb, jobs, labels = ev.load_golden()
    assert len(jobs) >= 30 and len({j["id"] for j in jobs}) == len(jobs)
    assert set(labels.values()) == {0, 1, 2}
    assert profile["target_roles"] and fb == []


def test_pipeline_beats_random_and_filters_matter():
    profile, fb, jobs, labels = ev.load_golden()
    r = ev.evaluate(profile, fb, jobs, labels, vector.get_embedder())
    m = r["metrics"]
    assert m["full"]["ndcg@10"] >= 0.7 and m["full"]["auc"] >= 0.8
    assert m["full"]["ndcg@10"] > m["random"]["ndcg@10"] + 0.3
    assert m["full"]["ndcg@10"] > m["full_no_filters"]["ndcg@10"] + 0.2   # жёсткие фильтры реально работают


def test_leave_one_out_hides_the_rated_job_from_its_own_score():
    profile, _, jobs, labels = ev.load_golden()
    a, b = jobs[0], jobs[1]   # обе проходят фильтры
    fb = [{"job_id": a["id"], "rating": "like", "title": a["title"], "categories": a["categories"]}]
    emb = vector.get_embedder()
    now = time.time()
    with_fb = ev.score_variants(profile, fb, jobs, now, emb)
    without = ev.score_variants(profile, [], jobs, now, emb)
    assert with_fb["full"][a["id"]] == without["full"][a["id"]]    # собственная оценка не подсказывает себе ответ
    assert with_fb["full"][b["id"]] != without["full"][b["id"]]    # а остальные вакансии оценка сдвигает


def test_mine_mode_needs_enough_ratings_and_runs():
    core.DATA_DIR = _tmp / "mine"
    _, _, jobs, _ = ev.load_golden()
    core._write("profile", {"summary": "x", "target_roles": ["LLM Evaluation Engineer"], "queries": ["LLM evaluation"]})
    core._write("jobs", {j["id"]: j for j in jobs})
    try:
        ev.load_mine()
        raise AssertionError("должен был отказаться: оценок нет")
    except SystemExit as e:
        assert "Мало оценок" in str(e)
    fb = [{"ts": i, "job_id": j["id"], "rating": "like" if i < 3 else "dislike", "reason": "", "applied": True,
           "title": j["title"], "company": j["company"], "categories": j["categories"]} for i, j in enumerate(jobs[:6])]
    core._write("feedback", fb)
    profile, rated, js, labels = ev.load_mine()
    r = ev.evaluate(profile, rated, js, labels, vector.get_embedder())
    assert r["jobs"] == 6 and "full" in r["metrics"]
    assert "Замер" in ev.report(r, "Замер")


if __name__ == "__main__":
    names = [n for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    for n in names:
        globals()[n]()
        print("ok ", n)
    print(f"\nПроверки замера качества пройдены: {len(names)}")
