"""Official WeRead Skills 1.0.6 gateway, independent of browser cookies.

Contract: https://github.com/Tencent/WeChatReading/tree/main/skills
Use documented fields and observed optional fields; missing pages/dates stay unknown.
"""

import time
import math
import json
import hashlib
import tempfile
from pathlib import Path
from threading import Lock
from datetime import datetime, timedelta, timezone

import requests

from config import env, translate_genres

GATEWAY = "https://i.weread.qq.com/api/agent/gateway"
SKILL_VERSION = "1.0.6"
CST = timezone(timedelta(hours=8))


class WeReadRateLimitError(RuntimeError):
    """The official gateway is still rate limiting after bounded retries."""


class WeReadGateway:
    # Local pacing policy, not an official published quota. Shared within a process.
    _request_lock = Lock()
    _next_request = 0.0
    _adaptive_interval = 1.1
    _last_limited_at = None
    _last_recovery_at = 0.0

    @classmethod
    def _wait_for_slot(cls):
        with cls._request_lock:
            delay = cls._next_request - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            cls._next_request = time.monotonic() + max(cls._adaptive_interval, float(env("WEREAD_REQUEST_INTERVAL", "1.1")))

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

    def call(self, api_name, **params):
        payload = {**params, "api_name": api_name, "skill_version": SKILL_VERSION}
        for attempt in range(4):
            self._wait_for_slot()
            self.request_count += 1
            response = self.session.post(GATEWAY, json=payload, timeout=30)
            try:
                data = response.json()
            except ValueError:
                data = None
            if isinstance(data, dict) and "upgrade_info" in data:
                raise RuntimeError(
                    f"WeRead Skills upgrade required (client {SKILL_VERSION}); "
                    "review https://github.com/Tencent/WeChatReading/tree/main/skills "
                    "and update the official contract before syncing"
                )
            codes = [data.get(k) for k in ("errcode", "errCode")] if isinstance(data, dict) else []
            limited = response.status_code == 429 or any(code in (-2014, "-2014") for code in codes)
            # Statistics can also return HTTP 499 without a business error code.
            transient_stats = (api_name == "/readdata/detail" and response.status_code == 499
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
                    reason = "rate limited" if limited else "temporarily unavailable"
                    print(f"[API] {api_name} {reason} (HTTP {response.status_code}); "
                          f"waiting {delay:g} seconds and slowing subsequent requests")
                    self._cool_down(delay)
                    continue
                if transient_stats:
                    raise RuntimeError("WeRead statistics returned HTTP 499 after four attempts")
                raise WeReadRateLimitError("WeRead request quota exceeded after retries; try again later")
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
        progress = data.get("book")
        if not isinstance(progress, dict) or "progress" not in progress:
            raise RuntimeError(f"WeRead {book_id}: missing reading progress")
        value = progress["progress"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
            raise RuntimeError(f"WeRead {book_id}: invalid reading progress")
        return progress

    def get_notebooks(self):
        books, seen_ids, seen_cursors = [], set(), set()
        params = {"count": 100}
        while True:
            data = self.call("/user/notebooks", **params)
            page = data.get("books")
            if not isinstance(page, list):
                raise RuntimeError("WeRead: missing notebooks array")
            for item in page:
                book_id = str(item.get("bookId", ""))
                if not book_id:
                    raise RuntimeError("WeRead: notebook missing book ID")
                if book_id not in seen_ids:
                    books.append(item)
                    seen_ids.add(book_id)
            if data.get("hasMore") not in (1, True, "1"):
                return books
            cursor = page[-1].get("sort") if page else None
            if cursor is None or cursor in seen_cursors:
                raise RuntimeError("WeRead: notebook pagination did not advance")
            seen_cursors.add(cursor)
            params["lastSort"] = cursor

    def get_sync_books(self):
        data, shelf, progress = self.get_shelf()
        books = list(shelf)
        ids = {str(item.get("book", item.get("bookInfo", item)).get("bookId")) for item in books}
        notebooks = {str(item["bookId"]): item for item in self.get_notebooks()}
        for book_id, item in notebooks.items():
            if book_id not in ids:
                books.append({"book": {**item.get("book", {}), "bookId": book_id}})
                ids.add(book_id)
        print(f"[API] Including {len(books) - len(shelf)} books with notes outside the shelf")
        return {**data, "notebooks_by_book_id": notebooks}, books, progress

    def get_reviews(self, book_id):
        items, seen_cursors, seen_ids = [], {0}, set()
        cursor = 0
        while True:
            data = self.call("/review/list/mine", bookid=book_id, synckey=cursor, count=100)
            if not isinstance(data.get("reviews"), list):
                raise RuntimeError("WeRead: missing personal reviews array")
            for item in data["reviews"]:
                review = item.get("review", {})
                review_id = review.get("reviewId")
                if not review_id:
                    raise RuntimeError("WeRead: personal review missing ID")
                if review_id not in seen_ids:
                    items.append(review)
                    seen_ids.add(review_id)
            if data.get("hasMore") not in (1, True, "1"):
                return items
            cursor = data.get("synckey")
            if cursor is None or cursor in seen_cursors:
                raise RuntimeError("WeRead: personal review pagination did not advance")
            seen_cursors.add(cursor)

    @staticmethod
    def timestamp(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            return None
        try:
            return datetime.fromtimestamp(value, CST)
        except (ValueError, OverflowError, OSError):
            return None

    def get_notes(self, book_id):
        highlights = self.call("/book/bookmarklist", bookId=book_id)
        if not isinstance(highlights.get("updated"), list):
            raise RuntimeError(f"WeRead {book_id}: missing highlights array")
        reviews = self.get_reviews(book_id)
        chapters = {c["chapterUid"]: c for c in highlights.get("chapters", [])}
        # The personal review contract does not promise the old numeric type field.
        # Preserve every personal thought, with its abstract and chapter if present.
        bookmarks = list(highlights["updated"])
        summaries = []
        for review in reviews:
            if review.get("chapterUid") is not None or review.get("abstract"):
                bookmarks.append({**review, "markText": review.get("content", "")})
            else:
                summaries.append({"review": review})
        return {"bookmarks": bookmarks, "summary_reviews": summaries,
                "page_notes": [], "chapter_notes": [], "chapter_info": chapters}

    def get_single_book_data(self, book_id, book_item=None):
        info = self.call("/book/info", bookId=book_id)
        if not info.get("title"):
            raise RuntimeError(f"WeRead {book_id}: missing book title")
        progress = self.get_read_info(book_id)
        notes = self.get_notes(book_id)
        percent = progress["progress"]  # 1 means 1%, never 100%.
        # Observed optional gateway field, absent from the abbreviated skill docs.
        # Zero means unavailable. User-approved fallback uses observed activity,
        # explicitly labelled as an estimate rather than a true first-read date.
        started_at = self.timestamp(progress.get("startReadingTime"))
        start_source = "微信读书开始时间" if started_at else None
        if not started_at:
            candidates = []
            note_items = notes["bookmarks"] + [item["review"] for item in notes["summary_reviews"]]
            for note in note_items:
                created = self.timestamp(note.get("createTime"))
                if created:
                    candidates.append(created)
            has_reading = any(isinstance(progress.get(key), (int, float))
                              and not isinstance(progress.get(key), bool) and progress[key] > 0
                              for key in ("readingTime", "ttsTime", "recordReadingTime"))
            observed = self.timestamp(progress.get("updateTime")) if has_reading else None
            if observed:
                candidates.append(observed)
            if candidates:
                started_at = min(candidates)
                start_source = "最早可核验阅读记录（替代）"
        finished_at = self.timestamp(progress.get("finishTime"))
        # A user can mark a book finished before the last chapter (for example,
        # before appendices). The shelf flag is independent of reading position.
        item = book_item or {}
        completion_sources = (info, progress, item, item.get("book"), item.get("bookInfo"))
        marked_finished = any(isinstance(source, dict) and source.get("finishReading") == 1
                              for source in completion_sources)
        if finished_at or marked_finished:
            percent = 100
        status = ("Read" if percent == 100 else "Currently Reading"
                  if percent > 0 or progress.get("isStartReading") or started_at else "To Be Read")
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
            "start_date_source": start_source,
            **notes,
            "read_info": progress, "reading_time_seconds": seconds,
            "reading_time": f"{seconds // 3600}时{seconds % 3600 // 60}分" if seconds is not None else None,
            "data_source": "weread_official_gateway",
        }

    def get_chapters(self, book_id, required_uid=None):
        cache_dir = env("WEREAD_CHAPTER_CACHE_DIR", "")
        path = (Path(cache_dir) / (hashlib.sha256(str(book_id).encode()).hexdigest() + ".json")) if cache_dir else None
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
        chapters = data.get("chapters")
        if not isinstance(chapters, list) or not all(isinstance(c, dict) for c in chapters):
            raise RuntimeError(f"WeRead {book_id}: missing chapter list")
        if path and chapters:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as temporary:
                    public_chapters = [{key: c[key] for key in ("chapterUid", "chapterIdx", "title", "wordCount", "level") if key in c} for c in chapters]
                    json.dump({"cached_at": time.time(), "chapters": public_chapters}, temporary)
                Path(temporary.name).replace(path)
            except OSError:
                print("[API] Chapter cache unavailable; continuing with the fresh response")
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
