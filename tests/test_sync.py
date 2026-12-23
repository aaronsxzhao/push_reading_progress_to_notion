import io
import os
import sys
import unittest
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from weread_gateway import StartDate, WeReadGateway, WeReadRateLimitError, create_weread_client
from weread_api import WeReadAPI
import weread_notion_sync_api as sync
from weread_notion_sync import build_props, build_update_props, upsert_page, index_weread_pages, weread_cover_book_id, archive_empty_weread_alias, changed_properties
from config import translate_genres


class GatewayTests(unittest.TestCase):
    def test_chapter_cache_reuses_metadata_but_refreshes_new_positions(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'WEREAD_CHAPTER_CACHE_DIR': directory}):
            self.api.call = Mock(return_value={'chapters': [{'chapterUid': 1, 'title': 'First', 'wordCount': 5500, 'paid': True}]})
            self.api.get_chapters('123', 1)
            self.api.get_chapters('123', 1)
            self.api.call.assert_called_once()
            self.assertNotIn('paid', next(Path(directory).glob('*.json')).read_text())
            self.api.call.return_value = {'chapters': [{'chapterUid': 2, 'title': 'New', 'wordCount': 6600}]}
            self.assertEqual(self.api.get_chapters('123', 2)[0]['title'], 'New')
            self.assertEqual(self.api.call.call_count, 2)
            for path in Path(directory).glob('*.json'):
                path.write_text('{invalid')
            self.api.get_chapters('123', 2)
            self.assertEqual(self.api.call.call_count, 3)

    def test_chapter_cache_expires_after_a_week(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'WEREAD_CHAPTER_CACHE_DIR': directory}), patch('weread_gateway.time.time') as now:
            self.api.call = Mock(return_value={'chapters': [{'chapterUid': 1, 'wordCount': 5500}]})
            now.return_value = 1000000
            self.api.get_chapters('123')
            now.return_value += 7 * 86400
            self.api.get_chapters('123')
            self.assertEqual(self.api.call.call_count, 2)

    def test_private_import_does_not_cache_chapters(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'WEREAD_CHAPTER_CACHE_DIR': directory}):
            self.api.call = Mock(return_value={'chapters': [{'chapterUid': 1, 'title': 'Private', 'wordCount': 100}]})
            self.api.get_chapters('imported-id')
            self.api.get_chapters('imported-id')
            self.assertEqual(self.api.call.call_count, 2)
            self.assertFalse(list(Path(directory).glob('*.json')))

    def test_pacing_recovers_only_after_quiet_period(self):
        with patch.object(WeReadGateway, '_adaptive_interval', 30), patch.object(WeReadGateway, '_last_limited_at', 100), patch.object(WeReadGateway, '_last_recovery_at', 0), patch('weread_gateway.time.monotonic') as now:
            now.return_value = 399
            self.api._record_success()
            self.assertEqual(WeReadGateway._adaptive_interval, 30)
            now.return_value = 400
            self.api._record_success()
            self.assertEqual(WeReadGateway._adaptive_interval, 15)
            now.return_value = 459
            self.api._record_success()
            self.assertEqual(WeReadGateway._adaptive_interval, 15)
            now.return_value = 460
            self.api._record_success()
            self.assertEqual(WeReadGateway._adaptive_interval, 7.5)

    def setUp(self):
        self.slot_patch = patch.object(WeReadGateway, '_wait_for_slot')
        self.slot_patch.start()
        self.addCleanup(self.slot_patch.stop)
        self.api = WeReadGateway('wrk-test')
        self.api.session = Mock()

    def response(self, data, status=200):
        response = Mock(status_code=status)
        response.json.return_value = data
        return response

    def test_flat_versioned_request(self):
        for endpoint, params in [
            ('/shelf/sync', {}),
            ('/user/notebooks', {'count': 100, 'lastSort': 123}),
            ('/book/bookmarklist', {'bookId': '123'}),
            ('/review/list/mine', {'bookid': '123', 'synckey': 0, 'count': 100}),
            ('/readdata/detail', {'mode': 'overall', 'baseTime': 0}),
        ]:
            with self.subTest(endpoint=endpoint):
                self.api.session.post.return_value = self.response({})
                self.api.call(endpoint, **params)
                kwargs = self.api.session.post.call_args.kwargs
                self.assertEqual(kwargs['json'], {'api_name': endpoint, 'skill_version': '1.0.7', **params})
                self.assertEqual(kwargs['timeout'], 30)

    def test_business_errors_and_upgrade_stop(self):
        for data in [{'errcode': -2012}, {'errCode': -2013}, {'upgrade_info': {}}, []]:
            with self.subTest(data=data):
                self.api.session.post.return_value = self.response(data)
                with self.assertRaises(RuntimeError):
                    self.api.call('/shelf/sync')

    def test_upgrade_advice_with_a_valid_payload_uses_the_first_reply(self):
        self.api.session.post.return_value = self.response({'upgrade_info': {}, 'books': []})
        self.assertEqual(self.api.get_shelf()[1], [])
        self.api.session.post.assert_called_once()

    def test_notebook_total_must_agree_with_complete_unique_listing(self):
        for second, verified in [('2', True), ('1', False)]:
            with self.subTest(second=second):
                self.api.call = Mock(side_effect=[
                    {'totalBookCount': 2, 'books': [{'bookId': 1, 'sort': 30}], 'hasMore': 1},
                    {'totalBookCount': 2, 'books': [{'bookId': second}], 'hasMore': 0},
                ])
                self.api.get_notebooks()
                self.assertIs(self.api.notebook_counts_verified, verified)
                self.assertEqual(self.api.call.call_args.kwargs['lastSort'], 30)

    def test_skip_only_explicit_zero_note_categories(self):
        self.api.call = Mock(return_value={'updated': [], 'chapters': []})
        self.api.get_notes('123', {'noteCount': None, 'reviewCount': 0})
        self.api.call.assert_called_once_with('/book/bookmarklist', bookId='123')
        self.api.call.reset_mock()
        self.api.get_notes('123', {'noteCount': 0, 'reviewCount': 0})
        self.api.call.assert_not_called()

    def test_wrong_book_is_rejected_before_using_progress_or_notes(self):
        self.api.call = Mock(return_value={'bookId': '124', 'book': {'progress': 50}})
        with self.assertRaisesRegex(RuntimeError, 'different book'):
            self.api.get_read_info('123')
        self.api.call.return_value = {'updated': [{'bookmarkId': 'a', 'bookId': '124'}]}
        with self.assertRaisesRegex(RuntimeError, 'different book'):
            self.api.get_notes('123', {'reviewCount': 0})

    def test_public_metadata_reused_until_shelf_revision_changes(self):
        cover = 'https://cdn.weread.qq.com/yuewen_123/icon.jpg'
        book = {'book': {'title': 'Book', 'cover': cover, 'updateTime': 123, 'finishReading': 1}}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'WEREAD_CHAPTER_CACHE_DIR': directory}):
            self.api.call = Mock(return_value={'bookId': 123, 'title': 'Book', 'cover': cover,
                                               'wordCount': 1234, 'private': 'never cached'})
            self.assertEqual(self.api.get_book_info('123', book, True)['wordCount'], 1234)
            cached = self.api.get_book_info('123', book, True)
            self.assertNotIn('private', cached)
            self.api.call.assert_called_once_with('/book/info', bookId='123')
            book['book']['updateTime'] += 1
            self.api.get_book_info('123', book, True)
            self.assertEqual(self.api.call.call_count, 2)

    def test_book_info_is_always_fresh_when_the_shelf_cannot_confirm_completion(self):
        cover = 'https://cdn.weread.qq.com/yuewen_123/icon.jpg'
        book = {'book': {'title': 'Book', 'cover': cover}}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'WEREAD_CHAPTER_CACHE_DIR': directory}):
            self.api.call = Mock(side_effect=[{'title': 'Book', 'cover': cover},
                                              {'title': 'Book', 'cover': cover, 'finishReading': 1}])
            self.api.get_book_info('123', book, True)
            self.assertEqual(self.api.get_book_info('123', book, True)['finishReading'], 1)
            self.assertEqual(self.api.call.call_count, 2)
            self.assertFalse(list(Path(directory).glob('*.json')))

    def test_rate_limit_retry(self):
        self.api.session.post.side_effect = [self.response({}, 429), self.response({'books': []})]
        with patch('weread_gateway.time.sleep'):
            self.assertEqual(self.api.get_shelf()[1], [])
        self.assertEqual(self.api.session.post.call_count, 2)

    def test_official_499_quota_error_retries(self):
        self.api.session.post.side_effect = [
            self.response({'errcode': -2014}, 499), self.response({'books': []})]
        with patch.object(WeReadGateway, '_cool_down') as cooldown:
            self.assertEqual(self.api.get_shelf()[1], [])
            cooldown.assert_called_once_with(60)

    def test_statistics_499_without_business_code_recovers(self):
        failure = self.response(None, 499)
        failure.json.side_effect = ValueError('not JSON')
        self.api.session.post.side_effect = [failure, self.response({'readTimes': {}})]
        with patch.object(WeReadGateway, '_cool_down') as cooldown:
            self.assertEqual(self.api.call('/readdata/detail'), {'readTimes': {}})
        cooldown.assert_called_once_with(60)

    def test_persistent_statistics_499_stops_after_four_attempts(self):
        self.api.session.post.return_value = self.response({}, 499)
        with patch.object(WeReadGateway, '_cool_down') as cooldown:
            with self.assertRaisesRegex(RuntimeError, '499 after four attempts'):
                self.api.call('/readdata/detail')
        self.assertEqual([c.args[0] for c in cooldown.call_args_list], [60, 120, 240])

    def test_statistics_499_upgrade_or_explicit_error_does_not_retry(self):
        for data in [{'upgrade_info': {}, 'errcode': -2014}, {'errCode': -2012}]:
            with self.subTest(data=data), patch.object(WeReadGateway, '_cool_down') as cooldown:
                self.api.session.post.return_value = self.response(data, 499)
                with self.assertRaises(RuntimeError):
                    self.api.call('/readdata/detail')
                cooldown.assert_not_called()

    def test_readinfo_limits_defer_only_dates_for_this_run(self):
        notes = {'bookmarks': [{'createTime': 1735835400}], 'summary_reviews': []}
        for code, body in [(499, {}), (499, {'errcode': -2014}), (429, {})]:
            api = WeReadGateway('wrk-test')
            api.session = Mock()
            limited = self.response(body, code)
            limited.headers = {'Retry-After': '90'}
            api.session.post.side_effect = [limited, self.response({'book': {'progress': 35}})]
            with self.subTest(code=code, body=body), patch.object(WeReadGateway, '_cool_down') as cooldown:
                self.assertEqual(api.resolve_start('1', {}, notes), StartDate())
                self.assertEqual(api.resolve_start('2', {}, notes), StartDate())
                cooldown.assert_called_once_with(90)
                self.assertEqual(api.get_read_info('2')['progress'], 35)
                self.assertEqual(api.session.post.call_count, 2)
                self.assertFalse(self.api.start_lookup_paused.is_set())

    def test_unavailable_history_does_not_block_progress_or_invent_a_date(self):
        for error in [requests.Timeout(), self.response({}, 503)]:
            with self.subTest(error=error):
                api = WeReadGateway('wrk-test')
                api.session = Mock()
                api.session.post.side_effect = [error, self.response({'book': {'progress': 10}})]
                self.assertEqual(api.resolve_start('1', {'startReadingTime': 1735662600}, {}), StartDate())
                self.assertEqual(api.get_read_info('2')['progress'], 10)
                self.assertTrue(api.start_lookup_paused.is_set())

    def test_global_backoff_is_not_swallowed_by_optional_date_lookup(self):
        busy = self.response({}, 429)
        busy.headers = {'Retry-After': '1800'}
        self.api.session.post.return_value = busy
        with self.assertRaises(WeReadRateLimitError):
            self.api.resolve_start('1', {}, {'bookmarks': [], 'summary_reviews': []})

    def test_repeated_quota_error_fails(self):
        self.api.session.post.return_value = self.response({'errcode': -2014}, 499)
        with patch.object(WeReadGateway, '_cool_down'):
            with self.assertRaisesRegex(RuntimeError, 'quota exceeded'):
                self.api.get_shelf()
        self.assertEqual(self.api.session.post.call_count, 4)

    def test_server_retry_after_is_respected(self):
        limited = self.response({'errcode': -2014}, 499)
        limited.headers = {'Retry-After': '180'}
        self.api.session.post.side_effect = [limited, self.response({'ok': True})]
        with patch.object(WeReadGateway, '_cool_down') as cooldown:
            self.api.call('/readdata/detail')
            cooldown.assert_called_once_with(180)

    def test_repeated_throttling_increases_backoff(self):
        limited = self.response({'errcode': -2014}, 499)
        limited.headers = {}
        self.api.session.post.side_effect = [limited, limited, limited, self.response({'ok': True})]
        with patch.object(WeReadGateway, '_cool_down') as cooldown:
            self.api.call('/readdata/detail')
            self.assertEqual([c.args[0] for c in cooldown.call_args_list], [60, 120, 240])

    def test_progress_and_unknown_fields(self):
        for percent, status in [(0, 'To Be Read'), (1, 'Currently Reading'), (100, 'Read')]:
            self.api.call = Mock(side_effect=[
                {'title': 'Book', 'wordCount': 550000, 'newRating': 98},
                {'book': {'progress': percent, 'recordReadingTime': 0, 'updateTime': 1788798600}},
                {'updated': [], 'chapters': []}, {'reviews': []}, {},
            ])
            data = self.api.get_single_book_data('1')
            self.assertEqual(data['percent'], percent)
            self.assertEqual(data['status'], status)
            self.assertEqual(data['reading_time'], '0时0分')
            self.assertEqual(data['total_words'], 550000)
            self.assertEqual(data['total_page'], 1000)
            self.assertEqual(data['current_page'], percent * 10)
            for key in ['started_at', 'date_finished', 'rating']:
                self.assertIsNone(data[key])

    def test_missing_progress_fails(self):
        for progress in [{}, {'progress': None}, {'progress': 101}, {'progress': True}]:
            self.api.call = Mock(return_value={'book': progress})
            with self.assertRaises(RuntimeError):
                self.api.get_read_info('1')

    def test_finished_book_keeps_full_progress_after_returning_to_an_earlier_chapter(self):
        self.api.call = Mock(side_effect=[
            {'title': 'Book', 'wordCount': 55000},
            {'book': {'progress': 28, 'finishTime': 1735749000}},
            {'updated': [], 'chapters': []}, {'reviews': []}, {},
        ])
        data = self.api.get_single_book_data('1')
        self.assertEqual((data['status'], data['percent'], data['current_page']), ('Read', 100, 100))
        self.assertIsNotNone(data['date_finished'])

    def test_chapter_resolves_uid_instead_of_using_array_position(self):
        self.api.call = Mock(return_value={'chapters': [
            {'chapterUid': 102, 'chapterIdx': 0, 'title': 'Foreword'},
            {'chapterUid': 7, 'chapterIdx': 9, 'title': 'Chapter 3: Practice'},
        ]})
        title = self.api.get_current_chapter('book', {'chapterUid': '7'}, {}, 'Currently Reading')
        self.assertEqual(title, 'Chapter 3: Practice')
        self.api.call.assert_called_once_with('/book/chapterinfo', bookId='book')

    def test_official_finished_flag_overrides_position_without_inventing_date(self):
        for location in ('info', 'progress', 'item', 'book', 'bookInfo'):
            for flag in (0, 1):
                with self.subTest(location=location, flag=flag):
                    info = {'title': 'Book', 'wordCount': 55000}
                    progress = {'progress': 98, 'finishTime': 0}
                    item = {}
                    if location == 'info':
                        info['finishReading'] = flag
                    elif location == 'progress':
                        progress['finishReading'] = flag
                    elif location == 'item':
                        item['finishReading'] = flag
                    else:
                        item[location] = {'finishReading': flag}
                    self.api.call = Mock(side_effect=[info, {'book': progress},
                        {'updated': [], 'chapters': []}, {'reviews': []}, {}])
                    data = self.api.get_single_book_data('1', item)
                    self.assertEqual(data['status'], 'Read' if flag else 'Currently Reading')
                    self.assertEqual(data['percent'], 100 if flag else 98)
                    self.assertEqual(data['current_page'], 100 if flag else 98)
                    self.assertIsNone(data['date_finished'])

    def test_note_chapter_metadata_avoids_extra_request(self):
        self.api.call = Mock()
        notes = {'chapter_info': {7: {'chapterUid': 7, 'title': 'Chapter 3'}}}
        self.assertEqual(self.api.get_current_chapter('book', {'chapterUid': 7}, notes, 'Read'), 'Chapter 3')
        self.api.call.assert_not_called()

    def test_no_position_and_missing_chapter_are_explicit(self):
        self.api.call = Mock(return_value={'chapters': []})
        self.assertEqual(self.api.get_current_chapter('book', {'chapterUid': 7}, {}, 'To Be Read'), '未开始阅读')
        self.api.call.assert_not_called()
        self.assertEqual(self.api.get_current_chapter('book', {}, {}, 'Read'), '已读完')
        self.assertEqual(self.api.get_current_chapter('book', {'chapterUid': 7}, {}, 'Currently Reading'), '章节名称暂不可用')
        self.api.call.return_value = {}
        with self.assertRaisesRegex(RuntimeError, 'missing chapter list'):
            self.api.get_current_chapter('book', {'chapterUid': 7}, {}, 'Currently Reading')

    def test_invalid_word_counts_do_not_invent_estimated_pages(self):
        for value in [None, -1, True, '10000', 3.5, 0, 120000]:
            with self.subTest(value=value):
                self.api.call = Mock(side_effect=[{'title': 'Book', 'wordCount': value}, {}, {'chapters': []}])
                self.api.get_read_info = Mock(return_value={'progress': 0})
                self.api.get_notes = Mock(return_value={'bookmarks': [], 'summary_reviews': []})
                fields = self.api.get_single_book_data('book')
                expected = value if type(value) is int and value >= 0 else None
                self.assertEqual(fields['total_words'], expected)
                if expected and expected > 0:
                    self.assertEqual(fields['current_page'], 0)
                    self.assertEqual(fields['total_page'], max(1, round(expected / 550)))
                else:
                    self.assertIsNone(fields['current_page'])
                    self.assertIsNone(fields['total_page'])

    def test_start_time_is_optional_and_uses_shanghai_year(self):
        for value in [None, 0, True, 'unknown', float('nan'), float('inf'), 1735662600]:
            with self.subTest(value=value):
                self.api.call = Mock(side_effect=[
                    {'title': 'Book', 'wordCount': 5500},
                    {'book': {'progress': 5, 'startReadingTime': value, 'updateTime': 1788798600}},
                    {'updated': []}, {'reviews': []}, {},
                ])
                fields = self.api.get_single_book_data('1')
                if value == 1735662600:  # 2024-12-31 16:30 UTC = 2025 in Shanghai
                    self.assertEqual(fields['started_at'].date().isoformat(), '2025-01-01')
                    self.assertEqual(fields['year_started'], 2025)
                else:
                    self.assertIsNone(fields['started_at'])
                    self.assertIsNone(fields['year_started'])

    def test_missing_book_word_count_uses_complete_directory_once(self):
        for uid, expected_title in [(7, 'Chapter 3'), (99, '章节名称暂不可用')]:
            with self.subTest(uid=uid):
                self.api.call = Mock(side_effect=[{'title': 'Book'}, {'chapters': [
                    {'chapterUid': 102, 'title': 'Foreword', 'wordCount': 317},
                    {'chapterUid': 7, 'title': 'Chapter 3', 'wordCount': 181028},
                    {'chapterUid': 9, 'title': 'End', 'wordCount': 0},
                ]}])
                self.api.get_read_info = Mock(return_value={
                    'progress': 6, 'chapterUid': uid, 'startReadingTime': 1735662600})
                self.api.get_notes = Mock(return_value={'bookmarks': [], 'summary_reviews': [],
                    'chapter_info': {7: {'chapterUid': 7, 'title': 'Old title', 'wordCount': 999}}})
                fields = self.api.get_single_book_data('book', verified_start=datetime(2025, 1, 1).date())
                self.assertEqual(fields['total_words'], 181345)
                self.assertEqual(fields['total_page'], 330)
                self.assertEqual(fields['current_page'], 20)
                self.assertEqual(fields['current_chapter'], expected_title)
                self.assertEqual(self.api.call.call_count, 2)
                self.api.call.assert_called_with('/book/chapterinfo', bookId='book')

    def test_incomplete_directory_does_not_publish_partial_word_total(self):
        for count in [None, True, -1, '100', 2.5]:
            with self.subTest(count=count):
                self.api.call = Mock(side_effect=[{'title': 'Book'}, {}, {'chapters': [
                    {'chapterUid': 1, 'wordCount': 5500}, {'chapterUid': 2, 'wordCount': count}
                ]}])
                self.api.get_read_info = Mock(return_value={'progress': 0})
                self.api.get_notes = Mock(return_value={'bookmarks': [], 'summary_reviews': []})
                fields = self.api.get_single_book_data('book')
                for key in ['total_words', 'total_page', 'current_page']:
                    self.assertIsNone(fields[key])

    def test_new_book_start_date_fallback(self):
        cases = [
            ({'readingTime': 0}, [], [], None, None, 'To Be Read'),
            ({'readingTime': 2}, [], [], 1735835400, '最早可核验阅读记录（替代）', 'Currently Reading'),
            ({'readingTime': 20}, [{'createTime': 1735749000}], [{'review': {'createTime': 1735662600}}], 1735662600, '最早可核验阅读记录（替代）', 'Currently Reading'),
            ({'startReadingTime': 1735835400, 'readingTime': 20}, [{'createTime': 1735662600}], [], 1735835400, '微信读书开始时间', 'Currently Reading'),
        ]
        for extra, marks, reviews, expected, source, status in cases:
            with self.subTest(extra=extra, marks=marks):
                self.api.call = Mock(return_value={'title': 'New book', 'wordCount': 5500})
                self.api.get_read_info = Mock(return_value={'progress': 0, 'updateTime': 1735835400, **extra})
                self.api.get_notes = Mock(return_value={'bookmarks': marks, 'summary_reviews': reviews})
                fields = self.api.get_single_book_data('new')
                self.assertEqual(fields['started_at'], self.api.timestamp(expected))
                self.assertEqual(fields['start_date_source'], source)
                self.assertEqual(fields['status'], status)
                schema = {'Title': {'type': 'title'}, 'Date Started': {'type': 'date'}, 'Year Started': {'type': 'select'}, 'Start Date Source': {'type': 'rich_text'}}
                with patch('weread_notion_sync.PROP_STARTED_AT', 'Date Started'):
                    props = build_props(schema, fields)
                if expected:
                    self.assertEqual(props['Year Started']['select']['name'], '2025')
                    self.assertEqual(props['Start Date Source']['rich_text'][0]['text']['content'], source)
                else:
                    self.assertNotIn('Date Started', props)

    def test_official_start_from_single_book_detail(self):
        first = 1735662600  # 2025-01-01 in Shanghai
        for detail in [
            {'showDetail': 0, 'readingBookDate': first},
            {'readingBookDate': 0, 'readDetail': {'beginReadingDate': first}},
            {'readingBookDate': first, 'readDetail': {'beginReadingDate': first + 30,
             'data': [{'readDate': first + 86400, 'readTime': 90}]}},
        ]:
            with self.subTest(detail=detail):
                self.api.call = Mock(side_effect=[
                    {'title': 'Imported', 'wordCount': 800},
                    {'book': {'progress': 1, 'startReadingTime': 0}},
                    {'updated': [{'createTime': first - 86400}]}, {'reviews': []}, detail,
                ])
                fields = self.api.get_single_book_data('CB_import')
                self.api.call.assert_called_with('/book/readinfo', bookId='CB_import')
                self.assertEqual(fields['started_at'].date().isoformat(), '2025-01-01')
                self.assertEqual(fields['year_started'], 2025)
                self.assertEqual(fields['start_date_source'], '微信读书开始时间')
                self.assertEqual(fields['history_start'], fields['started_at'].date())
                self.assertEqual(len(fields['bookmarks']), 1)

    def test_skip_detail_for_verified_page_with_matching_or_missing_start(self):
        verified = datetime(2025, 1, 1).date()
        for progress, source in [
            ({'progress': 1, 'startReadingTime': 1735662600}, '微信读书开始时间'),
            ({'progress': 1, 'startReadingTime': 0, 'readingTime': 10, 'updateTime': 1735662600}, None),
        ]:
            with self.subTest(progress=progress):
                self.api.call = Mock(side_effect=[
                    {'title': 'Book', 'wordCount': 800}, {'book': progress},
                    {'updated': []}, {'reviews': []},
                ])
                fields = self.api.get_single_book_data('1', verified_start=verified)
                self.assertEqual(self.api.call.call_count, 4)
                self.assertEqual(fields['start_date_source'], source)
                if source is None:
                    self.assertIsNone(fields['started_at'])

    def test_historical_start_alone_does_not_change_shelf_status(self):
        self.api.call = Mock(side_effect=[
            {'title': 'Book', 'wordCount': 500}, {'book': {'progress': 0}},
            {'updated': []}, {'reviews': []}, {'readingBookDate': 1735662600},
        ])
        fields = self.api.get_single_book_data('1')
        self.assertIsNotNone(fields['history_start'])
        self.assertEqual(fields['status'], 'To Be Read')

    def test_untrusted_dates_and_daily_buckets_cannot_establish_an_official_start(self):
        for value in [None, 0, 1, True, 'invalid', float('nan'), 1735662600000, 4102444800]:
            with self.subTest(value=value):
                self.api.call = Mock(return_value={
                    'readingBookDate': value, 'readDetail': {'beginReadingDate': value,
                    'data': [{'readDate': 1735662600, 'readTime': 15}]}})
                notes = {'bookmarks': [], 'summary_reviews': []}
                self.assertEqual(self.api.resolve_start('1', {'startReadingTime': value}, notes), StartDate())

    def test_single_book_history_overrides_a_restart_and_survives_missing_history(self):
        notes = {'bookmarks': [], 'summary_reviews': []}
        earlier, later = 1735662600, 1735835400
        first = self.api.timestamp(earlier)
        progress = {'startReadingTime': later}
        self.api.call = Mock(return_value={'readingBookDate': earlier,
            'readDetail': {'beginReadingDate': earlier}})
        for stored in (None, first.date()):
            with self.subTest(stored=stored):
                self.assertEqual(self.api.resolve_start('1', progress, notes, verified_start=stored),
                                 StartDate(first, '微信读书开始时间', from_history=True))
        self.api.call.return_value = {}
        self.assertEqual(self.api.resolve_start('1', progress, notes, verified_start=first.date()),
                         StartDate())
        self.assertEqual(self.api.resolve_start('1', progress, notes),
                         StartDate(self.api.timestamp(later), '微信读书开始时间'))

    def test_readinfo_rejects_other_books_and_does_not_guess_on_conflict(self):
        notes = {'bookmarks': [{'createTime': 1735662600}], 'summary_reviews': []}
        for payload in [{'bookId': '2'}, {'book': {'bookId': '2'}},
                        {'readDetail': {'bookId': '2'}}, {'readDetail': []}]:
            self.api.call = Mock(return_value=payload)
            with self.subTest(payload=payload), self.assertRaises(RuntimeError):
                self.api.resolve_start('1', {}, notes)
        self.api.call = Mock(return_value={
            'readingBookDate': 1735662600, 'readDetail': {'beginReadingDate': 1735835400}})
        self.assertEqual(self.api.resolve_start('1', {}, notes), StartDate())

    def test_review_pagination_and_dedup(self):
        self.api.call = Mock(side_effect=[
            {'reviews': [{'review': {'reviewId': 'a', 'content': 'one'}}], 'hasMore': 1, 'synckey': 22},
            {'reviews': [{'review': {'reviewId': 'a'}}, {'review': {'reviewId': 'b'}}], 'hasMore': 0},
        ])
        self.assertEqual(len(self.api.get_reviews('1')), 2)
        self.assertEqual(self.api.call.call_args.kwargs['synckey'], 22)
        self.assertEqual(self.api.call.call_args.kwargs['bookid'], '1')

    def test_stuck_pagination_fails(self):
        self.api.call = Mock(return_value={'reviews': [], 'hasMore': 1, 'synckey': 0})
        with self.assertRaises(RuntimeError):
            self.api.get_reviews('1')

    def test_notebooks_paginate_and_include_removed_shelf_books(self):
        self.api.get_shelf = Mock(return_value=({}, [{'bookId': '1', 'title': 'On shelf'}], []))
        self.api.call = Mock(side_effect=[
            {'books': [{'bookId': '1', 'sort': 22}], 'hasMore': 1},
            {'books': [{'bookId': '1'}, {'bookId': '2', 'book': {'title': 'Removed'}}], 'hasMore': 0},
        ])
        books = self.api.get_sync_books()[1]
        self.assertEqual(len(books), 2)
        self.assertEqual(books[1]['book'], {'bookId': '2', 'title': 'Removed'})
        self.assertEqual(self.api.call.call_args.kwargs, {'count': 100, 'lastSort': 22})

    def test_notebook_pagination_failure_is_not_silently_truncated(self):
        for page in [
            {'books': [], 'hasMore': 1},
            {'books': [{'bookId': '1', 'sort': 22}], 'hasMore': 1},
        ]:
            self.api.call = Mock(return_value=page)
            with self.assertRaisesRegex(RuntimeError, 'pagination'):
                self.api.get_notebooks()

    def test_key_preferred_over_cookies(self):
        with patch.dict(os.environ, {'WEREAD_API_KEY': 'wrk-test'}):
            self.assertIsInstance(create_weread_client('invalid cookies'), WeReadGateway)


class SyncTests(unittest.TestCase):
    def test_shelf_completion_flag_reaches_gateway_after_book_normalization(self):
        for item in ({'bookId': '1', 'title': 'Book', 'finishReading': 1},
                     {'book': {'bookId': '1', 'title': 'Book', 'finishReading': 1}},
                     {'bookInfo': {'bookId': '1', 'title': 'Book'}, 'finishReading': 1}):
            with self.subTest(item=item):
                api = Mock(spec=WeReadGateway)
                api.get_sync_books.return_value = ({}, [item], [])
                api.get_single_book_data.return_value = {'title': 'Book', 'status': 'Read'}
                with patch.object(sync, 'create_weread_client', return_value=api), \
                     patch.object(sync, 'upsert_page', return_value=('page', False)), \
                     patch.object(sync, 'index_weread_pages', return_value={}), \
                     redirect_stdout(io.StringIO()):
                    sync.sync_books_from_api(Mock(), 'db', {}, '')
                self.assertEqual(api.get_single_book_data.call_args.args[1]['book']['finishReading'], 1)

    def completion_schema(self, kind='status', fmt='percent'):
        return {'Status': {'type': kind, kind: {'options': [{'name': name} for name in
                    ('Read', 'Currently Reading', 'To Be Read')]}},
                'Date Finished': {'type': 'date'}, 'Current Page': {'type': 'number'},
                'Total Page': {'type': 'number'},
                'Reading Progress': {'type': 'number', 'number': {'format': fmt}}}

    def test_completion_survives_regressed_progress_with_each_persisted_signal(self):
        for kind in ('status', 'select'):
            for fmt, full in (('percent', 1), ('number', 100)):
                for evidence in ({'Status': {kind: {'name': 'Read'}}},
                                 {'Date Finished': {'date': {'start': '2024-01-02'}}},
                                 {'Reading Progress': {'number': full}}):
                    with self.subTest(kind=kind, fmt=fmt, evidence=evidence):
                        notion = Mock()
                        notion.pages.retrieve.return_value = {'properties': evidence}
                        fields = {'status': 'Currently Reading', 'percent': 28,
                                  'current_page': 28, 'total_page': 100}
                        props = build_update_props(notion, 'book', self.completion_schema(kind, fmt), fields)
                        self.assertEqual(props['Status'][kind]['name'], 'Read')
                        self.assertEqual(props['Reading Progress']['number'], full)
                        self.assertEqual(props['Current Page']['number'], 100)
                        self.assertEqual(fields['percent'], 28)  # No shared-input mutation.
                        self.assertNotIn('Date Finished', props)
                        notion.pages.retrieve.assert_called_once_with(page_id='book')

    def test_completion_preserves_original_date_and_uses_existing_total_when_source_missing(self):
        notion = Mock()
        notion.pages.retrieve.return_value = {'properties': {
            'Date Finished': {'date': {'start': '2024-01-02'}}, 'Total Page': {'number': 212}}}
        props = build_update_props(notion, 'book', self.completion_schema(), {
            'percent': 64, 'current_page': None, 'total_page': None,
            'date_finished': datetime(2025, 2, 3)})
        self.assertEqual(props['Current Page']['number'], 212)
        self.assertNotIn('Date Finished', props)
        self.assertNotIn('Total Page', props)
        notion.pages.retrieve.return_value['properties'].pop('Total Page')
        props = build_update_props(notion, 'book', self.completion_schema(), {'percent': 64})
        self.assertEqual(props['Reading Progress']['number'], 1)
        self.assertNotIn('Current Page', props)

    def test_newly_completed_book_stays_completed_on_next_sync(self):
        schema = self.completion_schema()
        fields = {'status': 'Read', 'percent': 64, 'current_page': 136, 'total_page': 212}
        created = build_props(schema, fields)
        self.assertEqual(created['Current Page']['number'], 212)
        self.assertEqual(created['Reading Progress']['number'], 1)
        notion = Mock()
        notion.pages.retrieve.return_value = {'properties': created}
        updated = build_update_props(notion, 'book', schema, {
            'status': 'Currently Reading', 'percent': 1, 'current_page': 3, 'total_page': 220})
        self.assertEqual(updated['Status']['status']['name'], 'Read')
        self.assertEqual(updated['Current Page']['number'], 220)
        self.assertEqual(updated['Reading Progress']['number'], 1)

    def test_official_finish_date_wins_without_regressing_completion(self):
        notion = Mock()
        notion.pages.retrieve.return_value = {'properties': {
            'Date Finished': {'date': {'start': '2024-01-02'}}}}
        fields = {'data_source': 'weread_official_gateway', 'percent': 28,
                  'date_finished': datetime(2025, 2, 3, 20, tzinfo=timezone.utc)}
        props = build_update_props(notion, 'book', self.completion_schema(), fields)
        self.assertEqual(props['Date Finished']['date']['start'], '2025-02-04')
        self.assertEqual(props['Reading Progress']['number'], 1)
        props = build_update_props(notion, 'book', self.completion_schema(), {**fields, 'date_finished': None})
        self.assertNotIn('Date Finished', props)
        self.assertEqual(props['Reading Progress']['number'], 1)

    def test_unfinished_progress_still_updates_and_full_old_pages_do_not_imply_completion(self):
        notion = Mock()
        notion.pages.retrieve.return_value = {'properties': {
            'Status': {'status': {'name': 'Currently Reading'}},
            'Current Page': {'number': 100}, 'Total Page': {'number': 100}}}
        fields = {'status': 'Currently Reading', 'percent': 64, 'current_page': 64, 'total_page': 100}
        self.assertEqual(build_update_props(notion, 'book', self.completion_schema(), fields),
                         build_props(self.completion_schema(), fields))

    def test_failed_completion_read_stops_update_even_without_start_date(self):
        notion = Mock()
        notion.pages.retrieve.side_effect = RuntimeError('read failed')
        with self.assertRaisesRegex(RuntimeError, 'read failed'):
            build_update_props(notion, 'book', self.completion_schema(), {'percent': 28})

    def test_partial_sync_filters_stable_ids_and_fails_closed(self):
        items = [{'bookId': '11'}, {'bookId': 22}, {'bookId': '33'}]
        self.assertEqual(sync.filter_requested_books(items, ''), items)
        self.assertEqual(sync.filter_requested_books(items, ' 33,22,22 '), items[1:])
        with self.assertRaisesRegex(ValueError, 'absent'):
            sync.filter_requested_books(items, '22,999')

    def test_legacy_alias_index_paginates_and_rejects_untrusted_cover_ids(self):
        def page(id, url):
            return {'id': id, 'cover': {'external': {'url': url}},
                    'properties': {'Source': {'multi_select': [{'name': 'WeRead'}]}}}
        notion = Mock()
        notion.databases.query.side_effect = [
            {'results': [page('a', 'https://cdn.weread.qq.com/weread/cover/39/YueWen_123/t6_YueWen_123.jpg'),
                         page('bad', 'https://example.com/YueWen_123/image.jpg')], 'has_more': True, 'next_cursor': 'next'},
            {'results': [page('b', 'https://wfqqreader-1252317822.image.myqcloud.com/cover/123/123/t6_123.jpg'),
                         page('unknown', 'https://cdn.weread.qq.com/cover/opaque.jpg')], 'has_more': False},
        ]
        result = index_weread_pages(notion, 'db', {'Source': {'type': 'multi_select'}})
        self.assertEqual([p['id'] for p in result['123']], ['a', 'b'])
        self.assertEqual(list(result), ['123'])
        self.assertEqual(notion.databases.query.call_args.kwargs['start_cursor'], 'next')
        notion.databases.query.side_effect = None
        notion.databases.query.return_value = {'results': [], 'has_more': True}
        with self.assertRaisesRegex(RuntimeError, 'pagination'):
            index_weread_pages(notion, 'db', {'Source': {'type': 'multi_select'}})

    def test_renamed_book_reuses_page_and_updates_aliases_without_renaming(self):
        notion = Mock()
        notion.databases.query.return_value = {'results': []}
        schema = {'Title': {'type': 'title'}, 'Current Page': {'type': 'number'}, 'Total Page': {'type': 'number'}}
        fields = {'title': 'Current title', 'current_page': 20, 'total_page': 330}
        aliases = [{'id': 'old-a'}, {'id': 'old-b'}]
        self.assertEqual(upsert_page(notion, 'db', schema, fields, matching_pages=aliases), ('old-a', False))
        notion.pages.create.assert_not_called()
        self.assertEqual([c.kwargs['page_id'] for c in notion.pages.update.call_args_list], ['old-a', 'old-b'])
        for call in notion.pages.update.call_args_list:
            self.assertNotIn('Title', call.kwargs['properties'])
            self.assertEqual(call.kwargs['properties']['Current Page']['number'], 20)

    def weread_match_fixture(self):
        schema = {'Title': {'type': 'title'}, 'Author': {'type': 'rich_text'},
                  'Source': {'type': 'multi_select'}, 'Current Page': {'type': 'number'}}
        fields = {'title': 'Current title', 'author': 'Author', 'book_id': '123',
                  'source': 'WeRead', 'current_page': 20}
        def page(id, sources=('WeRead',), title='Current title', book_id='123'):
            return {'id': id, 'cover': {'external': {'url': f'https://cdn.weread.qq.com/cover/YueWen_{book_id}/image.jpg'}},
                    'properties': {'Source': {'multi_select': [{'name': s} for s in sources]},
                                   'Author': {'rich_text': [{'plain_text': 'Author'}]},
                                   'Title': {'title': [{'plain_text': title}]}}}
        return schema, fields, page

    def test_weread_id_match_precedes_title_and_protects_other_sources(self):
        schema, fields, page = self.weread_match_fixture()
        paper = page('paper', ('Paperback',))
        ebook = page('ebook')
        alias = page('alias', title='Old title')
        notion = Mock()
        notion.databases.query.return_value = {'results': [paper]}
        notion.pages.retrieve.side_effect = lambda page_id: {'ebook': ebook, 'alias': alias}[page_id]
        notion.blocks.children.list.return_value = {'results': [], 'has_more': False}
        self.assertEqual(upsert_page(notion, 'db', schema, fields, [alias, paper, ebook]), ('ebook', False))
        notion.databases.query.assert_not_called()
        notion.pages.create.assert_not_called()
        self.assertEqual([c.kwargs['page_id'] for c in notion.pages.update.call_args_list], ['ebook', 'alias'])
        self.assertEqual(notion.pages.update.call_args_list[0].kwargs['properties']['Title']['title'][0]['text']['content'], 'Current title')
        self.assertEqual(notion.pages.update.call_args_list[1].kwargs, {'page_id': 'alias', 'archived': True})

    def test_weread_title_fallback_is_scoped_and_ignores_other_editions(self):
        schema, fields, page = self.weread_match_fixture()
        ebook = page('ebook', book_id='opaque')
        notion = Mock()
        notion.databases.query.return_value = {'results': [page('paper', ('Paperback',)),
            page('kindle', ('Kindle',)), page('blank', ()), page('mixed', ('WeRead', 'Paperback')),
            page('edition', book_id='456'), ebook]}
        notion.pages.retrieve.return_value = ebook
        self.assertEqual(upsert_page(notion, 'db', schema, fields), ('ebook', False))
        self.assertIn({'property': 'Source', 'multi_select': {'contains': 'WeRead'}},
                      notion.databases.query.call_args.kwargs['filter']['and'])
        notion.pages.update.assert_called_once()
        self.assertEqual(notion.pages.update.call_args.kwargs['page_id'], 'ebook')

    def test_weread_new_ebook_does_not_claim_paper_or_unlabelled_record(self):
        schema, fields, page = self.weread_match_fixture()
        notion = Mock()
        notion.databases.query.return_value = {'results': [page('paper', ('Paperback',)), page('blank', ())]}
        notion.pages.create.return_value = {'id': 'new-ebook'}
        self.assertEqual(upsert_page(notion, 'db', schema, fields), ('new-ebook', True))
        notion.pages.update.assert_not_called()
        self.assertEqual(notion.pages.create.call_args.kwargs['properties']['Source'],
                         {'multi_select': [{'name': 'WeRead'}]})

    def test_weread_query_failure_never_falls_back_or_writes(self):
        schema, fields, _ = self.weread_match_fixture()
        notion = Mock()
        notion.databases.query.side_effect = RuntimeError('query failed')
        with self.assertRaisesRegex(RuntimeError, 'query failed'):
            upsert_page(notion, 'db', schema, fields)
        notion.databases.query.assert_called_once()
        notion.pages.create.assert_not_called()
        notion.pages.update.assert_not_called()

    def test_weread_refuses_when_the_linked_id_disappears_before_write(self):
        schema, fields, page = self.weread_match_fixture()
        notion = Mock()
        notion.pages.retrieve.return_value = page('ebook', book_id='unknown')
        with self.assertRaisesRegex(ValueError, 'ID changed'):
            upsert_page(notion, 'db', schema, fields, [page('ebook')])
        notion.pages.retrieve.assert_called_once_with(page_id='ebook')
        notion.pages.update.assert_not_called()

    def test_multiple_legacy_editions_block_ambiguous_title_matching(self):
        schema, fields, page = self.weread_match_fixture()
        notion = Mock()
        notion.databases.query.return_value = {'results': [page('edition1', book_id='unknown'),
                                                            page('edition2', book_id='unknown')]}
        with self.assertRaisesRegex(ValueError, 'Multiple unlinked'):
            upsert_page(notion, 'db', schema, fields, [])
        notion.pages.retrieve.assert_not_called()
        notion.pages.create.assert_not_called()

    def test_weread_rechecks_source_before_write_and_requires_source_schema(self):
        schema, fields, page = self.weread_match_fixture()
        for sources in [('Paperback',), ('Kindle',), (), ('WeRead', 'Kindle')]:
            with self.subTest(sources=sources):
                notion = Mock()
                notion.pages.retrieve.return_value = page('ebook', sources)
                with self.assertRaisesRegex(ValueError, 'Refusing WeRead update'):
                    upsert_page(notion, 'db', schema, fields, [page('ebook')])
                notion.pages.update.assert_not_called()
                notion.pages.create.assert_not_called()
        notion = Mock()
        with self.assertRaisesRegex(ValueError, 'Source property'):
            upsert_page(notion, 'db', {}, fields)
        notion.pages.create.assert_not_called()

    def test_source_categories_are_not_silently_dropped(self):
        self.assertEqual(translate_genres([{'title': '历史-中国古代'}, {'title': '历史-中国近现代'}]), ['History'])
        self.assertEqual(translate_genres([{'title': '个人成长-情绪心灵'}]), ['Psychology', 'Self-Help'])
        self.assertEqual(translate_genres([{'title': '哲学宗教-逻辑学'}]), ['Philosophy'])
        self.assertEqual(translate_genres([{'title': 'New official category'}, {'title': None}]), ['New official category'])

    def test_missing_metadata_is_filled_without_overwriting_existing_choices(self):
        schema = {'Author': {'type': 'rich_text'}, 'Genre': {'type': 'multi_select'}}
        fields = {'author': 'Source author', 'genre': ['History']}
        notion = Mock()
        notion.pages.retrieve.return_value = {'properties': {'Author': {'rich_text': []}, 'Genre': {'multi_select': []}}}
        self.assertEqual(build_update_props(notion, 'book', schema, fields), build_props(schema, fields))
        notion.pages.retrieve.assert_called_once_with(page_id='book')
        notion.pages.retrieve.return_value = {'properties': {'Author': {'rich_text': [{'plain_text': 'My author'}]},
            'Genre': {'multi_select': [{'name': 'My genre'}]}}}
        self.assertEqual(build_update_props(notion, 'book', schema, fields), {})
        notion.pages.retrieve.side_effect = RuntimeError('read failed')
        with self.assertRaisesRegex(RuntimeError, 'read failed'):
            build_update_props(notion, 'book', schema, fields)

    def setUp(self):
        # Personal .env aliases must not change test schemas.
        for name, value in [('PROP_STARTED_AT', 'Date Started'), ('PROP_YEAR_STARTED', 'Year Started')]:
            setting = patch('weread_notion_sync.' + name, value)
            setting.start()
            self.addCleanup(setting.stop)

    def test_reading_details_are_created_and_updated_without_touching_progress(self):
        schema = {'Current Chapter': {'type': 'rich_text'}, 'Total Words': {'type': 'number'},
                  'Reading Progress': {'type': 'number'}, 'Page Count': {'type': 'formula'}}
        fields = {'current_chapter': '第二章 方法', 'total_words': 120345}
        expected = {'Current Chapter': {'rich_text': [{'text': {'content': '第二章 方法'}}]},
                    'Total Words': {'number': 120345}}
        self.assertEqual(build_props(schema, fields), expected)
        self.assertEqual(build_update_props(Mock(), 'page', schema, fields), expected)
        self.assertEqual(build_update_props(Mock(), 'page', schema, {'total_words': None}), {})
        self.assertEqual(build_props(schema, {'total_words': 0}), {'Total Words': {'number': 0}})

    def test_reading_detail_schema_only_adds_missing_fields(self):
        notion = Mock()
        schema = {'Reading Progress': {'type': 'formula'}, 'Start Date Source': {'type': 'rich_text'}}
        with patch.object(sync, 'get_db_properties', return_value={'refreshed': True}):
            self.assertEqual(sync.ensure_sync_properties(notion, 'db', schema), {'refreshed': True})
        notion.databases.update.assert_called_once_with(database_id='db', properties={
            'Current Chapter': {'rich_text': {}}, 'Total Words': {'number': {}}, 'WeRead Book ID': {'rich_text': {}}})
        notion.databases.update.reset_mock()
        with self.assertRaisesRegex(ValueError, 'Total Words'):
            sync.ensure_sync_properties(notion, 'db', {'Total Words': {'type': 'formula'}})
        notion.databases.update.assert_not_called()

    def test_long_chapter_titles_respect_notion_text_limit(self):
        title = '字' * 2100
        props = build_props({'Current Chapter': {'type': 'rich_text'}}, {'current_chapter': title})
        items = props['Current Chapter']['rich_text']
        self.assertTrue(all(len(item['text']['content']) <= 2000 for item in items))
        self.assertEqual(''.join(item['text']['content'] for item in items), title)

    def test_start_date_and_year_are_updated_together(self):
        schema = {'Date Started': {'type': 'date'}, 'Year Started': {'type': 'select'}}
        for existing, expected in [(None, '2024-02-03'), ('2023-12-01', '2023-12-01'), ('2025-01-01', '2024-02-03')]:
            with self.subTest(existing=existing):
                notion = Mock()
                notion.pages.retrieve.return_value = {'properties': {'Date Started': {'date': {'start': existing} if existing else None}}}
                props = build_update_props(notion, 'p', schema, {'started_at': datetime(2024, 2, 3), 'year_started': 2024})
                self.assertEqual(props['Year Started']['select']['name'], expected[:4])
                if existing == expected:
                    self.assertNotIn('Date Started', props)
                else:
                    self.assertEqual(props['Date Started']['date']['start'], expected)

    def test_failed_date_read_does_not_overwrite_existing_date(self):
        notion = Mock()
        notion.pages.retrieve.side_effect = RuntimeError('read failed')
        with self.assertRaisesRegex(RuntimeError, 'read failed'):
            build_update_props(notion, 'p', {'Date Started': {'type': 'date'}}, {'started_at': datetime(2024, 2, 3)})

    def test_start_date_provenance_and_repeated_sync(self):
        official, estimate = '微信读书开始时间', '最早可核验阅读记录（替代）'
        schema = {'Date Started': {'type': 'date'}, 'Year Started': {'type': 'select'}, 'Start Date Source': {'type': 'rich_text'}}
        cases = [(estimate, estimate, '2024-02-03', False),
                 (estimate, official, '2025-01-01', True),
                 ('', official, '2025-01-01', True),
                 (official, official, '2025-01-01', True),
                 (official, estimate, '2024-02-03', False),
                 ('', estimate, '2024-02-03', False)]
        for old_source, incoming_source, expected, changed in cases:
            with self.subTest(old=old_source, incoming=incoming_source):
                notion = Mock()
                notion.pages.retrieve.return_value = {'properties': {'Date Started': {'date': {'start': '2024-02-03'}}, 'Start Date Source': {'rich_text': [{'plain_text': old_source}]}}}
                props = build_update_props(notion, 'p', schema, {'started_at': datetime(2025, 1, 1), 'start_date_source': incoming_source})
                self.assertEqual(props['Year Started']['select']['name'], expected[:4])
                self.assertEqual('Date Started' in props, changed)
                if changed:
                    self.assertEqual(props['Date Started']['date']['start'], expected)
                    self.assertEqual(props['Start Date Source']['rich_text'][0]['text']['content'], official)

    def test_official_confirmation_only_fills_the_source_once(self):
        schema = {'Date Started': {'type': 'date'}, 'Year Started': {'type': 'select'},
                  'Start Date Source': {'type': 'rich_text'}}
        fields = {'started_at': datetime(2025, 1, 1), 'start_date_source': '微信读书开始时间'}
        for old in ('', '最早可核验阅读记录（替代）', '微信读书开始时间', 'Personal annotation'):
            with self.subTest(source=old):
                page = {'properties': {'Date Started': {'date': {'start': '2025-01-01'}},
                        'Year Started': {'select': {'name': '2025'}},
                        'Start Date Source': {'rich_text': [{'plain_text': old}]}}}
                props = build_update_props(Mock(), 'p', schema, fields, existing_page=page)
                delta = changed_properties(page['properties'], props)
                if old in ('', '最早可核验阅读记录（替代）'):
                    self.assertEqual(list(delta), ['Start Date Source'])
                    self.assertEqual(delta['Start Date Source']['rich_text'][0]['text']['content'],
                                     '微信读书开始时间')
                else:
                    self.assertEqual(delta, {})
                expected = datetime(2025, 1, 1).date() if old == '微信读书开始时间' else None
                self.assertEqual(sync.verified_start_date([page]), expected)
                self.assertIsNone(sync.verified_start_date([page, page]))
                page['properties']['Date Started']['date'] = None
                self.assertIsNone(sync.verified_start_date([page]))

    def test_date_sync_leaves_custom_provenance_and_precise_dates_alone(self):
        schema = {'Date Started': {'type': 'date'}, 'Year Started': {'type': 'select'},
                  'Start Date Source': {'type': 'rich_text'}}
        for old, value in [
            ('Personal note', {'start': '2024-01-01'}),
            ('微信读书开始时间', {'start': '2024-01-01', 'end': '2024-01-02'}),
            ('微信读书开始时间', {'start': '2024-01-01T09:10:11+08:00'}),
        ]:
            with self.subTest(old=old, value=value):
                page = {'properties': {'Date Started': {'date': value},
                        'Start Date Source': {'rich_text': [{'plain_text': old}]}}}
                fields = {'started_at': datetime(2025, 1, 1), 'start_date_source': '微信读书开始时间'}
                self.assertIsNone(sync.verified_start_date([page]))
                self.assertEqual(build_update_props(Mock(), 'p', schema, fields, existing_page=page), {})

    def test_unverified_estimate_cannot_change_an_unlabelled_existing_day(self):
        schema = {'Date Started': {'type': 'date'}, 'Year Started': {'type': 'select'},
                  'Start Date Source': {'type': 'rich_text'}}
        page = {'properties': {'Date Started': {'date': {'start': '2025-01-01'}}}}
        fields = {'started_at': datetime(2024, 8, 2), 'start_date_source': '最早可核验阅读记录（替代）'}
        self.assertEqual(build_update_props(Mock(), 'p', schema, fields, existing_page=page),
                         {'Year Started': {'select': {'name': '2025'}}})

    def test_new_book_is_created_once_and_later_activity_keeps_start(self):
        schema = {'Title': {'type': 'title'}, 'Date Started': {'type': 'date'}, 'Year Started': {'type': 'select'}, 'Start Date Source': {'type': 'rich_text'}}
        notion = Mock()
        notion.pages.create.return_value = {'id': 'new-page'}
        notion.pages.retrieve.return_value = {'properties': {'Date Started': {'date': {'start': '2024-02-03'}}, 'Start Date Source': {'rich_text': [{'plain_text': '最早可核验阅读记录（替代）'}]}}}
        fields = {'title': 'New book', 'author': 'Author', 'started_at': datetime(2024, 2, 3), 'year_started': 2024, 'start_date_source': '最早可核验阅读记录（替代）'}
        with patch('weread_notion_sync.find_page_by_title_and_author', side_effect=[None, {'id': 'new-page'}]), redirect_stdout(io.StringIO()):
            self.assertEqual(upsert_page(notion, 'db', schema, fields), ('new-page', True))
            self.assertEqual(upsert_page(notion, 'db', schema, {**fields, 'started_at': datetime(2025, 1, 1), 'year_started': 2025}), ('new-page', False))
        notion.pages.create.assert_called_once()
        notion.pages.update.assert_called_once()
        updated = notion.pages.update.call_args.kwargs['properties']
        self.assertNotIn('Date Started', updated)
        self.assertEqual(updated['Year Started']['select']['name'], '2024')

    def test_failed_source_never_writes(self):
        api = Mock()
        api.get_shelf.side_effect = RuntimeError('expired')
        with patch.object(sync, 'create_weread_client', return_value=api), patch.object(sync, 'upsert_page') as upsert:
            with self.assertRaises(RuntimeError), redirect_stdout(io.StringIO()):
                sync.sync_books_from_api(Mock(), 'db', {}, '')
            upsert.assert_not_called()

    def test_empty_shelf_is_not_success(self):
        api = Mock()
        api.get_shelf.return_value = ({'books': []}, [], [])
        with patch.object(sync, 'create_weread_client', return_value=api):
            with self.assertRaises(RuntimeError), redirect_stdout(io.StringIO()):
                sync.sync_books_from_api(Mock(), 'db', {}, '')

    def test_per_book_failure_propagates(self):
        api = Mock()
        api.get_shelf.return_value = ({}, [{'bookId': '1', 'title': 'Book'}], [])
        api.get_single_book_data.side_effect = RuntimeError('Notion or WeRead failure')
        with patch.object(sync, 'create_weread_client', return_value=api):
            with self.assertRaisesRegex(RuntimeError, '1 failed'), redirect_stdout(io.StringIO()):
                sync.sync_books_from_api(Mock(), 'db', {}, '')

    def test_notion_write_failure_propagates(self):
        api = Mock()
        api.get_shelf.return_value = ({}, [{'bookId': '1', 'title': 'Book'}], [])
        api.get_single_book_data.return_value = {'title': 'Book', 'status': 'Read', 'bookmarks': [{'markText': 'note'}]}
        with patch.object(sync, 'create_weread_client', return_value=api), patch.object(sync, 'upsert_page', return_value=('page', False)), patch.object(sync, 'sync_blocks_to_page', side_effect=RuntimeError('write failed')):
            with self.assertRaisesRegex(RuntimeError, '1 failed'), redirect_stdout(io.StringIO()):
                sync.sync_books_from_api(Mock(), 'db', {}, '')

    def test_notion_pagination(self):
        notion = Mock()
        notion.blocks.children.list.side_effect = [
            {'results': [], 'has_more': True, 'next_cursor': 'next'},
            {'results': [], 'has_more': False},
        ]
        sync.get_existing_blocks(notion, 'page')
        self.assertEqual(notion.blocks.children.list.call_args.kwargs['start_cursor'], 'next')

    def test_existing_numeric_progress_property(self):
        with patch.dict(os.environ, {'PROP_PROGRESS': 'Reading Progress'}):
            for fmt, expected in [('number', 1), ('percent', .01)]:
                props = {'Reading Progress': {'type': 'number', 'number': {'format': fmt}}}
                self.assertEqual(build_props(props, {'percent': 1})['Reading Progress']['number'], expected)
                self.assertEqual(build_update_props(Mock(), 'p', props, {'percent': 1})['Reading Progress']['number'], expected)
            self.assertEqual(build_props({'Reading Progress': {'type': 'formula'}}, {'percent': 1}), {})

    def test_legacy_restores_word_based_pages_without_inventing_dates(self):
        api = WeReadAPI('')
        self.assertEqual(api._calc_total_pages({1: {'wordCount': 550000}}, {}), 1000)
        self.assertEqual(api._calc_total_pages({}, {'wordCount': 275000}), 500)
        self.assertIsNone(api._calc_total_pages({}, {}))
        self.assertEqual(api._extract_dates(None, {'updateTime': 1788798600}, 'Read'), (None, None, None))

    def test_original_progress_formula_inputs_create_and_update_including_zero(self):
        schema = {'Current Page': {'type': 'number'}, 'Total Page': {'type': 'number'}, 'Page Count': {'type': 'formula'}}
        for current in (0, 38, 100):
            with self.subTest(current=current):
                fields = {'current_page': current, 'total_page': 100}
                with patch('weread_notion_sync.PROP_CURRENT_PAGE', 'Current Page'), patch('weread_notion_sync.PROP_TOTAL_PAGE', 'Total Page'):
                    created = build_props(schema, fields)
                    updated = build_update_props(Mock(), 'book', schema, fields)
                expected = {'Current Page': {'number': current}, 'Total Page': {'number': 100}}
                self.assertEqual(created, expected)
                self.assertEqual(updated, expected)

    def test_legacy_http200_auth_failure(self):
        response = Mock(url='https://weread.qq.com/web/shelf/sync')
        response.json.return_value = {'errCode': -2012}
        with self.assertRaises(Exception):
            WeReadAPI._check_response(response)


class BookIdentityTests(unittest.TestCase):
    def fixture(self):
        def page(id, title):
            return {'id': id, 'last_edited_time': '2026-10-24T01:00:00Z',
                    'cover': {'external': {'url': 'https://cdn.weread.qq.com/cover/YueWen_123/image.jpg'}},
                    'properties': {'Title': {'type': 'title', 'title': [{'text': {'content': title}}]},
                                   'Source': {'type': 'multi_select', 'multi_select': [{'name': 'WeRead'}]}}}
        a, b = page('a', 'Current'), page('b', 'Old')
        notion = Mock()
        notion.pages.retrieve.side_effect = lambda page_id: {'a': a, 'b': b}[page_id]
        notion.blocks.children.list.return_value = {'results': [], 'has_more': False}
        return notion, a, b

    def test_explicit_id_is_used_without_cover_for_imported_book(self):
        self.assertEqual(weread_cover_book_id({'properties': {'WeRead Book ID': {'rich_text': [{'plain_text': 'CB_imported-1'}]}}}), 'CB_imported-1')
        with self.assertRaises(ValueError):
            weread_cover_book_id({'properties': {'WeRead Book ID': {'rich_text': [{'plain_text': 'bad id'}]}}})

    def test_rename_updates_same_page_and_persists_id(self):
        notion, a, _ = self.fixture()
        a['properties']['WeRead Book ID'] = {'type': 'rich_text', 'rich_text': [{'text': {'content': '123'}}]}
        schema = {'Title': {'type': 'title'}, 'Source': {'type': 'multi_select'}, 'WeRead Book ID': {'type': 'rich_text'}}
        fields = {'source': 'WeRead', 'book_id': '123', 'title': 'Renamed again'}
        self.assertEqual(upsert_page(notion, 'db', schema, fields, [a]), ('a', False))
        props = notion.pages.update.call_args.kwargs['properties']
        self.assertEqual(props['Title']['title'][0]['text']['content'], 'Renamed again')
        self.assertNotIn('WeRead Book ID', props)  # Existing identity is unchanged.
        notion.pages.create.assert_not_called()

    def test_unchanged_book_does_not_touch_notion_edit_time(self):
        notion, a, _ = self.fixture()
        a['properties']['WeRead Book ID'] = {'type': 'rich_text', 'rich_text': [{'type': 'text', 'plain_text': '123', 'text': {'content': '123', 'link': None}}]}
        schema = {'Title': {'type': 'title'}, 'Source': {'type': 'multi_select'}, 'WeRead Book ID': {'type': 'rich_text'}}
        fields = {'source': 'WeRead', 'book_id': '123', 'title': 'Current'}
        self.assertEqual(upsert_page(notion, 'db', schema, fields, [a]), ('a', False))
        notion.pages.update.assert_not_called()
        notion.pages.create.assert_not_called()

    def test_property_comparison_ignores_response_metadata_but_keeps_real_changes(self):
        current = {
            'Status': {'type': 'status', 'status': {'id': 'id', 'name': 'Read', 'color': 'green'}},
            'Date': {'type': 'date', 'date': {'start': '2026-10-24', 'end': None, 'time_zone': None}},
            'Words': {'type': 'number', 'number': 12000},
            'Title': {'type': 'title', 'title': [{'type': 'text', 'text': {'content': 'A', 'link': None}, 'plain_text': 'A', 'annotations': {'bold': True}}]},
        }
        proposed = {'Status': {'status': {'name': 'Read'}}, 'Date': {'date': {'start': '2026-10-24'}},
                    'Words': {'number': 13000}, 'Title': {'title': [{'text': {'content': 'A'}}]}}
        self.assertEqual(set(changed_properties(current, proposed)), {'Words', 'Title'})
        self.assertEqual(changed_properties({}, proposed), proposed)

    def test_empty_alias_can_be_trashed_but_primary_is_not(self):
        notion, a, b = self.fixture()
        self.assertTrue(archive_empty_weread_alias(notion, 'a', 'b', '123'))
        notion.pages.update.assert_called_once_with(page_id='b', archived=True)

    def test_alias_with_unique_notes_or_rating_is_retained(self):
        notion, a, b = self.fixture()
        notion.blocks.children.list.return_value = {'results': [{'id': 'child'}], 'has_more': False}
        self.assertFalse(archive_empty_weread_alias(notion, 'a', 'b', '123'))
        notion.blocks.children.list.return_value = {'results': [], 'has_more': False}
        b['properties']['Rating'] = {'type': 'select', 'select': {'name': 'five stars'}}
        self.assertFalse(archive_empty_weread_alias(notion, 'a', 'b', '123'))
        notion.pages.update.assert_not_called()

    def test_unique_relation_and_zero_personal_number_are_not_discarded(self):
        for kind, value, other in [('relation', [{'id': 'personal-a'}], [{'id': 'personal-b'}]), ('number', 0, None)]:
            notion, a, b = self.fixture()
            b['properties']['Personal'] = {'type': kind, kind: value}
            a['properties']['Personal'] = {'type': kind, kind: other}
            self.assertFalse(archive_empty_weread_alias(notion, 'a', 'b', '123'))
            notion.pages.update.assert_not_called()

    def test_wrong_source_and_changed_identity_cannot_be_trashed(self):
        for mutate in [lambda b: b['properties']['Source'].update(multi_select=[{'name': 'Paperback'}]),
                       lambda b: b['properties'].update({'WeRead Book ID': {'rich_text': [{'plain_text': '456'}]}})]:
            notion, a, b = self.fixture(); mutate(b)
            with self.assertRaises(ValueError): archive_empty_weread_alias(notion, 'a', 'b', '123')
            notion.pages.update.assert_not_called()

    def test_changed_page_during_cleanup_aborts_before_trash(self):
        notion, a, b = self.fixture()
        notion.pages.retrieve.side_effect = [a, b, a, {**b, 'last_edited_time': 'later'}]
        with self.assertRaisesRegex(ValueError, 'changed'):
            archive_empty_weread_alias(notion, 'a', 'b', '123')
        notion.pages.update.assert_not_called()

    def test_request_metadata_changes_are_not_page_edits(self):
        notion, a, b = self.fixture()
        notion.pages.retrieve.side_effect = [{**a, 'request_id': 'one'}, {**b, 'request_id': 'two'}, {**a, 'request_id': 'three'}, {**b, 'request_id': 'four'}]
        self.assertTrue(archive_empty_weread_alias(notion, 'a', 'b', '123'))
        notion.pages.update.assert_called_once_with(page_id='b', archived=True)

    def test_malformed_content_response_cannot_trash_page(self):
        notion, _, _ = self.fixture()
        notion.blocks.children.list.return_value = {'results': []}
        with self.assertRaises(ValueError): archive_empty_weread_alias(notion, 'a', 'b', '123')
        notion.pages.update.assert_not_called()


if __name__ == '__main__':
    unittest.main()
