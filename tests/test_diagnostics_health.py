#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.9.0 诊断/健康接线测试：scan_probe 的 health 块与 format_report 的【解析健康】节"""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import diagnostics, health  # noqa: E402

STATS = {
    "ts": 1796740000.0, "processes": 3, "keys_seen": 8, "urls_full": 8,
    "paired": 8, "json_items": 2, "native_total": 8, "titled_native": 6,
    "nick_seen": 12, "bundle_versions": ["v1.2.61"], "wx_version": "4.2.1.11",
    "elapsed": 0.5, "full": False,
}
ALERT = health.Alert(
    kind="pairing_broken", level="error",
    message="密钥和地址配对失败（视频号前端字段可能变了）",
    suggestion="先点刷新；仍失败请反馈诊断包",
    evidence={"keys_seen": 8, "paired": 0},
)


class HealthSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.old_samples = getattr(health.RECORDER, "_samples", None)
        health.RECORDER.reset()

    def tearDown(self):
        health.RECORDER.reset()

    def test_snapshot_contains_stats_baseline_and_alerts(self):
        with mock.patch("wechat_dl.scanner.last_scan_stats", create=True,
                        return_value=dict(STATS)), \
                mock.patch.object(health.RECORDER, "record", return_value=[ALERT]), \
                mock.patch.object(health.RECORDER, "baseline",
                                  return_value={"keys_median": 7.0, "samples": 3, "ts": 1.0}), \
                mock.patch.object(health.RECORDER, "last_healthy",
                                  return_value={"ts": 1796739000.0, "keys_seen": 7, "paired": 7}), \
                mock.patch.object(health.RECORDER, "summary_lines",
                                  return_value=["最近正常 22:10"]):
            block = diagnostics.health_snapshot()
        self.assertIn("stats", block)
        self.assertEqual(block["stats"]["keys_seen"], 8)
        self.assertEqual(block["baseline"]["keys_median"], 7.0)
        self.assertEqual(len(block["alerts"]), 1)
        self.assertEqual(block["alerts"][0]["kind"], "pairing_broken")
        self.assertTrue(block["summary"])

    def test_snapshot_never_raises(self):
        with mock.patch.object(health.RECORDER, "record", side_effect=RuntimeError("boom")):
            block = diagnostics.health_snapshot()
        self.assertIsInstance(block, dict)
        self.assertNotIn("error", block)   # record 失败只影响 alerts，不影响结构

    def test_snapshot_handles_missing_scanner_stats(self):
        with mock.patch("wechat_dl.scanner.last_scan_stats", create=True,
                        side_effect=RuntimeError("no scan")):
            block = diagnostics.health_snapshot()
        self.assertIsInstance(block, dict)
        self.assertIn("stats", block)


class ReportFormatTest(unittest.TestCase):
    def test_report_contains_health_section(self):
        payload = {
            "python": {"version": "3.12.14", "bits": 64, "executable": "python.exe"},
            "platform": {"system": "Windows"},
            "wechat": {"count": 1, "processes": [{"pid": 1, "name": "Weixin.exe"}]},
            "rules": {"path": "compat.json", "window_chars": 45000, "fields": {}},
            "now": "2026-12-08 22:30:00",
            "scan": {"ok": True, "elapsed": 0.5, "count": 3, "error": "",
                     "coverage": {"total": 3, "titled": 3, "missing": 0, "rate": 100.0,
                                  "by_source": {"json": 3},
                                  "index": {"feeds": 1, "media": 1}},
                     "health": {
                         "stats": STATS,
                         "baseline": {"keys_median": 7.0, "samples": 3, "ts": 1.0},
                         "last_healthy": {"ts": 1796739000.0, "keys_seen": 7, "paired": 7},
                         "alerts": [{"kind": "pairing_broken", "level": "error",
                                     "message": "密钥和地址配对失败", "suggestion": "先点刷新"}],
                         "summary": ["最近正常 22:10"],
                     }},
        }
        text = diagnostics.format_report(payload)
        self.assertIn("【解析健康】", text)
        self.assertIn("keys 8", text)
        self.assertIn("配对 8", text)
        self.assertIn("v1.2.61", text)
        self.assertIn("密钥和地址配对失败", text)
        self.assertIn("先点刷新", text)

    def test_report_without_health_keeps_old_behavior(self):
        payload = {"python": {"version": "3.12.14"}, "now": "2026-12-08 22:30:00",
                   "scan": {"ok": True, "elapsed": 0.5, "count": 0, "error": ""}}
        text = diagnostics.format_report(payload)
        self.assertNotIn("【解析健康】", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
