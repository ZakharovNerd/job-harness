"""Ядро на фейковых вакансиях: поиск, фильтры, профиль, фидбек, изоляция пользователей, чтение страниц."""
import os
import tempfile
import time
from pathlib import Path

from fixtures import write_fixture  # noqa: E402

_tmp = Path(tempfile.mkdtemp())
os.environ["HARNESS_FIXTURE"] = str(write_fixture(_tmp / "jobs.json"))
os.environ["HARNESS_DATA_DIR"] = str(_tmp / "data0")

from job_harness import core, reader  # noqa: E402

PROFILE = {
    "summary": "Хочет роль в оценке качества LLM, без ответственности за прод.",
    "queries": ["llm evaluation", "ai solutions architect"],
    "target_roles": ["AI Evals Engineer"],
    "work_from_country": "Portugal",
    "seniority": ["Entry-level", "Mid-level"],
    "employment_types": ["Full Time"],
    "avoid_keywords": ["on-call", "sales quota"],
    "min_salary_usd_year": 50000,
}


def fresh():
    core.DATA_DIR = Path(tempfile.mkdtemp()) / "data"
    core.save_profile(PROFILE)


def titles(res):
    return [j["title"] for j in res["jobs"]]


def test_state_empty_then_ready():
    core.DATA_DIR = Path(tempfile.mkdtemp()) / "data"
    assert core.state()["onboarding_complete"] is False
    core.save_profile(PROFILE)
    assert core.state()["onboarding_complete"] is True


def test_save_profile_validation():
    core.DATA_DIR = Path(tempfile.mkdtemp()) / "data"
    r = core.save_profile({"queries": "llm", "seniority": ["mid-level", "wizard"], "min_salary_usd_year": "abc"})
    assert r["profile"]["queries"] == ["llm"]
    assert r["profile"]["seniority"] == ["Mid-level"]
    assert any("wizard" in w for w in r["warnings"])
    assert any("min_salary" in w for w in r["warnings"])
    r = core.save_profile({"queries": None})
    assert "queries" not in r["profile"]


def test_hard_filters_and_ranking():
    fresh()
    res = core.search(limit=15)
    got = titles(res)
    assert got[0] == "LLM Evaluation Engineer", got
    for bad in ["Senior ML Platform Engineer", "LLM Evals Scientist", "AI Engineer On-Call Rotation",
                "AI Product Manager", "Data Scientist LLM Evaluation", "AI Solutions Architect Closed",
                "LLM Evaluation Specialist Part-time"]:
        assert bad not in got, bad
    assert res["stats"]["filtered_out"] == {
        "seniority": 1, "location": 1, "avoid_in_title": 1, "salary": 1,
        "stale": 1, "expired": 1, "employment_type": 1,
    }, res["stats"]
    by = {j["title"]: j for j in res["jobs"]}
    assert by["LLM Application Engineer"]["avoid_hits"] == ["on-call"]
    assert by["Sales Engineer AI"]["avoid_hits"] == ["sales quota"]
    assert by["AI Evaluation Analyst"]["salary"].startswith("40 000")


def test_seen_excluded_then_included():
    fresh()
    first = core.search(limit=3)
    second = core.search(limit=3)
    assert not set(titles(first)) & set(titles(second))
    again = core.search(limit=15, include_seen=True)
    assert set(titles(first)) <= set(titles(again))


def test_feedback_moves_scores():
    fresh()
    res = core.search(limit=15)
    by = {j["title"]: j for j in res["jobs"]}
    like_id, dislike_id = by["LLM Evaluation Engineer"]["id"], by["Sales Engineer AI"]["id"]
    base_analyst = by["AI Evaluation Analyst"]["score"]
    base_sales = by["Sales Engineer AI"]["score"]
    core.rate(like_id, "like", "именно про оценку качества")
    out = core.rate(dislike_id, "dislike", "продажи, а не техническая работа")
    assert out["totals"] == {"likes": 1, "dislikes": 1}
    assert "evaluation" in out["learned_positive"] and "sales" in out["learned_negative"]
    res2 = core.search(limit=15, include_seen=True)
    by2 = {j["title"]: j for j in res2["jobs"]}
    assert by2["AI Evaluation Analyst"]["score"] > base_analyst
    assert by2["Sales Engineer AI"]["score"] < base_sales
    assert by2["AI Evaluation Analyst"]["feedback_signal"] > 0
    assert by2["Sales Engineer AI"]["feedback_signal"] < 0
    st = core.state()
    assert st["recent_feedback"][-1]["reason"].startswith("продажи")


def test_unknown_job_and_bad_rating():
    fresh()
    for call in (lambda: core.rate("nope", "like"), lambda: core.job_details("nope"),
                 lambda: core.rate("nope", "meh")):
        try:
            call()
        except core.HarnessError:
            continue
        raise AssertionError("ожидалась HarnessError")


def test_details_and_sample_role():
    fresh()
    res = core.search(limit=1)
    d = core.job_details(res["jobs"][0]["id"])
    assert "Python" in d["description"] and d["salary"] != ""
    s = core.sample_role("LLM Evaluation Engineer", n=5)
    assert s["samples"] and "Mid-level" in s["seniority_distribution"]
    assert all(x["requirements_text"] for x in s["samples"])


def test_empty_profile_is_clear_error():
    core.DATA_DIR = Path(tempfile.mkdtemp()) / "data"
    try:
        core.search()
    except core.HarnessError as e:
        assert "онбординг" in str(e)
        return
    raise AssertionError("ожидалась HarnessError")


def test_country_400_falls_back():
    fresh()
    orig = core._fetch_page

    def picky(params):
        if "country" in params:
            raise core.BadRequest("unknown country")
        return orig(params)

    core._fetch_page = picky
    try:
        res = core.search(limit=5)
    finally:
        core._fetch_page = orig
    assert res["jobs"] and any("страну" in e for e in res["errors"])


def test_source_down_is_reported():
    fresh()
    orig = core._fetch_page

    def down(params):
        raise core.HarnessError("Himalayas недоступен: сеть")

    core._fetch_page = down
    try:
        try:
            core.search()
        except core.HarnessError as e:
            assert "недоступен" in str(e)
            return
        raise AssertionError("ожидалась HarnessError")
    finally:
        core._fetch_page = orig


def test_feedback_queue_applied():
    fresh()
    jid = core.search(1)["jobs"][0]["id"]
    r = core.rate(jid, "dislike", "нужен португальский")
    assert [p["job_id"] for p in r["feedback_to_apply"]] == [jid]
    assert core.state()["feedback_to_apply"]
    sv = core.save_profile({"notes": "no Portuguese"}, applied_feedback=[jid])
    assert sv["feedback_marked_applied"] == [jid] and not sv["feedback_to_apply"]
    core.rate(jid, "like")
    assert not core.state()["feedback_to_apply"]


def test_read_url():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    page = ("<html><head><title>AI Evals Lead</title></head><body><nav>меню</nav><script>var x=1</script>"
            "<h1>AI Evals Lead</h1><p>" + "Строим оценку качества LLM. " * 20 + "</p></body></html>")

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/gone":
                self.send_response(404); self.end_headers(); return
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.end_headers()
            self.wfile.write(page.encode())

        def log_message(self, *a): ...

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        old = os.environ.pop("HARNESS_ALLOW_PRIVATE", None)
        try:  # по умолчанию локальные адреса закрыты
            reader.read_url(base + "/")
            raise AssertionError("ожидалась HarnessError")
        except core.HarnessError as e:
            assert "закрыт" in str(e)
        os.environ["HARNESS_ALLOW_PRIVATE"] = "1"
        r = reader.read_url(base + "/")
        assert r["ok"] and r["title"] == "AI Evals Lead" and "оценку качества LLM" in r["text"]
        assert "меню" not in r["text"] and "var x" not in r["text"]
        g = reader.read_url(base + "/gone")
        assert g["ok"] is False and "404" in g["reason"]
        assert reader.read_url("https://www.linkedin.com/in/someone")["ok"] is False
        try:
            reader.read_url("file:///etc/passwd")
            raise AssertionError("ожидалась BadRequest")
        except core.BadRequest:
            pass
    finally:
        srv.shutdown()
        os.environ.pop("HARNESS_ALLOW_PRIVATE", None)
        if old:
            os.environ["HARNESS_ALLOW_PRIVATE"] = old


def test_read_url_falls_back_to_reader():
    calls = []
    orig = reader._jina_get
    full = "Title: Agent Architect\nURL Source: x\nMarkdown Content:\n" + "Обязанности и требования. " * 30
    reader._jina_get = lambda url: (calls.append(url) or full)
    os.environ["HARNESS_ALLOW_PRIVATE"] = "1"
    os.environ.pop("HARNESS_READER", None)
    try:
        # 404 на прямом запросе -> берём из читалки
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/spa":  # страница почти без текста (рисуется скриптами)
                    self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
                    self.wfile.write(b"<html><head><title>App</title></head><body><div id=root></div></body></html>")
                else:
                    self.send_response(403); self.end_headers()

            def log_message(self, *a): ...

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"
        r = reader.read_url(base + "/spa")
        assert r["ok"] and r["via"] == "jina-reader" and r["title"] == "Agent Architect" and "Обязанности" in r["text"]
        assert reader.read_url(base + "/closed")["via"] == "jina-reader"
        n = len(calls)
        assert reader.read_url("https://www.linkedin.com/in/x")["ok"] is False and len(calls) == n   # закрытые сайты не отправляем
        os.environ["HARNESS_READER"] = "off"
        off = reader.read_url(base + "/spa")
        assert len(calls) == n  # /closed и /spa уже посчитаны, при off новых обращений нет
        assert off.get("via") is None and off["ok"] and off.get("note")
        srv.shutdown()
    finally:
        reader._jina_get = orig
        os.environ.pop("HARNESS_ALLOW_PRIVATE", None)
        os.environ.pop("HARNESS_READER", None)


def test_location_text_is_short():
    fresh()
    core.save_profile({"work_from_country": "Portugal"})
    many = ["Portugal"] + [f"C{i}" for i in range(49)]
    assert core._location({"locations": many}) == "удалёнка, твоя страна входит в 50 допустимых"
    assert core._location({"locations": [f"C{i}" for i in range(20)]}) == "удалёнка в 20 странах, твоей в списке нет"
    assert core._location({"locations": ["Spain", "France"]}) == "только: Spain, France"
    assert core._location({"locations": []}) == "без ограничений по странам"


def test_profile_changes_are_human_readable_and_clear_queue():
    fresh()
    core.save_profile({"target_roles": ["AI Architect"], "seniority": ["Mid-level"], "queries": ["ai architect"]})
    core._write("queue", [{"job_id": "x", "why": "", "risk": ""}])
    r = core.save_profile({"avoid_keywords": ["Principal"], "seniority": ["Senior"]}, applied_feedback=[])
    assert any(c.startswith("исключения: добавлено Principal") for c in r["changes"])
    assert core._read("queue", []) != []            # без применённых причин очередь не трогаем
    core.rate(core.search(limit=1)["jobs"][0]["id"], "dislike", "слишком старший")
    pend = core.pending_feedback()
    r = core.save_profile({"avoid_keywords": ["Principal", "Staff"]}, applied_feedback=[p["job_id"] for p in pend])
    assert r["feedback_marked_applied"] and r["changes"] == ["исключения: добавлено Staff"]
    assert core._read("queue", []) == []             # очередь собрана по старому профилю: сбрасываем
    assert core.profile_changes({"a": 1}, {"a": 1}) == []


def test_auto_card_explains_with_real_facts_and_varies():
    fresh()
    core.save_profile({"summary": "x", "target_roles": ["AI Solutions Architect"], "queries": ["AI", "solutions"],
                       "avoid_keywords": ["on-call"], "min_salary_usd_year": 50000, "work_from_country": "Portugal"})
    cards = {j["title"]: core._job_card(j["id"]) for j in core.search(limit=12, include_seen=True)["jobs"]}
    assert len(cards) >= 5
    why = {c["why"] for c in cards.values()}
    risk = {c["risk"] for c in cards.values()}
    assert len(why) >= 3 and len(risk) >= 3                      # не одна и та же строка у всех
    assert "Solutions" in next(c["why"] for t, c in cards.items() if "Solutions Architect" in t)
    assert "on-call" in cards["LLM Application Engineer"]["risk"]          # реальное упоминание в тексте
    assert "продаж" in cards["Sales Engineer AI"]["risk"]                  # продажная роль по названию
    assert cards["LLM Evaluation Engineer"]["what"]                          # есть строка «о чём»
    # то, что написал агент, автоподстановка не перетирает
    j = next(iter(cards.values()))
    assert core._job_card(j["id"], "своё", "")["why"] == "своё"


def test_queries_are_fetched_in_parallel_and_order_is_kept():
    fresh()
    import threading
    core.save_profile({"queries": ["q1", "q2", "q3", "q4"], "summary": "x"})
    saved_fix, saved_pages = core.FIXTURE, core._search_pages
    threads = set()

    def slow(q, profile, sort, pages, errors):
        threads.add(threading.get_ident())
        time.sleep(0.4)
        return [{"title": f"Job {q}", "companyName": "C", "guid": f"https://x.test/{q}", "categories": [],
                 "seniority": [], "locationRestrictions": [], "excerpt": q}]
    core.FIXTURE, core._search_pages = None, slow
    try:
        t0 = time.time()
        res = core.search(limit=8)
        took = time.time() - t0
    finally:
        core.FIXTURE, core._search_pages = saved_fix, saved_pages
    assert took < 1.0 and len(threads) > 1, (took, len(threads))      # 4 запроса по 0.4 с не идут друг за другом
    assert res["stats"]["fetched_unique"] == 4


def test_legacy_data_migration_gives_files_to_the_named_user_only():
    from job_harness import migrate as migrate_legacy
    root = Path(tempfile.mkdtemp())
    for n in ("profile", "feedback", "chat_history"):
        (root / f"{n}.json").write_text('{"x": 1}')
    (root / "owner.json").write_text('{"chat_id": 5}')
    (root / "http_cache.json").write_text("{}")            # общий кэш остаётся на месте
    (root / "qdrant").mkdir()
    moved = migrate_legacy.migrate(root, 42)
    assert set(moved) == {"profile.json", "feedback.json", "chat_history.json", "qdrant"}
    assert (root / "users" / "42" / "profile.json").exists() and not (root / "profile.json").exists()
    assert (root / "http_cache.json").exists() and not (root / "owner.json").exists()
    assert migrate_legacy.migrate(root, 42) == []           # повторный запуск ничего не делает
    (root / "profile.json").write_text("{}")
    try:
        migrate_legacy.migrate(root, 42)
        raise AssertionError("не должен затирать существующие данные без --force")
    except SystemExit as e:
        assert "--force" in str(e)



def test_curated_queue_is_not_topped_up_by_rules():
    """Агент отобрал одну вакансию: карточки не должны добираться правилами из того, что он отбросил."""
    fresh()
    core.save_profile({"summary": "x", "target_roles": ["AI Solutions Architect"], "queries": ["AI", "solutions"]})
    jobs = core.search(limit=6)["jobs"]
    assert len(jobs) >= 3
    first = core.job_card(jobs[0]["id"], "почему", "риск", queue=[])
    assert first["id"] == jobs[0]["id"]
    assert core.next_job() == {"done": True, "queue_left": 0, "curated": True}
    # без отбора агента (никто не звал job_card) правила по-прежнему подкачивают карточки
    fresh()
    core.save_profile({"summary": "x", "target_roles": ["AI Solutions Architect"], "queries": ["AI", "solutions"]})
    assert core.next_job().get("auto") is True
