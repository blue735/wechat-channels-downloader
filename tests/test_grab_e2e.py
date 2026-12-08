#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端测试：本地 HTTP Range 服务 -> 下载 -> 解密头部 -> 校验 MP4。

合成方式（不依赖微信、不依赖外网）：
  * 构造 200000 字节明文，前 12 字节为 ftyp box 头 b"\\x00\\x00\\x00\\x20ftypisom"，
    其余为固定字节填充；
  * 只有前 131072 字节是密文（ISAAC64 密钥流异或，异或自反），之后保持明文；
  * 用 ThreadingHTTPServer（端口 0 自动分配）提供 206 Range 响应；
  * 依次调用 grab.probe_size / grab.download / grab.decrypt_file / grab.verify_mp4。
"""
import re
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

from wechat_dl import grab
from wechat_dl.isaac64 import MAX_ENCRYPT_LENGTH, Isaac64Decryptor

SEED = "1833018893"
TOTAL = 200_000
FTYP_HEAD = b"\x00\x00\x00\x20ftypisom"
FILL = 0x5A


def _make_plain() -> bytes:
    plain = bytearray([FILL]) * TOTAL
    plain[:len(FTYP_HEAD)] = FTYP_HEAD
    return bytes(plain)


def _make_cipher(plain: bytes) -> bytes:
    """前 128KB 用 ISAAC64 密钥流异或成密文，尾部原样保留。"""
    encrypted = Isaac64Decryptor(SEED).decrypt(plain[:MAX_ENCRYPT_LENGTH], 0)
    return encrypted + plain[MAX_ENCRYPT_LENGTH:]


class _RangeHandler(BaseHTTPRequestHandler):
    """最小 Range 服务器：只服务类属性 payload，支持 bytes=a-b 的 206 响应。"""

    payload = b""

    def log_message(self, fmt, *args):  # noqa: A003 - 静默，避免污染测试输出
        pass

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
        data = type(self).payload
        total = len(data)
        range_header = self.headers.get("Range")
        if range_header:
            m = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header.strip())
            if not m:
                self.send_error(400, "Bad Range")
                return
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else total - 1
            end = min(end, total - 1)
            if start >= total:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = data[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._safe_write(body)
        else:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(total))
            self.end_headers()
            self._safe_write(data)

    def _safe_write(self, body: bytes) -> None:
        # 客户端可能只看头部就断开（probe_size 就是这样），写入失败属正常。
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class GrabEndToEndTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="wechat_dl_e2e_")
        self.out_dir = Path(self.tmpdir)

        self.plain = _make_plain()
        self.cipher = _make_cipher(self.plain)
        self.assertEqual(len(self.cipher), TOTAL)
        self.assertTrue(grab.is_encrypted(self.cipher[:MAX_ENCRYPT_LENGTH]),
                        "合成的密文头部不应被误判为明文 MP4")

        _RangeHandler.payload = self.cipher
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.url = (f"http://{host}:{port}/251/20302/stodownload"
                    f"?encfilekey=TEST&idx=1&m={'0' * 32}")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_probe_size_reads_content_range(self):
        """probe_size 应通过 Range: bytes=0-0 的 Content-Range 拿到总长度。"""
        self.assertEqual(grab.probe_size(self.url), TOTAL)

    def test_download_produces_exact_cipher_bytes(self):
        out = self.out_dir / "raw.bin"
        grab.download(self.url, out, workers=2, progress=False)

        self.assertEqual(out.stat().st_size, TOTAL)
        self.assertEqual(out.read_bytes(), self.cipher)

    def test_end_to_end_decrypt_and_verify_mp4(self):
        """完整链路：下载 -> 就地解密前 128KB -> verify_mp4 -> 内容逐字节复原。"""
        out = self.out_dir / "video.mp4"
        grab.download(self.url, out, workers=2, progress=False)

        changed = grab.decrypt_file(out, SEED)
        self.assertTrue(changed, "密文文件应发生解密改写")

        ok, msg = grab.verify_mp4(out)
        self.assertTrue(ok, msg)

        data = out.read_bytes()
        self.assertEqual(len(data), TOTAL)
        self.assertEqual(data[4:8], b"ftyp")
        self.assertEqual(data[8:12], b"isom")
        self.assertEqual(data, self.plain, "解密后应与原始明文逐字节一致")


if __name__ == "__main__":
    unittest.main(verbosity=2)
