"""Official WeRead Skills gateway, independent of browser cookies.

Contract: https://github.com/Tencent/WeChatReading/tree/main/skills
Use documented fields and observed optional fields; missing pages/dates stay unknown.
"""

import time
import math
import json
import hashlib
import tempfile
from pathlib import Path
from threading import Event, Lock
from datetime import datetime, timedelta, timezone
from typing import NamedTuple, Optional

import requests

from config import OFFICIAL_START, OBSERVED_START, env, translate_genres
from weread_identity import book_id_string, is_store_book, public_cover_book_id, verify_book_response

GATEWAY = "https://i.weread.qq.com/api/agent/gateway"
SKILL_VERSION = "1.0.7"
CST = timezone(timedelta(hours=8))


class WeReadRateLimitError(RuntimeError):
    """The official gateway is still rate limiting after bounded retries."""


class HistoryUnavailable(RuntimeError):
    """The optional history lookup can wait for another sync."""


class StartDate(NamedTuple):
    timestamp: Optional[datetime] = None
    source: Optional[str] = None
    from_history: bool = False


class WeReadGateway:
    # Local pacing policy, not an official published quota. Shared within a process.
    _request_lock = Lock()
    _next_request = 0.0
    _adaptive_interval = 1.1
    _last_limited_at = None
    _last_recovery_at = 0.0

    @classmethod
    def _wait_for_slot(cls):
        interval = float(env("WEREAD_REQUEST_INTERVAL", "1.1"))
        while True:
            with cls._request_lock:
                now = time.monotonic()
                delay = cls._next_request - now
                if delay <= 0:
                    cls._next_request = now + max(cls._adaptive_interval, interval)
                    return
            # A rate-limit response can extend the wait while a worker sleeps.
            time.sleep(delay)

    @classmethod
    def _cool_down(cls, seconds):
        with cls._request_lock:
            cls._last_limited_at = time.monotonic()
            cls._adaptive_interval = min(30.0, cls._adaptive_interval * 2)
            cls._next_request = max(cls._next_request, time.monotonic() + seconds)

    @classmethod
    def _record_success(cls):
        # Local recovery policy: after five quiet minutes, cautiously recover
        # once per minute instead of retaining a 30-second interval forever.
        with cls._request_lock:
            now = time.monotonic()
            if (cls._last_limited_at is not None and now - cls._last_limited_at >= 300
                    and now - cls._last_recovery_at >= 60):
                cls._adaptive_interval = max(1.1, cls._adaptive_interval / 2)
                cls._last_recovery_at = now

    def __init__(self, api_key):
        if not api_key or not api_key.startswith("wrk-"):
            raise ValueError("WEREAD_API_KEY must be an official wrk- key")
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {api_key}"})
        self.request_count = 0
        self.skipped_note_requests = 0
        self.metadata_cache_hits = 0
        self.start_lookup_paused = Event()
        self._upgrade_reported = False

    def call(self, api_name, **params):
        payload = {**params, "api_name": api_name, "skill_version": SKILL_VERSION}
        for attempt in range(4):
            self._wait_for_slot()
            if api_name == "/book/readinfo" and self.start_lookup_paused.is_set():
                raise HistoryUnavailable()
            self.request_count += 1
            try:
                response = self.session.post(GATEWAY, json=payload, timeout=30)
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
                if api_name == "/book/readinfo":
                    raise HistoryUnavailable("history connection failed") from None
                if attempt == 3:
                    raise RuntimeError(f"WeRead {api_name}: connection failed after four attempts") from None
                time.sleep(2 ** attempt)
                continue
            try:
                data = response.json()
            except ValueError:
                data = None
            codes = [data.get(k) for k in ("errcode", "errCode")] if isinstance(data, dict) else []
            if isinstance(data, dict) and "upgrade_info" in data:
                # The official contract treats an upgrade hint as advisory when
                # the same successful response still contains business data.
                if not (200 <= response.status_code < 300 and
                        all(code in (None, 0, "0") for code in codes) and
                        data.keys() - {"upgrade_info", "errcode", "errCode", "errmsg", "message"}):
                    raise RuntimeError(
                        f"WeRead Skills upgrade required (client {SKILL_VERSION}); "
                        "review https://github.com/Tencent/WeChatReading/tree/main/skills"
                    )
                if not self._upgrade_reported:
                    print(f"[API] WeRead requests a Skills upgrade from {SKILL_VERSION}; using the valid response")
                    self._upgrade_reported = True
            limited = response.status_code == 429 or any(code in (-2014, "-2014") for code in codes)
            # Statistics can also return HTTP 499 without a business error code.
            transient_stats = (api_name in {"/readdata/detail", "/book/readinfo"} and response.status_code == 499
                               and all(code in (None, 0, "0") for code in codes))
            if limited or transient_stats:
                if attempt < 3:
                    delay = 60 * (2 ** attempt)
                    retry_after = response.headers.get("Retry-After")
                    if isinstance(retry_after, str):
                        try:
                            delay = max(delay, float(retry_after))
                        except ValueError:
                            from email.utils import parsedate_to_datetime
                            try:
                                delay = max(delay, parsedate_to_datetime(retry_after).timestamp() - time.time())
                            except (ValueError, TypeError, OverflowError):
                                pass
                    if not math.isfinite(delay) or delay > 900:
                        raise WeReadRateLimitError("WeRead requested a longer cooldown; defer to a later run")
                    reason = "rate limited" if limited else "temporarily unavailable"
                    print(f"[API] {api_name} {reason} (HTTP {response.status_code}); "
                          f"waiting {delay:g} seconds and slowing subsequent requests")
                    self._cool_down(delay)
                    if api_name == "/book/readinfo":
                        raise HistoryUnavailable(reason)
                    continue
                if transient_stats:
                    raise RuntimeError("WeRead statistics returned HTTP 499 after four attempts")
                raise WeReadRateLimitError("WeRead request quota exceeded after retries; try again later")
            if api_name == "/book/readinfo" and response.status_code >= 500:
                raise HistoryUnavailable(f"HTTP {response.status_code}")
            if response.status_code >= 500 and attempt < 3:
                time.sleep(2 ** attempt)
                continue
            if response.status_code == 499 and isinstance(data, dict):
                for code in codes:
                    if code not in (None, 0, "0"):
                        raise RuntimeError(f"WeRead {api_name}: HTTP 499, business error {code}")
            response.raise_for_status()
            if not isinstance(data, dict):
                raise RuntimeError(f"WeRead {api_name}: invalid response")
            for key in ("errcode", "errCode"):
                if data.get(key) not in (None, 0, "0"):
                    raise RuntimeError(f"WeRead {api_name}: {key}={data[key]}")
            self._record_success()
            return data

    def get_shelf(self):
        data = self.call("/shelf/sync")
        if not isinstance(data.get("books"), list):
            raise RuntimeError("WeRead shelf response missing books array")
        print(f"[API] Official shelf: {len(data['books'])} book entries, "
              f"{len(data.get('albums', []))} audio albums, "
              f"{int(bool(data.get('mp')))} article collection. Syncing book entries.")
        return data, data["books"], []

    def get_read_info(self, book_id):
        data = self.call("/book/getprogress", bookId=book_id)
        verify_book_response(book_id, data, "/book/getprogress")
        progress = data.get("book")
        if not isinstance(progress, dict) or "progress" not in progress:
            raise RuntimeError(f"WeRead {book_id}: missing reading progress")
        verify_book_response(book_id, progress, "/book/getprogress")
        value = progress["progress"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
            raise RuntimeError(f"WeRead {book_id}: invalid reading progress")
        return progress

    def get_notebooks(self):
        books, seen_ids, seen_cursors = [], set(), set()
        params = {"count": 100}
        totals = set()
        consistent = True
        self.notebook_counts_verified = False
        while True:
            data = self.call("/user/notebooks", **params)
            page = data.get("books")
            if not isinstance(page, list):
                raise RuntimeError("WeRead: missing notebooks array")
            total = data.get("totalBookCount")
            if type(total) is int and total >= 0:
                totals.add(total)
            for item in page:
                book_id = book_id_string(item.get("bookId")) if isinstance(item, dict) else ""
                if not book_id:
                    raise RuntimeError("WeRead: notebook missing book ID")
                if book_id in seen_ids:
                    consistent = False
                    continue
                books.append(item)
                seen_ids.add(book_id)
            more = data.get("hasMore")
            if more not in (1, True, "1"):
                self.notebook_counts_verified = consistent and totals == {len(books)} and more in (None, 0, False, "0")
                return books
            cursor = page[-1].get("sort") if page else None
            if cursor is None or str(cursor) in seen_cursors or len(seen_cursors) >= 1000:
                raise RuntimeError("WeRead: notebook pagination did not advance")
            seen_cursors.add(str(cursor))
            params["lastSort"] = cursor

    def get_sync_books(self):
        data, shelf, progress = self.get_shelf()
        books = list(shelf)
        ids = {book_id_string(item.get("book", item.get("bookInfo", item)).get("bookId")) for item in books}
        notebooks = {str(item["bookId"]): item for item in self.get_notebooks()}
        for book_id, item in notebooks.items():
            supplied_book = item.get("book") or {}
            verify_book_response(book_id, supplied_book, "/user/notebooks")
            if book_id not in ids:
                books.append({"book": {**supplied_book, "bookId": book_id}})
                ids.add(book_id)
        print(f"[API] Including {len(books) - len(shelf)} books with notes outside the shelf")
        return {**data, "notebooks_by_book_id": notebooks,
                "notebook_counts_verified": self.notebook_counts_verified}, books, progress

    def get_reviews(self, book_id):
        items, seen_cursors, seen_ids = [], {"0"}, set()
        cursor = 0
        while True:
            data = self.call("/review/list/mine", bookid=book_id, synckey=cursor, count=100)
            verify_book_response(book_id, data, "/review/list/mine")
            if not isinstance(data.get("reviews"), list):
                raise RuntimeError("WeRead: missing personal reviews array")
            for item in data["reviews"]:
                review = item.get("review", {})
                verify_book_response(book_id, review, "/review/list/mine")
                review_id = str(review.get("reviewId") or "")
                if not review_id:
                    raise RuntimeError("WeRead: personal review missing ID")
                if review_id not in seen_ids:
                    items.append(review)
                    seen_ids.add(review_id)
            if data.get("hasMore") not in (1, True, "1"):
                return items
            cursor = data.get("synckey")
            if cursor is None or str(cursor) in seen_cursors or len(seen_cursors) >= 1000:
                raise RuntimeError("WeRead: personal review pagination did not advance")
            seen_cursors.add(str(cursor))

    @staticmethod
    def timestamp(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            return None
        try:
            return datetime.fromtimestamp(value, CST)
        except (ValueError, OverflowError, OSError):
            return None

    def get_notes(self, book_id, overview=None):
        def empty(field):
            value = (overview or {}).get(field)
            return type(value) is int and value == 0

        if empty("noteCount"):
            self.skipped_note_requests += 1
            highlights = {"updated": []}
        else:
            highlights = self.call("/book/bookmarklist", bookId=book_id)
            verify_book_response(book_id, highlights, "/book/bookmarklist")
            verify_book_response(book_id, highlights.get("book") or {}, "/book/bookmarklist")
        if not isinstance(highlights.get("updated"), list):
            raise RuntimeError(f"WeRead {book_id}: missing highlights array")
        if empty("reviewCount"):
            self.skipped_note_requests += 1
            reviews = []
        else:
            reviews = self.get_reviews(book_id)
        chapters = {c["chapterUid"]: c for c in highlights.get("chapters", [])}
        # Same source ID may repeat. Equal text with different IDs remains separate.
        bookmarks, seen = [], set()
        for bookmark in highlights["updated"]:
            verify_book_response(book_id, bookmark, "/book/bookmarklist")
            bookmark_id = str(bookmark.get("bookmarkId") or "")
            if bookmark_id and bookmark_id in seen:
                continue
            bookmarks.append(bookmark)
            if bookmark_id:
                seen.add(bookmark_id)
        summaries = []
        for review in reviews:
            if review.get("chapterUid") is not None or review.get("abstract"):
                bookmarks.append({**review, "markText": review.get("content", "")})
            else:
                summaries.append({"review": review})
        return {"bookmarks": bookmarks, "summary_reviews": summaries,
                "page_notes": [], "chapter_notes": [], "chapter_info": chapters}

    def get_book_info(self, book_id, book_item, use_cache):
        shelf = (book_item or {}).get("book", {})
        # /book/info can be the only endpoint carrying finishReading. Reuse
        # its public metadata only when the live shelf already confirms completion.
        use_cache = use_cache and shelf.get("finishReading") == 1
        revision = hashlib.sha256(json.dumps(
            [shelf.get(key) for key in ("title", "author", "updateTime", "cover")],
            separators=(",", ":"), sort_keys=True,
        ).encode()).hexdigest()
        cache = self.metadata_path(book_id, "book") if use_cache and shelf.get("title") else None
        if cache:
            try:
                saved = json.loads(cache.read_text())
                info = saved["data"]
                if (0 <= time.time() - saved["cached_at"] < 30 * 86400 and saved["revision"] == revision
                        and info.get("title") == shelf["title"] and public_cover_book_id(info.get("cover")) == book_id):
                    self.metadata_cache_hits += 1
                    return info
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass
        info = self.call("/book/info", bookId=book_id)
        verify_book_response(book_id, info, "/book/info")
        if not isinstance(info.get("title"), str) or not info["title"].strip():
            raise RuntimeError(f"WeRead {book_id}: missing book title")
        cover = info.get("cover") or ""
        if (cache and info["title"] == shelf["title"] and public_cover_book_id(cover) == book_id
                and "?" not in cover and "#" not in cover):
            # Only the public catalog description, never positions, notes or imports.
            self.save_metadata(cache, {"cached_at": time.time(), "revision": revision,
                                       "data": {field: info[field] for field in
                                                ("title", "author", "wordCount", "category", "cover") if field in info}})
        return info

    @classmethod
    def start_timestamp(cls, value):
        # Reject epoch placeholders, millisecond values and future starts.
        stamp = cls.timestamp(value)
        if stamp and stamp.year >= 2000 and value <= time.time() + 300:
            return stamp
        return None

    def resolve_start(self, book_id, progress, notes, *, verified_start=None, check_history=False):
        # A progress snapshot may report a later restart. Confirm new dates
        # against the single-book history before accepting them.
        position_start = self.start_timestamp(progress.get("startReadingTime"))
        if verified_start and not check_history:
            if not position_start:
                return StartDate()
            if position_start.date() == verified_start:
                return StartDate(position_start, OFFICIAL_START)

        # Daily buckets may start years after the first read. Only the explicit
        # start fields qualify as official, even when showDetail is disabled.
        if self.start_lookup_paused.is_set():
            return StartDate()
        try:
            info = self.call("/book/readinfo", bookId=book_id)
        except HistoryUnavailable as error:
            self.start_lookup_paused.set()
            print(f"[API] Deferring further start-date lookups for this run ({error})")
            return StartDate()
        verify_book_response(book_id, info, "/book/readinfo")
        if isinstance(info.get("book"), dict):
            verify_book_response(book_id, info["book"], "/book/readinfo")
        detail = info.get("readDetail")
        if detail is None:
            detail = {}
        if not isinstance(detail, dict):
            raise RuntimeError("WeRead /book/readinfo: invalid readDetail")
        verify_book_response(book_id, detail, "/book/readinfo")
        primary = self.start_timestamp(info.get("readingBookDate"))
        first = self.start_timestamp(detail.get("beginReadingDate"))
        if primary and first and primary.date() != first.date():
            print("[API] Conflicting official start dates; leaving start fields unchanged")
            return StartDate()
        if primary or first:
            return StartDate(primary or first, OFFICIAL_START, from_history=True)
        if verified_start:
            # An empty history does not refute an already verified date.
            return StartDate()
        if position_start:
            return StartDate(position_start, OFFICIAL_START)

        observed = self.observed_start(progress, notes)
        return StartDate(observed, OBSERVED_START) if observed else StartDate()

    def observed_start(self, progress, notes):
        note_items = notes["bookmarks"] + [item["review"] for item in notes["summary_reviews"]]
        candidates = [self.start_timestamp(note.get("createTime")) for note in note_items]
        has_duration = any(type(v) in (int, float) and math.isfinite(v) and v > 0
                           for v in (progress.get("readingTime"), progress.get("ttsTime"),
                                     progress.get("recordReadingTime")))
        if has_duration:
            candidates.append(self.start_timestamp(progress.get("updateTime")))
        return min((date for date in candidates if date), default=None)

    def get_single_book_data(self, book_id, book_item=None, *, overview=None, use_cache=False,
                             verified_start=None, check_history=False):
        info = self.get_book_info(book_id, book_item, use_cache)
        progress = self.get_read_info(book_id)
        notes = self.get_notes(book_id, overview)
        percent = progress["progress"]  # 1 means 1%, never 100%.
        finished_at = self.timestamp(progress.get("finishTime"))
        # A user can mark a book finished before the last chapter (for example,
        # before appendices). The shelf flag is independent of reading position.
        item = book_item or {}
        completion_sources = (info, progress, item, item.get("book"), item.get("bookInfo"))
        marked_finished = any(isinstance(source, dict) and source.get("finishReading") == 1
                              for source in completion_sources)
        if finished_at or marked_finished:
            percent = 100
        start = self.resolve_start(book_id, progress, notes, verified_start=verified_start,
                                   check_history=check_history)
        started_at = start.timestamp
        # A history lookup (or its deferral) must not change a shelf status.
        active = (percent > 0 or progress.get("isStartReading")
                  or self.start_timestamp(progress.get("startReadingTime"))
                  or self.observed_start(progress, notes))
        status = "Read" if percent == 100 else "Currently Reading" if active else "To Be Read"
        total_words = info.get("wordCount")
        if isinstance(total_words, bool) or not isinstance(total_words, int) or total_words < 0:
            total_words = None
        chapters = None
        if total_words is None:
            # The gateway can omit book-level wordCount. Only the complete
            # directory is suitable for summing; note metadata is a subset.
            chapters = self.get_chapters(book_id, progress.get("chapterUid"))
            counts = [chapter.get("wordCount") for chapter in chapters]
            if counts and all(type(count) is int and count >= 0 for count in counts):
                total_words = sum(counts)
        current_chapter = self.get_current_chapter(book_id, progress, notes, status, chapters)
        # Existing Notion Page Count formulas use these legacy estimated-page
        # fields. Keep their original 550-words/page convention, including 0 read.
        total_page = max(1, round(total_words / 550)) if total_words else None
        current_page = math.ceil(total_page * percent / 100) if total_page is not None else None
        seconds = progress.get("recordReadingTime")
        category = info.get("category")
        genres = translate_genres([{"title": category}]) if isinstance(category, str) else []
        return {
            "book_id": book_id, "title": info["title"], "author": info.get("author", ""),
            "percent": percent, "status": status, "source": "WeRead",
            "current_page": current_page, "total_page": total_page, "started_at": started_at,
            "current_chapter": current_chapter, "total_words": total_words,
            "last_read_at": self.timestamp(progress.get("updateTime")),
            "date_finished": finished_at, "cover_image": info.get("cover"),
            "genre": genres, "rating": None, "year_started": started_at.year if started_at else None,
            "start_date_source": start.source,
            "history_start": started_at.date() if start.from_history else None,
            **notes,
            "read_info": progress, "reading_time_seconds": seconds,
            "reading_time": f"{seconds // 3600}时{seconds % 3600 // 60}分" if seconds is not None else None,
            "data_source": "weread_official_gateway",
        }

    @staticmethod
    def metadata_path(book_id, kind):
        directory = env("WEREAD_CHAPTER_CACHE_DIR")
        if not directory or not is_store_book(book_id):
            return None
        digest = hashlib.sha256(book_id.encode()).hexdigest()
        return Path(directory) / f"{kind}-{digest}.json"

    @staticmethod
    def save_metadata(path, metadata):
        temporary_path = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
                temporary_path = Path(file.name)
                json.dump(metadata, file, separators=(",", ":"))
            temporary_path.replace(path)
        except OSError:
            print("[API] Metadata cache unavailable; continuing with the fresh response")
        finally:
            if temporary_path:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def get_chapters(self, book_id, required_uid=None):
        path = self.metadata_path(book_id, "chapters")
        if path:
            try:
                cached = json.loads(path.read_text())
                chapters = cached["chapters"]
                age = time.time() - cached["cached_at"]
                valid = isinstance(chapters, list) and bool(chapters) and all(isinstance(c, dict) for c in chapters)
                known_uid = required_uid in (None, 0, "0", "") or (valid and any(str(c.get("chapterUid")) == str(required_uid) for c in chapters))
                if valid and known_uid and 0 <= age < 7 * 86400:
                    return chapters
            except (OSError, ValueError, KeyError, TypeError):
                pass
        data = self.call("/book/chapterinfo", bookId=book_id)
        verify_book_response(book_id, data, "/book/chapterinfo")
        chapters = data.get("chapters")
        if not isinstance(chapters, list) or not all(isinstance(c, dict) for c in chapters):
            raise RuntimeError(f"WeRead {book_id}: missing chapter list")
        if path and chapters:
            public_chapters = [{key: c[key] for key in ("chapterUid", "chapterIdx", "title", "wordCount", "level") if key in c} for c in chapters]
            self.save_metadata(path, {"cached_at": time.time(), "chapters": public_chapters})
        return chapters

    def get_current_chapter(self, book_id, progress, notes, status, full_chapters=None):
        if status == "To Be Read":
            return "未开始阅读"
        chapter_uid = progress.get("chapterUid")
        if isinstance(chapter_uid, bool) or chapter_uid in (None, 0, "0", ""):
            return "已读完" if status == "Read" else "章节名称暂不可用"
        # Reuse note chapter metadata when present; UID is not an array index.
        chapters = full_chapters if full_chapters is not None else notes.get("chapter_info", {}).values()
        title = next((c.get("title") for c in chapters
                      if str(c.get("chapterUid")) == str(chapter_uid) and c.get("title")), None)
        if not title and full_chapters is None:
            chapters = self.get_chapters(book_id, chapter_uid)
            title = next((c.get("title") for c in chapters
                          if str(c.get("chapterUid")) == str(chapter_uid) and c.get("title")), None)
        # Do not retain a stale chapter or invent a page/character count.
        return title if isinstance(title, str) else "章节名称暂不可用"


def create_weread_client(cookies="", auto_refresh=False):
    key = env("WEREAD_API_KEY")
    if key:
        return WeReadGateway(key)
    if not cookies:
        raise ValueError("Missing WEREAD_API_KEY (recommended) or WEREAD_COOKIES")
    from weread_api import WeReadAPI
    return WeReadAPI(cookies, auto_refresh=auto_refresh)
