#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.9.1 规则热更新测试：校验 / 拉取 / 安装 / 优先级 / 每日节流 / 回退"""
import http.server
import json
import shutil
import socketserver
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import compat, paths, rules_update  # noqa: E402

GOOD = {
    "window_chars": 50000,
    "fields": dict(compat.DEFAULT_RULES["fields"]),
    "hosts_replace": {"wxapp.tc.qq.com": "finder.video.qq.com"},
    "rules_version": 3,
}


def _good_bytes(**overrides) -> bytes:
    rules = json.loads(json.dumps(GOOD))
    rules.update(overrides)
    return json.dumps(rules, ensure_ascii=False).encode("utf-8")


class _Server:
    """本地 HTTP 服务（127.0.0.1 允许 http）"""

    def __init__(self, body: bytes, status: int = 200):
        self.body = body
        self.status_code = status
        body_ref = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):  # noqa: N802
                self.send_response(body_ref.status_code)
                self.send_header("Content-Length", str(len(body_ref.body)))
                self.end_headers()
                self.wfile.write(body_ref.body)

            def log_message(self, *_a):
                pass

        self.httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d/compat.json" % self.httpd.server_address[1]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class ValidateTest(unittest.TestCase):
    def test_valid_dict_normalized(self):
        rules = rules_update.validate_rules(_good_bytes())
        self.assertEqual(rules["window_chars"], 50000)
        self.assertEqual(rules["rules_version"], 3)
        self.assertEqual(set(rules["fields"]), set(compat.FIELD_NAMES))

    def test_accepts_str_and_bytes(self):
        text = _good_bytes().decode("utf-8")
        self.assertEqual(rules_update.validate_rules(text)["rules_version"], 3)
        self.assertEqual(rules_update.validate_rules(_good_bytes())["rules_version"], 3)

    def test_missing_field_rejected(self):
        bad = json.loads(_good_bytes())
        bad["fields"].pop("decode_key")
        with self.assertRaises(rules_update.RuleUpdateError):
            rules_update.validate_rules(bad)

    def test_bad_regex_rejected(self):
        with self.assertRaises(rules_update.RuleUpdateError):
            rules_update.validate_rules(_good_bytes(fields={
                **compat.DEFAULT_RULES["fields"], "url": "(unclosed"}))

    def test_pattern_too_long_rejected(self):
        fields = dict(compat.DEFAULT_RULES["fields"])
        fields["title"] = "a" * (rules_update.MAX_PATTERN_LEN + 1)
        with self.assertRaises(rules_update.RuleUpdateError):
            rules_update.validate_rules(_good_bytes(fields=fields))

    def test_window_out_of_range_rejected(self):
        for value in (0, -1, rules_update.MAX_WINDOW + 1):
            with self.assertRaises(rules_update.RuleUpdateError):
                rules_update.validate_rules(_good_bytes(window_chars=value))

    def test_bad_hosts_rejected(self):
        with self.assertRaises(rules_update.RuleUpdateError):
            rules_update.validate_rules(_good_bytes(hosts_replace={"a": 1}))
        too_many = {"h%d" % i: "x" for i in range(rules_update.MAX_HOSTS + 1)}
        with self.assertRaises(rules_update.RuleUpdateError):
            rules_update.validate_rules(_good_bytes(hosts_replace=too_many))

    def test_negative_version_rejected(self):
        with self.assertRaises(rules_update.RuleUpdateError):
            rules_update.validate_rules(_good_bytes(rules_version=-2))

    def test_non_json_rejected(self):
        with self.assertRaises(rules_update.RuleUpdateError):
            rules_update.validate_rules(b"{broken")


class UrlPolicyTest(unittest.TestCase):
    def test_https_allowed(self):
        self.assertTrue(rules_update._url_allowed("https://raw.githubusercontent.com/x/y/main/compat.json"))

    def test_localhost_http_allowed(self):
        self.assertTrue(rules_update._url_allowed("http://127.0.0.1:8000/compat.json"))
        self.assertTrue(rules_update._url_allowed("http://localhost/compat.json"))

    def test_external_http_rejected(self):
        self.assertFalse(rules_update._url_allowed("http://example.com/compat.json"))
        self.assertFalse(rules_update._url_allowed("ftp://example.com/compat.json"))

    def test_fetch_rejects_external_http_without_network(self):
        with self.assertRaises(rules_update.RuleUpdateError):
            rules_update.fetch_rules("http://example.com/compat.json")


class FetchInstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rules_"))
        self.data = self.tmp / "data"
        self.data.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_fetch_local_server(self):
        server = _Server(_good_bytes())
        try:
            raw = rules_update.fetch_rules(server.url, timeout=3)
        finally:
            server.close()
        self.assertEqual(rules_update.validate_rules(raw)["rules_version"], 3)

    def test_fetch_oversized_rejected(self):
        server = _Server(b"{" + b" " * (rules_update.MAX_BYTES + 10))
        try:
            with self.assertRaises(rules_update.RuleUpdateError):
                rules_update.fetch_rules(server.url, timeout=3)
        finally:
            server.close()

    def test_fetch_http_error_rejected(self):
        server = _Server(b"nope", status=404)
        try:
            with self.assertRaises(rules_update.RuleUpdateError):
                rules_update.fetch_rules(server.url, timeout=3)
        finally:
            server.close()

    def test_install_writes_remote_and_backup(self):
        rules = rules_update.validate_rules(_good_bytes())
        first = rules_update.install_rules(self.data, rules, "https://example.com/a.json")
        self.assertTrue(rules_update.remote_path(self.data).exists())
        second = rules_update.install_rules(
            self.data, rules_update.validate_rules(_good_bytes(rules_version=4)),
            "https://example.com/a.json")
        self.assertNotEqual(first["sha256"], second["sha256"])
        backup = self.data / "rules" / "compat_remote.prev.json"
        self.assertTrue(backup.exists(), "第二次安装应保留上一版备份")
        self.assertEqual(json.loads(backup.read_text(encoding="utf-8"))["rules_version"], 3)


class CheckAndUpdateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rulescheck_"))
        self.data = self.tmp / "data"
        self.data.mkdir()
        self._orig_data_dir = paths.data_dir
        paths.data_dir = lambda: self.data  # type: ignore[assignment]
        compat.reload()

    def tearDown(self):
        paths.data_dir = self._orig_data_dir  # type: ignore[assignment]
        compat.reload()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, url="https://example.com/compat.json", force=True, body=None, now=1000.0):
        body = _good_bytes() if body is None else body
        return rules_update.check_and_update(
            self.data, url, force=force, now=now, fetcher=lambda _u: body)

    def test_not_configured(self):
        status = rules_update.check_and_update(self.data, None)
        self.assertEqual(status["status"], "not_configured")
        self.assertFalse(status["ok"])

    def test_update_installs_and_compat_picks_remote(self):
        status = self._run()
        self.assertTrue(status["ok"])
        self.assertEqual(status["status"], "ok_updated")
        self.assertEqual(status["rules_version"], 3)
        self.assertTrue(rules_update.remote_path(self.data).exists())
        # compat 优先级：remote 生效
        self.assertEqual(compat.source(), "remote")
        self.assertEqual(compat.window_chars(), 50000)

    def test_local_override_beats_remote(self):
        local = self.data / "rules" / "compat_local.json"
        local.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(GOOD)
        payload["window_chars"] = 31000
        local.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        self._run()
        self.assertEqual(compat.source(), "local")
        self.assertEqual(compat.window_chars(), 31000)

    def test_interval_skip_and_force(self):
        first = self._run(now=1000.0)
        self.assertEqual(first["status"], "ok_updated")
        skipped = rules_update.check_and_update(
            self.data, "https://example.com/compat.json", force=False,
            now=1000.0 + 3600, fetcher=lambda _u: _good_bytes())
        self.assertEqual(skipped["status"], "skipped_interval")
        forced = rules_update.check_and_update(
            self.data, "https://example.com/compat.json", force=True,
            now=1000.0 + 7200, fetcher=lambda _u: _good_bytes())
        self.assertEqual(forced["status"], "ok_unchanged")

    def test_invalid_rules_keeps_previous(self):
        self._run(now=1000.0)
        before = rules_update.remote_path(self.data).read_bytes()
        status = rules_update.check_and_update(
            self.data, "https://example.com/compat.json", force=True,
            now=2000.0, fetcher=lambda _u: b"{bad json")
        self.assertFalse(status["ok"])
        self.assertEqual(status["status"], "error")
        self.assertEqual(rules_update.remote_path(self.data).read_bytes(), before)
        self.assertEqual(compat.source(), "remote")

    def test_network_error_is_reported_not_raised(self):
        def boom(_url):
            raise OSError("network down")
        status = rules_update.check_and_update(
            self.data, "https://example.com/compat.json", force=True,
            now=3000.0, fetcher=boom)
        self.assertEqual(status["status"], "error")
        self.assertIn("network down", status["message"])
        meta = rules_update.load_meta(self.data)
        self.assertEqual(meta.get("result"), "error")

    def test_mirror_list_falls_through(self):
        calls = []

        def fetcher(url):
            calls.append(url)
            if "bad" in url:
                raise OSError("bad mirror")
            return _good_bytes()

        status = rules_update.check_and_update(
            self.data, ["https://example.com/bad.json", "https://example.com/good.json"],
            force=True, now=4000.0, fetcher=fetcher)
        self.assertTrue(status["ok"])
        self.assertIn("good.json", status["url"])
        self.assertEqual(len(calls), 2)

    def test_status_reports_sources(self):
        self._run()
        info = rules_update.status(self.data)
        self.assertEqual(info["active_source"], "remote")
        self.assertTrue(info["remote_exists"])
        self.assertEqual(info["rules_version"], 3)
        self.assertTrue(info["active_path"].endswith("compat_remote.json"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
