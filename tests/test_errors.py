#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2.7 公共错误模型测试：分类、标签、提示、payload"""
import socket
import sys
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import errors as E  # noqa: E402


class ClassifyTest(unittest.TestCase):
    def test_http_4xx_is_expired(self):
        for code in (400, 403, 404, 410):
            err = E.classify(urllib.error.HTTPError("u", code, "x", None, None))
            self.assertEqual(err.kind, E.KIND_EXPIRED, code)

    def test_http_408_and_429_and_5xx_are_network(self):
        for code in (408, 429, 500, 502, 503):
            err = E.classify(urllib.error.HTTPError("u", code, "x", None, None))
            self.assertEqual(err.kind, E.KIND_NETWORK, code)

    def test_url_error_is_network(self):
        err = E.classify(urllib.error.URLError("boom"))
        self.assertEqual(err.kind, E.KIND_NETWORK)

    def test_timeout_is_network(self):
        self.assertEqual(E.classify(socket.timeout("t")).kind, E.KIND_NETWORK)

    def test_permission_error(self):
        self.assertEqual(E.classify(PermissionError(13, "denied")).kind,
                         E.KIND_PERMISSION)

    def test_disk_full(self):
        self.assertEqual(E.classify(OSError(28, "full")).kind, E.KIND_DISK)

    def test_passthrough(self):
        err = E.DownloadError(E.KIND_VERIFY, "bad")
        self.assertIs(E.classify(err), err)

    def test_expired_url_error_compat(self):
        err = E.classify(E.ExpiredUrlError("expired"))
        self.assertEqual(err.kind, E.KIND_EXPIRED)

    def test_unknown(self):
        self.assertEqual(E.classify(ValueError("x")).kind, E.KIND_UNKNOWN)


class LabelsTest(unittest.TestCase):
    def test_labels_and_hints_cover_all_kinds(self):
        for kind in E.ALL_KINDS:
            self.assertTrue(E.label_of(kind))
            self.assertTrue(E.hint_of(kind))

    def test_unknown_defaults(self):
        self.assertEqual(E.label_of(""), E.LABELS[E.KIND_UNKNOWN])
        self.assertEqual(E.label_of("not-exist"), E.LABELS[E.KIND_UNKNOWN])

    def test_payload_shape(self):
        err = E.DownloadError(E.KIND_PERMISSION, "写不进去")
        payload = E.payload_of(err)
        self.assertEqual(payload["kind"], E.KIND_PERMISSION)
        self.assertEqual(payload["message"], "写不进去")
        self.assertEqual(payload["label"], "权限不足")
        self.assertTrue(payload["hint"])

    def test_invalid_kind_falls_back_to_unknown(self):
        err = E.DownloadError("nonsense", "x")
        self.assertEqual(err.kind, E.KIND_UNKNOWN)
        self.assertTrue(err.hint)

    def test_str_returns_message(self):
        self.assertEqual(str(E.DownloadError(E.KIND_NETWORK, "超时")), "超时")


if __name__ == "__main__":
    unittest.main(verbosity=2)
