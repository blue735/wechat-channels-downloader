#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""covers 封面缓存模块单元测试：缓存目录、Pillow 可用性、下载转 PNG、缓存命中、清理。

全程离线：图片由 Pillow 现场生成，只通过 127.0.0.1 上的临时 http.server 提供；
不可达路径固定用 127.0.0.1:1（必定拒绝连接）。Pillow / Tk 缺失时相关用例 skipTest。
"""
import hashlib
import io
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import covers

try:
    from PIL import Image
    HAS_PIL = True
except Exception:  # noqa: BLE001
    HAS_PIL = False

NO_PIL = "未安装 Pillow，跳过依赖图片编解码的用例"


def _jpeg_bytes(size: tuple[int, int] = (640, 360),
                color: tuple[int, int, int] = (200, 40, 40)) -> bytes:
    """用 Pillow 现场生成一张 JPEG（不读磁盘、不联网）。"""
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG", quality=80)
    return buf.getvalue()


def _make_tk_root():
    """创建隐藏 Tk root；返回 (root, 失败原因)。"""
    try:
        import tkinter as tk
    except Exception as exc:  # noqa: BLE001
        return None, "Tk 不可用：%s: %s" % (type(exc).__name__, exc)
    try:
        root = tk.Tk()
    except Exception as exc:  # noqa: BLE001
        return None, "无法创建 Tk root：%s: %s" % (type(exc).__name__, exc)
    root.withdraw()  # 隐藏窗口
    return root, None


class _CoverHandler(BaseHTTPRequestHandler):
    """最小图片服务器：返回类属性 payload（JPEG），并统计收到的请求数。"""

    payload = b""
    hits = 0

    def log_message(self, fmt, *args):  # noqa: A003 - 静默，避免污染测试输出
        pass

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
        type(self).hits += 1
        data = type(self).payload
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class DefaultCacheDirTest(unittest.TestCase):
    def test_ends_with_data_covers(self):
        d = covers.default_cache_dir()
        self.assertIsInstance(d, Path)
        self.assertEqual(d.parts[-2:], ("data", "covers"))

    def test_is_under_project_root(self):
        self.assertEqual(covers.default_cache_dir().resolve(),
                         ROOT / "data" / "covers")


class AvailableTest(unittest.TestCase):
    def test_available_matches_pillow_importability(self):
        """available() 必须是 bool，且与本进程能否 import PIL 一致。"""
        available = covers.available()
        self.assertIsInstance(available, bool)
        if HAS_PIL:
            self.assertTrue(available, "Pillow 已安装时 available() 应为 True")
        else:
            self.assertFalse(available, "Pillow 未安装时 available() 应为 False")

    def test_unavailable_reason_is_text(self):
        reason = covers.unavailable_reason()
        self.assertIsInstance(reason, str)
        self.assertTrue(reason.strip(), "unavailable_reason() 不应返回空文案")


class FetchFailureTest(unittest.TestCase):
    """失败路径：无论网络/参数如何，fetch_png 都只返回 None，绝不抛异常。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wechat_dl_covers_"))

    def tearDown(self):
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_empty_url_returns_none(self):
        self.assertIsNone(covers.fetch_png("", cache_dir=self.tmp))
        self.assertEqual(list(self.tmp.glob("*.png")), [])

    def test_unreachable_url_returns_none_without_raising(self):
        # 127.0.0.1:1 没有监听者，连接必定失败；约定失败返回 None
        result = covers.fetch_png("http://127.0.0.1:1/missing.jpg",
                                  cache_dir=self.tmp, timeout=3)
        self.assertIsNone(result)
        self.assertEqual(list(self.tmp.glob("*.png")), [])

    def test_preseeded_cache_file_is_returned_directly(self):
        """缓存命中不依赖网络：按 url 的 sha1 前缀预置文件即可直接返回。"""
        if not HAS_PIL:
            self.skipTest(NO_PIL)
        url = "http://127.0.0.1:1/cached-cover.jpg"
        key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:24]
        cached = self.tmp / (key + ".png")
        cached.write_bytes(b"\x89PNG\r\n\x1a\nnon-empty-placeholder")
        self.assertEqual(covers.fetch_png(url, cache_dir=self.tmp), cached)


class LocalServerFetchTest(unittest.TestCase):
    """用本地 http.server 提供 Pillow 生成的 JPEG，验证下载 -> PNG 缓存 -> 命中缓存。"""

    @classmethod
    def setUpClass(cls):
        if not HAS_PIL:
            raise unittest.SkipTest(NO_PIL)
        cls.jpeg = _jpeg_bytes()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wechat_dl_covers_srv_"))
        _CoverHandler.payload = self.jpeg
        _CoverHandler.hits = 0
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _CoverHandler)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.url = "http://%s:%d/251/20304/cover.jpg" % (host, port)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_fetch_png_downloads_and_converts_to_png(self):
        cache_dir = self.tmp / "nested" / "covers"   # 目录不存在，顺带验证会自动创建
        out = covers.fetch_png(self.url, cache_dir=cache_dir,
                               size=(320, 180), timeout=5)

        self.assertIsNotNone(out, "本地图片服务器可用时 fetch_png 应成功")
        self.assertIsInstance(out, Path)
        self.assertTrue(out.exists(), "返回的缓存文件应真实存在")
        self.assertTrue(cache_dir.is_dir(), "fetch_png 应自动创建缓存目录")
        self.assertEqual(out.suffix, ".png")
        key = hashlib.sha1(self.url.encode("utf-8")).hexdigest()[:24]
        self.assertEqual(out, cache_dir / (key + ".png"))

        with Image.open(out) as img:
            self.assertEqual(img.format, "PNG", "下载的 JPEG 应被转成 PNG 落盘")
            self.assertGreater(img.width, 0)
            self.assertGreater(img.height, 0)
            self.assertLessEqual(img.width, 320)
            self.assertLessEqual(img.height, 180)

        self.assertEqual(_CoverHandler.hits, 1)

    def test_second_fetch_hits_cache_and_does_not_redownload(self):
        first = covers.fetch_png(self.url, cache_dir=self.tmp, timeout=5)
        second = covers.fetch_png(self.url, cache_dir=self.tmp, timeout=5)

        self.assertIsNotNone(first)
        self.assertEqual(first, second, "同一 url 两次调用应返回同一个缓存路径")
        self.assertEqual(_CoverHandler.hits, 1,
                         "第二次调用应直接命中缓存，不应再请求服务器")


class MakePhotoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wechat_dl_photo_"))

    def tearDown(self):
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_corrupt_file_returns_none(self):
        if not HAS_PIL:
            self.skipTest(NO_PIL)
        bad = self.tmp / "broken.png"
        bad.write_bytes(b"not an image, definitely not a png")
        self.assertIsNone(covers.make_photo(bad))

    def test_missing_file_returns_none(self):
        if not HAS_PIL:
            self.skipTest(NO_PIL)
        self.assertIsNone(covers.make_photo(self.tmp / "no-such-file.png"))

    def test_valid_png_returns_photoimage(self):
        if not HAS_PIL:
            self.skipTest(NO_PIL)
        root, reason = _make_tk_root()
        if reason is not None:
            self.skipTest(reason)
        try:
            path = self.tmp / "good.png"
            Image.new("RGB", (90, 50), (10, 120, 200)).save(path, "PNG")

            photo = covers.make_photo(path)
            self.assertIsNotNone(photo)
            self.assertEqual((photo.width(), photo.height()), (90, 50))

            thumb = covers.make_photo(path, size=(45, 45))
            self.assertIsNotNone(thumb)
            self.assertLessEqual(thumb.width(), 45)
            self.assertLessEqual(thumb.height(), 45)
        finally:
            root.destroy()


class ClearCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="wechat_dl_clear_"))

    def tearDown(self):
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def test_clear_cache_deletes_png_and_returns_count(self):
        (self.tmp / "a.png").write_bytes(b"a")
        (self.tmp / "b.png").write_bytes(b"b")
        (self.tmp / "keep.jpg").write_bytes(b"c")

        self.assertEqual(covers.clear_cache(self.tmp), 2)
        self.assertEqual(list(self.tmp.glob("*.png")), [])
        self.assertTrue((self.tmp / "keep.jpg").exists(),
                        "clear_cache 只应清理 png 缓存，不应误删其他文件")

    def test_clear_cache_empty_dir_returns_zero(self):
        self.assertEqual(covers.clear_cache(self.tmp), 0)

    def test_clear_cache_missing_dir_returns_zero_without_creating_it(self):
        target = self.tmp / "missing"
        self.assertEqual(covers.clear_cache(target), 0)
        self.assertFalse(target.exists(), "目录不存在时 clear_cache 不应创建目录")


if __name__ == "__main__":
    unittest.main(verbosity=2)
