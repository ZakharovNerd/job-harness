"""Ядро job-harness: источник вакансий (Himalayas), фильтры, скоринг, профиль и фидбек.

Не зависит от MCP: тот же модуль можно подключить к любому интерфейсу
(MCP-сервер сейчас, Telegram-бот потом). Хранилище прототипа: JSON-файлы в data/.
"""
from __future__ import annotations

import hashlib
import html
import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
import json
import contextlib
import contextvars
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from pathlib import Path

import vector

import httpx

API_URL = "https://himalayas.app/jobs/api/search"
DATA_DIR = Path(os.environ.get("HARNESS_DATA_DIR") or Path(__file__).parent / "data")
FIXTURE = os.environ.get("HARNESS_FIXTURE")  # JSON с вакансиями: офлайн-режим для тестов
CACHE_TTL = 6 * 3600  # Himalayas обновляет данные раз в сутки
PAGES_PER_QUERY = 2
SEARCH_WORKERS = 4   # запросов к Himalayas одновременно (вежливо к их лимитам)
VECTOR_WEIGHT = 10   # вес смысловой близости относительно ключевого скоринга
_IO = threading.RLock()  # файлы данных трогают и бот, и рабочие потоки

SENIORITY = ["Entry-level", "Mid-level", "Senior", "Manager", "Director", "Executive"]
EMPLOYMENT = ["Full Time", "Part Time", "Contractor", "Temporary", "Intern", "Volunteer", "Other"]
LIST_FIELDS = ["target_roles", "queries", "must_have_keywords", "avoid_keywords", "seniority", "employment_types"]
STOP = set("a an and the of to for in on at with or as by from is are be we you your our this that will".split())


class HarnessError(Exception):
    """Ожидаемая проблема (сеть, пустой профиль, неизвестная вакансия). Текст уходит агенту."""


class BadRequest(HarnessError):
    """Himalayas ответил 400 (например, не понял страну)."""


# ---------- хранилище ----------
# Данные каждого человека лежат в своей папке: DATA_DIR/users/<id>. Кто «текущий», определяет контекст
# (user_context). В многопользовательском режиме (бот) без контекста код не читает и не пишет ничего,
# а падает: так общие файлы никогда не попадут чужому человеку. Общий только кэш публичных ответов Himalayas.

MULTIUSER = False
SHARED = {"http_cache"}
_USER: contextvars.ContextVar = contextvars.ContextVar("harness_user_dir", default=None)


def data_dir() -> Path:
    d = _USER.get()
    if d is not None:
        return d
    if MULTIUSER:
        raise HarnessError("Нет контекста пользователя: данные без владельца не читаются")
    return DATA_DIR


@contextlib.contextmanager
def user_context(user_id: int):
    """Все чтения и записи внутри блока идут в папку этого человека."""
    token = _USER.set(DATA_DIR / "users" / str(int(user_id)))
    try:
        yield
    finally:
        _USER.reset(token)


def list_users() -> list[int]:
    root = DATA_DIR / "users"
    return sorted(int(p.name) for p in root.iterdir() if p.name.isdigit()) if root.is_dir() else []


def _path(name: str) -> Path:
    return (DATA_DIR if name in SHARED else data_dir()) / f"{name}.json"


def _read(name: str, default):
    with _IO:
        try:
            return json.loads(_path(name).read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return default


def _write(name: str, obj) -> None:
    with _IO:
        _path(name).parent.mkdir(parents=True, exist_ok=True)
        tmp = _path(name).with_suffix(".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(_path(name))


# ---------- текст ----------

def strip_html(s: str) -> str:
    s = re.sub(r"<(br|/p|/div|/h\d|/ul|/ol)[^>]*>", "\n", s or "", flags=re.I)
    s = re.sub(r"<li[^>]*>", "- ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\n{3,}", "\n\n", html.unescape(s)).strip()


def toks(text: str) -> list[str]:
    out = []
    for t in re.findall(r"[a-z0-9][a-z0-9+#.]*", (text or "").lower()):
        t = t.rstrip(".")
        if len(t) >= 2 and t not in STOP:
            out.append(t)
    return out


# ---------- источник: Himalayas ----------

def normalize(raw: dict) -> dict:
    guid = raw.get("guid") or raw.get("applicationLink") or raw.get("title", "")
    desc = strip_html(raw.get("description") or "")
    sen = raw.get("seniority") or []
    if isinstance(sen, str):
        sen = [sen]
    return {
        "id": hashlib.sha1(guid.encode()).hexdigest()[:8],
        "title": raw.get("title") or "",
        "company": raw.get("companyName") or "",
        "url": raw.get("applicationLink") or guid,
        "seniority": sen,
        "employment_type": raw.get("employmentType") or "",
        "min_salary": raw.get("minSalary"),
        "max_salary": raw.get("maxSalary"),
        "currency": raw.get("currency") or "",
        "salary_period": raw.get("salaryPeriod") or "annual",
        "locations": raw.get("locationRestrictions") or [],
        "categories": [c.replace("-", " ") for c in raw.get("categories") or []],
        "excerpt": strip_html(raw.get("excerpt") or "") or desc[:400],
        "description": desc,
        "pub_ts": raw.get("pubDate") or 0,
        "expiry_ts": raw.get("expiryDate") or 0,
    }


def _fixture_page(params: dict) -> list[dict]:
    if params.get("page", 1) > 1:
        return []
    data = json.loads(Path(FIXTURE).read_text(encoding="utf-8"))
    q = set(toks(params.get("q", "")))
    out = []
    for j in data:
        text = f"{j.get('title', '')} {' '.join(j.get('categories', []))} {j.get('excerpt', '')}"
        if not q or q & set(toks(text)):
            out.append(j)
    return out


def _fetch_page(params: dict) -> list[dict]:
    """Одна страница выдачи Himalayas: дисковый кэш, ретраи, разбор 429."""
    if FIXTURE:
        return _fixture_page(params)
    key = json.dumps(params, sort_keys=True)
    hit = _read("http_cache", {}).get(key)
    if hit and time.time() - hit["ts"] < CACHE_TTL:
        return hit["jobs"]
    headers = {"User-Agent": "job-harness-prototype/0.1 (personal use)"}
    last = "неизвестная ошибка"
    for attempt in range(3):
        try:
            r = httpx.get(API_URL, params=params, headers=headers, timeout=20)
        except httpx.HTTPError as e:
            last = f"сеть: {e.__class__.__name__}"
        else:
            if r.status_code == 400:
                raise BadRequest(r.text[:200])
            if r.status_code == 429:
                last = "лимит запросов Himalayas (429)"
                try:
                    wait = float(r.headers.get("Retry-After", 3))
                except ValueError:
                    wait = 3.0
                time.sleep(min(wait, 8))
                continue
            if r.status_code >= 500:
                last = f"ошибка сервера Himalayas ({r.status_code})"
            elif r.status_code >= 400:
                raise HarnessError(f"Himalayas ответил {r.status_code}")
            else:
                try:
                    jobs = r.json().get("jobs", [])
                except ValueError:
                    raise HarnessError("Himalayas вернул не JSON")
                now = time.time()
                with _IO:  # несколько потоков пишут в один кэш
                    cache = {k: v for k, v in _read("http_cache", {}).items() if now - v["ts"] < CACHE_TTL}
                    cache[key] = {"ts": now, "jobs": jobs}
                    _write("http_cache", cache)
                return jobs
        time.sleep(1.5 * (attempt + 1))
    raise HarnessError(f"Himalayas недоступен: {last}")


def _search_pages(q: str, profile: dict, sort: str, pages: int, errors: list[str]) -> list[dict]:
    base = {"q": q, "sort": sort}
    sen = [s for s in profile.get("seniority", []) if s in SENIORITY]
    if sen:
        base["seniority"] = ",".join(sen)
    country = profile.get("work_from_country")
    out: list[dict] = []
    for page in range(1, pages + 1):
        params = dict(base, page=page)
        if country:
            params["country"] = country
        try:
            try:
                jobs = _fetch_page(params)
            except BadRequest:
                params.pop("country", None)
                errors.append(f"Himalayas не понял страну «{country}»: искал без неё, локацию проверил сам")
                jobs = _fetch_page(params)
        except HarnessError as e:
            errors.append(f"запрос «{q}», стр. {page}: {e}")
            break
        if not jobs:
            break
        out += jobs
    return out


def _remember(jobs) -> None:
    with _IO:
        store = _read("jobs", {})
        now = time.time()
        for j in jobs:
            store[j["id"]] = dict(j, saved_ts=now)
        if len(store) > 400:
            store = dict(sorted(store.items(), key=lambda kv: -kv[1]["saved_ts"])[:400])
        _write("jobs", store)


# ---------- пояснения к карточке без LLM ----------

_OFFTOPIC = {"manager": "менеджерская", "sales": "продажная", "account": "аккаунт-менеджерская",
             "support": "роль поддержки", "recruiter": "рекрутерская", "marketing": "маркетинговая"}
_TEXT_RISKS = [  # (regex по тексту вакансии, что сказать человеку)
    (r"on[- ]?call|pager ?duty|24/7", "в тексте есть дежурства (on-call)"),
    (r"\bquota\b|commission", "есть план продаж или комиссия"),
    (r"travel (up to )?\d+\s?%|\d+\s?% (of the time )?travel|frequent travel", "нужны командировки"),
    (r"security clearance|\bclearance required", "требуется допуск (clearance)"),
    (r"must (be|live|reside)[^.]{0,40}(located|based|in the)|work authori[sz]ation (is )?required", "могут требовать жить или иметь право работать в конкретной стране"),
]


def _first_sentence(text: str, n: int = 150) -> str:
    t = re.sub(r"\s+", " ", strip_html(text or "")).strip()
    if not t:
        return ""
    m = re.match(r"(.{40," + str(n) + r"}?[.!?])(\s|$)", t)
    if m:
        return m.group(1)
    return t[:n].rsplit(" ", 1)[0] + ("…" if len(t) > n else "")


def explain(job: dict, profile: dict, now: float | None = None, weights: dict | None = None) -> tuple[str, str]:
    """Короткие «почему подходит» и «на что обратить внимание» из реальных признаков вакансии.
    Риск пишем только когда он действительно виден в вакансии; нет признаков, нет и строки."""
    now = now or time.time()
    score, matched, hits, fb = _score(job, profile, weights or {}, now)
    tt = set(toks(job["title"]))
    best, overlap = None, 0.0
    for r in profile.get("target_roles") or []:
        rt = set(toks(r))
        if rt and len(rt & tt) / len(rt) > overlap:
            best, overlap = r, len(rt & tt) / len(rt)
    age = int((now - job["pub_ts"]) / 86400) if job.get("pub_ts") else None
    country = (profile.get("work_from_country") or "").strip()
    locs = job.get("locations") or []

    why: list[str] = []
    if best and overlap >= 0.5:
        why.append(f"название близко к роли «{best}»")
    rest = [m for m in matched if m != best]
    if rest:
        why.append("в вакансии есть: " + ", ".join(rest[:3]))
    if not locs:
        why.append("удалёнка без привязки к стране")
    elif country and len(locs) <= 4 and country.lower() in [x.lower() for x in locs]:
        why.append(f"можно работать из {country}")
    if _salary(job) and profile.get("min_salary_usd_year"):
        why.append(f"зарплата указана: {_salary(job)}")
    if profile.get("seniority") and job.get("seniority"):
        why.append("уровень " + ", ".join(job["seniority"]) + " из твоих")
    if age is not None and age <= 3:
        why.append("опубликована совсем недавно" if age == 0 else f"опубликована {age} дн. назад")
    if fb >= 0.5:
        why.append("похожа на вакансии, которые ты лайкал")

    risk: list[str] = []
    if hits:
        risk.append("в тексте есть: " + ", ".join(hits[:3]))
    if overlap < 0.5:
        word = next((k for k in _OFFTOPIC if k in tt), None)
        if word:
            risk.append(f"по названию это скорее {_OFFTOPIC[word]} роль, чем твои целевые")
        elif overlap == 0 and profile.get("target_roles"):
            risk.append("название не похоже ни на одну из твоих целевых ролей")
    body = f"{job['title']} {job.get('excerpt', '')} {job.get('description', '')}".lower()
    for rx, msg in _TEXT_RISKS:
        if re.search(rx, body) and msg not in risk and not any(h.lower() in msg for h in hits):
            risk.append(msg)
    yrs = [int(x) for x in re.findall(r"(\d{1,2})\s?\+?\s?(?:years|yrs)", body)]
    need = max(yrs) if yrs else 0
    if need >= int(profile.get("years_experience") or 0) + 3 and need >= 6:
        risk.append(f"просят от {need} лет опыта")
    if profile.get("min_salary_usd_year") and not _salary(job):
        risk.append("зарплата не указана, порог не проверить")
    if age is not None and age > 14:
        risk.append(f"опубликована {age} дн. назад, могла устареть")
    if fb <= -0.5:
        risk.append("похожа на вакансии, которые ты отклонял")
    return "; ".join(why[:2]), "; ".join(risk[:2])


# ---------- профиль ----------

def load_profile() -> dict:
    return _read("profile", {})


def pending_feedback(feedback: list[dict] | None = None) -> list[dict]:
    """Оценки с причиной, которые агент ещё не превратил в правку профиля."""
    fb = _read("feedback", []) if feedback is None else feedback
    jobs = _read("jobs", {})
    out = []
    for e in fb:
        if e.get("reason") and not e.get("applied"):
            j = jobs.get(e["job_id"], {})
            out.append({"job_id": e["job_id"], "rating": e["rating"], "reason": e["reason"],
                        "title": e["title"], "company": e["company"],
                        "level": ", ".join(j.get("seniority", [])) or "не указан"})
    return out


def _mark_applied(job_ids: list[str]) -> list[str]:
    ids = {str(i) for i in job_ids or []}
    with _IO:
        fb = _read("feedback", [])
        done = []
        for e in fb:
            if e["job_id"] in ids and e.get("reason") and not e.get("applied"):
                e["applied"] = True
                done.append(e["job_id"])
        _write("feedback", fb)
    return done


_FIELD_NAMES = {"target_roles": "роли", "queries": "запросы", "must_have_keywords": "обязательные слова",
                "avoid_keywords": "исключения", "seniority": "уровень", "employment_types": "тип занятости",
                "work_from_country": "страна", "min_salary_usd_year": "мин. зарплата, USD/год",
                "summary": "описание", "notes": "заметки"}


def profile_changes(before: dict, after: dict) -> list[str]:
    """Что изменилось в профиле, человеческим языком: по строке на поле."""
    short = lambda v: (str(v)[:80] + "…") if len(str(v)) > 80 else str(v)
    out = []
    for k in dict.fromkeys(list(before) + list(after)):
        a, b = before.get(k), after.get(k)
        if a == b:
            continue
        name = _FIELD_NAMES.get(k, k)
        if isinstance(a, list) or isinstance(b, list):
            old, new = list(a or []), list(b or [])
            parts = []
            if [x for x in new if x not in old]:
                parts.append("добавлено " + ", ".join(x for x in new if x not in old))
            if [x for x in old if x not in new]:
                parts.append("убрано " + ", ".join(x for x in old if x not in new))
            out.append(f"{name}: " + "; ".join(parts))
        elif a is None:
            out.append(f"{name}: {short(b)}")
        elif b is None:
            out.append(f"{name}: убрано")
        else:
            out.append(f"{name}: {short(a)} → {short(b)}")
    return out


def save_profile(updates: dict, applied_feedback: list[str] | None = None) -> dict:
    with _IO:  # чтение профиля и запись должны идти без вмешательства других потоков
        return _save_profile(updates, applied_feedback)


def _save_profile(updates: dict, applied_feedback: list[str] | None = None) -> dict:
    profile = load_profile()
    before = json.loads(json.dumps(profile))
    warnings: list[str] = []
    for key, val in (updates or {}).items():
        if val is None or val == "" or val == []:
            profile.pop(key, None)
            continue
        if key in LIST_FIELDS:
            val = [val] if isinstance(val, str) else list(val)
            val = [str(v).strip() for v in val if str(v).strip()]
        if key in ("seniority", "employment_types"):
            allowed = SENIORITY if key == "seniority" else EMPLOYMENT
            fixed = []
            for v in val:
                m = next((a for a in allowed if a.lower() == v.lower()), None)
                if m:
                    fixed.append(m)
                else:
                    warnings.append(f"{key}: «{v}» не из списка {allowed}, пропущено")
            val = fixed
            if not val:
                profile.pop(key, None)
                continue
        if key == "min_salary_usd_year":
            try:
                val = int(val)
            except (TypeError, ValueError):
                warnings.append("min_salary_usd_year должно быть числом, пропущено")
                continue
        profile[key] = val
    if not (profile.get("queries") or profile.get("target_roles")):
        warnings.append("нет queries и target_roles: поиск не запустится")
    _write("profile", profile)
    marked = _mark_applied(applied_feedback) if applied_feedback else []
    changes = profile_changes(before, profile)
    if marked and changes:
        _write("queue", [])  # очередь собрана по старому профилю: следующая подборка пересчитается
    return {"profile": profile, "warnings": warnings, "feedback_marked_applied": marked, "changes": changes,
            "feedback_to_apply": pending_feedback()}


# ---------- фильтры и скоринг ----------

def _hard_filter(job: dict, profile: dict, now: float, max_age_days: int) -> str | None:
    if job["expiry_ts"] and job["expiry_ts"] < now:
        return "expired"
    if job["pub_ts"] and now - job["pub_ts"] > max_age_days * 86400:
        return "stale"
    want = [s.lower() for s in profile.get("seniority", [])]
    if want and job["seniority"] and not any(s.lower() in want for s in job["seniority"]):
        return "seniority"
    country = (profile.get("work_from_country") or "").strip().lower()
    if country and job["locations"] and country not in [loc.lower() for loc in job["locations"]]:
        return "location"
    floor = profile.get("min_salary_usd_year")
    if floor and job["currency"] == "USD" and job["salary_period"] in ("annual", "year", "yearly"):
        top = job["max_salary"] or job["min_salary"]
        if top and top < floor:
            return "salary"
    et = [e.lower() for e in profile.get("employment_types", [])]
    if et and job["employment_type"] and job["employment_type"].lower() not in et:
        return "employment_type"
    title = set(toks(job["title"]))
    for kw in profile.get("avoid_keywords", []):
        k = toks(kw)
        if k and all(t in title for t in k):
            return "avoid_in_title"
    return None


def token_weights(feedback: list[dict]) -> dict[str, int]:
    """Упрощённый Rocchio: слова из названия и категорий лайкнутых вакансий растут, дизлайкнутых падают."""
    w: dict[str, int] = {}
    for ev in feedback:
        r = 1 if ev["rating"] == "like" else -1
        for t in set(toks(ev["title"]) + toks(" ".join(ev.get("categories", [])))):
            w[t] = w.get(t, 0) + r
    return w


def _learned(feedback: list[dict], k: int = 6) -> dict:
    w = token_weights(feedback)
    pos = [t for t, v in sorted(w.items(), key=lambda x: -x[1]) if v > 0][:k]
    neg = [t for t, v in sorted(w.items(), key=lambda x: x[1]) if v < 0][:k]
    return {"learned_positive": pos, "learned_negative": neg}


def _score(job: dict, profile: dict, weights: dict, now: float):
    phrases = list(dict.fromkeys(
        (profile.get("queries") or []) + (profile.get("target_roles") or []) + (profile.get("must_have_keywords") or [])
    ))
    title = set(toks(job["title"]))
    cats = set(toks(" ".join(job["categories"])))
    exc = set(toks(job["excerpt"]))
    kw_score, matched = 0.0, []
    for p in phrases:
        pt = toks(p)
        if not pt:
            continue
        if all(t in title for t in pt):
            kw_score += 3
            matched.append(p)
        elif all(t in cats for t in pt):
            kw_score += 1.5
            matched.append(p)
        elif all(t in exc for t in pt):
            kw_score += 1
            matched.append(p)
    ftoks = set(toks(job["title"]) + toks(" ".join(job["categories"])))
    fb = max(-6.0, min(6.0, 0.5 * sum(weights.get(t, 0) for t in ftoks)))
    age = (now - job["pub_ts"]) / 86400 if job["pub_ts"] else 99
    rec = 1.0 if age <= 7 else 0.5 if age <= 14 else 0.0
    body = f"{job['title']} {job['excerpt']} {job['description']}".lower()
    hits = [
        a for a in profile.get("avoid_keywords", [])
        if re.search(r"(?<![a-z0-9])" + re.escape(a.lower()) + r"(?![a-z0-9])", body)
    ]
    penalty = min(6.0, 2.0 * len(hits))
    return round(kw_score + fb + rec - penalty, 2), matched, hits, round(fb, 2)


def _salary(job: dict) -> str | None:
    lo, hi = job["min_salary"], job["max_salary"]
    if not lo and not hi:
        return None
    rng = f"{lo:,.0f}–{hi:,.0f}" if lo and hi else f"{(lo or hi):,.0f}"
    return f"{rng} {job['currency']}/{job['salary_period']}".replace(",", " ")


def _location(job: dict) -> str:
    locs = job["locations"]
    n = len(locs)
    if n == 0:
        return "без ограничений по странам"
    if n <= 4:
        return "только: " + ", ".join(locs)
    mine = (load_profile().get("work_from_country") or "").strip().lower()
    if mine and mine in [x.lower() for x in locs]:
        return f"удалёнка, твоя страна входит в {n} допустимых"
    return f"удалёнка в {n} странах, твоей в списке нет" if mine else f"удалёнка в {n} странах"


def _card(job: dict, scored: tuple, now: float) -> dict:
    score, matched, hits, fb = scored
    return {
        "id": job["id"],
        "title": job["title"],
        "company": job["company"],
        "level": ", ".join(job["seniority"]) or "не указан",
        "type": job["employment_type"],
        "salary": _salary(job) or "не указана",
        "location": _location(job),
        "posted_days_ago": int((now - job["pub_ts"]) / 86400) if job["pub_ts"] else None,
        "excerpt": job["excerpt"][:300],
        "url": job["url"],
        "score": score,
        "matched": matched,
        "avoid_hits": hits,
        "feedback_signal": fb,
    }


# ---------- сценарии ----------

def search(limit: int = 8, extra_queries: list[str] | None = None, include_seen: bool = False,
           max_age_days: int = 30, sort: str = "recent") -> dict:
    profile = load_profile()
    base = (profile.get("queries") or profile.get("target_roles") or [])
    queries = list(dict.fromkeys(list(base) + list(extra_queries or [])))[:8]
    if not queries:
        raise HarnessError("В профиле нет queries и target_roles: сначала онбординг и save_profile")
    now = time.time()
    errors: list[str] = []
    found: dict[str, dict] = {}
    # Запросы независимы, ждём сеть параллельно; порядок выдачи сохраняем по порядку запросов.
    ctx = contextvars.copy_context()  # рабочие потоки наследуют «чей это поиск»
    with ThreadPoolExecutor(max_workers=1 if FIXTURE else SEARCH_WORKERS) as pool:
        batches = list(pool.map(lambda q: ctx.copy().run(_search_pages, q, profile, sort, PAGES_PER_QUERY, errors), queries))
    for raws in batches:
        for raw in raws:
            job = normalize(raw)
            found.setdefault(job["id"], job)
    if not found and errors:
        raise HarnessError("; ".join(dict.fromkeys(errors)))
    _remember(found.values())
    if vector.available():
        return _search_vector(profile, found, limit, include_seen, max_age_days, queries, errors, now)
    seen = _read("seen", {})
    weights = token_weights(_read("feedback", []))
    dropped: Counter = Counter()
    scored = []
    for job in found.values():
        reason = _hard_filter(job, profile, now, max_age_days)
        if not reason and not include_seen and job["id"] in seen:
            reason = "already_shown"
        if reason:
            dropped[reason] += 1
            continue
        scored.append((_score(job, profile, weights, now), job))
    scored.sort(key=lambda x: -x[0][0])
    top = scored[: max(1, min(limit, 15))]
    _mark_seen([job["id"] for _, job in top], now)
    return {
        "jobs": [_card(job, sc, now) for sc, job in top],
        "stats": {
            "queries": queries,
            "fetched_unique": len(found),
            "filtered_out": dict(dropped),
            "candidates_after_filters": len(scored),
            "returned": len(top),
        },
        "errors": list(dict.fromkeys(errors)),
        "feedback_to_apply": pending_feedback(),
    }


def _mark_seen(ids: list[str], now: float) -> None:
    with _IO:
        seen = _read("seen", {})
        for i in ids:
            seen[i] = now
        _write("seen", seen)


_INDEXES: dict = {}


def _index():
    d = str(data_dir())
    if d not in _INDEXES:
        _INDEXES[d] = vector.JobIndex(data_dir())
    return _INDEXES[d]


def _set_index(ix):
    """Тесты: _set_index(None) сбрасывает кэш индексов (после смены папки данных)."""
    _INDEXES.clear()
    if ix is not None:
        _INDEXES[str(data_dir())] = ix


def _profile_text(profile: dict) -> str:
    return " ".join(filter(None, [
        profile.get("summary", ""), "Roles: " + ", ".join(profile.get("target_roles") or []),
        "Keywords: " + ", ".join((profile.get("queries") or []) + (profile.get("must_have_keywords") or [])),
        profile.get("notes", "")]))


def _rocchio(base: list[float], likes: list[list[float]], dislikes: list[list[float]]) -> list[float]:
    """Запрос = профиль + 0.6 * центр лайков - 0.4 * центр дизлайков (Rocchio в векторном пространстве)."""
    parts = [(1.0, base)]
    for w, vs in ((0.6, likes), (-0.4, dislikes)):
        if vs:
            parts.append((w, [sum(c) / len(vs) for c in zip(*vs)]))
    return vector._combine(parts)


def _query_vector(ix, profile: dict, feedback: list[dict]) -> list[float]:
    vecs = ix.vectors_for([e["job_id"] for e in feedback])
    pick = lambda kind: [vecs[e["job_id"]] for e in feedback if e["rating"] == kind and e["job_id"] in vecs]
    return _rocchio(ix.emb.embed([_profile_text(profile)])[0], pick("like"), pick("dislike"))


def _search_vector(profile, found, limit, include_seen, max_age_days, queries, errors, now) -> dict:
    ix = _index()
    ix.upsert(list(found.values()))
    seen = _read("seen", {})
    feedback = _read("feedback", [])
    seen_ids = [] if include_seen else list(seen)
    conds = ix.conditions(profile, now, max_age_days, seen_ids)
    qvec = _query_vector(ix, profile, feedback)
    hits = ix.search(qvec, conds, seen_ids, limit=60)
    weights = token_weights(feedback)
    dropped: Counter = Counter()
    scored = []
    for h in hits:
        job = dict(h.payload["job"], description="")
        reason = _hard_filter(job, profile, now, max_age_days)
        if reason:
            dropped[reason] += 1
            continue
        sc = _score(job, profile, weights, now)
        scored.append(((sc[0] + VECTOR_WEIGHT * h.score, *sc[1:]), job, h.score))
    scored.sort(key=lambda x: -x[0][0])
    top = scored[: max(1, min(limit, 15))]
    _mark_seen([job["id"] for _, job, _ in top], now)
    cards = []
    for sc, job, sim in top:
        c = _card(job, sc, now)
        c["similarity"] = round(float(sim), 3)
        cards.append(c)
    passes = {name: ix.count_with(f) for name, f in conds.items()}
    total = ix.count()
    stats = {
        "queries": queries, "fetched_unique": len(found), "index_size": total,
        "filter_pass_counts": passes,  # сколько вакансий каталога проходит каждый фильтр по отдельности
        "tightest_filter": min(passes, key=passes.get) if passes else None,
        "candidates_after_filters": len(hits), "filtered_out": dict(dropped), "returned": len(top),
        "embedder": ix.emb.name, "semantic_model": ix.emb.semantic,
    }
    note = vector.embedder_note()
    return {"jobs": cards, "stats": stats, "feedback_to_apply": pending_feedback(),
            "errors": list(dict.fromkeys(errors)) + ([note] if note else [])}


def sample_role(role: str, n: int = 10) -> dict:
    """Выборка живых вакансий по роли: сырьё для ассессмента (типичные требования и уровни)."""
    errors: list[str] = []
    jobs = [normalize(r) for r in _search_pages(role, {}, "relevant", 1, errors)]
    now = time.time()
    jobs = [j for j in jobs if not (j["expiry_ts"] and j["expiry_ts"] < now)]
    rt = set(toks(role))
    need = max(1, math.ceil(len(rt) / 2))
    close = [j for j in jobs if len(rt & set(toks(j["title"]))) >= need] or jobs
    if not close:
        raise HarnessError(f"Не нашёл вакансий по роли «{role}»" + (": " + "; ".join(errors) if errors else ""))
    _remember(close)
    sample = close[: max(3, min(n, 15))]
    return {
        "role": role,
        "found": len(jobs),
        "title_matches": len(close),
        "seniority_distribution": dict(Counter(s for j in close for s in (j["seniority"] or ["не указан"]))),
        "samples": [
            {
                "title": j["title"],
                "company": j["company"],
                "level": ", ".join(j["seniority"]) or "не указан",
                "salary": _salary(j) or "не указана",
                "categories": j["categories"][:6],
                "requirements_text": j["description"][:1200],
            }
            for j in sample
        ],
        "errors": list(dict.fromkeys(errors)),
    }


def job_details(job_id: str) -> dict:
    job = _read("jobs", {}).get(job_id)
    if not job:
        raise HarnessError(f"Вакансия {job_id} не найдена: она не появлялась в выдаче")
    d = {k: v for k, v in job.items() if k not in ("description", "saved_ts")}
    d["salary"] = _salary(job) or "не указана"
    d["description"] = job["description"][:6000]
    return d


def rate(job_id: str, rating: str, reason: str = "") -> dict:
    if rating not in ("like", "dislike"):
        raise HarnessError("rating должен быть like или dislike")
    job = _read("jobs", {}).get(job_id)
    if not job:
        raise HarnessError(f"Вакансия {job_id} не найдена: она не появлялась в выдаче")
    with _IO:
        fb = [e for e in _read("feedback", []) if e["job_id"] != job_id]
        fb.append({
            "ts": time.time(), "job_id": job_id, "rating": rating, "reason": reason.strip(), "applied": not reason.strip(),
            "title": job["title"], "company": job["company"], "categories": job["categories"],
        })
        _write("feedback", fb)
    return {
        "saved": True, "title": job["title"], "company": job["company"],
        "totals": {"likes": sum(e["rating"] == "like" for e in fb), "dislikes": sum(e["rating"] == "dislike" for e in fb)},
        **_learned(fb),
        "feedback_to_apply": pending_feedback(fb),
    }


def state() -> dict:
    profile = load_profile()
    fb = _read("feedback", [])
    return {
        "profile": profile,
        "onboarding_complete": bool(profile.get("summary") and (profile.get("queries") or profile.get("target_roles"))),
        "counts": {
            "likes": sum(e["rating"] == "like" for e in fb),
            "dislikes": sum(e["rating"] == "dislike" for e in fb),
            "shown": len(_read("seen", {})),
        },
        "recent_feedback": [
            {"title": e["title"], "company": e["company"], "rating": e["rating"], "reason": e["reason"]} for e in fb[-10:]
        ],
        **_learned(fb),
        "feedback_to_apply": pending_feedback(fb),
        "data_dir": str(data_dir()),
        "vector_search": vector.available(),
    }


def export_data(target_dir: str | None = None) -> dict:
    """Выгрузка всего, что накоплено: профиль, оценки с причинами, показанные вакансии. JSON + Markdown."""
    profile = load_profile()
    fb = sorted(_read("feedback", []), key=lambda e: e["ts"])
    jobs = _read("jobs", {})
    seen = _read("seen", {})
    stamp = time.strftime("%Y-%m-%d_%H%M")
    out_dir = Path(target_dir).expanduser() if target_dir and not MULTIUSER else (Path.home() / "Downloads")
    if MULTIUSER or not out_dir.is_dir():  # у бота выгрузка человека лежит в его папке, не в общих «Загрузках»
        out_dir = data_dir() / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)
    rated = {e["job_id"]: e for e in fb}

    def line(j):
        return f"{j['title']}, {j['company']} ({_salary(j) or 'зарплата не указана'}) {j.get('url', '')}"

    shown = [jobs[i] for i in sorted(seen, key=lambda k: -seen[k]) if i in jobs]
    data = {
        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "profile": profile,
        "feedback": fb,
        "shown_jobs": [{"id": j["id"], "title": j["title"], "company": j["company"], "url": j.get("url"),
                        "salary": _salary(j), "rating": rated.get(j["id"], {}).get("rating")} for j in shown],
        "learned": _learned(fb),
    }
    md = ["# Job Harness: выгрузка", f"_{data['exported_at']}_", "", "## Профиль"]
    for k, v in profile.items():
        md.append(f"- **{k}**: {', '.join(map(str, v)) if isinstance(v, list) else v}")
    for title, kind in (("Понравились", "like"), ("Не подошли", "dislike")):
        md += ["", f"## {title}"]
        items = [e for e in fb if e["rating"] == kind]
        md += [f"- {line(jobs[e['job_id']]) if e['job_id'] in jobs else e['title'] + ', ' + e['company']}"
               + (f" — причина: {e['reason']}" if e["reason"] else "") for e in items] or ["- пока нет"]
    unrated = [j for j in shown if j["id"] not in rated]
    md += ["", "## Показаны, без оценки"] + ([f"- {line(j)}" for j in unrated] or ["- нет"])
    jp, mp = out_dir / f"job-harness-export_{stamp}.json", out_dir / f"job-harness-export_{stamp}.md"
    jp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    mp.write_text("\n".join(md) + "\n", encoding="utf-8")
    return {"saved": True, "json": str(jp), "markdown": str(mp),
            "counts": {"profile_fields": len(profile), "ratings": len(fb), "shown": len(shown)}}


def _job_card(job_id: str, why: str = "", risk: str = "") -> dict:
    job = _read("jobs", {}).get(job_id)
    if not job:
        raise HarnessError(f"Вакансия {job_id} не найдена: она не появлялась в выдаче")
    why, risk = (why or "").strip(), (risk or "").strip()
    if not why:  # карточка пришла без пояснений от агента (автоподбор): собираем из фактов вакансии
        why, auto_risk = explain(job, load_profile(), weights=token_weights(_read("feedback", [])))
        risk = risk or auto_risk
    return {"id": job_id, "title": job["title"], "company": job["company"],
            "level": ", ".join(job["seniority"]) or "уровень не указан", "salary": _salary(job) or "зарплата не указана",
            "location": _location(job), "url": job["url"], "why": why, "risk": risk,
            "what": _first_sentence(job.get("excerpt") or job.get("description", ""))}


def job_card(job_id: str, why: str = "", risk: str = "", queue: list[dict] | None = None) -> dict:
    """Карточка вакансии. queue = остальные вакансии подборки [{job_id, why, risk}] по порядку:
    карточка сама покажет их одну за другой после каждой оценки (через next_job)."""
    card = _job_card(job_id, why, risk)
    if queue is not None:
        jobs = _read("jobs", {})
        q = [{"job_id": str(x.get("job_id", "")), "why": x.get("why", ""), "risk": x.get("risk", "")}
             for x in queue if isinstance(x, dict) and str(x.get("job_id", "")) in jobs and x.get("job_id") != job_id]
        _write("queue", q)
    card["queue_left"] = len(_read("queue", []))
    return card


def next_job() -> dict:
    """Следующая вакансия из очереди подборки (пропуская уже оценённые). Пустая очередь: {"done": True}."""
    rated = {e["job_id"] for e in _read("feedback", [])}
    q = _read("queue", [])
    while q:
        item = q.pop(0)
        if item["job_id"] in rated:
            continue
        _write("queue", q)
        card = _job_card(item["job_id"], item.get("why", ""), item.get("risk", ""))
        card["queue_left"] = len(q)
        return card
    # Очередь агента кончилась: подкачиваем сами, по правилам скоринга (с учётом свежих оценок),
    # чтобы карточка не упиралась в тупик и человеку не нужно было писать в чат.
    try:
        found = search(limit=6)
    except HarnessError:
        found = {"jobs": []}
    fresh = [j for j in found["jobs"] if j["id"] not in rated]
    if not fresh:
        _write("queue", [])
        return {"done": True, "queue_left": 0}
    _write("queue", [{"job_id": j["id"], "why": "", "risk": ""} for j in fresh[1:]])
    card = _job_card(fresh[0]["id"], "", "")
    card["queue_left"] = len(fresh) - 1
    card["auto"] = True
    return card


# ---------- чтение публичных страниц (вакансии-примеры) ----------

_CLOSED_HOSTS = ("linkedin.com", "facebook.com", "instagram.com")
_SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form"}
_BLOCK_TAGS = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "tr", "section", "article"}


class _TextOnly(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self.title, self._skip, self._in_title = [], "", 0, False

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        if tag == "title":
            self._in_title = False
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.parts.append(data)


def _check_public(host: str) -> None:
    """Не даём модели ходить в локальную сеть: только публичные адреса (в тестах HARNESS_ALLOW_PRIVATE=1)."""
    if os.environ.get("HARNESS_ALLOW_PRIVATE") == "1":
        return
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise HarnessError(f"Адрес {host} не найден")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise HarnessError("Адрес закрыт: читаю только публичные сайты")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urllib.parse.urlparse(newurl)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise HarnessError("Редирект на недопустимый адрес")
        _check_public(u.hostname)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_direct(url: str, max_chars: int = 8000) -> dict:
    """Прочитать публичную страницу (например, вакансию) и вернуть чистый текст. Страницы за логином
    (LinkedIn и т.п.) и страницы, которые целиком рисуются скриптами, не читаются: тогда нужен вставленный текст."""
    u = urllib.parse.urlparse(url)
    req = urllib.request.Request(u.geturl(), headers={"User-Agent": "Mozilla/5.0 (job-harness)", "Accept": "text/html,text/plain"})
    opener = urllib.request.build_opener(_SafeRedirect())
    try:
        with opener.open(req, timeout=15) as r:
            ctype = r.headers.get("Content-Type", "")
            if "html" not in ctype and "text" not in ctype:
                return {"ok": False, "url": url, "reason": f"Это не страница с текстом ({ctype or 'неизвестный тип'})."}
            raw = r.read(2_000_000)
            charset = r.headers.get_content_charset() or "utf-8"
    except urllib.error.HTTPError as e:
        return {"ok": False, "url": url, "reason": f"Сайт ответил {e.code}: страница недоступна без входа или закрыта от ботов. "
                "Попроси человека вставить текст."}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"ok": False, "url": url, "reason": f"Не удалось открыть страницу ({type(e).__name__})."}
    text = raw.decode(charset, errors="replace")
    if "html" in ctype:
        p = _TextOnly()
        p.feed(text)
        title = html.unescape(p.title).strip()
        text = html.unescape("".join(p.parts))
    else:
        title = ""
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    out = {"ok": True, "url": url, "title": title, "text": text[:max_chars], "truncated": len(text) > max_chars}
    if len(text) < 300:
        out["note"] = "Текста очень мало: страница, видимо, рисуется скриптами или закрыта. Попроси человека вставить текст."
    return out


def _jina_get(url: str) -> str:
    """Низкоуровневый запрос к Jina Reader (r.jina.ai): он открывает страницу в настоящем браузере, выполняет
    скрипты и отдаёт текст. Бесплатно без ключа с лимитом около 20 запросов в минуту, с JINA_API_KEY лимит выше."""
    headers = {"Accept": "text/plain", "X-Return-Format": "markdown", "User-Agent": "job-harness"}
    if os.environ.get("JINA_API_KEY"):
        headers["Authorization"] = "Bearer " + os.environ["JINA_API_KEY"]
    req = urllib.request.Request("https://r.jina.ai/" + url, headers=headers)
    with urllib.request.urlopen(req, timeout=45) as r:
        return r.read(2_000_000).decode("utf-8", errors="replace")


def _read_via_reader(url: str, max_chars: int) -> dict:
    try:
        raw = _jina_get(url)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"ok": False, "url": url, "reason": f"Сервис чтения страниц не ответил ({type(e).__name__})."}
    title = ""
    m = re.match(r"\s*Title:\s*(.*)", raw)
    if m:
        title = m.group(1).strip()
    if "Markdown Content:" in raw:
        raw = raw.split("Markdown Content:", 1)[1]
    text = re.sub(r"\n\s*\n+", "\n\n", raw).strip()
    return {"ok": True, "url": url, "title": title, "text": text[:max_chars], "truncated": len(text) > max_chars,
            "via": "jina-reader"}


def read_url(url: str, max_chars: int = 8000) -> dict:
    """Прочитать публичную страницу (например, вакансию) и вернуть чистый текст. Сначала прямой запрос; если
    страница пустая (рисуется скриптами) или не отдалась, пробует сервис Jina Reader, который выполняет скрипты
    (ему уходит только адрес страницы; отключить: HARNESS_READER=off). Страницы за входом (LinkedIn и т.п.) не
    читаются: тогда нужен вставленный человеком текст."""
    url = (url or "").strip()
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise BadRequest("Нужна ссылка вида https://...")
    host = u.hostname.lower()
    if any(host == h or host.endswith("." + h) for h in _CLOSED_HOSTS):
        return {"ok": False, "url": url, "reason": "Этот сайт закрыт для автоматического чтения (нужен вход). "
                "Попроси человека вставить текст."}
    _check_public(host)
    res = _read_direct(url, max_chars)
    thin = (not res["ok"]) or bool(res.get("note"))
    if thin and os.environ.get("HARNESS_READER", "on") != "off":
        alt = _read_via_reader(url, max_chars)
        if alt["ok"] and len(alt["text"]) >= 300:
            return alt
    return res
