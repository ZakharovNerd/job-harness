"""Безопасное чтение публичных страниц (вакансии-примеры): прямой запрос, затем Jina Reader для страниц на скриптах."""
from __future__ import annotations

import html
import ipaddress
import os
import re
import socket
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from .errors import BadRequest, HarnessError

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
        raise HarnessError(f"Адрес {host} не найден") from None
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
