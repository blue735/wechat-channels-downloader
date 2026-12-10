#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
规则热更新（v2.9.1）：从静态 URL 拉取 compat.json → 严格校验 → 原子安装 → 热加载。

设计约束（用户/审查要求）：
  * 不需要服务器：任何静态文件托管（GitHub raw / Gitee / 对象存储）都行；
  * 规则只当数据：不执行代码，正则必须能编译，字段/长度/数量全部限死；
  * 只允许 https（本机 127.0.0.1/localhost 例外，便于测试）；
  * 任何失败都保留上一版可用规则，静默回退，绝不把程序搞崩；
  * 优先级：data/rules/compat_local.json（手动覆盖）> data/rules/compat_remote.json（下载）> 内置 compat.json

文件布局：
    data/rules/compat_remote.json   下载的规则（原子写，保留 .prev 备份）
    data/rules/compat_remote.prev.json
    data/rules/compat_local.json    用户手动覆盖（程序永不改写）
    data/rules/meta.json            最近检查时间/结果/来源，用于每日节流与诊断
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.request
from pathlib import Path

from . import compat

logger = logging.getLogger(__name__)

GITHUB_RULES_URL = (
    "https://raw.githubusercontent.com/blue735/wechat-channels-downloader/main/updates/compat.json"
)
DEFAULT_INTERVAL = 24 * 3600.0     # 每天最多自动检查一次
FETCH_TIMEOUT = 8.0
MAX_BYTES = 256 * 1024             # 规则文件上限 256KB
MIN_WINDOW = 1_000
MAX_WINDOW = 2_000_000
MAX_PATTERN_LEN = 600              # 单个正则最大长度
MAX_HOSTS = 50
META_NAME = "meta.json"
REMOTE_NAME = "compat_remote.json"
LOCAL_NAME = "compat_local.json"
_LOCK = threading.RLock()


class RuleUpdateError(RuntimeError):
    """规则拉取/校验失败（内部用，不抛给界面）"""


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------
def rules_dir(data_dir) -> Path:
    return Path(data_dir) / "rules"


def remote_path(data_dir) -> Path:
    return rules_dir(data_dir) / REMOTE_NAME


def local_path(data_dir) -> Path:
    return rules_dir(data_dir) / LOCAL_NAME


def meta_path(data_dir) -> Path:
    return rules_dir(data_dir) / META_NAME


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------
def validate_rules(raw) -> dict:
    """
    校验并归一化规则：返回 {"window_chars","fields","hosts_replace","rules_version"}。

    任何不合法都抛 RuleUpdateError（由调用方转成状态，不向界面抛）。
    只接受白名单结构，未知键忽略并记日志。
    """
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise RuleUpdateError("规则文件不是 UTF-8 编码：%s" % exc) from exc
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuleUpdateError("规则不是合法 JSON：%s" % exc) from exc
    if not isinstance(raw, dict):
        raise RuleUpdateError("规则根节点必须是 JSON 对象")

    fields_raw = raw.get("fields")
    if not isinstance(fields_raw, dict):
        raise RuleUpdateError("缺少 fields 对象")
    fields: dict[str, str] = {}
    for name in compat.FIELD_NAMES:
        pattern = fields_raw.get(name)
        if not isinstance(pattern, str) or not pattern.strip():
            raise RuleUpdateError("缺少必填字段 fields.%s" % name)
        if len(pattern) > MAX_PATTERN_LEN:
            raise RuleUpdateError("fields.%s 正则过长（>%d 字符）" % (name, MAX_PATTERN_LEN))
        try:
            re.compile(pattern)
        except re.error as exc:
            raise RuleUpdateError("fields.%s 正则无法编译：%s" % (name, exc)) from exc
        fields[name] = pattern.strip()
    extra = sorted(k for k in fields_raw if k not in compat.FIELD_NAMES)
    if extra:
        logger.warning("规则包含未知字段 %r，已忽略", extra)

    window_raw = raw.get("window_chars", compat.DEFAULT_RULES["window_chars"])
    try:
        window = int(window_raw)
    except (TypeError, ValueError) as exc:
        raise RuleUpdateError("window_chars 不是整数") from exc
    if not (MIN_WINDOW <= window <= MAX_WINDOW):
        raise RuleUpdateError("window_chars 超出范围（%d~%d）" % (MIN_WINDOW, MAX_WINDOW))

    hosts_raw = raw.get("hosts_replace", {})
    if not isinstance(hosts_raw, dict):
        raise RuleUpdateError("hosts_replace 必须是对象")
    if len(hosts_raw) > MAX_HOSTS:
        raise RuleUpdateError("hosts_replace 条目过多（>%d）" % MAX_HOSTS)
    hosts: dict[str, str] = {}
    for old, new in hosts_raw.items():
        if not (isinstance(old, str) and isinstance(new, str) and old and new):
            raise RuleUpdateError("hosts_replace 条目非法：%r -> %r" % (old, new))
        if len(old) > 200 or len(new) > 200:
            raise RuleUpdateError("hosts_replace 域名过长")
        hosts[old] = new

    version_raw = raw.get("rules_version", 0)
    try:
        rules_version = int(version_raw or 0)
    except (TypeError, ValueError) as exc:
        raise RuleUpdateError("rules_version 不是整数") from exc
    if rules_version < 0:
        raise RuleUpdateError("rules_version 不能为负")

    return {
        "window_chars": window,
        "fields": fields,
        "hosts_replace": hosts,
        "rules_version": rules_version,
    }


# ---------------------------------------------------------------------------
# 拉取
# ---------------------------------------------------------------------------
def _url_allowed(url: str) -> bool:
    lowered = str(url or "").strip().lower()
    if lowered.startswith("https://"):
        return True
    # 本机测试/内网镜像：只允许 127.0.0.1 / localhost 的 http
    if lowered.startswith("http://"):
        host = lowered[len("http://"):].split("/", 1)[0].split(":", 1)[0]
        return host in ("127.0.0.1", "localhost", "::1")
    return False


def _build_opener(proxy: str | None = None):
    """构造 urllib opener：proxy 形如 http://127.0.0.1:<端口>；空则用系统默认。"""
    proxy = str(proxy or "").strip()
    if not proxy:
        return urllib.request.build_opener()
    handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    return urllib.request.build_opener(handler)


def fetch_rules(url: str, timeout: float = FETCH_TIMEOUT,
                proxy: str | None = None) -> bytes:
    """下载规则原文；拒绝非 https（本机例外）、超大文件、非 200。"""
    if not _url_allowed(url):
        raise RuleUpdateError("规则地址必须使用 https（本机 localhost 除外）")
    request = urllib.request.Request(
        url, headers={"User-Agent": "wechat-dl-rules-updater/2.9.1"})
    try:
        with _build_opener(proxy).open(request, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise RuleUpdateError("规则服务器返回 HTTP %s" % status)
            data = resp.read(MAX_BYTES + 1)
    except RuleUpdateError:
        raise
    except Exception as exc:  # noqa: BLE001 - 网络错误一律转成可读原因
        raise RuleUpdateError("下载失败：%s: %s" % (type(exc).__name__, exc)) from exc
    if len(data) > MAX_BYTES:
        raise RuleUpdateError("规则文件过大（>%dKB）" % (MAX_BYTES // 1024))
    if not data.strip():
        raise RuleUpdateError("规则文件为空")
    return data


# ---------------------------------------------------------------------------
# 安装 / 元数据
# ---------------------------------------------------------------------------
def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def load_meta(data_dir) -> dict:
    try:
        raw = json.loads(meta_path(data_dir).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_meta(data_dir, updates: dict) -> dict:
    meta = load_meta(data_dir)
    meta.update(updates)
    try:
        _atomic_write(meta_path(data_dir), json.dumps(meta, ensure_ascii=False, indent=2))
    except OSError:
        logger.warning("写入规则元数据失败", exc_info=True)
    return meta


def install_rules(data_dir, rules: dict, source_url: str = "") -> dict:
    """把已校验的规则写入 data/rules/compat_remote.json（原子写 + 保留上一版）。"""
    target = remote_path(data_dir)
    payload = {
        "window_chars": rules["window_chars"],
        "fields": rules["fields"],
        "hosts_replace": rules["hosts_replace"],
        "rules_version": rules.get("rules_version", 0),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    with _LOCK:
        old_text = None
        if target.exists():
            try:
                old_text = target.read_text(encoding="utf-8")
            except OSError:
                old_text = None
        if old_text is not None:
            try:
                _atomic_write(target.with_name(REMOTE_NAME.replace(".json", ".prev.json")),
                              old_text)
            except OSError:
                pass
        _atomic_write(target, text)
    return {"sha256": digest, "bytes": len(text.encode("utf-8"))}


def _sha256_of(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def check_and_update(data_dir, url=None, force: bool = False,
                     now: float | None = None,
                     fetcher=None, proxy: str | None = None) -> dict:
    """
    检查并更新规则（可直接在后台线程调用，绝不抛异常）。

    返回状态字典：{ok, status, message, rules_version, sha256, url, checked_ts}
    status ∈ ok_updated / ok_unchanged / skipped_interval / not_configured / error
    """
    now = time.time() if now is None else float(now)
    urls = [u for u in ([url] if isinstance(url, str) else list(url or [])) if u]
    status: dict = {"ok": False, "status": "not_configured", "message": "未配置规则更新地址",
                    "rules_version": 0, "sha256": "", "url": "", "checked_ts": now}
    if not urls:
        return status

    meta = load_meta(data_dir)
    last_check = float(meta.get("checked_ts") or 0.0)
    if not force and last_check and (now - last_check) < DEFAULT_INTERVAL:
        return {"ok": True, "status": "skipped_interval",
                "message": "距上次检查不足 24 小时，跳过",
                "rules_version": int(meta.get("rules_version") or 0),
                "sha256": str(meta.get("sha256") or ""),
                "url": str(meta.get("url") or ""), "checked_ts": last_check}

    last_error = ""
    for candidate_url in urls:
        try:
            raw = (fetcher or (lambda u: fetch_rules(u, proxy=proxy)))(candidate_url)
            rules = validate_rules(raw)
            install = install_rules(data_dir, rules, candidate_url)
            unchanged = bool(meta.get("sha256")) and install["sha256"] == meta.get("sha256")
            _save_meta(data_dir, {
                "checked_ts": now, "url": candidate_url,
                "rules_version": rules.get("rules_version", 0),
                "sha256": install["sha256"], "result": "ok" if not unchanged else "unchanged",
                "error": "",
            })
            try:
                compat.reload()
            except Exception:  # noqa: BLE001
                logger.warning("规则热加载失败，将在下次扫描时重试", exc_info=True)
            logger.info("规则更新成功（%s，version=%s，sha256=%s…）",
                        candidate_url, rules.get("rules_version", 0),
                        install["sha256"][:12])
            return {"ok": True,
                    "status": "ok_unchanged" if unchanged else "ok_updated",
                    "message": "规则已是最新" if unchanged else "规则已更新",
                    "rules_version": rules.get("rules_version", 0),
                    "sha256": install["sha256"], "url": candidate_url,
                    "checked_ts": now}
        except RuleUpdateError as exc:
            last_error = str(exc)
            logger.warning("规则更新失败（%s）：%s", candidate_url, exc)
        except Exception as exc:  # noqa: BLE001
            last_error = "%s: %s" % (type(exc).__name__, exc)
            logger.warning("规则更新出现意外错误（%s）：%s", candidate_url, exc)

    _save_meta(data_dir, {"checked_ts": now, "result": "error", "error": last_error,
                          "url": urls[-1]})
    return {"ok": False, "status": "error", "message": last_error or "规则更新失败",
            "rules_version": int(meta.get("rules_version") or 0),
            "sha256": str(meta.get("sha256") or ""), "url": urls[-1],
            "checked_ts": now}


def status(data_dir) -> dict:
    """诊断用：当前生效的规则文件/来源 + 最近检查状态。"""
    info = {
        "active_source": compat.source(),
        "active_path": compat.active_path(),
        "local_exists": local_path(data_dir).exists(),
        "remote_exists": remote_path(data_dir).exists(),
        "remote_sha256": _sha256_of(remote_path(data_dir)),
    }
    info.update(load_meta(data_dir))
    return info
