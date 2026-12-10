#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""命令行入口

    python -m wechat_dl list                 # 列出客户端缓存里能挖到的视频地址
    python -m wechat_dl grab 1 --seed 123    # 下第 1 个并解密
    python -m wechat_dl grab --url <URL> --seed 123
    python -m wechat_dl selftest             # 解密算法自检
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
import time
from pathlib import Path

from . import grab as G
from .isaac64 import selftest as isaac_selftest
from .source import collect_feed_pages, collect_media_urls

DEFAULT_OUT = Path.cwd() / "downloads"


def cmd_list(args: argparse.Namespace) -> int:
    print("正在扫描客户端数据（只读）...")
    t0 = time.time()
    urls = collect_media_urls()
    print(f"扫描完成，用时 {time.time()-t0:.1f}s，找到 {len(urls)} 个媒体地址\n")
    if not urls:
        print("没找到。请先在微信里打开一次视频号视频，再重试。")
        return 1
    print(f"{'#':<4}{'新鲜度':<12}{'token':<7}地址")
    print("-" * 100)
    for i, u in enumerate(urls[:args.limit], 1):
        age = f"{u.age_minutes:.0f} 分钟前" if u.age_minutes < 1440 else f"{u.age_minutes/1440:.0f} 天前"
        print(f"{i:<4}{age:<12}{'有' if u.has_token else '无':<7}{u.url[:70]}...")

    feeds = collect_feed_pages()
    if feeds:
        print(f"\n顺带发现 {len(feeds)} 个视频号页面地址（含 oid/nid/exportkey）:")
        for f in feeds[:5]:
            print("  ", f[:110], "...")
    return 0


def _name_for(url: str) -> str:
    key = re.search(r"encfilekey=([^&]+)", url)
    base = key.group(1)[:24] if key else hashlib.md5(url.encode()).hexdigest()[:16]
    return f"{time.strftime('%Y%m%d_%H%M%S')}_{base}.mp4"


def cmd_grab(args: argparse.Namespace) -> int:
    url = args.url
    if not url:
        urls = collect_media_urls()
        if not urls:
            print("没找到可用地址，先运行: python -m wechat_dl list")
            return 1
        if not (1 <= args.index <= len(urls)):
            print(f"序号超出范围（共 {len(urls)} 个）")
            return 1
        url = urls[args.index - 1].url
    print(f"目标: {url[:100]}...")
    out = Path(args.out) / (args.name or _name_for(url))
    try:
        total = G.probe_size(url)
        print(f"大小: {total/1024/1024:.2f} MB，分块 {G.CHUNK//1024}KB × {args.workers} 并发")
        G.download(url, out, workers=args.workers)
    except Exception as e:  # noqa: BLE001
        print(f"下载失败: {e}")
        return 1

    head = out.read_bytes()[:16]
    if head[4:8] == b"ftyp":
        ok, msg = G.verify_mp4(out)
        print(f"完成（明文，无需解密）: {out}\n  {msg}")
        return 0

    print("文件头是密文，需要 decodeKey（seed）来解密。")
    if args.seed:
        print(f"用 seed={args.seed} 解密前 128KB ...")
        changed = G.decrypt_file(out, str(args.seed))
        ok, msg = G.verify_mp4(out)
        print(f"{'解密成功' if ok else '解密后仍异常'}（changed={changed}）: {msg}")
        print(f"输出: {out}")
        return 0 if ok else 2
    print(f"已保存密文: {out}")
    print("拿到 seed 后可执行: python -m wechat_dl grab --url <同一URL> --seed <decodeKey>")
    return 3


def cmd_selftest(_args: argparse.Namespace) -> int:
    print("ISAAC64 解密算法自检（对照微信前端原实现）")
    ok = isaac_selftest()
    print("\n结果:", "全部通过" if ok else "存在不一致")
    return 0 if ok else 1


def cmd_key(args: argparse.Namespace) -> int:
    """列出内存中扫到的作品候选（地址 + decodeKey）"""
    from .scanner import scan_once
    print("扫描微信进程内存（只读）...")
    t0 = time.time()
    items = scan_once()
    print(f"用时 {time.time()-t0:.1f}s，找到 {len(items)} 个作品\n")
    for i, it in enumerate(items, 1):
        print(f"[{i}] {it.author or '未知作者'} | {it.title[:40] or '无标题'} | "
              f"{it.duration}s | decodeKey={it.decode_key}")
        print(f"     {it.url[:110]}...")
    return 0 if items else 1


def cmd_auto(args: argparse.Namespace) -> int:
    """扫描内存 → 试解密配对 → 下载 → 解密 → 校验"""
    from .isaac64 import MAX_ENCRYPT_LENGTH, Isaac64Decryptor
    from .scanner import scan_once

    print("① 扫描微信进程内存（只读，不注入）...")
    t0 = time.time()
    items = scan_once()
    print(f"   用时 {time.time()-t0:.1f}s，候选 {len(items)} 个")
    if not items:
        print("\n没扫到作品。请先：打开微信 → 视频号 → 播放一个视频，")
        print("保持该视频页面不要关，然后重新运行。")
        return 1

    print("\n② 逐条试解密头部，确认地址与密钥可用...")
    chosen = None
    for i, it in enumerate(items[:args.max_try], 1):
        code, head = G.probe_head(it.url, MAX_ENCRYPT_LENGTH)
        if code not in (200, 206) or not head:
            print(f"   [{i}] HTTP {code}，跳过（地址可能已过期）")
            continue
        if head[4:8] == b"ftyp":
            plain = head
        else:
            plain = Isaac64Decryptor(it.decode_key).decrypt(head, 0)
        if len(plain) < 8 or plain[4:8] != b"ftyp":
            print(f"   [{i}] decodeKey={it.decode_key} 未命中")
            continue
        brand = plain[8:12].decode("ascii", "replace")
        print(f"   [{i}] *** 命中  {it.author or '未知作者'} | "
              f"{it.title[:30] or '无标题'} | 品牌={brand}")
        chosen = it
        break
    if not chosen:
        print("\n所有候选都未命中。")
        return 2

    print("\n③ 下载...")
    total, supports_range = G.probe(chosen.url)
    print(f"   {total/1024/1024:.2f} MB，{args.workers} 并发")
    out = Path(args.out) / (args.name or f"{chosen.safe_name()}.mp4")
    G.download(chosen.url, out, workers=args.workers,
               total=total, supports_range=supports_range)

    print("\n④ 解密头部 128KB...")
    changed = G.decrypt_file(out, chosen.decode_key)
    ok, msg = G.verify_mp4(out)
    print(f"   {'已解密' if changed else '无需解密'}  校验: {ok}  {msg}")
    if ok:
        print(f"\n完成: {out}")
        return 0
    print("\n解密后校验失败")
    return 3


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="wechat_dl", description="微信视频号下载器")
    sub = p.add_subparsers(dest="cmd", required=True)

    l = sub.add_parser("list", help="列出可下载的媒体地址")
    l.add_argument("--limit", type=int, default=20)
    l.set_defaults(func=cmd_list)

    g = sub.add_parser("grab", help="下载（可解密）")
    g.add_argument("index", nargs="?", type=int, default=1, help="list 里的序号")
    g.add_argument("--url", help="直接指定媒体 URL")
    g.add_argument("--seed", help="decodeKey，用于解密头部 128KB")
    g.add_argument("--out", default=str(DEFAULT_OUT))
    g.add_argument("--name", help="输出文件名")
    g.add_argument("--workers", type=int, default=4)
    g.set_defaults(func=cmd_grab)

    s = sub.add_parser("selftest", help="解密算法自检")
    s.set_defaults(func=cmd_selftest)

    k = sub.add_parser("key", help="列出内存中扫到的 decodeKey 候选")
    k.set_defaults(func=cmd_key)

    a = sub.add_parser("auto", help="一条龙：扫内存 → 配对 → 下载 → 解密")
    a.add_argument("--out", default=str(DEFAULT_OUT))
    a.add_argument("--name", help="输出文件名")
    a.add_argument("--workers", type=int, default=6)
    a.add_argument("--max-try", type=int, default=40)
    a.set_defaults(func=cmd_auto)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
