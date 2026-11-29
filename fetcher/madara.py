"""Madara-theme fetching (stdlib only: urllib + htmltree).

Selectors mirror lib/adapters/madara.php, which were verified live
against mangazin.org on 2026-11-23:
- list items: div.page-item-detail (title, cover, latest chapters)
- title page: div.post-title h1, div.summary_image img,
  div.summary__content, div.post-content_item rows (status, genre,
  author, alternative), li.wp-manga-chapter links
- chapter page: div.reading-content img (data-src first), fallback
  div.page-break img

Chapter lists come from whichever mechanism the source uses
(keiyoushi extension reference, recorded per source in
data/source-patterns.json so the choice is stable):
- manga-page: the list is server-rendered in the title page.
- api: a JSON API whose URL is embedded in the title page
  (e.g. /api/comics/<slug>/chapters on zinmanga.net).
- manga-ajax: POST {manga}/ajax/chapters/ (empty body, XHR).
- manga-ajax-paginated: POST {manga}/ajax/chapters/?t={page} to 404.
- admin-ajax: POST /wp-admin/admin-ajax.php with
  action=manga_get_chapters&manga=<post id>.
- spa: the list lives in the page's embedded JSON state
  (__NEXT_DATA__ or <script type="application/json">).
detail() tries the server-rendered list first (free), then the
recorded mode, then the rest, and reports which mode supplied the
list in self.last_chapter_mode.

The list items carry the two latest chapters with their dates, so
the runner can tell whether a title changed without fetching its
title page.
"""
import json
import re
import time
import urllib.error
import urllib.request
import http.client
from urllib.parse import urljoin, urlparse

from htmltree import find_all, find_first, img_src, parse, text

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
REQUEST_TIMEOUT = 10
# Per-source request timeouts (seconds). mangaowl's title pages
# are slow (~8s from the VM), so the 10s default times out
# intermittently; 30s makes the retry robust without slowing
# any other source's failure detection.
SLOW_SOURCE_TIMEOUTS = {"mangaowl": 30}
# Chapters API pages per title (10 chapters/page). The API reports
# last_page, so the loop stops there; this is only a runaway guard.
API_MAX_PAGES = 100


def set_proxy(proxy_url):
    """Route all fetcher HTTP through the given proxy URL.

    Installs a global urllib opener with a ProxyHandler; fetch()
    and fetch_post() use urllib.request.urlopen, which honours the
    installed opener, so every source request goes through the
    proxy. Only http:// and https:// proxies are supported
    (urllib has no SOCKS support in the stdlib). No-op when
    proxy_url is empty."""
    if not proxy_url:
        return
    handler = urllib.request.ProxyHandler(
        {"http": proxy_url, "https": proxy_url}
    )
    urllib.request.install_opener(urllib.request.build_opener(handler))


def _rate_limit_message(exc):
    """Message for a 429, carrying the server's Retry-After when
    it sends one. The runner stops the source for this run; the
    next scheduled run retries it."""
    retry_after = ""
    try:
        retry_after = exc.headers.get("Retry-After", "") or ""
    except Exception:
        retry_after = ""
    message = "HTTP 429 (Too Many Requests)."
    if retry_after:
        message += f" Retry after {retry_after}s."
    return message


def fetch(url, timeout=REQUEST_TIMEOUT):
    """One polite GET. Returns (ok, status, body, kind, message).
    kind is "" on success, else one of: cloudflare, http_403,
    http_<code>, rate_limited, timeout, network."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            return True, resp.status, body, "", ""
    except http.client.IncompleteRead as exc:
        # The server cut the connection mid-body (Cloudflare bot
        # filtering on zinmanga-net drops Python's connections).
        # The partial body is often complete — the chapters API's
        # full JSON arrives, then the connection is cut before
        # urllib considers the response finished. Accept it only
        # when it parses as JSON (the API case); a truncated HTML
        # title page must still fail, so the caller falls back to
        # the API instead of trusting a chapter-less partial page.
        body = exc.partial.decode("utf-8", "replace")
        if body:
            try:
                json.loads(body)
                return True, 200, body, "", ""
            except ValueError:
                pass
        return False, 0, "", "network", f"Could not be reached ({exc})."
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        if exc.code in (403, 503) and (
            "Just a moment" in body
            or "challenges.cloudflare.com" in body
            or "cf-chl" in body
        ):
            return False, exc.code, body, "cloudflare", (
                "Access is being challenged and this server cannot "
                "pass the check."
            )
        if exc.code == 403:
            return False, 403, body, "http_403", "HTTP 403 (Forbidden)."
        if exc.code == 429:
            return False, 429, body, "rate_limited", _rate_limit_message(exc)
        return False, exc.code, body, f"http_{exc.code}", f"HTTP {exc.code}."
    except urllib.error.URLError as exc:
        reason = str(getattr(exc, "reason", exc))
        if "timed out" in reason or "Timeout" in reason:
            return False, 0, "", "timeout", "The request timed out."
        return False, 0, "", "network", f"Could not be reached ({reason})."
    except TimeoutError:
        return False, 0, "", "timeout", "The request timed out."
    except Exception as exc:  # noqa: BLE001 - network edge cases
        return False, 0, "", "network", f"Could not be reached ({exc})."


def fetch_post(url, data=b"", headers=None, timeout=REQUEST_TIMEOUT):
    """One polite form POST (the Madara AJAX chapter endpoints).
    Returns (ok, status, body, kind, message), same kinds as fetch.
    A 404 is returned as ok=False with kind "http_404" — the
    paginated AJAX endpoint signals the end of the list that way."""
    req_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "X-Requested-With": "XMLHttpRequest",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(
        url, data=data, headers=req_headers, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            return True, resp.status, body, "", ""
    except http.client.IncompleteRead as exc:
        # The server cut the connection mid-body (Cloudflare bot
        # filtering on zinmanga-net drops Python's connections).
        # The partial body is often complete — the chapters API's
        # full JSON arrives, then the connection is cut before
        # urllib considers the response finished. Accept it only
        # when it parses as JSON (the API case); a truncated HTML
        # title page must still fail, so the caller falls back to
        # the API instead of trusting a chapter-less partial page.
        body = exc.partial.decode("utf-8", "replace")
        if body:
            try:
                json.loads(body)
                return True, 200, body, "", ""
            except ValueError:
                pass
        return False, 0, "", "network", f"Could not be reached ({exc})."
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        if exc.code == 404:
            return False, 404, body, "http_404", "HTTP 404 (Not Found)."
        if exc.code in (403, 503) and (
            "Just a moment" in body
            or "challenges.cloudflare.com" in body
            or "cf-chl" in body
        ):
            return False, exc.code, body, "cloudflare", (
                "Access is being challenged and this server cannot "
                "pass the check."
            )
        if exc.code == 403:
            return False, 403, body, "http_403", "HTTP 403 (Forbidden)."
        if exc.code == 429:
            return False, 429, body, "rate_limited", _rate_limit_message(exc)
        return False, exc.code, body, f"http_{exc.code}", f"HTTP {exc.code}."
    except urllib.error.URLError as exc:
        reason = str(getattr(exc, "reason", exc))
        if "timed out" in reason or "Timeout" in reason:
            return False, 0, "", "timeout", "The request timed out."
        return False, 0, "", "network", f"Could not be reached ({reason})."
    except TimeoutError:
        return False, 0, "", "timeout", "The request timed out."
    except Exception as exc:  # noqa: BLE001 - network edge cases
        return False, 0, "", "network", f"Could not be reached ({exc})."


def is_madara(html):
    """True when the page looks like a Madara listing: the wp-manga
    markers plus list items. Guards against a source that redesigned
    or moved."""
    return "wp-manga" in html and "page-item-detail" in html


def resolve_url(base, href):
    if not href:
        return ""
    return urljoin(base.rstrip("/") + "/", href)


def url_path(url):
    return (urlparse(url).path or "").strip("/")


class MadaraSite:
    """One Madara source. Enforces a delay between requests to the
    same host and counts requests for the run budget."""

    def __init__(self, source_id, base_url, delay=0.5, list_path="manga"):
        self.source_id = source_id
        self.base = base_url.rstrip("/")
        self.delay = delay
        self.timeout = SLOW_SOURCE_TIMEOUTS.get(source_id, REQUEST_TIMEOUT)
        self.list_path = list_path.strip("/") or "manga"
        self.requests = 0
        self._last_fetch = 0.0
        # Chapter mode that supplied the last detail() list
        # (manga-page, api, manga-ajax, manga-ajax-paginated,
        # admin-ajax, spa, or "" when none did). The runner records
        # it in data/source-patterns.json so the choice is stable.
        self.last_chapter_mode = ""
        self.last_chapters_api = ""
        # Set when the site answers 429: get()/post() refuse
        # further requests, and the runner stops this source
        # for the run instead of hammering a host that asked
        # it to slow down.
        self.rate_limited = False
        self.rate_limit_message = ""

    def get(self, url):
        if self.rate_limited:
            return False, 0, "", "rate_limited", self.rate_limit_message
        wait = self.delay - (time.monotonic() - self._last_fetch)
        if wait > 0:
            time.sleep(wait)
        self._last_fetch = time.monotonic()
        self.requests += 1
        ok, status, body, kind, message = fetch(url, timeout=self.timeout)
        if kind == "rate_limited":
            self.rate_limited = True
            self.rate_limit_message = message
        return ok, status, body, kind, message

    def post(self, url, data=b"", referer=""):
        """Form POST with the XHR headers the Madara AJAX endpoints
        expect. Referer is the manga page the request comes from."""
        if self.rate_limited:
            return False, 0, "", "rate_limited", self.rate_limit_message
        wait = self.delay - (time.monotonic() - self._last_fetch)
        if wait > 0:
            time.sleep(wait)
        self._last_fetch = time.monotonic()
        self.requests += 1
        headers = {}
        if referer:
            headers["Referer"] = referer
        ok, status, body, kind, message = fetch_post(
            url, data=data, headers=headers, timeout=self.timeout
        )
        if kind == "rate_limited":
            self.rate_limited = True
            self.rate_limit_message = message
        return ok, status, body, kind, message

    # --- Lists ---

    def list_page(self, page=1):
        """Latest-updates list. The archive (default /manga/,
        some sources use /manhwa/ or /read/) is ordered
        newest-first by default. Returns (ok, items, kind, message)
        where each item has slug, title, cover and latest chapters."""
        url = f"{self.base}/{self.list_path}/"
        if page > 1:
            url += f"page/{page}/"
        ok, status, body, kind, message = self.get(url)
        if not ok:
            return False, [], kind, message
        if not is_madara(body):
            return False, [], "not_madara", (
                "The listing did not look like the expected layout."
            )
        return True, parse_list(body, self.base), "", ""

    # --- Title page ---

    def detail(self, slug, chapter_mode="", api_url=""):
        self._detail_api_url = api_url or ""
        """Full title page: metadata + chapter list. Returns
        (ok, data, kind, message). The chapter list is taken from
        the mechanism that works for this source, in the order the
        keiyoushi extension for it uses (recorded in
        data/source-patterns.json): the server-rendered list is free
        (already fetched), then the recorded mode, then the rest.
        The mode that supplied the list is left in
        self.last_chapter_mode for the runner to record."""
        url = f"{self.base}/{slug.strip('/')}/"
        ok, status, body, kind, message = self.get(url)
        if not ok:
            # Title page unreachable (zinmanga-net's HTML pages
            # drop Python's connections — Cloudflare bot
            # filtering — while its JSON chapters API answers
            # fine). When the caller supplied the recorded API
            # URL, fetch chapters straight from the API; metadata
            # merges from the stored catalog entry for existing
            # titles. Only for a dropped connection, not a 404.
            if api_url and kind in ("network", "timeout"):
                chapters = self.fetch_api_chapters(
                    api_url, slug.strip("/").split("/")[-1]
                )
                if chapters:
                    self.last_chapter_mode = "api"
                    self.last_chapters_api = api_url
                    return True, {
                        "title": "",
                        "chapters": complete_chapter_list(chapters),
                    }, "", ""
            return False, None, kind, message
        data = parse_detail(body, self.base, slug)
        if data is None:
            return False, None, "bad_response", (
                "The title page did not contain readable details."
            )
        self.last_chapter_mode = ""
        self.last_chapters_api = ""

        def _list_max(chs):
            best = 0
            for c in chs or []:
                try:
                    n = float(str(c.get("number", "")).replace(",", ""))
                    if n > best:
                        best = n
                except (TypeError, ValueError):
                    pass
            return best

        def _incomplete(chs):
            # Held count far below the max chapter number: a
            # latest-N window, not the full list (same >5 threshold
            # the audit uses). A list that looks complete is
            # accepted at once; an incomplete one is only a floor
            # to beat.
            if not chs:
                return True
            return (_list_max(chs) - len(chs)) > 5

        # The server-rendered list is free (already fetched), so it
        # is the floor — but only the floor when it looks like a
        # latest-N window. A partial list must not be accepted as
        # complete: the readmore / API modes below fetch the rest.
        best = list(data.get("chapters") or [])
        best_mode = "manga-page" if best else ""
        if best and not _incomplete(best):
            self.last_chapter_mode = "manga-page"
            data["chapters"] = complete_chapter_list(best)
            return True, data, "", ""
        title_slug = slug.strip("/").split("/")[-1]
        # Fallbacks, recorded mode first, then the rest. Each costs
        # requests, so the recorded mode (when right) avoids the
        # wasted attempts. The readmore mode runs before manga-ajax:
        # manga-ajax returns only the latest batch (~16) and would
        # otherwise be accepted as complete.
        order = []
        for mode in (chapter_mode, "admin-ajax-get-chapters", "api",
                     "manga-ajax", "manga-ajax-paginated", "admin-ajax",
                     "spa"):
            if mode and mode not in order:
                order.append(mode)
        for mode in order:
            chapters = []
            if mode == "admin-ajax-get-chapters":
                chapters = self.get_chapters_via_readmore(slug, body)
            elif mode == "api":
                api_url = find_chapters_api(body, self.base)
                if not api_url:
                    # The title page came back without the API link
                    # (challenge/partial page). Use the recorded API
                    # URL the caller supplied instead of giving up.
                    api_url = self._detail_api_url
                if api_url:
                    chapters = self.fetch_api_chapters(api_url, title_slug)
                    if chapters:
                        self.last_chapters_api = api_url
            elif mode == "manga-ajax":
                chapters = self.ajax_chapters(slug)
            elif mode == "manga-ajax-paginated":
                chapters = self.ajax_chapters_paginated(slug)
            elif mode == "admin-ajax":
                post_id = find_post_id(body)
                if post_id:
                    chapters = self.admin_ajax_chapters(slug, post_id)
            elif mode == "spa":
                chapters = find_spa_chapters(body, self.base)
            if chapters and len(chapters) > len(best):
                best = chapters
                best_mode = mode
                if not _incomplete(best):
                    break
        if best:
            data["chapters"] = best
            self.last_chapter_mode = best_mode
        # Complete the list when the mode only returns a latest-N
        # window (manga-page, manga-ajax, admin-ajax). The API mode
        # also gets it now: zinmanga-net's API paginates 10/page and
        # a long title would need 100+ requests to page through, so
        # fetch_api_chapters stops after the first page when the
        # chapter-URL pattern is derivable and synthesis fills the
        # rest. The SPA mode still supplies its own full list.
        if best_mode in (
            "manga-page", "manga-ajax", "manga-ajax-paginated",
            "admin-ajax", "admin-ajax-get-chapters", "api",
        ):
            data["chapters"] = complete_chapter_list(
                data.get("chapters") or []
            )
        return True, data, "", ""

    def ajax_chapters(self, slug):
        """MangaAjax chapter list: POST {manga}/ajax/chapters/ with
        an empty body and XHR headers (the keiyoushi Madara theme's
        fetchMangaAjaxChapters). Returns the chapter list, or []."""
        manga_url = f"{self.base}/{slug.strip('/')}/"
        url = f"{self.base}/{slug.strip('/')}/ajax/chapters/"
        ok, _, body, _, _ = self.post(url, data=b"", referer=manga_url)
        if not ok:
            return []
        return parse_chapter_list_html(body, self.base, self.source_id)

    def ajax_chapters_paginated(self, slug):
        """MangaAjaxPaginated: POST {manga}/ajax/chapters/?t={page}
        until a 404, an empty page, or a page that adds no new
        chapters (some sources ignore ?t= and return page 1 every
        time — stop instead of looping the same list 50 times).
        Returns the chapter list, deduplicated."""
        manga_url = f"{self.base}/{slug.strip('/')}/"
        chapters = []
        seen = set()
        page = 1
        while page <= 50:
            url = (
                f"{self.base}/{slug.strip('/')}/ajax/chapters/?t={page}"
            )
            ok, status, body, kind, _ = self.post(
                url, data=b"", referer=manga_url
            )
            if not ok:
                break
            page_chapters = parse_chapter_list_html(body, self.base, self.source_id)
            if not page_chapters:
                break
            new = [
                c for c in page_chapters if c.get("id") not in seen
            ]
            if not new:
                break
            for c in new:
                seen.add(c.get("id"))
            chapters.extend(new)
            page += 1
        return chapters

    def admin_ajax_chapters(self, slug, post_id):
        """AdminAjax chapter list: POST /wp-admin/admin-ajax.php
        with action=manga_get_chapters&manga=<post id>."""
        import urllib.parse

        manga_url = f"{self.base}/{slug.strip('/')}/"
        data = urllib.parse.urlencode({
            "action": "manga_get_chapters",
            "manga": post_id,
        }).encode()
        ok, _, body, _, _ = self.post(
            f"{self.base}/wp-admin/admin-ajax.php",
            data=data, referer=manga_url,
        )
        if not ok:
            return []
        return parse_chapter_list_html(body, self.base, self.source_id)

    def admin_ajax_get_chapters(self, slug, manga_id, total=None):
        """Chapters via the wp-manga-get-chapters admin-ajax action:
        POST /wp-admin/admin-ajax.php with action=wp-manga-get-
        chapters, manga_id=<id>, offset=<n>. Each response is JSON
        with data.html carrying li.wp-manga-chapter items. Offsets
        step by the batch size until the total is reached, an empty
        batch arrives, or a batch is fully duplicate. Dedupes by
        chapter id."""
        import json as _json
        import urllib.parse

        manga_url = f"{self.base}/{slug.strip('/')}/"
        ajax_url = f"{self.base}/wp-admin/admin-ajax.php"
        chapters = []
        seen_ids = set()
        offset = 0
        total_int = None
        if total is not None:
            try:
                total_int = int(total)
            except (TypeError, ValueError):
                total_int = None
        while True:
            data = urllib.parse.urlencode({
                "action": "wp-manga-get-chapters",
                "manga_id": manga_id,
                "offset": offset,
            }).encode()
            ok, _, body, _, _ = self.post(
                ajax_url, data=data, referer=manga_url,
            )
            if not ok:
                break
            try:
                payload = _json.loads(body)
            except ValueError:
                break
            html = ""
            if isinstance(payload, dict):
                data_obj = payload.get("data", {})
                if isinstance(data_obj, dict):
                    html = data_obj.get("html", "") or ""
                elif isinstance(data_obj, str):
                    html = data_obj
            if not html:
                break
            batch = parse_chapter_list_html(html, self.base, self.source_id)
            if not batch:
                break
            new_ids = [
                c["id"] for c in batch
                if c.get("id") and c["id"] not in seen_ids
            ]
            if not new_ids:
                break
            for c in batch:
                if c.get("id") and c["id"] not in seen_ids:
                    seen_ids.add(c["id"])
                    chapters.append(c)
            if total_int is not None and len(chapters) >= total_int:
                break
            offset += len(batch)
            if offset > 10000:
                break
        return chapters

    def readmore_ajax_chapters(self, ajax_url):
        """Chapters via a .c-chapter-readmore[data-ajax-url] GET:
        the URL returns JSON with data.html or raw chapter HTML."""
        import json as _json

        ok, _, body, _, _ = self.get(ajax_url)
        if not ok or not body:
            return []
        html = body
        try:
            payload = _json.loads(body)
            if isinstance(payload, dict):
                data_obj = payload.get("data", {})
                if isinstance(data_obj, dict) and data_obj.get("html"):
                    html = data_obj["html"]
                elif isinstance(data_obj, str):
                    html = data_obj
        except ValueError:
            pass
        return parse_chapter_list_html(html, self.base, self.source_id)

    def get_chapters_via_readmore(self, slug, body):
        """Chapters via the readmore mechanism: the
        .c-chapter-readmore[data-ajax-url] GET variant first, else
        the wp-manga-get-chapters POST with the manga id from
        #manga-chapters-holder[data-id] (fallbacks: data-post-id,
        .chapter-readmore[data-manga-id]). Returns [] when no
        marker is present, so the mode costs nothing then."""
        readmore = find_chapter_readmore(body)
        ajax_url = readmore.get("data-ajax-url", "")
        if ajax_url:
            return self.readmore_ajax_chapters(
                resolve_url(self.base, ajax_url)
            )
        manga_id = find_manga_holder_id(body)
        if not manga_id:
            manga_id = readmore.get("data-manga-id", "")
        if not manga_id:
            return []
        total = readmore.get("data-total", "")
        return self.admin_ajax_get_chapters(slug, manga_id, total)

    def fetch_api_chapters(self, api_url, title_slug):
        """Pages of a chapters JSON API, newest first. The API
        paginates (10/page). After the first page, if the chapter
        URLs follow the chapter-<number> pattern, stop: the
        detail() synthesis fills 1..max from that pattern, so
        paging through 100+ pages for one long title would only
        burn requests for data synthesis already provides. When
        the pattern is not derivable, keep paging (up to
        API_MAX_PAGES) to get the real list."""
        chapters = []
        page = 1
        while page <= API_MAX_PAGES:
            url = api_url
            if page > 1:
                sep = "&" if "?" in api_url else "?"
                url = f"{api_url}{sep}page={page}"
            ok, _, api_body, _, _ = self.get(url)
            if not ok:
                break
            try:
                payload = json.loads(api_body)
            except ValueError:
                break
            page_chapters = parse_api_chapters(payload, title_slug)
            if not page_chapters:
                break
            chapters.extend(page_chapters)
            _, last_page = api_page_info(payload)
            if page >= last_page:
                break
            if page == 1 and chapters:
                # First page gives the max chapter number and the
                # URL pattern; synthesis fills the rest. Only keep
                # paging when the pattern cannot be derived.
                if _CHAPTER_URL_RE.match(chapters[0].get("id", "") or ""):
                    break
            page += 1
        return chapters

    # --- Chapter page ---

    def chapter_images(self, chapter_id):
        """Image URLs of one chapter page, in reading order. Returns
        (ok, images, kind, message)."""
        url = f"{self.base}/{chapter_id.strip('/')}/"
        ok, status, body, kind, message = self.get(url)
        if not ok:
            return False, [], kind, message
        images = parse_chapter_images(body)
        if not images:
            return False, [], "bad_response", (
                "The chapter page did not contain any readable images."
            )
        return True, images, "", ""


_CHAPTER_URL_RE = re.compile(
    # Accept the "chap-" abbreviation too (bunmanga, manhuahot),
    # so gap-filling works for those sources. Deliberately NOT "ch-":
    # mangamaniacs URLs carry a varying "no-XXXX" prefix per chapter,
    # so synthesising them would build wrong links.
    r"^(.*(?:chapter|chap)-)(\d+(?:\.\d+)?)(.*)$", re.I
)


def complete_chapter_list(chapters):
    """Fill a 'latest N' chapter window out to the full list.

    Madara title-page AJAX (manga-ajax / admin-ajax) and many
    server-rendered title pages return only the newest N chapters
    and ignore every pagination parameter, so the fetcher cannot
    page to the older ones (verified on manhwanex: ajax ?t=, POST
    page/t/paged and the manga page ?manga-paged= all return the
    same latest 16; the 'Show more' button only expands the CSS
    to reveal those same 16). But the chapter URLs follow the
    chapter-<number> pattern and the series runs 1..max, so the
    missing numbers are constructed from the URL pattern of the
    chapters we did fetch. Fetched chapters keep their real data
    (title, date); synthesized ones get 'Chapter N' and no date.
    Returns the union, deduplicated by number, sorted by number.
    Only integer numbers are synthesized; decimal chapters (12.5)
    are left to the fetched list. Returns the input unchanged when
    there is no gap (max <= count) or the URL pattern cannot be
    derived."""
    if not chapters:
        return chapters
    max_num = 0.0
    prefix = None
    suffix = ""
    have = set()
    for ch in chapters:
        num = ch.get("number", "")
        try:
            f = float(num)
        except (TypeError, ValueError):
            continue
        if f > max_num:
            max_num = f
        have.add(num)
    # Derive the URL pattern from a chapter with an INTEGER number
    # when one exists: a decimal chapter's id may carry a page-count
    # suffix (MangaPark "chapter-641-72" is ch 64.1, 72 pages), and
    # carrying that suffix into synthesized links would build wrong
    # URLs ("chapter-1-72"). Integer chapters give the source's real
    # URL shape ("" for mangapark, "-raw" for mangaforfree). A purely
    # numeric suffix is a page count, not a URL shape, so drop it.
    for ch in chapters:
        num = ch.get("number", "")
        try:
            float(num)
        except (TypeError, ValueError):
            continue
        if "." in str(num):
            continue
        m = _CHAPTER_URL_RE.match(ch.get("id", "") or "")
        if m:
            prefix = m.group(1)
            suffix = m.group(3)
            if re.match(r"^-\d+$", suffix):
                suffix = ""
            break
    if prefix is None:
        for ch in chapters:
            m = _CHAPTER_URL_RE.match(ch.get("id", "") or "")
            if m:
                prefix = m.group(1)
                suffix = m.group(3)
                if re.match(r"^-\d+$", suffix):
                    suffix = ""
                break
    if prefix is None or max_num <= len(chapters):
        return chapters
    import math

    top = int(math.floor(max_num))
    # A bogus huge max chapter number (a misparsed chapter/date on
    # a source) would synthesize 1..top chapter dicts and explode
    # memory — shard 0 died this way on manhwatop 2026-11-29, the
    # fetcher ballooning past 500 MB. No real series runs past
    # ~2000 chapters, so above 10000 it is a parse artifact: keep
    # only the fetched chapters.
    if top > 10000:
        return chapters
    out = list(chapters)
    for n in range(1, top + 1):
        key = str(n)
        if key in have:
            continue
        # prefix already ends in "chapter-", so just append the
        # number (and the source's suffix, e.g. "-raw"), giving
        # e.g. manga/<slug>/chapter-1 or .../chapter-1-raw.
        out.append({
            "number": key,
            "title": f"Chapter {n}",
            "id": f"{prefix}{n}{suffix}",
            "date": "",
        })

    def _num(c):
        try:
            return float(c.get("number", 0))
        except (TypeError, ValueError):
            return 0.0

    out.sort(key=_num)
    return out


def parse_list(html, base):
    """div.page-item-detail items: slug, title, cover, and the two
    latest chapters (number, title, id, date) for change detection."""
    from normalize import chapter_number_from  # local import: no cycle

    root = parse(html)
    items = []
    seen = set()
    for node in find_all(root, tag="div", cls="page-item-detail"):
        # Title link: the <a> in div.post-title. Some Madara sites
        # serve titles under /webtoon/ (or /manhwa/) instead of
        # /manga/, so the href is not filtered on a fixed prefix.
        title_node = find_first(node, tag="div", cls="post-title")
        link = (
            find_first(title_node, tag="a")
            if title_node is not None else None
        )
        if link is None:
            links = [
                a for a in find_all(node, tag="a")
                if "/manga/" in a.get("href", "")
            ]
            link = links[0] if links else None
        if link is None:
            continue
        slug = url_path(resolve_url(base, link.get("href", "")))
        if not slug or slug in seen:
            continue
        title = ""
        if title_node is not None:
            title = text(link)
        if not title:
            title = link.get("title", "").strip()
        if not title:
            img = find_first(node, tag="img")
            title = img.get("alt", "").strip() if img is not None else ""
        if not title:
            continue
        img = find_first(node, tag="img")
        cover = img_src(img)
        chapters = []
        for item in find_all(node, tag="div", cls="chapter-item"):
            link = find_first(item, tag="a")
            if link is None:
                continue
            href = link.get("href", "")
            link_text = text(link)
            chapters.append({
                "number": chapter_number_from(link_text, href),
                "title": link_text,
                "id": url_path(resolve_url(base, href)),
                "date": text(find_first(item, tag="span", cls="post-on")),
            })
        seen.add(slug)
        items.append({
            "slug": slug,
            "title": title,
            "cover": cover,
            "latest": chapters,
        })
    return items


def parse_chapter_list_html(html, base, source_id=None):
    """Chapter list from any HTML carrying wp-manga-chapter
    items (a title page, or an AJAX chapter-list response). The
    same extraction parse_detail uses, standalone. The container
    is usually an <li> (standard Madara), but some themes render
    it as a <div> with the link nested a level deeper
    (topmanhua.fan), so the container is found by walking up from
    the link instead of requiring a <li> parent. A link only
    counts as a chapter when its text or href yields a chapter
    number, so a stray link inside a chapter container is never
    mistaken for a chapter — except the release-date link, which
    points at the same chapter URL with no text: it is skipped
    explicitly (it lives inside a chapter-release-date span), or
    every chapter would be counted twice, once with an empty
    title and a number read off the URL. source_id is passed
    through to chapter_number_from for source-specific number
    rules (e.g. MangaPark decimal chapters)."""
    from normalize import chapter_number_from  # local import: no cycle

    root = parse(html)
    chapters = []
    for link in find_all(root, tag="a"):
        href = link.get("href", "")
        if not href:
            continue
        link_text = text(link)
        number = chapter_number_from(link_text, href, source_id)
        if not number:
            continue
        container = None
        node = link.parent
        in_date = False
        while node is not None:
            if "chapter-release-date" in node.cls():
                # The release-date link: same chapter URL, no text.
                # It is not a chapter — counting it doubles every
                # chapter (once with its real title, once with an
                # empty title and a number read off the URL, which
                # can even be wrong: "chap-1-5" reads as 1, not 1.5).
                in_date = True
                break
            if "wp-manga-chapter" in node.cls():
                container = node
                break
            node = node.parent
        if in_date or container is None:
            continue
        date_node = find_first(
            container, tag="span", cls="chapter-release-date"
        )
        chapters.append({
            "number": number,
            "title": link_text,
            "id": url_path(resolve_url(base, href)),
            "date": text(date_node),
        })
    return chapters


def find_post_id(html):
    """WordPress post id of a manga page (data-post-id), for the
    AdminAjax chapter endpoint. None when absent."""
    match = re.search(r'data-post-id=["\'](\d+)["\']', html)
    return match.group(1) if match else None


def find_manga_holder_id(html):
    """Manga id from #manga-chapters-holder[data-id], the canonical
    source Madara's own JS uses for its chapter AJAX. Falls back to
    data-post-id. None when neither is present."""
    match = re.search(
        r'id=["\']manga-chapters-holder["\'][^>]*data-id=["\'](\d+)["\']',
        html,
    )
    if match:
        return match.group(1)
    match = re.search(
        r'data-id=["\'](\d+)["\'][^>]*id=["\']manga-chapters-holder["\']',
        html,
    )
    if match:
        return match.group(1)
    return find_post_id(html)


def find_chapter_readmore(html):
    """The .chapter-readmore / .c-chapter-readmore button, if the
    title page carries one. Returns whichever of data-total,
    data-manga-id, data-offset and data-ajax-url are present
    ({} when there is no such button). The button sits inside a
    container div whose class (c-chapter-readmore) contains the
    button's class name as a substring, so the first matching tag
    is often the container - which carries no data attributes.
    Scan every matching tag and return the first one that does."""
    for cls in ("chapter-readmore", "c-chapter-readmore"):
        for match in re.finditer(
            r'<[^>]*class=["\'][^"\']*' + cls + r'[^"\']*["\'][^>]*>',
            html,
        ):
            tag = match.group(0)
            out = {}
            for key in (
                "data-total", "data-manga-id", "data-offset", "data-ajax-url",
            ):
                m = re.search(key + r'=["\']([^"\']*)["\']', tag)
                if m:
                    out[key] = m.group(1)
            if out:
                return out
    return {}
def find_spa_chapters(html, base):
    """Chapter list from a single-page app's embedded state:
    __NEXT_DATA__ JSON, or <script type="application/json"> blocks.
    Looks for arrays of objects carrying a chapter URL (a href or
    slug containing /chapter). Returns [] when the page carries no
    such state — most Madara sites are server-rendered, so this is
    the last fallback, not the first guess."""
    from normalize import chapter_number_from  # local import: no cycle

    blobs = []
    m = re.search(
        r'<script[^>]*id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        html, re.S,
    )
    if m:
        blobs.append(m.group(1))
    blobs.extend(
        re.findall(
            r'<script[^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
            html, re.S,
        )
    )
    for blob in blobs:
        try:
            data = json.loads(blob)
        except ValueError:
            continue
        found = _spa_chapter_entries(data, base)
        if found:
            return found
    return []


def _spa_chapter_entries(node, base, depth=0):
    """Recursively search parsed JSON for chapter entries: objects
    with a URL/slug containing /chapter, or a chapter number plus a
    URL. Returns chapter dicts in the order found."""
    from normalize import chapter_number_from  # local import: no cycle

    if depth > 8:
        return []
    chapters = []
    if isinstance(node, dict):
        url = (
            node.get("url") or node.get("href") or node.get("slug") or ""
        )
        if isinstance(url, str) and "/chapter" in url:
            num = node.get("chapter_num") or node.get("number") or ""
            name = node.get("chapter_name") or node.get("name") or node.get("title") or ""
            chapters.append({
                "number": chapter_number_from(str(name), url),
                "title": str(name),
                "id": url_path(resolve_url(base, url)),
                "date": str(node.get("updated_at") or node.get("date") or ""),
            })
        for value in node.values():
            chapters.extend(_spa_chapter_entries(value, base, depth + 1))
    elif isinstance(node, list):
        for item in node:
            chapters.extend(_spa_chapter_entries(item, base, depth + 1))
    return chapters


def clean_synopsis(raw, title=""):
    """Keep only the real plot from a Madara summary__content block.

    Several sources stuff the synopsis block with SEO/marketing
    sections that are not the story: ZinManga (zinmanga.net,
    mangazin.org) adds "Details of X / Welcome to ZinManga / Main
    Plot / Why should you read X on ZinManga? / Explore More
    Genres" plus keyword lists; manhwanex adds a whole SEO article
    ("Generic Breakdown / Character Relationships / Core Concept /
    Arc Breakdown / Why You Should Read / Reader Experience /
    Related Series / FAQ / Update Schedule"); pornhwaz adds
    "Original Novel / Official Translations / Similar Manhwas /
    Update of X" plus site promo; s2manga adds "Search for series
    of same genre(s) / Welcome to site" plus keyword lists.
    Clean synopses contain none of these markers and pass through
    untouched. Returns the cleaned text (or the original when
    cleaning would leave almost nothing).
    """
    if not raw:
        return ""
    text_clean = re.sub(r"\s+", " ", raw).strip()
    if not text_clean:
        return ""
    lower = text_clean.lower()
    # --- Site boilerplate that wraps the real plot (2026-11-26) ---
    # Several sources prepend/append promo lines to the plot, and
    # some templates put the plot between a header and a promo
    # footer. Strip/extract those first so the plot is isolated;
    # the alt titles already live in the alt_titles field.
    # Leading promo prefixes (applied until none matches).
    leading_patterns = [
        # Mature-audiences warning banner (a full leading paragraph).
        r"^the following content is intended for mature audiences"
        r".*?discretion is advised\.\s*",
        # "Read Manga X Online For Free At/On <Site>" / "Read Manhwa X
        # Online" (title embedded; bound so a real sentence that
        # happens to start with "Read" is never eaten). The site
        # name may be two words ("MANGA ZIN").
        r"^read\s+(?:manga|manhwa|manhua)\s+.{1,150}?\s+online\b"
        r"(?:\s+(?:for\s+)?free\s+(?:at|on)\s+\S+(?:\s+(?-i:[A-Z]{2,}))?)?\s*",
        # "Read <Title> <medium> online for free at <Site>".
        r"^read\s+.{1,150}?\s+(?:manhwa|manga|manhua)\s+online\s+"
        r"(?:for\s+)?free\s+(?:at|on)\s+\S+\s*",
        # "Read 'X Novel' - 'X Manhwa' Online Free At/On <Site>".
        r"^read\s+.{1,200}?\s+online\s+free\s+(?:at|on)\s+\S+"
        r"(?:\s+(?-i:[A-Z]{2,}))?\s*",
        # "Read '<Title>' online at Best manga website".
        r"^read\s+.{1,200}?\s+online\s+at\s+best\s+manga\s+website\s*",
        # NewManhua: "Read Manhua X English complete and new in
        # <Site>. We provide ... you can read online for free.
        # Summary <plot>".
        r"^read\s+(?:manhua|manga|manhwa)\s+.{1,150}?"
        r"we provide\s+.{1,150}?summary\s+",
        # "You are reading the comic <Title> Online Free At the
        # website <Site>".
        r"^you are reading the comic\s+.{1,150}?\s+online\s+free\s+"
        r"at\s+the\s+website\s+\S+\s*",
        # "The Content X: " / "The summary of the comics 'X': " /
        # "Description about 'X': " / "Description of the comic".
        r"^the content\s+.{1,150}?:\s*",
        r"^(?:the\s+)?summary\s+of\s+the\s+comics?\s+.{0,150}?:\s*",
        r"^description about\s+.{1,150}?:\s*",
        r"^description of the comic\s+",
        # "Description of X Manhwa/Manga" header line.
        r"^description of\s+.{1,150}?\s+(?:manhwa|manga|manhua)\s*",
        # "<title/alt list> at manhwa website" /
        # "<alt list> at Manhua to <site> website".
        r"^.{1,500}?\s+at\s+(?:manhwa|manga|manhua)\s+"
        r"(?:to\s+\S+\s+)?website\s*",
        # "<Title> Read Online Now" header.
        r"^.{1,150}?\s+read online now\s*",
    ]
    for _ in range(3):
        stripped = False
        for pat in leading_patterns:
            m = re.match(pat, text_clean, re.IGNORECASE)
            if m:
                text_clean = text_clean[m.end():].strip()
                lower = text_clean.lower()
                stripped = True
                break
        if not stripped:
            break
    # Title-aware leading headers (the title is known here). Runs
    # after the generic prefixes so a template the generic patterns
    # match whole (e.g. the NewManhua "Read Manhua ... Summary"
    # prefix) is not half-eaten by the title strip first.
    if title:
        t = re.escape(title.strip())
        # "Description of <Title>" header.
        m = re.match(
            r"^description of\s+" + t + r"\b\s*",
            text_clean, re.IGNORECASE,
        )
        if m:
            text_clean = text_clean[m.end():].strip()
            lower = text_clean.lower()
        # "<Title> Summary" header (the space after "Summary" is
        # often missing in the source, so no word boundary).
        m = re.match(
            r"^" + t + r"\s+summary\s*(?=(?-i:[A-Z]))",
            text_clean, re.IGNORECASE,
        )
        if m:
            text_clean = text_clean[m.end():].strip()
            lower = text_clean.lower()
        # "Summary of <Title>" header.
        m = re.match(
            r"^summary of\s+" + t + r"\b\s*",
            text_clean, re.IGNORECASE,
        )
        if m:
            text_clean = text_clean[m.end():].strip()
            lower = text_clean.lower()
        # A bare leading title (the site repeats it before the plot).
        # Not when it is followed by "Summary": "<Title> Summary is
        # ..." is a sentence whose subject is the title, not a header.
        m = re.match(
            r"^" + t + r"\b(?!\s+summary\b)\s*",
            text_clean, re.IGNORECASE,
        )
        if m:
            text_clean = text_clean[m.end():].strip()
            lower = text_clean.lower()
        # "Read <medium> <Title>" header, optionally followed by
        # " / <alt>" (the alt list is already stored) and by an
        # "Online For Free At/On <Site>" tail.
        m = re.match(
            r"^read\s+(?:manhwa|manga|manhua)\s+" + t + r"\b\s*",
            text_clean, re.IGNORECASE,
        )
        if m:
            text_clean = text_clean[m.end():].strip()
            lower = text_clean.lower()
            if text_clean.startswith("/"):
                m2 = re.search(r"[A-Z][a-z]", text_clean[1:])
                if m2:
                    text_clean = text_clean[1 + m2.start():].strip()
                    lower = text_clean.lower()
            m3 = re.match(
                r"^online\b(?:\s+(?:for\s+)?free\s+(?:at|on)\s+\S+"
                r"(?:\s+(?-i:[A-Z]{2,}))?)?\s*",
                text_clean, re.IGNORECASE,
            )
            if m3:
                text_clean = text_clean[m3.end():].strip()
                lower = text_clean.lower()
    # "The content of the comic <Title>: <plot> ... belongs to the
    # Genre:" template (Hari Manga / ZinManga): the plot is the
    # stretch between the content marker and the promo footer. The
    # title may sit between "Content" and the colon.
    m = re.search(
        r"the content(?: of the comic)?\b.{0,120}?:\s*",
        text_clean,
        re.IGNORECASE,
    )
    if m:
        plot = text_clean[m.end():]
        plot_lower = plot.lower()
        cut = len(plot)
        for marker in (
            "belongs to the genre",
            "associated names",
            "new and hot comics",
            "is a website that aggregates",
            "is a comprehensive website",
            "please always follow",
            "follow get to read",
            "can recommendation",
            "where to read",
            "you can follow",
        ):
            pos = plot_lower.find(marker)
            if 0 <= pos < cut:
                cut = pos
        plot = plot[:cut].strip()
        if len(plot) >= 30:
            return _trim_synopsis(plot)
    # Cut at "also known as" / "Associated Names:" / "is an
    # ongoing" / "also known by" when what follows is the site's
    # marketing template (the plot is everything before it).
    # Without a template marker after it, the phrase is part of the
    # real plot and is left alone.
    template_markers = (
        "originally released in",
        "beautifully illustrated",
        "essential pick for fans",
        "this on-going webtoon was released",
        "ongoing webtoon was released",
        "this series was written by",
        "webtoon is about",
        "read the latest",
        "you can follow",
        "is a website",
        "belongs to the genre",
        "are the most searched keywords",
        "authored by",
        "is a provocative",
        "the place to read",
    )
    for marker_word in (
        "also known as",
        "associated names",
        "is an ongoing",
        "also known by",
    ):
        start = 0
        while True:
            pos = lower.find(marker_word, start)
            if pos < 0:
                break
            after = lower[pos + len(marker_word):pos + len(marker_word) + 800]
            if any(mk in after for mk in template_markers):
                text_clean = text_clean[:pos].rstrip(" ,").strip()
                lower = text_clean.lower()
                break
            start = pos + len(marker_word)
    # Trailing promo/recommendation blocks: cut at the first marker
    # (the plot is everything before it).
    trailing_markers = [
        "recommend for you",
        "maybe you like",
        "best manhwa to read",
        "best manhua to read",
        "best manga to read",
        "top manhwa to read",
        "top 10 manhua online",
        "top 10 manga online",
        "top 10 manhwa online",
        "good manhwa to read",
        "where to read",
        "read newtoday",
        "manga read online",
        "manhua read online",
        "manhwa read online",
        "is alternatively named",
        "is also known as",
        "belongs to the genre",
        "are the most searched keywords",
        "details about",
        "read pornhwa",
        "pornhwaz",
        "can recommendation",
        "the place to read",
        "read the latest",
        "you can follow",
        "alternative name",
        "is the most searched",
    ]
    cut = len(text_clean)
    for marker in trailing_markers:
        pos = lower.find(marker)
        if 0 <= pos < cut:
            cut = pos
    if cut < len(text_clean):
        text_clean = text_clean[:cut].strip()
        lower = text_clean.lower()
    # Trailing site promo ("Read the Latest Manhwa Chapters Online
    # of in English at ...", the "Online" is sometimes missing).
    m = re.search(
        r"\s*read the latest\s+(?:manhwa|manga|manhua)\s+chapters\b.*$",
        text_clean,
        re.IGNORECASE,
    )
    if m:
        text_clean = text_clean[: m.start()].strip()
        lower = text_clean.lower()
    # Trailing share-buttons block ("Share on X (Opens in new
    # window)X Share on Reddit ... Telegram ... Mastodon ...").
    m = re.search(
        r"\s*share on\s+(?:reddit|telegram|mastodon|facebook|x|"
        r"twitter|whatsapp)\b.*$",
        text_clean,
        re.IGNORECASE,
    )
    if m:
        text_clean = text_clean[: m.start()].strip()
        lower = text_clean.lower()
    # "not found" fragments: a source placeholder left in the text
    # ("... not found...", sometimes the whole synopsis). Only the
    # ellipsis/dots form is stripped, so a bare "not found" inside
    # a real sentence is left alone. If nothing is left, the
    # synopsis is genuinely missing (return "" so it can be
    # re-fetched, instead of keeping the junk via the <30 fallback).
    text_clean = re.sub(
        r"\s*not found[\u2026.]+", "", text_clean, flags=re.IGNORECASE
    )
    text_clean = text_clean.strip()
    lower = text_clean.lower()
    if not text_clean or lower.strip(" .!") == "not found":
        return ""
    # Section headings that start SEO/marketing content. The plot
    # is everything before the first of these.
    section_markers = [
        "generic breakdown",
        "character relationships",
        "core concept",
        "arc breakdown",
        "why you should read",
        "why should you read",
        "reader experience",
        "related series",
        "faq of the",
        "update schedule",
        "explore more genres",
        "similar manhwas",
        "search for series of same genre",
        "original novel",
        "welcome to zinmanga",
        "welcome to site",
        "free access",
        "daily updates",
        "user-friendly interface",
        "high-quality content",
        "accessibility",
    ]
    # ZinManga pattern: the real plot sits under a "Main Plot"
    # heading, after the "Details of X / Welcome to ZinManga"
    # blurb and before the marketing sections.
    main_plot = lower.find("main plot")
    if main_plot >= 0:
        after = text_clean[main_plot + len("main plot"):]
        after_lower = after.lower()
        cut = len(after)
        for marker in section_markers:
            pos = after_lower.find(marker)
            if 0 <= pos < cut:
                cut = pos
        plot = after[:cut].strip()
        if len(plot) >= 30:
            return _trim_synopsis(plot)
    # Generic pattern: the plot is the intro, before the first
    # SEO/marketing section heading.
    cut = len(text_clean)
    for marker in section_markers:
        pos = lower.find(marker)
        if 0 <= pos < cut:
            cut = pos
    plot = text_clean[:cut].strip()
    # pornhwaz leads with "Summary of X Online Manhwa" before the
    # plot; drop that header.
    m = re.match(
        r"^summary of .{1,120}? online manhwa", plot, re.IGNORECASE
    )
    if m:
        plot = plot[m.end():].strip()
    # Drop the broken "Also known as , , , and ," template line
    # manhwanex embeds in the intro (alt titles already live in
    # the alt_titles field).
    plot = re.sub(
        r"also known as(?:\s*,){1,}\s*(?:and\s*,)?\s*",
        "",
        plot,
        flags=re.IGNORECASE,
    )
    # Drop the broken "Other titles including , , and are also
    # recognized by fans..." template sentence.
    plot = re.sub(
        r"other titles including\s*,.*?are also recognized by fans"
        r"[^.]*\.\s*",
        "",
        plot,
        flags=re.IGNORECASE,
    )
    # Drop inline keyword clusters ("... read manhua online",
    # "... manhua online free") left inside the intro. Longest
    # phrase first so "read manhua online free" is removed whole
    # instead of leaving a stray "free".
    plot = re.sub(
        r"\s*(?:read\s+(?:manhua|manga|manhwa)\s+online\s+free"
        r"|read\s+(?:manhua|manga|manhwa)\s+online"
        r"|read\s+online\s+(?:manhua|manga|manhwa)"
        r"|(?:manhua|manga|manhwa)\s+online\s+free)\s*",
        " ",
        plot,
        flags=re.IGNORECASE,
    )
    # Drop concatenated genre-keyword tokens ("Manhuaevolution",
    # "manhuaread") left when the keyword line is stripped.
    plot = re.sub(
        r"\b\w*(?:manhua|manga|manhwa)[a-z]{2,}\b",
        "",
        plot,
        flags=re.IGNORECASE,
    )
    # Drop a long CJK span: manhwanex embeds the (already stored)
    # alt titles as one concatenated blob of CJK + English names
    # inside the intro. Remove from the first to the last CJK
    # character of such a span (only when it is long, so a single
    # CJK name in a real sentence survives).
    def _drop_cjk_span(sentence):
        cjk = re.compile(
            r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]"
        )
        hits = [m.start() for m in cjk.finditer(sentence)]
        if len(hits) >= 2 and hits[-1] - hits[0] > 40:
            return sentence[: hits[0]] + sentence[hits[-1] + 1 :]
        if len(hits) == 1:
            return cjk.sub("", sentence)
        return sentence

    parts = re.split(r"(?<=[.!?])\s+", plot)
    plot = " ".join(_drop_cjk_span(p) for p in parts)
    # Drop a repeated title fragment: manhwanex repeats the title
    # in its keyword line ("... Title Manhuaevolution manhua ..."),
    # leaving a bare "Title manhua" after the keyword tokens are
    # stripped. Keep the first occurrence, drop later ones.
    if title and len(title) >= 8:
        occ = [m for m in re.finditer(re.escape(title), plot, re.IGNORECASE)]
        if len(occ) > 1:
            for m in reversed(occ[1:]):
                end = m.end()
                tail = re.match(
                    r"\s+(?:manhua|manga|manhwa)\b", plot[end:],
                    re.IGNORECASE,
                )
                if tail:
                    end += tail.end()
                plot = plot[: m.start()] + plot[end:]
    plot = re.sub(r"\s+", " ", plot).strip()
    if len(plot) < 30:
        return text_clean
    return _trim_synopsis(plot)


def _trim_synopsis(plot):
    """Cap a cleaned synopsis at ~2000 chars on a sentence boundary."""
    if len(plot) <= 2000:
        return plot
    head = plot[:2000]
    for sep in (". ", "! ", "? "):
        pos = head.rfind(sep)
        if pos >= 500:
            return head[: pos + 1].strip()
    return head.rstrip() + "…"


def parse_detail(html, base, slug):
    """Title page. Returns None when the page has no readable title."""
    from normalize import chapter_number_from  # local import: no cycle

    root = parse(html)
    title = ""
    title_node = find_first(root, tag="div", cls="post-title")
    if title_node is not None:
        title = text(find_first(title_node, tag="h1"))
    if not title:
        title = text(find_first(root, tag="h1"))
    if not title:
        meta = find_first(root, tag="meta", attr="property", value="og:title")
        title = meta.get("content", "").strip() if meta is not None else ""
    if not title:
        return None
    cover_node = find_first(root, tag="div", cls="summary_image")
    cover = img_src(find_first(cover_node, tag="img")) if cover_node else ""
    synopsis = clean_synopsis(
        text(find_first(root, tag="div", cls="summary__content")),
        title=title,
    )
    status, genres, author, alt_titles = "", [], "", []
    for row in find_all(root, tag="div", cls="post-content_item"):
        heading = text(find_first(row, tag="div", cls="summary-heading")).lower()
        content = find_first(row, tag="div", cls="summary-content")
        if "status" in heading:
            status = text(content)
        elif "genre" in heading and content is not None:
            genres = [
                text(a) for a in find_all(content, tag="a") if text(a)
            ]
        elif "author" in heading:
            author = text(content)
        elif "alternative" in heading or "alt name" in heading:
            raw = text(content)
            alt_titles = [
                part.strip() for part in re.split(r"[,/|•]", raw)
                if part.strip()
            ]
    chapters = parse_chapter_list_html(html, base)
    return {
        "slug": slug.strip("/"),
        "title": title,
        "cover": cover,
        "synopsis": synopsis,
        "status": status,
        "genres": genres,
        "author": author,
        "alt_titles": alt_titles,
        "chapters": chapters,
    }


_API_CHAPTERS_RE = re.compile(
    r"""["']([^"']*?/api/[^"']*?/chapters[^"']*)["']"""
)


def find_chapters_api(html, base):
    """URL of the chapters JSON API embedded in a title page, if
    any (e.g. /api/comics/<slug>/chapters on zinmanga.net)."""
    match = _API_CHAPTERS_RE.search(html)
    if not match:
        return None
    return resolve_url(base, match.group(1))


def api_page_info(payload):
    """(current_page, last_page) of a chapters API response;
    (1, 1) when the payload carries no pagination info."""
    if isinstance(payload, dict):
        data = payload.get("data", {})
        if isinstance(data, dict):
            try:
                current = int(data.get("current_page", 1))
                last = int(data.get("last_page", 1))
                return max(1, current), max(1, last)
            except (TypeError, ValueError):
                pass
    return 1, 1


def parse_api_chapters(payload, title_slug):
    """Chapter list from a Madara chapters JSON API. Accepts
    {"data": {"chapters": [...]}}, {"data": [...]}, or a bare list.
    Items carry chapter_num, chapter_name, chapter_slug and an ISO
    updated_at. Returns the same chapter dicts as parse_detail."""
    from normalize import chapter_number_from, normalize_number, parse_date  # local import: no cycle

    if isinstance(payload, dict):
        data = payload.get("data", payload)
        items = data.get("chapters", []) if isinstance(data, dict) else []
    elif isinstance(payload, list):
        items = payload
    else:
        return []
    if not isinstance(items, list):
        return []
    chapters = []
    for item in items:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("chapter_slug", "") or "")
        name = str(item.get("chapter_name", "") or "")
        number = ""
        if item.get("chapter_num") is not None:
            number = normalize_number(str(item["chapter_num"]))
        if not number:
            number = chapter_number_from(name, slug)
        if not number:
            continue
        chapters.append({
            "number": number,
            "title": name,
            "id": f"manga/{title_slug}/{slug}" if slug else "",
            "date": parse_date(str(item.get("updated_at", "") or "")),
        })
    return chapters


def parse_chapter_images(html):
    """Image URLs of a chapter page, in reading order (data-src
    first). Returns a deduplicated list of absolute http(s) URLs."""
    root = parse(html)
    # Exact class token, not substring: the page also has
    # "reading-content-wrap" (the outer wrapper, which contains the
    # whole page including related manga) and
    # "related-reading-content" (related thumbnails).
    container = None
    for cand in find_all(root, tag="div", cls="reading-content"):
        if "reading-content" in cand.cls().split():
            container = cand
            break
    if container is None:
        container = find_first(root, tag="div", cls="page-break")
    if container is None:
        return []
    images = []
    for img in find_all(container, tag="img"):
        src = img_src(img)
        if src.startswith("http://") or src.startswith("https://"):
            if src not in images:
                images.append(src)
    return images
