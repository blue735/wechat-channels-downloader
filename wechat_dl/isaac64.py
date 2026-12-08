#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
视频号视频解密：ISAAC64 流密码

来源：微信视频号轻应用 bundle (chunks-common.js) 中的 Isaac64Decryptor 类，
已逐字节与 JS 原实现对齐（见 ref/isaac64_ref.js）。

用法：
    from isaac64 import Isaac64Decryptor
    plain = Isaac64Decryptor(decode_key).decrypt(cipher_chunk, start_offset)
"""
from __future__ import annotations

M = (1 << 64) - 1
RANDSIZ = 256
MAX_ENCRYPT_LENGTH = 131072  # 4 处代码一致：每次最多处理/解密 128KB


class Isaac64Decryptor:
    """ISAAC64 密钥流生成器 + 异或解密"""

    def __init__(self, seed: str | int):
        self.randrsl = [0] * RANDSIZ
        self.mm = [0] * RANDSIZ
        self.aa = 0
        self.bb = 0
        self.cc = 0
        self.randcnt = 0
        self.randbytecnt = 8
        self.randrsl[0] = int(seed) & M  # BigInt(seed)
        self._randinit(True)

    # ---- 内部 ----
    def _mix(self, e: list[int]) -> list[int]:
        n, r, o, a, s, l, u, c = e
        e[0] = (n - s) & M
        e[5] = l ^ (c >> 9)
        e[7] = (c + e[0]) & M
        e[1] = (r - e[5]) & M
        e[6] = u ^ (e[0] << 9)
        e[0] = (e[0] + e[1]) & M
        e[2] = (o - e[6]) & M
        e[7] = e[7] ^ (e[1] >> 23)
        e[1] = (e[1] + e[2]) & M
        e[3] = (a - e[7]) & M
        e[0] = e[0] ^ (e[2] << 15)
        e[2] = (e[2] + e[3]) & M
        e[4] = (s - e[0]) & M
        e[1] = e[1] ^ (e[3] >> 14)
        e[3] = (e[3] + e[4]) & M
        e[5] = (e[5] - e[1]) & M
        e[2] = e[2] ^ (e[4] << 20)
        e[4] = (e[4] + e[5]) & M
        e[6] = (e[6] - e[2]) & M
        e[3] = e[3] ^ (e[5] >> 17)
        e[5] = (e[5] + e[6]) & M
        e[7] = (e[7] - e[3]) & M
        e[4] = e[4] ^ (e[6] << 14)
        e[6] = (e[6] + e[7]) & M
        return e

    def _randinit(self, flag: bool) -> None:
        self.aa = self.bb = self.cc = 0
        t = [0x9E3779B97F4A7C13] * 8
        for _ in range(4):
            t = self._mix(t)
        for r in range(0, RANDSIZ, 8):
            if flag:
                for k in range(8):
                    t[k] = (t[k] + self.randrsl[r + k]) & M
            t = self._mix(t)
            for k in range(8):
                # 写入 BigUint64Array，等效截断
                self.mm[r + k] = t[k] & M
        if flag:
            for i in range(0, RANDSIZ, 8):
                for k in range(8):
                    t[k] = (t[k] + self.mm[i + k]) & M
                t = self._mix(t)
                for k in range(8):
                    self.mm[i + k] = t[k] & M
        self._isaac64()
        self.randcnt = RANDSIZ
        self.randbytecnt = 8

    def _ind(self, e: int) -> int:
        """对应 JS: return this.mm[Number(e & 2040n) >> 3]"""
        return self.mm[(e & 2040) >> 3]

    def _rngstep(self, e: int, t: int, n: int, r: int) -> tuple[int, int, int]:
        i = self.mm[t]
        self.aa = (e + self.mm[n]) & M
        n += 1
        o = (self._ind(i) + self.aa + self.bb) & M
        self.mm[t] = o
        t += 1
        self.bb = (self._ind(o >> 8) + i) & M
        self.randrsl[r] = self.bb
        return t, n, r + 1

    def _isaac64(self) -> None:
        self.cc = (self.cc + 1) & M
        self.bb = (self.bb + self.cc) & M
        e, t, n = 0, 128, 0
        while e < 128:
            e, t, n = self._rngstep(M & (self.aa ^ ~(self.aa << 21)), e, t, n)
            e, t, n = self._rngstep(M & (self.aa ^ (self.aa >> 5)), e, t, n)
            e, t, n = self._rngstep(M & (self.aa ^ (self.aa << 12)), e, t, n)
            e, t, n = self._rngstep(M & (self.aa ^ (self.aa >> 33)), e, t, n)
        t = 0
        while t < 128:
            e, t, n = self._rngstep(M & (self.aa ^ ~(self.aa << 21)), e, t, n)
            e, t, n = self._rngstep(M & (self.aa ^ (self.aa >> 5)), e, t, n)
            e, t, n = self._rngstep(M & (self.aa ^ (self.aa << 12)), e, t, n)
            e, t, n = self._rngstep(M & (self.aa ^ (self.aa >> 33)), e, t, n)

    # ---- 对外 ----
    def generate(self, nbytes: int) -> bytes:
        """生成 nbytes 字节密钥流（注意 JS 里整体做了字节反转）"""
        if nbytes <= 0:
            return b""
        words = [0] * ((nbytes + 7) // 8)
        for i in range(len(words) - 1, -1, -1):
            if self.randcnt == 0:
                self._isaac64()
                self.randcnt = RANDSIZ
            self.randcnt -= 1
            words[i] = self.randrsl[self.randcnt]
        raw = bytearray()
        for w in words:
            raw += w.to_bytes(8, "little")
        return bytes(raw[:nbytes])[::-1]

    def decrypt(self, buf: bytes, start: int = 0) -> bytes:
        """
        对应 JS: decrypt(buf, start=0)
        只有前 min(len, 131072 - start) 字节参与异或，其余原样保留。
        """
        n = min(len(buf), MAX_ENCRYPT_LENGTH - start)
        if n <= 0:
            return bytes(buf)
        ks = self.generate(n)
        # 用大整数异或，比逐字节循环快一个数量级
        a = int.from_bytes(buf[:n], "big") ^ int.from_bytes(ks, "big")
        return (a.to_bytes(n, "big") if n else b"") + bytes(buf[n:])


# 与 ref/isaac64_ref.js 输出对齐的期望值
_EXPECT = {
    "42": "bbd61fa5105a596a9b3cc89c4acb57baf2469ccfa2bc2790c84d04a408160c5d"
          "6ef7a3bd4b47bd78772b307de053be9a9f867e3b17f7d5935722e31b375f9c62",
    "1234567890123456789": "981c44954c02d3c62fd66a014dfdf39285b4e3e282339bff6115553361443053"
                           "91febb1701dc4218e8a174ccf77bb8cc2303c4cb12dce2a81bea6ef3f9f6b568",
    "9876543210987654321": "12b047ac5ec63eed67843bbc5aa4101464c1521a4b10bb82ecfd466eec76d239"
                           "96e372f6b96a766b0dd63452fbc0022e95d80a3354d8a46b9c340936a7427fe8",
}
_EXPECT_4096 = {  # 第 64~128 字节，用于验证状态推进（而非只有头部正确）
    "42": "31366507b448acc5f8b4e7aaf0a9e6c8aa06cf1193edbff1bad73ba0f936b5b"
          "0b44e4991c6a737803b2f8e98ebf74d55200741bda06e41d863f4b31bf78097a7",
    "1234567890123456789": "ed58427af356e9d4f9b4c6c1213993c26f33e4a92bf96fc98549e6f8f39632f4"
                           "7ccb6287531d63c30f5a32f5014227da591d6f6731b1177b9f2bec4f50e309f1",
    "9876543210987654321": "06d5351588001c0b4d446233538632f8d557ca9ab9fd6fdca1168b838bc2e5b0"
                           "1d3fbf770e9862e5c95eaeb0f0b07844856f3cc72371782f7ea150943241e4e0",
}


def selftest() -> bool:
    ok = True
    for seed, exp in _EXPECT.items():
        got = Isaac64Decryptor(seed).generate(64).hex()
        flag = "OK " if got == exp else "FAIL"
        if got != exp:
            ok = False
        print(f"  [{flag}] generate(64) seed={seed[:12]}...")
        if got != exp:
            print(f"        got {got}\n        exp {exp}")
        got4 = Isaac64Decryptor(seed).generate(4096).hex()[128:256]
        if got4 != _EXPECT_4096[seed]:
            ok = False
            print(f"  [FAIL] generate(4096)[64:128] seed={seed}")
        else:
            print(f"  [OK ] generate(4096)[64:128] seed={seed[:12]}...")
        # decrypt 语义：对零缓冲解密 == 密钥流
        z = Isaac64Decryptor(seed).decrypt(bytes(64))
        if z.hex() != exp:
            ok = False
            print("  [FAIL] decrypt(zeros)")
    return ok


if __name__ == "__main__":
    print("ISAAC64 自检（对照微信前端 JS 原实现）")
    sys_ok = selftest()
    print("\n结果:", "全部通过 ✓" if sys_ok else "存在不一致 ✗")
    raise SystemExit(0 if sys_ok else 1)
