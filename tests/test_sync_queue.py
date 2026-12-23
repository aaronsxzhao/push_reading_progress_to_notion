import copy
import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import weread_notion_sync_api as sync
from weread_gateway import WeReadGateway, WeReadRateLimitError
from weread_sync_queue import GistSyncState, STATE_FILE, SyncQueue


NOW = 1_800_000_000


def book(book_id, **shelf):
    return {"bookId": book_id, "book": {"title": "Title " + book_id, **shelf}}


def ids(items):
    return [item["bookId"] for item in items]


def empty_state():
    return {"version": 1, "round": 0, "books": {}}


class SyncQueueTests(unittest.TestCase):
    def setUp(self):
        output = redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        self.state = empty_state()

    def queue(self):
        return SyncQueue(self.state, "wrk-synthetic", "db")

    def test_prioritizes_retry_then_new_then_changed_with_room_for_audit(self):
        catalog = [book("retry"), book("reading"), book("with-note"), book("removed-note"),
                   *(book(f"old-{i}") for i in range(16))]
        notebooks = {"with-note": {"noteCount": 4}, "removed-note": {"reviewCount": 1}}
        queue = self.queue()
        for item in queue.plan(catalog, notebooks, ids(catalog), now=NOW, batch_size=25):
            if item["bookId"] != "retry":
                queue.complete(item["bookId"])

        catalog[1]["book"]["readUpdateTime"] = NOW
        notebooks["with-note"]["noteCount"] += 1
        del notebooks["removed-note"]
        queue = self.queue()
        batch = ids(queue.plan([*catalog, book("new")], notebooks, ids(catalog), now=NOW))
        self.assertEqual(batch[:5], ["retry", "new", "reading", "with-note", "removed-note"])
        self.assertEqual(len(batch), 16)
        self.assertIn("old-0", batch)

    def test_cold_queue_checks_recent_activity_and_rotates_rest_across_runs(self):
        catalog = [*(book(f"old-{i}") for i in range(35)), book("recent", readUpdateTime=NOW)]
        seen = set()
        for _ in range(3):
            queue = self.queue()
            selected = ids(queue.plan(catalog, {}, ids(catalog), now=NOW))
            if not seen:
                self.assertEqual(selected[0], "recent")
            self.assertEqual(len(selected), 16)
            for book_id in selected:
                queue.complete(book_id)
            seen.update(selected)
        self.assertEqual(seen, set(ids(catalog)))

    def test_keeps_a_changed_book_pending_until_its_check_succeeds(self):
        catalog = [book(f"book-{i}") for i in range(20)]
        queue = self.queue()
        for item in queue.plan(catalog, {}, ids(catalog), now=NOW, batch_size=20):
            queue.complete(item["bookId"])
        notebooks = {i: {"sort": NOW, "reviewCount": 1} for i in ids(catalog)}
        queue = self.queue()
        first = ids(queue.plan(catalog, notebooks, ids(catalog), now=NOW))
        for book_id in first:
            queue.complete(book_id)
        second = ids(self.queue().plan(catalog, notebooks, ids(catalog), now=NOW))
        self.assertEqual(second[:4], [i for i in ids(catalog) if i not in first])

    def test_gist_updates_only_opaque_queue_data(self):
        queue = self.queue()
        queue.plan([book("personal-book-id", readUpdateTime=NOW)], {}, [], now=NOW)
        with patch("weread_sync_queue.requests.patch", return_value=Mock(status_code=200)) as save:
            GistSyncState("test-token", "gist").save(queue.state)
        payload = save.call_args.kwargs["json"]["files"]
        self.assertEqual(set(payload), {STATE_FILE})
        for value in ("personal-book-id", "Title", str(NOW), "wrk-synthetic", "test-token"):
            self.assertNotIn(value, payload[STATE_FILE]["content"])

    def test_history_confirmation_is_private_and_bound_to_the_book_and_saved_day(self):
        catalog = [book("private-id-a"), book("private-id-b")]
        day = date(2024, 2, 3)
        queue = self.queue()
        queue.plan(catalog, {}, ids(catalog), now=NOW)
        for book_id in ids(catalog):
            self.assertFalse(queue.history_matches(book_id, day))
            queue.complete(book_id, history_start=day)
        tags = [item["history"] for item in self.state["books"].values()]
        self.assertNotEqual(*tags)
        for value in ("private-id", day.isoformat()):
            self.assertNotIn(value, str(self.state))
        for _ in range(2):
            queue = self.queue()
            queue.plan(catalog, {}, ids(catalog), now=NOW)
            for book_id in ids(catalog):
                self.assertTrue(queue.history_matches(book_id, day))
                self.assertFalse(queue.history_matches(book_id, None))
                self.assertFalse(queue.history_matches(book_id, date(2024, 2, 4)))
                queue.complete(book_id)

    def test_legacy_official_start_is_rechecked_after_deferral_then_cached(self):
        api = WeReadGateway("wrk-synthetic")
        api.get_sync_books = Mock(return_value=({"notebooks_by_book_id": {}},
                                               [{"bookId": "1", "title": "Book"}], []))
        api.get_book_info = Mock(return_value={"title": "Book", "wordCount": 100})
        api.get_read_info = Mock(return_value={"progress": 0, "startReadingTime": 1735835400})
        api.get_notes = Mock(return_value={"bookmarks": [], "summary_reviews": []})
        api.call = Mock(return_value={"readingBookDate": 1735662600})
        store = Mock()
        store.load.return_value = self.state
        page = {"properties": {"Date Started": {"date": {"start": "2025-01-03"}},
                               "Start Date Source": {"rich_text": [{"plain_text": "微信读书开始时间"}]}}}
        settings = {"WEREAD_INCREMENTAL_SYNC": "1", "WEREAD_API_KEY": "wrk-synthetic", "WEREAD_BOOK_IDS": ""}
        with patch.dict(os.environ, settings), \
             patch.object(sync, "create_weread_client", return_value=api), \
             patch.object(sync, "GistSyncState", return_value=store), \
             patch.object(sync, "index_weread_pages", return_value={"1": [page]}), \
             patch.object(sync, "upsert_page", return_value=("page", False)) as upsert:
            api.start_lookup_paused.set()
            sync.sync_books_from_api(Mock(), "db", {}, "")
            self.assertNotIn("history", next(iter(self.state["books"].values())))
            self.assertIsNone(upsert.call_args.args[3]["started_at"])
            api.start_lookup_paused.clear()
            sync.sync_books_from_api(Mock(), "db", {}, "")
            self.assertEqual(upsert.call_args.args[3]["history_start"], date(2025, 1, 1))
            page["properties"]["Date Started"]["date"]["start"] = "2025-01-01"
            api.get_read_info.return_value = {"progress": 0, "readingTime": 3, "updateTime": 1735835400}
            sync.sync_books_from_api(Mock(), "db", {}, "")
            self.assertEqual(upsert.call_args.args[3]["status"], "Currently Reading")
            self.assertEqual(api.call.call_count, 1)

    def test_rate_limit_stops_reads_and_persists_failed_and_unstarted_books(self):
        catalog = [book("done"), book("limited"), book("waiting")]
        api = Mock(spec=WeReadGateway)
        api.get_sync_books.return_value = ({"notebooks_by_book_id": {}},
                                           [item["book"] | {"bookId": item["bookId"]} for item in catalog],
                                           [])
        api.get_single_book_data.side_effect = [
            {"title": "Done", "status": "Read"},
            WeReadRateLimitError("quota"),
        ]
        saved = []
        store = Mock()
        store.load.return_value = self.state
        store.save.side_effect = lambda value: saved.append(copy.deepcopy(value))
        existing = {book_id: [] for book_id in ids(catalog)}
        settings = {"WEREAD_INCREMENTAL_SYNC": "1", "WEREAD_API_KEY": "wrk-synthetic", "WEREAD_BOOK_IDS": ""}
        with patch.dict(os.environ, settings), \
             patch.object(sync, "create_weread_client", return_value=api), \
             patch.object(sync, "GistSyncState", return_value=store), \
             patch.object(sync, "index_weread_pages", return_value=existing), \
             patch.object(sync, "upsert_page", return_value=("page", False)) as upsert:
            with self.assertRaisesRegex(RuntimeError, "1 synced, 1 failed"):
                sync.sync_books_from_api(Mock(), "db", {}, "")
        self.assertEqual([call.args[0] for call in api.get_single_book_data.call_args_list], ["done", "limited"])
        upsert.assert_called_once()
        self.assertEqual(len(saved), 2)
        self.assertEqual(sum(bool(r["pending"]) for r in saved[0]["books"].values()), 3)
        self.assertEqual(sum(bool(r["pending"]) for r in saved[1]["books"].values()), 2)
        restarted = SyncQueue(saved[1], "wrk-synthetic", "db")
        self.assertEqual(ids(restarted.plan(catalog, {}, existing, now=NOW))[:2], ["limited", "waiting"])


if __name__ == "__main__":
    unittest.main()
