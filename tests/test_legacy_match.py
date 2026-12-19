"""Regression tests for WeRead rows created before stable IDs were stored."""

import sys
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from weread_identity import author_key, public_cover_book_id
from weread_notion_sync import upsert_page


ASSET = "https://cdn.weread.qq.com/weread/cover/01/cpplatform_sample/t6_cpplatform_sample42.jpg"


def rich(value):
    return {"type": "rich_text", "rich_text": [{"type": "text", "text": {"content": value}}]}


class LegacyBookTests(unittest.TestCase):
    def setUp(self):
        self.schema = {"Title": {"type": "title"}, "Author": {"type": "rich_text"},
                       "Source": {"type": "multi_select"}, "Total Words": {"type": "number"},
                       "WeRead Book ID": {"type": "rich_text"}}
        self.fields = {"source": "WeRead", "book_id": "123", "title": "测试书",
                       "author": "[美]甲·乙", "total_words": 12000, "cover_image": ASSET}
        self.row = {"id": "original", "cover": {"external": {"url": ASSET + "?size=small"}},
                    "properties": {
                        "Title": {"title": [{"plain_text": "测试书"}]},
                        "Author": rich("甲·乙"), "Source": {"multi_select": [{"name": "WeRead"}]},
                        "Total Words": {"number": 12000}, "WeRead Book ID": {"rich_text": []},
                        "Review": rich("Personal review")}}
        self.notion = Mock()
        self.notion.databases.query.return_value = {"results": [self.row], "has_more": False}
        self.notion.pages.retrieve.return_value = self.row
        self.notion.pages.create.return_value = {"id": "separate"}

    def sync(self, matches=None):
        return upsert_page(self.notion, "db", self.schema, self.fields,
                           matching_pages=[] if matches is None else matches)

    def test_author_prefix_change_reuses_original_then_follows_id(self):
        self.assertEqual(self.sync(), ("original", False))
        filters = self.notion.databases.query.call_args.kwargs["filter"]["and"]
        self.assertEqual([f["property"] for f in filters], ["Title", "Source"])
        self.assertEqual(filters[1]["multi_select"], {"contains": "WeRead"})
        write = self.notion.pages.update.call_args.kwargs
        self.assertEqual(write["page_id"], "original")
        props = write["properties"]
        self.assertEqual(props["WeRead Book ID"]["rich_text"][0]["text"]["content"], "123")
        self.assertTrue({"Author", "Review"}.isdisjoint(props))
        self.row["properties"].update(props)
        self.fields.update(title="新书名", author="Different credit")
        self.assertEqual(self.sync([self.row]), ("original", False))
        self.notion.databases.query.assert_called_once()
        self.notion.pages.create.assert_not_called()
        self.notion.blocks.children.list.assert_not_called()

    def test_author_key_keeps_non_country_credits(self):
        for value in ("（美）甲·乙", "【美】 甲 ・ 乙 ", "［美国］甲•乙"):
            self.assertEqual(author_key(value), "甲·乙")
        for value in ("[编]甲·乙", "甲·乙 丙译", "甲乙"):
            self.assertNotEqual(author_key(value), "甲·乙")

    def test_old_cover_property_without_page_cover(self):
        self.row.pop("cover")
        for cover in ({"files": [{"external": {"url": ASSET}}]}, {"url": ASSET}, rich(ASSET)):
            with self.subTest(cover=cover):
                self.row["properties"]["Cover Image"] = cover
                self.assertEqual(self.sync(), ("original", False))
        self.notion.pages.create.assert_not_called()

    def test_weak_or_conflicting_metadata_cannot_modify_or_duplicate_a_book(self):
        for change in ({"cover_image": None}, {"total_words": None}, {"total_words": 0},
                       {"total_words": 12345}, {"cover_image": ASSET.replace("sample", "other")},
                       {"author": ""}, {"author": "甲·乙", "total_words": 12345}):
            with self.subTest(change=change):
                original = self.fields
                self.fields = {**original, **change}
                with self.assertRaisesRegex(ValueError, "conflicting|Insufficient"):
                    self.sync()
                self.fields = original
        self.notion.pages.update.assert_not_called()
        self.notion.pages.create.assert_not_called()

    def test_matching_lookalike_urls_are_not_evidence(self):
        for url in (ASSET.replace("qq.com", "qq.com.example.org"), ASSET.replace("https:", "http:"),
                    ASSET.replace("cdn.", "u@cdn."), "https://cdn.weread.qq.com/cover/default.jpg"):
            with self.subTest(url=url):
                self.row["cover"]["external"]["url"] = self.fields["cover_image"] = url
                with self.assertRaisesRegex(ValueError, "Insufficient"):
                    self.sync()
        self.notion.pages.create.assert_not_called()
        self.notion.pages.update.assert_not_called()

    def test_other_edition_or_author_is_not_claimed(self):
        for change in ({"Author": rich("另一位作者")}, {"WeRead Book ID": rich("456")},
                       {"Cover Image": {"url": "https://cdn.weread.qq.com/weread/cover/01/456/t6_456.jpg"}},
                       {"Cover Image": {"url": "https://res.weread.qq.com/wrepub/CB_upload_cover"}}):
            with self.subTest(change=list(change)):
                different = deepcopy(self.row)
                different["properties"].update(change)
                self.notion.databases.query.return_value["results"] = [different]
                self.assertEqual(self.sync(), ("separate", True))
        self.notion.pages.update.assert_not_called()

    def test_uploads_keep_distinct_ids_even_with_identical_metadata(self):
        self.fields.update(book_id="CB_second", author="甲·乙")
        for identity in ("", "CB_first"):
            self.row["properties"]["WeRead Book ID"] = rich(identity)
            self.assertEqual(self.sync(), ("separate", True))
        self.notion.pages.update.assert_not_called()

    def test_conflicting_identity_or_concurrent_edits_abort(self):
        for change in ({"Total Words": {"number": 13000}}, {"WeRead Book ID": rich("456")},
                       {"Cover Image": {"files": []}}, {"Author": rich("Another")}, None):
            with self.subTest(change=change):
                fresh = deepcopy(self.row)
                if change:
                    fresh["properties"].update(change)
                else:
                    fresh["cover"] = None
                self.notion.pages.retrieve.return_value = fresh
                with self.assertRaisesRegex(ValueError, "changed before write"):
                    self.sync()
        self.notion.pages.update.assert_not_called()
        self.notion.pages.create.assert_not_called()

    def test_multiple_matches_or_incomplete_lookup_never_write(self):
        other = dict(self.row, id="other")
        for response in ({"results": [self.row, other]}, {"results": [], "has_more": True}):
            self.notion.databases.query.return_value = response
            with self.assertRaises(ValueError):
                self.sync()
        self.notion.pages.create.assert_not_called()
        self.notion.pages.update.assert_not_called()

    def test_existing_id_wins_without_touching_unlinked_rows(self):
        pinned = deepcopy(self.row)
        pinned["id"] = "pinned"
        pinned["properties"]["WeRead Book ID"] = rich("123")
        self.row["properties"]["Total Words"] = {"number": 34000}
        self.notion.databases.query.return_value["results"].append(pinned)
        self.notion.pages.retrieve.return_value = pinned
        self.assertEqual(self.sync(), ("pinned", False))
        self.notion.pages.retrieve.assert_called_once_with(page_id="pinned")
        self.notion.blocks.children.list.assert_not_called()

    def test_numeric_cdn_cover_requires_both_ids_to_agree(self):
        url = "https://cdn.weread.qq.com/weread/cover/01/123/t6_123.jpg"
        self.assertEqual(public_cover_book_id(url), "123")
        for wrong in (ASSET, url.replace("t6_123", "t6_456"), url.replace("cdn.", "u@cdn.")):
            self.assertEqual(public_cover_book_id(wrong), "")

    def test_conflicting_incoming_cover_cannot_bind_an_exact_author_match(self):
        self.fields.update(author="甲·乙", cover_image="https://cdn.weread.qq.com/weread/cover/01/456/t6_456.jpg")
        with self.assertRaisesRegex(ValueError, "another book"):
            self.sync()
        self.notion.pages.update.assert_not_called()
        self.notion.pages.create.assert_not_called()
