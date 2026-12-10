import copy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from notion_client.errors import APIErrorCode, APIResponseError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import weread_notion_sync_api as sync
from notion_note_sync import block_text
from notion_transport import SyncNotionClient


class FakeNotion:
    def __init__(self, blocks=()):
        self.rows = {'page': []}
        self.next_id = 0
        self.writes = []
        self.blocks = SimpleNamespace(children=SimpleNamespace(list=self.list, append=self.append))
        self.rows['page'] = [self.store(b) for b in blocks]

    def store(self, block):
        block = copy.deepcopy(block)
        self.next_id += 1
        block['id'] = str(self.next_id)
        children = block[block['type']].pop('children', [])
        block['has_children'] = bool(children)
        self.rows[block['id']] = [self.store(c) for c in children]
        return block

    def list(self, block_id, page_size=100, start_cursor=None):
        start = int(start_cursor or 0)
        rows = self.rows[block_id]
        end = start + page_size
        return {'results': copy.deepcopy(rows[start:end]), 'has_more': end < len(rows),
                'next_cursor': str(end) if end < len(rows) else None}

    def append(self, block_id, children, after=None):
        self.writes.append((block_id, after, copy.deepcopy(children)))
        self.assert_wire(children)
        rows = self.rows[block_id]
        index = next(i + 1 for i, b in enumerate(rows) if b['id'] == after) if after else len(rows)
        added = [self.store(b) for b in children]
        rows[index:index] = added
        return {'results': copy.deepcopy(added)}

    def assert_wire(self, value):
        if isinstance(value, dict):
            assert not any(k.startswith('_weread_') for k in value)
            for child in value.values():
                self.assert_wire(child)
        elif isinstance(value, list):
            for child in value:
                self.assert_wire(child)


def thought(text, quote, identity):
    block = sync.get_callout(text, review_id=identity)
    block['_weread_source_id'] = identity
    block['callout']['children'] = [sync.get_quote(quote)]
    return block


class NoteReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.sleep = patch.object(sync.time, 'sleep').start()
        self.addCleanup(patch.stopall)

    def test_heading_level_change_does_not_add_empty_duplicate(self):
        n = FakeNotion([sync.get_heading(1, 'chapter'), sync.get_callout('old')])
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', [sync.get_heading(2, 'chapter'), sync.get_callout('old')]), (0, 0, 2))
        self.assertEqual(n.writes, [])

    def test_different_quotes_remain_separate_and_retry_is_noop(self):
        blocks = [sync.get_heading(2, 'chapter'), thought('mark', 'first', 'r1'), thought('mark', 'second', 'r2')]
        n = FakeNotion()
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', blocks)[0], 3)
        self.assertEqual(len(n.rows['page']), 3)
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', blocks)[0], 0)
        self.assertEqual([len(n.rows[b['id']]) for b in n.rows['page'][1:]], [1, 1])

    def test_same_content_distinct_ids_preserves_multiplicity(self):
        blocks = [thought('mark', 'same', 'r1'), thought('mark', 'same', 'r2')]
        n = FakeNotion([blocks[0]])
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', blocks + [blocks[0]])[0], 1)
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', blocks)[0], 0)

    def test_manual_content_and_legacy_wrong_chapter_are_preserved(self):
        manual = {'object': 'block', 'type': 'paragraph', 'paragraph': {'rich_text': [{'type': 'text', 'text': {'content': 'my own note'}}]}}
        n = FakeNotion([sync.get_heading(1, 'legacy placement'), thought('mark', 'quote', 'r'), manual])
        before = copy.deepcopy(n.rows)
        incoming = [sync.get_heading(2, 'official chapter'), thought('mark', 'quote', 'r')]
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', incoming, clear_existing=True)[0], 0)
        self.assertEqual(n.rows, before)

    def test_same_passage_in_two_chapters_keeps_the_exact_match(self):
        one, two = sync.get_heading(2, 'one'), sync.get_heading(2, 'two')
        note = sync.get_callout('same passage')
        n = FakeNotion([one, two, note])
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', [one, note, two, note])[0], 1)
        self.assertEqual([block_text(block) for block in n.rows['page']], ['one', 'same passage', 'two', 'same passage'])

    def test_large_unicode_note_is_reconciled_without_truncation(self):
        text = '读📘' * 1700
        block = sync.get_callout(text)
        for item in block['callout']['rich_text']:
            self.assertLessEqual(len(item['text']['content'].encode('utf-16-le')) // 2, 2000)
        n = FakeNotion()
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', [block])[0], 1)
        self.assertEqual(block_text(n.rows['page'][0]), text)
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', [block])[0], 0)

    def test_existing_short_phrase_is_never_used_as_quote_parent(self):
        n = FakeNotion([thought('mark', 'manual quote', 'old')])
        parent = n.rows['page'][0]['id']
        before = copy.deepcopy(n.rows[parent])
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', [thought('mark', 'source quote', 'new')])[0], 1)
        self.assertEqual(n.rows[parent], before)
        self.assertTrue(all(w[0] == 'page' for w in n.writes))

    def test_new_notes_insert_in_original_chapter_before_next_chapter(self):
        n = FakeNotion([sync.get_heading(1, 'one'), sync.get_callout('old'), sync.get_heading(1, 'two'), sync.get_callout('two note'), sync.get_heading(2, 'one')])
        source = [sync.get_heading(2, 'one'), sync.get_callout('old'), sync.get_callout('new')]
        sync.sync_blocks_to_page(n, 'page', source)
        self.assertEqual([block_text(b) for b in n.rows['page']], ['one', 'old', 'new', 'two', 'two note', 'one'])

    def test_more_than_100_insertions_preserve_order_and_pagination(self):
        n = FakeNotion([sync.get_heading(1, 'one')] + [sync.get_callout(str(i)) for i in range(101)] + [sync.get_heading(1, 'two')])
        source = [sync.get_heading(2, 'one')] + [sync.get_callout(str(i)) for i in range(205)]
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', source)[0], 104)
        self.assertEqual([block_text(b) for b in n.rows['page']], ['one'] + [str(i) for i in range(205)] + ['two'])
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', source)[0], 0)

    def test_legitimate_same_title_chapters_use_note_context(self):
        n = FakeNotion([sync.get_heading(2, 'discussion'), sync.get_callout('first'), sync.get_heading(2, 'discussion'), sync.get_callout('second')])
        source = [sync.get_heading(2, 'discussion'), sync.get_callout('first'), sync.get_heading(2, 'discussion'), sync.get_callout('second'), sync.get_callout('new second')]
        sync.sync_blocks_to_page(n, 'page', source)
        self.assertEqual([block_text(b) for b in n.rows['page']], ['discussion', 'first', 'discussion', 'second', 'new second'])

    def test_ambiguous_same_title_does_not_insert_in_arbitrary_chapter(self):
        n = FakeNotion([sync.get_heading(2, 'discussion'), sync.get_callout('first'), sync.get_heading(2, 'discussion'), sync.get_callout('second')])
        sync.sync_blocks_to_page(n, 'page', [sync.get_heading(2, 'discussion'), sync.get_callout('new')])
        self.assertEqual([block_text(b) for b in n.rows['page']], ['discussion', 'first', 'discussion', 'second', 'discussion', 'new'])

    def test_failed_read_never_writes(self):
        n = FakeNotion()
        n.blocks.children.list = lambda **kwargs: {'results': [], 'has_more': True}
        with self.assertRaises(RuntimeError):
            sync.sync_blocks_to_page(n, 'page', [sync.get_callout('new')])
        self.assertEqual(n.writes, [])

    def test_append_error_reports_status_without_logging_note_text(self):
        n = FakeNotion()
        n.blocks.children.append = Mock(side_effect=APIResponseError(
            httpx.Response(400, json={"message": "private text"}), "private text",
            APIErrorCode.ValidationError,
        ))
        with self.assertRaisesRegex(RuntimeError, r"HTTP 400, validation_error") as failure:
            sync.sync_blocks_to_page(n, "page", [sync.get_callout("private text")])
        self.assertNotIn("private text", str(failure.exception))
        self.assertEqual(n.rows["page"], [])

    def test_transport_retries_query_and_rejected_write_but_not_ambiguous_write(self):
        notion = SyncNotionClient(auth='synthetic')
        for status, method, path, retry in [(503, 'POST', 'databases/db/query', True),
                                            (503, 'PATCH', 'blocks/book/children', False),
                                            (429, 'PATCH', 'blocks/book/children', True)]:
            with self.subTest(status=status, method=method):
                response = httpx.Response(status, json={}, headers={'Retry-After': '3'})
                error = APIResponseError(response, 'transient', APIErrorCode.RateLimited)
                with patch.object(SyncNotionClient, '_wait'), patch('notion_client.Client.request', side_effect=[error, {}]) as request:
                    if retry:
                        self.assertEqual(notion.request(path, method), {})
                    else:
                        with self.assertRaises(APIResponseError):
                            notion.request(path, method)
                    self.assertEqual(request.call_count, 2 if retry else 1)

    def test_quote_read_failure_never_writes(self):
        n = FakeNotion([thought('mark', 'quote', 'r')])
        original = n.list
        def read(**kwargs):
            if kwargs['block_id'] != 'page':
                raise RuntimeError('read failure')
            return original(**kwargs)
        n.blocks.children.list = read
        with self.assertRaises(RuntimeError):
            sync.sync_blocks_to_page(n, 'page', [thought('mark', 'quote', 'r')])
        self.assertEqual(n.writes, [])

    def test_retry_after_partially_successful_write_adds_only_missing_notes(self):
        n = FakeNotion()
        original = n.append
        attempts = []
        def append(**kwargs):
            attempts.append(1)
            if len(attempts) == 2:
                raise RuntimeError('connection interrupted')
            return original(**kwargs)
        n.blocks.children.append = append
        source = [sync.get_callout(str(i)) for i in range(205)]
        with self.assertRaises(RuntimeError):
            sync.sync_blocks_to_page(n, 'page', source)
        self.assertEqual(len(n.rows['page']), 100)
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', source)[0], 105)
        self.assertEqual([block_text(b) for b in n.rows['page']], [str(i) for i in range(205)])

    def test_atomic_long_quote_retry(self):
        blocks = [sync.get_callout('mark', review_id='r')]
        n = FakeNotion()
        quote = {0: sync.get_quote('x' * 4500)}
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', blocks, quote)[0], 1)
        self.assertEqual(len(n.rows[n.rows['page'][0]['id']]), 3)
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', blocks, quote)[0], 0)

    def test_notion_unicode_separator_sanitization_does_not_repeat_quote(self):
        n = FakeNotion([thought('walk like a man ', 'sentence.second', 'r')])
        self.assertEqual(sync.sync_blocks_to_page(n, 'page', [thought('walk like a man ', 'sentence.\u2028second', 'r')])[0], 0)

    def test_chapter_ids_normalized_ordered_and_review_fallback_used(self):
        data = {'chapter_info': {'10': {'title': 'ten'}, '2': {'title': 'two'}}, 'bookmarks': [
            {'chapterUid': 10, 'markText': 'ten'}, {'chapterUid': 2, 'markText': 'two'},
            {'chapterUid': '2', 'markText': 'two again'},
            {'chapterUid': 5, 'chapterName': 'five', 'markText': 'review', 'reviewId': 'r', 'abstract': 'q'}]}
        blocks, quotes = sync.create_book_content_blocks(data)
        self.assertEqual([block_text(b) for b in blocks if b['type'].startswith('heading')], ['two', 'five', 'ten'])
        self.assertEqual(len(quotes), 1)
        self.assertEqual([b['_weread_source_id'] for b in blocks if '_weread_source_id' in b], ['review:r:0'])

    def test_filtered_empty_chapter_not_emitted(self):
        blocks, _ = sync.create_book_content_blocks({'chapter_info': {1: {'title': 'empty'}}, 'bookmarks': [{'chapterUid': 1, 'markText': 'hidden', 'style': 1}]}, styles=[0])
        self.assertFalse(any(b['type'].startswith('heading') for b in blocks))
        n = FakeNotion()
        sync.sync_blocks_to_page(n, 'page', blocks)
        self.assertEqual(n.writes, [])


if __name__ == '__main__':
    unittest.main()
