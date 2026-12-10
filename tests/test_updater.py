#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.10.0 自动更新测试：版本比较 / 清单校验 / 检查 / 下载校验 / 安装启动"""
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

from wechat_dl import updater  # noqa: E402

PAYLOAD = b"MZ" + b"fake-installer-bytes" * 100
SHA = __import__("hashlib").sha256(PAYLOAD).hexdigest()


def manifest(version="2.10.0", url="https://example.com/setup.exe",
             sha=SHA, size=len(PAYLOAD), **extra) -> bytes:
    data = {"version": version, "setup_url": url, "sha256": sha, "size": size}
    data.update(extra)
    return json.dumps(data).encode("utf-8")


class _Server:
    def __init__(self, routes: dict):
        self.counts: dict[str, int] = {}
        routes_ref = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):  # noqa: N802
                routes_ref.counts[self.path] = routes_ref.counts.get(self.path, 0) + 1
                body, status = routes.get(self.path, (b"", 404))
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_a):
                pass

        self.httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class VersionTest(unittest.TestCase):
    def test_parse_and_compare(self):
        self.assertEqual(updater.parse_version("v2.10.0-beta"), (2, 10, 0))
        self.assertEqual(updater.compare_versions("2.10.0", "2.9.9"), 1)
        self.assertEqual(updater.compare_versions("2.10.0", "2.10"), 0)
        self.assertEqual(updater.compare_versions("v2.10.0", "2.10.0"), 0)
        self.assertEqual(updater.compare_versions("2.9.1", "2.10.0"), -1)
        self.assertEqual(updater.compare_versions("", "2.0"), 0)


class ManifestTest(unittest.TestCase):
    def test_valid(self):
        info = updater.validate_manifest(manifest(notes="更新说明"))
        self.assertEqual(info.version, "2.10.0")
        self.assertEqual(info.sha256, SHA)
        self.assertEqual(info.size, len(PAYLOAD))
        self.assertEqual(info.notes, "更新说明")

    def test_missing_version_rejected(self):
        with self.assertRaises(updater.UpdateError):
            updater.validate_manifest(b'{"setup_url":"https://x/a.exe","sha256":"%s"}'
                                      % SHA.encode())

    def test_http_url_rejected(self):
        with self.assertRaises(updater.UpdateError):
            updater.validate_manifest(manifest(url="http://example.com/setup.exe"))

    def test_localhost_http_allowed(self):
        info = updater.validate_manifest(manifest(url="http://127.0.0.1:9/setup.exe"))
        self.assertTrue(info.setup_url.startswith("http://127.0.0.1"))

    def test_bad_sha_rejected(self):
        for sha in ("", "xyz", "a" * 63, "a" * 65):
            with self.assertRaises(updater.UpdateError):
                updater.validate_manifest(manifest(sha=sha))

    def test_bad_size_rejected(self):
        with self.assertRaises(updater.UpdateError):
            updater.validate_manifest(manifest(size="big"))
        with self.assertRaises(updater.UpdateError):
            updater.validate_manifest(manifest(size=-1))
        with self.assertRaises(updater.UpdateError):
            updater.validate_manifest(manifest(size=updater.DOWNLOAD_MAX_BYTES + 1))

    def test_broken_json_rejected(self):
        with self.assertRaises(updater.UpdateError):
            updater.validate_manifest(b"{broken")


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.server = _Server({
            "/latest.json": (manifest(), 200),
            "/old.json": (manifest(version="1.0.0"), 200),
            "/bad.json": (b"{oops", 200),
            "/missing.json": (b"", 404),
            "/big.json": (b" " * (updater.MANIFEST_MAX_BYTES + 10), 200),
        })

    def tearDown(self):
        self.server.close()

    def test_no_url(self):
        info, err = updater.check_for_update("2.9.1", "")
        self.assertIsNone(info)
        self.assertTrue(err)

    def test_new_version_found(self):
        info, err = updater.check_for_update("2.9.1", self.server.base + "/latest.json")
        self.assertEqual(err, "")
        self.assertIsNotNone(info)
        self.assertEqual(info.version, "2.10.0")

    def test_same_or_older_returns_none(self):
        for path in ("/old.json", "/latest.json"):
            info, err = updater.check_for_update("2.10.0", self.server.base + path)
            self.assertIsNone(info)
            self.assertEqual(err, "")

    def test_bad_manifest_reports_error(self):
        info, err = updater.check_for_update("2.9.1", self.server.base + "/bad.json")
        self.assertIsNone(info)
        self.assertIn("JSON", err)

    def test_http_404_reports_error(self):
        info, err = updater.check_for_update("2.9.1", self.server.base + "/missing.json")
        self.assertIsNone(info)
        self.assertTrue(err)

    def test_oversized_manifest_reports_error(self):
        info, err = updater.check_for_update("2.9.1", self.server.base + "/big.json")
        self.assertIsNone(info)
        self.assertTrue(err)


class GithubReleaseTest(unittest.TestCase):
    def setUp(self):
        self.name = "wechat-channels-downloader-v3.1.0-windows-x64.zip"
        self.url = ("https://github.com/blue735/wechat-channels-downloader/"
                    f"releases/download/v3.1.0/{self.name}")
        self.asset = {"name": self.name, "browser_download_url": self.url,
                      "state": "uploaded", "size": len(PAYLOAD), "digest": "sha256:" + SHA}
        self.setup = dict(self.asset, name=self.name.replace(".zip", "-setup.exe"),
                          browser_download_url=self.url.replace(".zip", "-setup.exe"))
        self.release = {"tag_name": "v3.1.0", "draft": False, "prerelease": False,
                        "body": "修复兼容问题", "assets": [self.setup, self.asset]}

    def _check(self, installed=False, **changes):
        payload = json.dumps(dict(self.release, **changes)).encode("utf-8")
        proxy = "http://127.0.0.1:8080"
        with (
            mock.patch.object(updater, "_fetch", return_value=payload) as fetch,
            mock.patch.object(updater, "is_installed", return_value=installed),
        ):
            result = updater.check_for_update("3.0.1", updater.GITHUB_UPDATE_URL, proxy=proxy)
        fetch.assert_called_once_with(updater.GITHUB_UPDATE_URL, updater.MANIFEST_MAX_BYTES,
                                      updater.TIMEOUT, proxy=proxy)
        return result

    def test_picks_windows_green_zip(self):
        info, err = self._check()
        self.assertEqual(err, "")
        self.assertEqual(info, updater.UpdateInfo("3.1.0", self.url, SHA, len(PAYLOAD),
                                                  "修复兼容问题", portable=True))

    def test_installed_copy_picks_windows_setup(self):
        info, err = self._check(installed=True)
        self.assertEqual(err, "")
        self.assertEqual(info, updater.UpdateInfo("3.1.0", self.setup["browser_download_url"],
                                                  SHA, len(PAYLOAD), "修复兼容问题"))

    def test_each_edition_requires_its_own_attachment(self):
        for installed, asset, expected in ((True, self.asset, "安装版"),
                                           (False, self.setup, "绿色版")):
            with self.subTest(installed=installed):
                info, err = self._check(installed=installed, assets=[asset])
                self.assertIsNone(info)
                self.assertIn(expected, err)

    def test_older_legacy_release_does_not_require_new_asset_name(self):
        self.assertEqual(self._check(tag_name="v2", assets=[]), (None, ""))
        self.assertEqual(self._check(tag_name="v3.0.1", assets=[]), (None, ""))

    def test_rejects_unpublished_or_mismatched_asset(self):
        for changes in ({"state": "new"}, {"name": "other.zip"},
                        {"browser_download_url": "https://example.com/other.zip"},
                        {"digest": None}, {"digest": "sha256:invalid"}, {"size": 0}):
            with self.subTest(changes=changes):
                info, err = self._check(assets=[dict(self.asset, **changes)])
                self.assertIsNone(info)
                self.assertTrue(err)

    def test_rejects_draft_prerelease_and_invalid_tag(self):
        for changes in ({"draft": True}, {"prerelease": True}, {"tag_name": "v3.0.0-beta"}):
            with self.subTest(changes=changes):
                info, err = self._check(**changes)
                self.assertIsNone(info)
                self.assertTrue(err)


class DownloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="updater_"))
        self.server = _Server({
            "/setup.exe": (PAYLOAD, 200),
            "/bad.exe": (b"tampered" * 100, 200),
        })

    def tearDown(self):
        self.server.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _info(self, path="/setup.exe", sha=SHA, size=len(PAYLOAD)):
        return updater.UpdateInfo(version="2.10.0",
                                  setup_url=self.server.base + path,
                                  sha256=sha, size=size)

    def test_download_and_verify(self):
        seen = []
        path = updater.download_update(self._info(), self.tmp, progress_cb=seen.append)
        self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), PAYLOAD)
        self.assertIn("2.10.0", path.name)
        self.assertTrue(seen and seen[-1] == 100)
        self.assertFalse(list(self.tmp.glob("*.part")))

    def test_sha_mismatch_deletes_download(self):
        with self.assertRaises(updater.UpdateError):
            updater.download_update(self._info(sha="0" * 64), self.tmp)
        self.assertEqual(list(self.tmp.glob("*.exe")), [])

    def test_size_mismatch_rejected(self):
        with self.assertRaises(updater.UpdateError):
            updater.download_update(self._info(size=len(PAYLOAD) + 1), self.tmp)

    def test_existing_valid_file_reused_without_second_download(self):
        first = updater.download_update(self._info(), self.tmp)
        before = dict(self.server.counts)
        again = updater.download_update(self._info(), self.tmp)
        self.assertEqual(first, again)
        self.assertEqual(self.server.counts.get("/setup.exe"), before.get("/setup.exe"))

    def test_http_download_rejected(self):
        info = self._info()
        info.setup_url = "http://example.com/setup.exe"
        with self.assertRaises(updater.UpdateError):
            updater.download_update(info, self.tmp)

    def test_cleanup_keeps_latest(self):
        for i in range(4):
            target = self.tmp / ("视频号采集器_Setup_v1.%d.exe" % i)
            target.write_bytes(b"x")
            import os
            os.utime(target, (1000 + i, 1000 + i))
        removed = updater.cleanup_downloads(self.tmp, keep_latest=2)
        self.assertEqual(removed, 2)
        self.assertEqual(len(list(self.tmp.glob("视频号采集器_Setup_v*.exe"))), 2)

    def test_portable_update_is_cached_as_zip_and_cleanup_preserves_it(self):
        info = self._info()
        info.portable = True
        path = updater.download_update(info, self.tmp)
        self.assertEqual(path.name, "wechat-channels-downloader-v2.10.0-windows-x64.zip")
        self.assertEqual(path.read_bytes(), PAYLOAD)
        old = self.tmp / "wechat-channels-downloader-v2.9.0-windows-x64.zip"
        other = self.tmp / "my-files.zip"
        old.touch()
        other.touch()
        self.assertEqual(updater.cleanup_downloads(self.tmp, keep_latest=1, keep_path=path), 1)
        self.assertEqual(set(self.tmp.iterdir()), {path, other})


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="updinstall_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_is_installed_detection(self):
        self.assertFalse(updater.is_installed(self.tmp))
        (self.tmp / "unins000.exe").write_bytes(b"x")
        self.assertTrue(updater.is_installed(self.tmp))

    def test_launch_missing_installer_returns_reason(self):
        message = updater.launch_installer(self.tmp / "nope.exe")
        self.assertTrue(message)

    def test_launch_installer_args(self):
        exe = self.tmp / "setup.exe"
        exe.write_bytes(b"x")
        with mock.patch.object(updater.subprocess, "Popen") as popen:
            message = updater.launch_installer(exe, silent=True)
        self.assertEqual(message, "")
        args = popen.call_args[0][0]
        self.assertEqual(args[0], str(exe))
        self.assertIn("/SILENT", args)
        self.assertIn("/CLOSEAPPLICATIONS", args)

    def test_launch_installer_exception_reported(self):
        exe = self.tmp / "setup.exe"
        exe.write_bytes(b"x")
        with mock.patch.object(updater.subprocess, "Popen", side_effect=OSError("denied")):
            message = updater.launch_installer(exe)
        self.assertIn("denied", message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
