#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.9.0 M0 测试：数据形状驱动的健康判定（wechat_dl/health.py）。

覆盖点（全部离线，不依赖微信、不联网；落盘只写临时目录）：
  * evaluate：健康形状不报警、版本变化不报警（显式用例）、样本不足不报警、
    无基线 / 基线不新鲜不报警；
  * 四条规则 no_data / pairing_broken / pairing_degraded / title_broken 各自触发；
  * baseline 中位数与窗口、last_healthy、summary_lines、reset；
  * record：30 秒落盘节流、保留最近 200 条、10 分钟同类告警去重、
    坏 JSON / 超大文件丢弃重建、原子写（os.replace 失败不抛）、
    health.json 不落标题/URL/token、并发调用不炸、非法入参不抛。
"""
from __future__ import annotations

import json
import logging
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import health
from wechat_dl.health import Alert, HealthRecorder, ScanStats

#: 固定的"过去时间"基准，避免测试依赖真实时钟
T0 = 1_700_000_000.0
SAMPLE_FIELDS = set(ScanStats.__dataclass_fields__)


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def _stats(**overrides) -> ScanStats:
    """一条"健康"的扫描形状；按需用 overrides 改坏某一层。"""
    data = dict(
        ts=T0,
        processes=2,
        keys_seen=20,
        urls_full=18,
        paired=18,
        json_items=8,
        native_total=6,
        titled_native=5,
        nick_seen=8,
        bundle_versions=["v1.2.61"],
        wx_version="3.9.10.19",
        elapsed=1.2,
        full=True,
    )
    data.update(overrides)
    return ScanStats(**data)


def _samples(count: int = 3, ts_start: float = T0 - 300.0,
             step: float = 30.0, **overrides) -> list[ScanStats]:
    return [_stats(ts=ts_start + index * step, **overrides)
            for index in range(count)]


def _write_health_file(path: Path, samples, last_alert: dict | None = None) -> None:
    """直接构造一份 health.json（用于测试"读盘恢复"分支）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": health.HEALTH_VERSION,
        "samples": [item.to_dict() if isinstance(item, ScanStats) else dict(item)
                    for item in samples],
        "last_alert": dict(last_alert or {}),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _read_health_file(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# evaluate：纯函数判定
# ---------------------------------------------------------------------------
class EvaluateTests(unittest.TestCase):
    def test_healthy_shape_no_alert(self):
        self.assertEqual(health.evaluate(_stats(), _samples(5), now=T0), [])

    def test_version_change_is_only_a_label(self):
        # 版本号变化绝不单独报警：形状完全健康时返回 []
        old = _samples(5, wx_version="3.9.9.9", bundle_versions=["v1.2.51"])
        new = _stats(ts=T0, wx_version="4.2.1.11", bundle_versions=["v9.9.9"])
        alerts = health.evaluate(new, old, now=T0)
        self.assertEqual(alerts, [])

    def test_version_change_does_not_suppress_real_alerts(self):
        # 反过来：版本变了也不能掩盖"形状坏了"的真实告警
        old = _samples(5, wx_version="3.9.9.9", bundle_versions=["v1.2.51"])
        broken = _stats(ts=T0, wx_version="4.2.1.11", bundle_versions=["v1.3.0"],
                        keys_seen=12, paired=0, urls_full=0, json_items=0,
                        native_total=0, titled_native=0, nick_seen=0)
        kinds = [alert.kind for alert in health.evaluate(broken, old, now=T0)]
        self.assertEqual(kinds, ["pairing_broken"])

    def test_insufficient_samples_only_recorded(self):
        # keys_seen<5 且各规则自己的样本门槛也不满足：只记录不报警
        stats = _stats(ts=T0, keys_seen=3, paired=0, urls_full=0,
                       json_items=0, native_total=2, titled_native=0,
                       nick_seen=5)
        self.assertEqual(health.evaluate(stats, _samples(5), now=T0), [])

    def test_no_alert_without_any_baseline(self):
        stats = _stats(ts=T0, processes=2, keys_seen=0, paired=0,
                       urls_full=0, json_items=0, native_total=0,
                       titled_native=0, nick_seen=0)
        self.assertEqual(health.evaluate(stats, [], now=T0), [])
        self.assertEqual(health.evaluate(stats, None, now=T0), [])

    def test_no_alert_when_baseline_stale(self):
        # 基线样本超过 30 分钟：不判断（哪怕这次形状很可疑）
        stale = _samples(5, ts_start=T0 - health.BASELINE_FRESH_SEC - 600.0)
        stats = _stats(ts=T0, keys_seen=12, paired=0, urls_full=0,
                       json_items=0, native_total=0, titled_native=0,
                       nick_seen=0)
        self.assertEqual(health.evaluate(stats, stale, now=T0), [])

    def test_no_data_alert(self):
        stats = _stats(ts=T0, processes=2, keys_seen=0, paired=0,
                       urls_full=0, json_items=0, native_total=0,
                       titled_native=0, nick_seen=0)
        alerts = health.evaluate(stats, _samples(3), now=T0)
        self.assertEqual([alert.kind for alert in alerts], ["no_data"])
        alert = alerts[0]
        self.assertIsInstance(alert, Alert)
        self.assertEqual(alert.level, "error")
        self.assertIn("读不到视频号数据", alert.message)
        self.assertIn("重启", alert.suggestion)
        self.assertEqual(alert.evidence.get("processes"), 2)

    def test_no_data_not_alert_when_wechat_closed(self):
        # 微信没开（processes==0）不能怪解析规则
        stats = _stats(ts=T0, processes=0, keys_seen=0, paired=0,
                       urls_full=0, json_items=0, native_total=0,
                       titled_native=0, nick_seen=0)
        self.assertEqual(health.evaluate(stats, _samples(3), now=T0), [])

    def test_pairing_broken_alert(self):
        stats = _stats(ts=T0, keys_seen=12, paired=0, urls_full=0,
                       json_items=0, native_total=0, titled_native=0,
                       nick_seen=0)
        alerts = health.evaluate(stats, _samples(5), now=T0)
        self.assertEqual([alert.kind for alert in alerts], ["pairing_broken"])
        alert = alerts[0]
        self.assertEqual(alert.level, "error")
        self.assertIn("配对失败", alert.message)
        self.assertTrue(alert.suggestion)
        self.assertEqual(alert.evidence.get("keys_seen"), 12)

    def test_pairing_degraded_alert(self):
        # 基线配对率约 0.9；本次 12 个密钥只配上 2 个（远低于一半）
        stats = _stats(ts=T0, keys_seen=12, paired=2, urls_full=2,
                       json_items=0, native_total=0, titled_native=0,
                       nick_seen=0)
        alerts = health.evaluate(stats, _samples(5), now=T0)
        self.assertEqual([alert.kind for alert in alerts], ["pairing_degraded"])
        alert = alerts[0]
        self.assertEqual(alert.level, "warn")
        self.assertIn("配对率", alert.message)
        self.assertIn("baseline_rate", alert.evidence)

    def test_pairing_ok_no_alert(self):
        # 配对率 0.5，刚好不低于基线 0.9 的一半 → 不报警
        stats = _stats(ts=T0, keys_seen=20, paired=10, urls_full=10,
                       json_items=0, native_total=0, titled_native=0,
                       nick_seen=0)
        self.assertEqual(health.evaluate(stats, _samples(5), now=T0), [])

    def test_title_broken_alert(self):
        stats = _stats(ts=T0, native_total=5, titled_native=0, nick_seen=4,
                       keys_seen=20, paired=18, urls_full=18)
        alerts = health.evaluate(stats, _samples(5), now=T0)
        self.assertEqual([alert.kind for alert in alerts], ["title_broken"])
        alert = alerts[0]
        self.assertEqual(alert.level, "warn")
        self.assertIn("标题", alert.message)
        self.assertIn("重新补全标题", alert.suggestion)

    def test_title_ok_no_alert(self):
        # 有标题 → 正常
        stats = _stats(ts=T0, native_total=5, titled_native=2, nick_seen=4)
        self.assertEqual(health.evaluate(stats, _samples(5), now=T0), [])
        # 内存里看不到 nickname → 不能断言标题关联坏了
        no_nick = _stats(ts=T0, native_total=5, titled_native=0, nick_seen=0)
        self.assertEqual(health.evaluate(no_nick, _samples(5), now=T0), [])
        # 原生条目太少 → 样本不足，只记录
        few_items = _stats(ts=T0, native_total=2, titled_native=0, nick_seen=5)
        self.assertEqual(health.evaluate(few_items, _samples(5), now=T0), [])

    def test_evaluate_is_pure_and_never_raises(self):
        # 不改入参、非法入参降级为 []
        samples = _samples(3)
        before = [item.to_dict() for item in samples]
        health.evaluate(_stats(), samples, now=T0)
        self.assertEqual([item.to_dict() for item in samples], before)
        self.assertEqual(health.evaluate(None, samples, now=T0), [])
        self.assertEqual(health.evaluate("bad", samples, now=T0), [])
        self.assertEqual(health.evaluate(_stats(), "bad-samples", now=T0), [])


# ---------------------------------------------------------------------------
# record：节流 / 落盘 / 去重 / 容错
# ---------------------------------------------------------------------------
class RecordTests(unittest.TestCase):
    def setUp(self):
        # 本类会故意触发"写盘失败/坏 JSON"分支，健康模块按设计会记 warning，
        # 这里临时静音日志，保持测试输出干净（结束后恢复）。
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "data" / "health.json"
        self.recorder = HealthRecorder(self.path)

    def _payload(self) -> dict:
        return _read_health_file(self.path)

    def test_record_persists_health_json(self):
        alerts = self.recorder.record(_stats(ts=T0))
        self.assertEqual(alerts, [])
        self.assertTrue(self.path.is_file())
        payload = self._payload()
        self.assertEqual(payload["version"], health.HEALTH_VERSION)
        self.assertEqual(len(payload["samples"]), 1)
        self.assertEqual(payload["samples"][0]["keys_seen"], 20)
        self.assertEqual(payload["last_alert"], {})

    def test_version_change_record_does_not_alert(self):
        self.recorder.record(_stats(ts=T0 - 60.0))
        alerts = self.recorder.record(
            _stats(ts=T0, wx_version="4.2.1.11", bundle_versions=["v9.9.9"]))
        self.assertEqual(alerts, [])
        # 版本只作为标签照常落盘
        latest = self._payload()["samples"][-1]
        self.assertEqual(latest["wx_version"], "4.2.1.11")
        self.assertEqual(latest["bundle_versions"], ["v9.9.9"])

    def test_record_throttles_disk_writes_to_30s(self):
        self.recorder.record(_stats(ts=T0))
        self.assertEqual(len(self._payload()["samples"]), 1)
        # 距上次落盘 <30 秒：只评估、不落盘
        self.recorder.record(_stats(ts=T0 + 10.0))
        self.assertEqual(len(self._payload()["samples"]), 1)
        self.assertEqual(self.recorder.baseline()["samples"], 1)
        # 满 30 秒：正常落盘
        self.recorder.record(_stats(ts=T0 + 31.0))
        self.assertEqual(len(self._payload()["samples"]), 2)

    def test_keep_last_200_samples(self):
        raw = [_stats(ts=T0 + index * 30.0).to_dict() for index in range(250)]
        _write_health_file(self.path, raw)
        recorder = HealthRecorder(self.path)
        self.assertEqual(recorder.baseline()["samples"], health.BASELINE_SIZE)

        recorder.record(_stats(ts=T0 + 250 * 30.0))
        payload = _read_health_file(self.path)
        self.assertEqual(len(payload["samples"]), health.KEEP_SAMPLES)
        self.assertEqual(payload["samples"][-1]["ts"], T0 + 250 * 30.0)
        # 保留的是最近 200 条（旧的被裁掉）
        self.assertEqual(payload["samples"][0]["ts"], T0 + 51 * 30.0)

    def test_alert_dedup_10_minutes(self):
        _write_health_file(self.path, _samples(2, ts_start=T0 - 90.0, step=30.0))
        recorder = HealthRecorder(self.path)
        bad = dict(processes=2, keys_seen=0, paired=0, urls_full=0,
                   json_items=0, native_total=0, titled_native=0, nick_seen=0)

        first = recorder.record(_stats(ts=T0, **bad))
        self.assertEqual([alert.kind for alert in first], ["no_data"])
        # 10 分钟内同一类告警不重复返回
        second = recorder.record(_stats(ts=T0 + 120.0, **bad))
        self.assertEqual(second, [])
        # 超过 10 分钟窗口后重新提示
        third = recorder.record(_stats(ts=T0 + 601.0, **bad))
        self.assertEqual([alert.kind for alert in third], ["no_data"])
        self.assertEqual(self._payload()["last_alert"].get("no_data"), T0 + 601.0)

    def test_bad_json_is_rebuilt(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{this is not json", encoding="utf-8")
        recorder = HealthRecorder(self.path)   # 不抛异常
        self.assertEqual(recorder.baseline()["samples"], 0)
        recorder.record(_stats(ts=T0))
        payload = _read_health_file(self.path)
        self.assertEqual(payload["version"], health.HEALTH_VERSION)
        self.assertEqual(len(payload["samples"]), 1)

    def test_oversized_file_is_rebuilt(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(b"x" * (health.MAX_FILE_BYTES + 1024))
        recorder = HealthRecorder(self.path)   # 不抛异常、内容丢弃
        self.assertEqual(recorder.baseline()["samples"], 0)
        recorder.record(_stats(ts=T0))
        self.assertLess(self.path.stat().st_size, health.MAX_FILE_BYTES)
        self.assertEqual(len(_read_health_file(self.path)["samples"]), 1)

    def test_atomic_write_no_tmp_left_and_replace_failure_is_ignored(self):
        self.recorder.record(_stats(ts=T0))
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])
        # os.replace 失败（如杀软占用）也不能抛，旧文件继续可用
        with mock.patch.object(health.os, "replace", side_effect=OSError("locked")):
            alerts = self.recorder.record(_stats(ts=T0 + 31.0))
        self.assertEqual(alerts, [])
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])
        self.assertEqual(len(self._payload()["samples"]), 1)

    def test_health_json_keeps_no_titles_urls_or_tokens(self):
        # 即使调用方塞了敏感字段，也不允许出现在 health.json 里
        raw = _stats(ts=T0).to_dict()
        raw.update({
            "title": "秘密标题不该落盘",
            "url": "https://finder.video.qq.com/secret?token=SECRET",
            "token": "SECRET",
        })
        self.recorder.record(raw)
        text = self.path.read_text(encoding="utf-8")
        self.assertNotIn("秘密标题", text)
        self.assertNotIn("SECRET", text)
        self.assertNotIn("https://", text)
        payload = json.loads(text)
        for sample in payload["samples"]:
            self.assertEqual(set(sample), SAMPLE_FIELDS)
        for banned_key in ("title", "url", "token", "decode_key", "author"):
            self.assertNotIn('"%s"' % banned_key, text)

    def test_last_healthy(self):
        _write_health_file(self.path, [
            _stats(ts=T0 - 120.0).to_dict(),
            _stats(ts=T0 - 60.0, keys_seen=12, paired=10).to_dict(),
            _stats(ts=T0, keys_seen=2, paired=0).to_dict(),   # 无效样本
        ])
        recorder = HealthRecorder(self.path)
        latest = recorder.last_healthy()
        self.assertIsNotNone(latest)
        self.assertEqual(latest["keys_seen"], 12)
        self.assertRegex(latest["time"],
                         r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertIsNone(HealthRecorder(self.path.with_name("none.json"))
                          .last_healthy())

    def test_baseline_median_and_window(self):
        _write_health_file(self.path, [
            _stats(ts=T0 - 300.0, keys_seen=10, paired=10).to_dict(),
            _stats(ts=T0 - 240.0, keys_seen=20, paired=20).to_dict(),
            _stats(ts=T0 - 180.0, keys_seen=30, paired=30).to_dict(),
            _stats(ts=T0 - 120.0, keys_seen=100, paired=100).to_dict(),
            _stats(ts=T0 - 60.0, keys_seen=3, paired=0).to_dict(),  # 不足阈值
        ])
        recorder = HealthRecorder(self.path)
        baseline = recorder.baseline()
        self.assertEqual(baseline["samples"], 4)
        self.assertEqual(baseline["keys_median"], 25.0)
        self.assertEqual(baseline["pairing_rate"], 1.0)
        self.assertEqual(baseline["ts"], T0 - 120.0)
        # 空记录器的基线为全 0
        empty = HealthRecorder(self.path.with_name("empty.json")).baseline()
        self.assertEqual(empty, {"keys_median": 0.0, "pairing_rate": 0.0,
                                 "ts": 0.0, "samples": 0})

    def test_summary_lines(self):
        now = time.time()
        _write_health_file(self.path, _samples(3, ts_start=now - 90.0))
        recorder = HealthRecorder(self.path)
        lines = recorder.summary_lines()
        self.assertGreaterEqual(len(lines), 2)
        self.assertLessEqual(len(lines), 4)
        text = "\n".join(lines)
        self.assertIn("最近正常", text)
        self.assertRegex(text, r"最近正常 \d{2}:\d{2}")
        self.assertIn("告警：无", text)
        self.assertIn("版本标签", text)
        self.assertIn("3.9.10.19", text)
        self.assertIn("v1.2.61", text)

    def test_summary_lines_marks_stale_samples(self):
        old_ts = time.time() - health.BASELINE_FRESH_SEC - 600.0
        _write_health_file(self.path, _samples(3, ts_start=old_ts))
        recorder = HealthRecorder(self.path)
        lines = recorder.summary_lines()
        self.assertLessEqual(len(lines), 4)
        text = "\n".join(lines)
        self.assertIn("没有新样本", text)
        self.assertIn("告警：无", text)

    def test_summary_lines_without_samples(self):
        lines = self.recorder.summary_lines()
        self.assertGreaterEqual(len(lines), 2)
        self.assertLessEqual(len(lines), 4)
        text = "\n".join(lines)
        self.assertIn("最近正常：暂无", text)
        self.assertIn("告警：无", text)

    def test_summary_lines_shows_current_alert(self):
        now = time.time()
        bad = dict(processes=2, keys_seen=0, paired=0, urls_full=0,
                   json_items=0, native_total=0, titled_native=0, nick_seen=0)
        _write_health_file(self.path, [
            _stats(ts=now - 90.0).to_dict(),
            _stats(ts=now - 60.0).to_dict(),
            _stats(ts=now - 30.0, **bad).to_dict(),
        ])
        lines = HealthRecorder(self.path).summary_lines()
        self.assertLessEqual(len(lines), 4)
        text = "\n".join(lines)
        self.assertIn("告警：no_data", text)
        # 既然已经报警，就不能再写"只记录不报警"自相矛盾
        self.assertNotIn("只记录不报警", text)
        self.assertIn("最近正常", text)

    def test_reset_clears_memory_and_dedup_but_keeps_file(self):
        bad = dict(processes=2, keys_seen=0, paired=0, urls_full=0,
                   json_items=0, native_total=0, titled_native=0, nick_seen=0)
        self.recorder.record(_stats(ts=T0 - 60.0))
        first = self.recorder.record(_stats(ts=T0, **bad))
        self.assertEqual([alert.kind for alert in first], ["no_data"])
        self.assertTrue(self.path.is_file())

        self.recorder.reset()
        self.assertEqual(self.recorder.baseline()["samples"], 0)
        self.assertIsNone(self.recorder.last_healthy())
        self.assertTrue(self.path.is_file())   # 文件保留，可作重启后的基线

        # 去重状态已清空：重新立基线后再触发同类告警仍能返回
        self.recorder.record(_stats(ts=T0 + 31.0))
        again = self.recorder.record(_stats(ts=T0 + 62.0, **bad))
        self.assertEqual([alert.kind for alert in again], ["no_data"])

    def test_concurrent_record_never_raises(self):
        errors: list[BaseException] = []

        def worker(index: int) -> None:
            try:
                for step in range(10):
                    ts = T0 + (index * 10 + step) * 31.0
                    self.recorder.record(_stats(ts=ts, keys_seen=10 + step))
            except BaseException as exc:  # noqa: BLE001 —— 测试要记录所有异常
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(index,))
                   for index in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        payload = self._payload()
        self.assertGreater(len(payload["samples"]), 0)
        self.assertLessEqual(len(payload["samples"]), health.KEEP_SAMPLES)

    def test_bind_and_load(self):
        _write_health_file(self.path, _samples(3))
        recorder = HealthRecorder()          # 未绑定路径：不读盘也不落盘
        recorder.bind(self.path)             # bind 自动加载
        self.assertEqual(recorder.baseline()["samples"], 3)
        _write_health_file(self.path, _samples(6))
        recorder.load()                      # 显式重读（外部改写文件后刷新）
        self.assertEqual(recorder.baseline()["samples"], 6)
        recorder.bind(None)                  # 解绑后仍可安全 record
        self.assertEqual(recorder.record(_stats(ts=T0)), [])

    def test_record_garbage_inputs_never_raise(self):
        self.assertEqual(self.recorder.record(None), [])
        self.assertEqual(self.recorder.record("garbage"), [])
        self.assertEqual(self.recorder.record({"keys_seen": "not-a-number"}), [])
        self.assertEqual(self.recorder.record(ScanStats(ts=0, keys_seen=7)), [])
        # 落盘路径是个目录（写不进去）也不能抛
        broken = HealthRecorder(Path(self._tmp.name))
        broken.record(_stats(ts=T0))


if __name__ == "__main__":
    unittest.main()
