#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""字段规则外置（抗微信更新）。

微信用的是内存里的 JSON 字段名（decodeKey / url / urlToken / description /
nickname / videoPlayLen）。哪天微信升级改了字段，只改同目录的 compat.json，
不用改代码、不用重新打包：

    {
      "window_chars": 45000,
      "fields": {
        "decode_key": "\\"decodeKey\\"\\\\s*:\\\\s*\\"(\\\\d{1,20})\\"",
        "url": "...",
        "url_token": "...",
        "title": "...",
        "author": "...",
        "duration": "..."
      },
      "hosts_replace": {"旧域名": "新域名"}
    }

设计要点：
  * import 本模块不读文件、不抛异常，首次调用时才懒加载规则。
  * **按优先级加载**（v2.9.1 规则热更新）：
      1) `data/rules/compat_local.json`（用户手动覆盖，程序不改写）
      2) `data/rules/compat_remote.json`（规则热更新下载，带校验）
      3) 内置 `compat.json`（打包自带）
    前一个不存在/损坏时自动回退到下一个，全失败 → 内置 DEFAULT_RULES。
  * 编译后的正则带缓存；改完 json 调 reload() 即可热加载。
  * 所有公开函数持有模块级 RLock，扫描线程与界面线程可同时调用。

对外接口（scanner.py 接入时用）：
    get_compiled() -> {"decode_key": Pattern, "url": Pattern, ...}
    window_chars() -> 45000        # 命中点前后各取多少字符
    hosts_replace() -> {"wxapp.tc.qq.com": "finder.video.qq.com", ...}
    reload()                       # 改完规则文件后清缓存
    source() -> "local"/"remote"/"json"/"default"   # 给诊断页用
    active_path() -> 实际生效的规则文件路径（内置默认时为空串）
"""
from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

#: compat.json 的默认路径（与本模块同目录）
RULES_PATH: Path = Path(__file__).resolve().with_name("compat.json")

#: 字段 key 的固定顺序（scanner 依赖这些 key，缺一不可）
FIELD_NAMES: tuple[str, ...] = (
    "decode_key",
    "url",
    "url_token",
    "title",
    "author",
    "duration",
    "cover",
)

#: 内置默认规则：必须与现有 scanner.py 中的常量保持一致。
#: compat.json 丢失或损坏时靠它继续工作。
DEFAULT_RULES: dict = {
    "window_chars": 45000,
    "fields": {
        "decode_key": r'"decodeKey"\s*:\s*"(\d{1,20})"',
        "url": r'"url"\s*:\s*"(https?://[^"]{10,60}?/251/20302/stodownload\?[^"]{20,3000})"',
        "url_token": r'"urlToken"\s*:\s*"([^"]{0,3000})"',
        "title": r'"description"\s*:\s*"([^"]{0,200})"',
        "author": r'"nickname"\s*:\s*"([^"]{0,80})"',
        "duration": r'"videoPlayLen"\s*:\s*(\d{1,9})',
        "cover": r'"(?:coverUrl|fullCoverUrl|thumbUrl)"\s*:\s*"(https?://[^"]{10,2000})"',
    },
    "hosts_replace": {
        "wxapp.tc.qq.com": "finder.video.qq.com",
        "vweixinf.tc.qq.com": "finder.video.qq.com",
    },
}

_LOCK = threading.RLock()
_rules_cache: dict | None = None                     # 已归一化的规则
_compiled_cache: dict[str, re.Pattern] | None = None  # 编译后的正则
_source: str = "default"                              # local / remote / json / default
_active_path: str = ""                                # 实际生效的规则文件（default 时为空）


# ---------------------------------------------------------------------------
# 内部工具：拷贝 / 归一化 / 读文件（均假设调用方已持有 _LOCK 或不需要）
# ---------------------------------------------------------------------------
def _clone_rules(rules: dict) -> dict:
    """深拷贝一层规则，避免调用方改坏默认值/缓存。"""
    return {
        "window_chars": rules["window_chars"],
        "fields": dict(rules["fields"]),
        "hosts_replace": dict(rules["hosts_replace"]),
    }


def _normalize(raw: object) -> tuple[dict, list[str]]:
    """把读到的 JSON 归一化成完整规则：缺什么补默认值，并返回告警列表。

    只有"根节点不是 JSON 对象"才抛 ValueError；缺字段一律补默认值，不抛异常。
    """
    if not isinstance(raw, dict):
        raise ValueError("规则根节点必须是 JSON 对象")

    warns: list[str] = []
    rules = _clone_rules(DEFAULT_RULES)

    fields_raw = raw.get("fields")
    if not isinstance(fields_raw, dict):
        warns.append("缺少 fields 对象，全部字段回退内置默认规则")
    else:
        for name in FIELD_NAMES:
            pattern = fields_raw.get(name)
            if isinstance(pattern, str) and pattern:
                rules["fields"][name] = pattern
            else:
                warns.append("fields.%s 缺失或不是非空字符串，回退内置默认规则" % name)
        extra = [k for k in fields_raw if k not in FIELD_NAMES]
        if extra:
            warns.append("fields 存在未知字段 %r，已忽略" % (extra,))

    window = raw.get("window_chars")
    if window is None:
        warns.append("缺少 window_chars，回退内置默认值 %d" % DEFAULT_RULES["window_chars"])
    else:
        try:
            window_int = int(window)
        except (TypeError, ValueError):
            warns.append("window_chars 不是整数（%r），回退内置默认值" % (window,))
        else:
            if window_int <= 0:
                warns.append("window_chars 必须为正整数（%r），回退内置默认值" % (window_int,))
            else:
                rules["window_chars"] = window_int

    hosts_raw = raw.get("hosts_replace")
    if hosts_raw is None:
        warns.append("缺少 hosts_replace，回退内置默认值")
    elif not isinstance(hosts_raw, dict):
        warns.append("hosts_replace 不是 JSON 对象，回退内置默认值")
    else:
        hosts: dict[str, str] = {}
        bad = False
        for old, new in hosts_raw.items():
            if isinstance(old, str) and isinstance(new, str) and old and new:
                hosts[old] = new
            else:
                warns.append("hosts_replace 条目非法（%r: %r），整项回退内置默认值"
                             % (old, new))
                bad = True
                break
        if not bad:
            # 允许用户配空对象表示"不做域名替换"，这是合法配置
            rules["hosts_replace"] = hosts

    return rules, warns


def _read_rules_file(path: Path) -> dict:
    """读取并归一化一个规则文件；文件 I/O 或 JSON 语法错误会向上抛，由调用方兜底。"""
    # utf-8-sig：兼容用户用记事本编辑后带 BOM 的 compat.json（无 BOM 也照常读）
    with path.open("r", encoding="utf-8-sig") as fp:
        raw = json.load(fp)
    rules, warns = _normalize(raw)
    for msg in warns:
        logger.warning("兼容规则 %s：%s", path, msg)
    return rules


def _default_rules_copy() -> dict:
    return _clone_rules(DEFAULT_RULES)


def _candidate_rules_paths() -> list[tuple[str, Path]]:
    """
    规则文件候选列表（按优先级）：data/rules 下的本地覆盖 → 远程下载 → 内置 compat.json。

    data 目录取不到时只保留内置文件，保证任何环境下都能加载。
    """
    out: list[tuple[str, Path]] = []
    try:
        from .paths import data_dir
        base = data_dir()
        out.append(("local", base / "rules" / "compat_local.json"))
        out.append(("remote", base / "rules" / "compat_remote.json"))
    except Exception:  # noqa: BLE001 - 路径异常时只用内置
        pass
    out.append(("json", RULES_PATH))
    return out


def _ensure_loaded_locked() -> None:
    """懒加载规则（调用前必须已持有 _LOCK）：按 local → remote → 内置 顺序取第一个可用的。"""
    global _rules_cache, _source, _active_path
    if _rules_cache is not None:
        return
    for label, path in _candidate_rules_paths():
        if not path.exists():
            continue
        try:
            _rules_cache = _read_rules_file(path)
            _source = label
            _active_path = str(path)
            if label != "json":
                logger.info("已加载%s规则：%s", "本地覆盖" if label == "local" else "远程更新", path)
            return
        except (OSError, ValueError) as exc:
            logger.warning("规则文件读取或解析失败：%s（%s: %s），尝试下一来源",
                           path, type(exc).__name__, exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("加载规则出现意外错误：%s（%s: %s），尝试下一来源",
                           path, type(exc).__name__, exc)
    logger.warning("没有可用的规则文件，使用内置默认规则")
    _rules_cache = _default_rules_copy()
    _source = "default"
    _active_path = ""


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------
def load_rules(path: Path | None = None) -> dict:
    """读取字段规则；任何失败都回退内置默认值，绝不抛异常。

    path 为 None 时读 RULES_PATH 并使用缓存（改文件后请调 reload()）；
    显式传入 path 时按该文件现读现用，不影响默认缓存。
    """
    if path is not None:
        try:
            rules = _read_rules_file(Path(path))
        except FileNotFoundError:
            logger.warning("兼容规则文件不存在：%s，使用内置默认规则", path)
            rules = _default_rules_copy()
        except (OSError, ValueError) as exc:
            logger.warning("兼容规则文件读取或解析失败：%s（%s: %s），使用内置默认规则",
                           path, type(exc).__name__, exc)
            rules = _default_rules_copy()
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取兼容规则出现意外错误：%s（%s: %s），使用内置默认规则",
                           path, type(exc).__name__, exc)
            rules = _default_rules_copy()
        with _LOCK:
            return _clone_rules(rules)

    with _LOCK:
        _ensure_loaded_locked()
        assert _rules_cache is not None
        return _clone_rules(_rules_cache)


def get_compiled() -> dict[str, re.Pattern]:
    """返回编译后的字段正则字典（首次调用时编译并缓存）。

    单个 pattern 编译失败时回退到内置默认 pattern，不会抛异常。
    """
    global _compiled_cache
    with _LOCK:
        _ensure_loaded_locked()
        if _compiled_cache is None:
            rules = _rules_cache or _default_rules_copy()
            compiled: dict[str, re.Pattern] = {}
            for name in FIELD_NAMES:
                configured = rules["fields"].get(name) or DEFAULT_RULES["fields"][name]
                try:
                    compiled[name] = re.compile(configured)
                except re.error as exc:
                    logger.warning("字段 %s 的正则无法编译（%s），回退内置默认规则：%r",
                                   name, exc, configured)
                    compiled[name] = re.compile(DEFAULT_RULES["fields"][name])
                except Exception as exc:  # noqa: BLE001
                    logger.warning("字段 %s 的正则编译出现意外错误（%s: %s），回退内置默认规则",
                                   name, type(exc).__name__, exc)
                    compiled[name] = re.compile(DEFAULT_RULES["fields"][name])
            _compiled_cache = compiled
        return dict(_compiled_cache)


def window_chars() -> int:
    """扫描窗口大小：命中点前后各取多少字符（默认 45000）。"""
    with _LOCK:
        _ensure_loaded_locked()
        rules = _rules_cache or _default_rules_copy()
        return int(rules["window_chars"])


def hosts_replace() -> dict:
    """需要替换的域名映射（旧域名 -> 新域名），返回副本。"""
    with _LOCK:
        _ensure_loaded_locked()
        rules = _rules_cache or _default_rules_copy()
        return dict(rules["hosts_replace"])


def source() -> str:
    """上次加载的规则来源："local"（手动覆盖）/ "remote"（下载）/ "json"（内置）/ "default"。"""
    with _LOCK:
        _ensure_loaded_locked()
        return _source


def active_path() -> str:
    """实际生效的规则文件路径；使用内置默认规则时返回空串。"""
    with _LOCK:
        _ensure_loaded_locked()
        return _active_path


def reload() -> None:
    """清空规则与正则缓存，下次访问时按优先级重新读取（热加载）。"""
    global _rules_cache, _compiled_cache, _source, _active_path
    with _LOCK:
        _rules_cache = None
        _compiled_cache = None
        _source = "default"
        _active_path = ""
    logger.info("兼容规则缓存已清空，下次访问将按 local → remote → 内置 重新加载")
