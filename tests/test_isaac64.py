#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ISAAC64 已知向量测试。

期望值直接取自 wechat_dl/isaac64.py 内与微信前端 JS 原实现逐字节对拍过的
_EXPECT / _EXPECT_4096 表；测试只验证 Python 实现稳定复现这些已知结果。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from wechat_dl import isaac64


class Isaac64KnownVectorTest(unittest.TestCase):
    SEEDS = ["42", "1234567890123456789", "9876543210987654321"]

    def test_generate_64_matches_expected(self):
        """generate(64) 前 64 字节必须与 _EXPECT 表一致（3 个 seed）。"""
        for seed in self.SEEDS:
            with self.subTest(seed=seed, size=64):
                got = isaac64.Isaac64Decryptor(seed).generate(64).hex()
                self.assertEqual(got, isaac64._EXPECT[seed])

    def test_generate_4096_window_matches_expected(self):
        """取 generate(4096) 的 [64:128] 字节，验证状态持续推进而不只是首块正确。"""
        for seed in self.SEEDS:
            with self.subTest(seed=seed, size=4096):
                got = isaac64.Isaac64Decryptor(seed).generate(4096).hex()[128:256]
                self.assertEqual(got, isaac64._EXPECT_4096[seed])

    def test_decrypt_zero_buffer_equals_keystream(self):
        """异或解密全零缓冲的结果等于密钥流本身（decrypt 语义自检）。"""
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                got = isaac64.Isaac64Decryptor(seed).decrypt(bytes(64)).hex()
                self.assertEqual(got, isaac64._EXPECT[seed])

    def test_decrypt_keeps_bytes_beyond_limit(self):
        """超过 MAX_ENCRYPT_LENGTH 的部分不参与异或，原样保留。"""
        limit = isaac64.MAX_ENCRYPT_LENGTH
        buf = bytes(limit) + b"tail-plain-text"
        out = isaac64.Isaac64Decryptor("42").decrypt(buf, 0)
        self.assertEqual(len(out), len(buf))
        self.assertEqual(out[limit:], b"tail-plain-text")


if __name__ == "__main__":
    unittest.main(verbosity=2)
