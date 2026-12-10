#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.8 MetaIndex（标题/作者索引）单元测试：双键索引、查询优先级、覆盖统计、持久化"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl.metaindex import MAX_ENTRIES, MetaIndex, SCHEMA_VERSION  # noqa: E402

M1 = "a" * 32
M2 = "b" * 32


class AddLookupTest(unittest.TestCase):
    def setUp(self):
        self.idx = MetaIndex()

    def test_add_and_lookup_by_feed_and_media(self):
        self.assertTrue(self.idx.add("1500000000000000001", [M1], "作者", "标题", "json"))
        self.assertEqual(self.idx.lookup("1500000000000000001"),
                         ("作者", "标题", "json"))
        self.assertEqual(self.idx.lookup(media_id=M1), ("作者", "标题", "json"))
        self.assertEqual(self.idx.lookup("no-such", "no-such"), ("", "", ""))

    def test_media_lookup_priority_over_feed(self):
        self.idx.add("f1", [M1], "作者A", "标题A", "json")
        # v2.8 对抗审查 A3 后：同优先级"后到者胜"（允许纠正先前的错/截断标题）
        self.idx.add("f1", [M1], "作者B", "标题B", "json")
        self.assertEqual(self.idx.lookup(media_id=M1)[1], "标题B")
        # 更高优先级（proto）可以覆盖
        self.idx.add("f1", [M1], "作者P", "标题P", "proto")
        self.assertEqual(self.idx.lookup(media_id=M1)[1], "标题P")
        # 低优先级（cache）不能覆盖高优先级
        self.idx.add("f1", [M1], "作者C", "标题C", "cache")
        self.assertEqual(self.idx.lookup(media_id=M1)[1], "标题P")

    def test_empty_title_does_not_overwrite_real_title(self):
        self.idx.add("f1", [], "作者", "真标题", "json")
        self.idx.add("f1", [], "作者", "", "feed")
        self.assertEqual(self.idx.lookup("f1")[1], "真标题")

    def test_author_only_is_kept(self):
        self.assertTrue(self.idx.add("f1", [], "只有作者", "", "json"))
        author, title, _ = self.idx.lookup("f1")
        self.assertEqual(author, "只有作者")
        self.assertEqual(title, "")

    def test_nothing_to_add_returns_false(self):
        self.assertFalse(self.idx.add("", [], "", ""))
        self.assertFalse(self.idx.add("", [], "作者", "标题"))  # 没有键

    def test_duplicate_add_is_not_new(self):
        self.idx.add("f1", [M1], "作者", "标题", "json")
        self.assertFalse(self.idx.add("f1", [M1], "作者", "标题", "json"))
        self.assertEqual(len(self.idx), 1)

    def test_manager_alias_dicts_share_storage(self):
        self.idx.add("f1", [M1], "作者", "标题", "json")
        self.assertEqual(self.idx.by_feed["f1"], ("作者", "标题"))
        self.assertEqual(self.idx.by_media[M1], ("作者", "标题"))


class CoverageTest(unittest.TestCase):
    def test_coverage_counts(self):
        idx = MetaIndex()
        idx.add("f1", [M1], "作者1", "标题1", "json")
        idx.add("f2", [], "作者2", "", "feed")
        idx.add("f3", [M2], "", "标题3", "media")
        cov = idx.coverage()
        self.assertEqual(cov["feeds"], 3)
        self.assertEqual(cov["media"], 2)
        self.assertEqual(cov["titled_feeds"], 2)
        self.assertEqual(cov["titled_media"], 2)
        # sources 按索引条目计数：f1 同时登记 feed+media（json），f2 只 feed（feed），
        # f3 只 media（media）→ json=2 / feed=1 / media=2
        self.assertEqual(cov["sources"].get("json"), 2)
        self.assertEqual(cov["sources"].get("feed"), 1)
        self.assertEqual(cov["sources"].get("media"), 2)


class PersistenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="metaidx_"))
        self.path = self.tmp / "meta_cache.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_save_and_load_roundtrip(self):
        idx = MetaIndex()
        idx.bind_cache(self.path)
        idx.add("f1", [M1], "作者", "标题", "json")
        self.assertTrue(idx.save(force=True))
        self.assertTrue(self.path.exists())
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw["version"], SCHEMA_VERSION)

        idx2 = MetaIndex()
        idx2.bind_cache(self.path)
        self.assertEqual(idx2.load(), 2)
        self.assertEqual(idx2.lookup("f1"), ("作者", "标题", "json"))
        self.assertEqual(idx2.lookup(media_id=M1)[1], "标题")

    def test_load_missing_or_broken_returns_zero(self):
        idx = MetaIndex()
        idx.bind_cache(self.tmp / "nope.json")
        self.assertEqual(idx.load(), 0)
        self.path.write_text("{broken", encoding="utf-8")
        idx2 = MetaIndex()
        idx2.bind_cache(self.path)
        self.assertEqual(idx2.load(), 0)

    def test_version_mismatch_is_ignored(self):
        self.path.write_text(json.dumps({"version": 999, "feeds": {"f1": ["a", "t", 0, "x"]}}),
                             encoding="utf-8")
        idx = MetaIndex()
        idx.bind_cache(self.path)
        self.assertEqual(idx.load(), 0)

    def test_expired_entries_are_dropped(self):
        self.path.write_text(json.dumps({
            "version": SCHEMA_VERSION, "updated": 0,
            "feeds": {"old": ["a", "旧标题", 1.0, "json"]},
            "media": {},
        }), encoding="utf-8")
        idx = MetaIndex(ttl=3600)
        idx.bind_cache(self.path)
        self.assertEqual(idx.load(), 0)
        self.assertEqual(idx.lookup("old"), ("", "", ""))

    def test_save_without_cache_path_is_noop(self):
        idx = MetaIndex()
        idx.add("f1", [], "作者", "标题", "json")
        self.assertFalse(idx.save(force=True))

    def test_max_entries_prune(self):
        idx = MetaIndex(max_entries=5)
        for i in range(30):
            idx.add(f"f{i}", [f"{i:032d}"], "作者", f"标题{i}", "json")
        self.assertLessEqual(len(idx.by_media), 5 * 2)
        # 最新的一定还在
        self.assertEqual(idx.lookup("f29")[1], "标题29")


class ConfigureCacheTest(unittest.TestCase):
    """v2.8 对抗审查 D4：configure_meta_cache 零覆盖 → 补上"""

    def setUp(self):
        from wechat_dl import scanner
        self.scanner = scanner
        self.old_path = scanner._META_INDEX.cache_path
        self.tmp = Path(tempfile.mkdtemp(prefix="metacfg_"))

    def tearDown(self):
        import shutil
        self.scanner._META_INDEX.bind_cache(self.old_path)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_configure_binds_and_loads(self):
        import time as _time
        from wechat_dl.metaindex import SCHEMA_VERSION
        cache = self.tmp / "meta_cache.json"
        cache.write_text(json.dumps({
            "version": SCHEMA_VERSION, "updated": _time.time(),
            "feeds": {"f-configured": ["作者", "标题", _time.time(), "json"]},
            "media": {},
        }), encoding="utf-8")
        self.scanner.configure_meta_cache(self.tmp)
        self.assertEqual(self.scanner._META_INDEX.cache_path, cache)
        self.assertIn("f-configured", self.scanner._META_INDEX.by_feed)

    def test_configure_with_missing_dir_does_not_raise(self):
        self.scanner.configure_meta_cache(self.tmp / "not-exists")


if __name__ == "__main__":
    unittest.main(verbosity=2)
