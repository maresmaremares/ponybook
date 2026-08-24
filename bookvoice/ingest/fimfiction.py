"""Fetch a fimfiction story as an epub.

Fimfiction sits behind an aggressive Cloudflare challenge. The fetch tries,
in order: a direct TLS-impersonated request, then the same request with the
user's Firefox cookies (cf_clearance). When both fail, the caller gets a
clear error that tells the user to download the epub manually (the download
button on the story page) and import the file instead.
"""

import logging
import re
import tempfile
from pathlib import Path

from .epub import parse_epub

log = logging.getLogger("bookvoice.fimfiction")

_STORY_RE = re.compile(r"fimfiction\.net/story/(\d+)")

MANUAL_HINT = ("fimfiction blocked the automatic download (Cloudflare). "
               "Open the story in your browser, use its 'Download > EPUB' "
               "button, and import the file here instead.")


class FimfictionError(Exception):
    pass


def story_id(url: str) -> str | None:
    m = _STORY_RE.search(url)
    return m.group(1) if m else None


def _attempts():
    try:
        from curl_cffi import requests as cr
    except ImportError:
        return
    yield lambda url: cr.get(url, impersonate="chrome", timeout=60)

    def with_firefox_cookies(url):
        import browser_cookie3
        cj = browser_cookie3.firefox(domain_name="fimfiction.net")
        cookies = {c.name: c.value for c in cj}
        if not cookies:
            raise FimfictionError("no Firefox cookies for fimfiction.net")
        return cr.get(url, impersonate="firefox135", cookies=cookies, timeout=60)
    yield with_firefox_cookies


def parse_fimfiction(url: str, workdir: Path | None = None):
    sid = story_id(url)
    if not sid:
        raise FimfictionError("the URL contains no fimfiction story id")
    dl = "https://www.fimfiction.net/story/download/%s/epub" % sid
    content = None
    for attempt in _attempts():
        try:
            r = attempt(dl)
        except Exception as e:  # noqa: BLE001
            log.info("fimfiction attempt failed: %s", e)
            continue
        if r.status_code == 200 and r.content[:2] == b"PK":
            content = r.content
            break
        log.info("fimfiction attempt got HTTP %s", r.status_code)
    if content is None:
        raise FimfictionError(MANUAL_HINT)
    workdir = workdir or Path(tempfile.gettempdir())
    epub_path = workdir / ("fimfiction_%s.epub" % sid)
    epub_path.write_bytes(content)
    return parse_epub(epub_path)
