#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从 GitHub Releases 下载 Windows 安装版或绿色版，也支持自定义更新清单。

安全约束：
  * 只接受 https 清单/下载地址（本机 127.0.0.1/localhost 的 http 仅供测试）；
  * 清单（≤64KB）与安装包（≤200MB）均有大小上限；
  * sha256 不匹配直接删除下载文件，绝不执行；
  * 只提示、不自动安装：下载与安装都必须由用户确认（GUI 负责弹确认框）；
  * 拒绝降级（远端版本必须高于当前版本）。

完全不依赖网络库之外的第三方包。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

GITHUB_REPO = "blue735/wechat-channels-downloader"
GITHUB_UPDATE_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
PORTABLE_FILENAME = "wechat-channels-downloader-v{}-windows-x64.zip"
INSTALLER_FILENAME = "wechat-channels-downloader-v{}-windows-x64-setup.exe"
MANIFEST_MAX_BYTES = 64 * 1024
DOWNLOAD_MAX_BYTES = 200 * 1024 * 1024
TIMEOUT = 10.0
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class UpdateError(RuntimeError):
    """更新过程错误（清单/下载/校验），GUI 转成提示"""


@dataclass
class UpdateInfo:
    version: str
    setup_url: str
    sha256: str
    size: int = 0
    notes: str = ""
    portable: bool = False

    def to_dict(self) -> dict:
        return {"version": self.version, "setup_url": self.setup_url,
                "sha256": self.sha256, "size": self.size, "notes": self.notes}


# ---------------------------------------------------------------------------
# 版本比较
# ---------------------------------------------------------------------------
def parse_version(text: str) -> tuple[int, ...]:
    """'2.10.0' / 'v2.10.0' / '2.10.0-beta' → (2, 10, 0)；无法解析返回 ()。"""
    match = re.search(r"(\d+(?:\.\d+)*)", str(text or ""))
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


def compare_versions(left: str, right: str) -> int:
    """left > right → 1；相等 0；left < right → -1。缺失段补 0。"""
    a, b = parse_version(left), parse_version(right)
    if not a or not b:
        return 0
    length = max(len(a), len(b))
    a = a + (0,) * (length - len(a))
    b = b + (0,) * (length - len(b))
    if a > b:
        return 1
    if a < b:
        return -1
    return 0


# ---------------------------------------------------------------------------
# 清单
# ---------------------------------------------------------------------------
def _url_allowed(url: str) -> bool:
    lowered = str(url or "").strip().lower()
    if lowered.startswith("https://"):
        return True
    if lowered.startswith("http://"):
        host = lowered[len("http://"):].split("/", 1)[0].split(":", 1)[0]
        return host in ("127.0.0.1", "localhost", "::1")
    return False


def _load_json_object(raw) -> dict:
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise UpdateError("更新清单不是 UTF-8：%s" % exc) from exc
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise UpdateError("更新清单不是合法 JSON：%s" % exc) from exc
    if not isinstance(raw, dict):
        raise UpdateError("更新清单根节点必须是对象")
    return raw


def validate_manifest(raw) -> UpdateInfo:
    raw = _load_json_object(raw)
    version = str(raw.get("version") or "").strip()
    if not parse_version(version):
        raise UpdateError("清单缺少合法的 version")
    setup_url = str(raw.get("setup_url") or "").strip()
    if not _url_allowed(setup_url):
        raise UpdateError("setup_url 必须是 https 地址（本机测试除外）")
    digest = str(raw.get("sha256") or "").strip().lower()
    if not _SHA256_RE.match(digest):
        raise UpdateError("清单 sha256 格式不正确")
    try:
        size = int(raw.get("size") or 0)
    except (TypeError, ValueError) as exc:
        raise UpdateError("清单 size 不是整数") from exc
    if size < 0:
        raise UpdateError("清单 size 不能为负")
    if size and size > DOWNLOAD_MAX_BYTES:
        raise UpdateError("安装包超过大小上限（%dMB）" % (DOWNLOAD_MAX_BYTES // 1024 // 1024))
    notes = str(raw.get("notes") or "")[:2000]
    return UpdateInfo(version=version, setup_url=setup_url, sha256=digest,
                      size=size, notes=notes)


def _github_release_info(raw, current_version: str, *, installed: bool) -> UpdateInfo | None:
    release = _load_json_object(raw)
    if release.get("draft") is not False or release.get("prerelease") is not False:
        raise UpdateError("GitHub 未返回正式发布版本")
    tag = release.get("tag_name")
    if not isinstance(tag, str) or not re.fullmatch(r"v[0-9]+(?:\.[0-9]+\.[0-9]+)?", tag):
        raise UpdateError("GitHub 发布标签格式不正确")
    version = tag[1:]
    if compare_versions(version, current_version) <= 0:
        return None

    filename = INSTALLER_FILENAME if installed else PORTABLE_FILENAME
    edition = "安装版" if installed else "绿色版"
    name = filename.format(version)
    url = f"https://github.com/{GITHUB_REPO}/releases/download/{tag}/{name}"
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise UpdateError("GitHub 发布缺少附件列表")
    asset = next((item for item in assets
                  if isinstance(item, dict) and item.get("name") == name), None)
    if asset is None or asset.get("state") != "uploaded":
        raise UpdateError(f"GitHub 发布缺少 Windows x64 {edition}附件 {name}")
    if asset.get("browser_download_url") != url:
        raise UpdateError(f"GitHub {edition}附件的下载地址不正确")

    size = asset.get("size")
    digest = asset.get("digest")
    if type(size) is not int or not 0 < size <= DOWNLOAD_MAX_BYTES:
        raise UpdateError(f"GitHub {edition}附件的大小无效")
    if not isinstance(digest, str) or not digest.startswith("sha256:"):
        raise UpdateError(f"GitHub {edition}附件缺少完整性信息")
    checksum = digest.removeprefix("sha256:").lower()
    if not _SHA256_RE.fullmatch(checksum):
        raise UpdateError(f"GitHub {edition}附件的完整性信息无效")
    notes = release.get("body")
    return UpdateInfo(version, url, checksum, size,
                      notes[:2000] if isinstance(notes, str) else "", portable=not installed)


def _build_opener(proxy: str | None = None):
    """构造 urllib opener：proxy 形如 http://127.0.0.1:<端口>；空则用系统默认。"""
    proxy = str(proxy or "").strip()
    if not proxy:
        return urllib.request.build_opener()
    handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    return urllib.request.build_opener(handler)


def _fetch(url: str, limit: int, timeout: float,
           proxy: str | None = None) -> bytes:
    if not _url_allowed(url):
        raise UpdateError("更新地址必须是 https（本机测试除外）")
    request = urllib.request.Request(url, headers={"User-Agent": "wechat-dl-updater/2.10"})
    try:
        with _build_opener(proxy).open(request, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise UpdateError("服务器返回 HTTP %s" % status)
            data = resp.read(limit + 1)
    except UpdateError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise UpdateError("网络请求失败：%s: %s" % (type(exc).__name__, exc)) from exc
    if len(data) > limit:
        raise UpdateError("响应内容过大")
    return data


def check_for_update(current_version: str, manifest_url: str,
                     timeout: float = TIMEOUT,
                     proxy: str | None = None) -> tuple[UpdateInfo | None, str]:
    """
    检查更新。返回 (info, "") 有新版本；(None, "") 已是最新；(None, 原因) 检查失败。
    绝不抛异常（GUI 可以直接展示第二个返回值）。
    """
    url = str(manifest_url or "").strip()
    if not url:
        return None, "未配置更新清单地址"
    try:
        raw = _fetch(url, MANIFEST_MAX_BYTES, timeout, proxy=proxy)
        if url == GITHUB_UPDATE_URL:
            return _github_release_info(raw, current_version, installed=is_installed()), ""
        info = validate_manifest(raw)
    except UpdateError as exc:
        logger.warning("检查更新失败：%s", exc)
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("检查更新出现意外错误：%s", exc)
        return None, "%s: %s" % (type(exc).__name__, exc)
    cmp = compare_versions(info.version, current_version)
    if cmp <= 0:
        return None, ""
    return info, ""


# ---------------------------------------------------------------------------
# 下载与校验
# ---------------------------------------------------------------------------
def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_update(info: UpdateInfo, dest_dir, progress_cb=None,
                   proxy: str | None = None) -> Path:
    """下载并验证更新包，完成后原子提交到缓存目录。"""
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    safe_version = re.sub(r"[^0-9A-Za-z._-]", "_", info.version) or "new"
    filename = (PORTABLE_FILENAME.format(safe_version) if info.portable
                else f"视频号采集器_Setup_v{safe_version}.exe")
    target = dest / filename
    try:
        if (target.is_file() and (not info.size or target.stat().st_size == info.size)
                and info.sha256 and file_sha256(target) == info.sha256):
            return target
    except OSError:
        pass

    if not _url_allowed(info.setup_url):
        raise UpdateError("下载地址必须是 https（本机测试除外）")
    request = urllib.request.Request(
        info.setup_url, headers={"User-Agent": "wechat-dl-updater/2.10"})
    received = 0
    tmp: Path | None = None
    try:
        with _build_opener(proxy).open(request, timeout=TIMEOUT) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise UpdateError("下载失败：HTTP %s" % status)
            total = int(resp.headers.get("Content-Length") or info.size or 0)
            if total > DOWNLOAD_MAX_BYTES:
                raise UpdateError("更新包超过大小上限")
            with tempfile.NamedTemporaryFile(mode="wb", dir=dest, prefix=target.name + ".",
                                             suffix=".part", delete=False) as fp:
                tmp = Path(fp.name)
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > DOWNLOAD_MAX_BYTES:
                        raise UpdateError("更新包超过大小上限")
                    fp.write(chunk)
                    if progress_cb is not None and total:
                        try:
                            progress_cb(int(received * 100 / total))
                        except Exception:  # noqa: BLE001
                            pass
        if info.size and received != info.size:
            raise UpdateError("下载大小不符：%d != %d" % (received, info.size))
        digest = file_sha256(tmp)
        if digest.lower() != info.sha256.lower():
            raise UpdateError("sha256 校验失败（下载包可能损坏或被篡改）")
        os.replace(tmp, target)
        logger.info("更新包已下载并通过校验：%s", target)
        return target
    except UpdateError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise UpdateError("下载失败：%s: %s" % (type(exc).__name__, exc)) from exc
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 安装
# ---------------------------------------------------------------------------
def is_installed(app_root=None) -> bool:
    """安装版判定：exe 同目录存在 Inno 的 unins000.exe（绿色版没有）。"""
    try:
        root = Path(app_root) if app_root else Path(sys.executable).resolve().parent
        return (root / "unins000.exe").is_file()
    except Exception:  # noqa: BLE001
        return False


def launch_installer(path, silent: bool = True) -> str:
    """启动安装器；成功返回空串，失败返回原因（绝不抛异常）。"""
    try:
        exe = Path(path)
        if not exe.exists():
            return "安装包不存在：%s" % exe
        args = [str(exe)]
        if silent:
            args += ["/SILENT", "/CLOSEAPPLICATIONS", "/NORESTART"]
        subprocess.Popen(args, close_fds=True)
        return ""
    except Exception as exc:  # noqa: BLE001
        return "%s: %s" % (type(exc).__name__, exc)


def cleanup_downloads(dest_dir, keep_latest: int = 2, *, keep_path=None) -> int:
    """清理旧更新包，优先保留本次已验证的包。"""
    try:
        dest = Path(dest_dir).resolve()
        files = [*dest.glob("视频号采集器_Setup_v*.exe"),
                 *dest.glob(PORTABLE_FILENAME.format("*"))]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        if keep_path is not None:
            current = Path(keep_path).resolve()
            if current not in files:
                return 0
            files.remove(current)
            keep_latest = max(0, keep_latest - 1)
        removed = 0
        for old in files[keep_latest:]:
            try:
                old.unlink()
                removed += 1
            except OSError:
                pass
        return removed
    except Exception:  # noqa: BLE001
        return 0
