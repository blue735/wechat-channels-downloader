#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地索引：去重、状态、路径（SQLite）"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

from .scanner import MediaItem

SCHEMA = """
CREATE TABLE IF NOT EXISTS items(
    media_id   TEXT PRIMARY KEY,
    url        TEXT NOT NULL,
    decode_key TEXT NOT NULL,
    title      TEXT,
    author     TEXT,
    duration   INTEGER DEFAULT 0,
    size       INTEGER DEFAULT 0,
    status     TEXT,
    path       TEXT,
    discovered REAL,
    cover_url  TEXT
);
CREATE TABLE IF NOT EXISTS ignored(
    media_id TEXT PRIMARY KEY,
    ts       REAL
)
"""

FIELDS = ("url", "decode_key", "title", "author", "duration", "size",
          "status", "path", "discovered", "cover_url")

_SELECT = ("SELECT media_id,url,decode_key,title,author,duration,size,status,"
           "path,discovered,cover_url,feed_id,error FROM items")


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self._migrate()

    def _migrate(self) -> None:
        """老版本索引自动补列"""
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(items)")]
        if "cover_url" not in cols:
            self.conn.execute("ALTER TABLE items ADD COLUMN cover_url TEXT")
            self.conn.commit()
        if "feed_id" not in cols:
            self.conn.execute("ALTER TABLE items ADD COLUMN feed_id TEXT")
            self.conn.commit()
        if "error" not in cols:
            self.conn.execute("ALTER TABLE items ADD COLUMN error TEXT")
            self.conn.commit()

    def add(self, item: MediaItem) -> bool:
        """返回是否是新记录"""
        with self._lock:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO items(media_id,url,decode_key,title,author,"
                "duration,size,status,path,discovered,cover_url,feed_id,error) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (item.media_id, item.url, item.decode_key, item.title, item.author,
                 item.duration, item.size, item.status, item.path, item.discovered,
                 item.cover_url, item.feed_id, item.error))
            self.conn.commit()
            return cur.rowcount > 0

    def update(self, media_id: str, **kw) -> None:
        if not kw:
            return
        sets = ", ".join(f"{k}=?" for k in kw)
        with self._lock:
            self.conn.execute(f"UPDATE items SET {sets} WHERE media_id=?",
                              (*kw.values(), media_id))
            self.conn.commit()

    def touch_url(self, media_id: str, url: str) -> None:
        """同一作品重新播放后地址会变，保留最新的可用地址"""
        with self._lock:
            self.conn.execute("UPDATE items SET url=? WHERE media_id=?", (url, media_id))
            self.conn.commit()

    def all(self) -> list[MediaItem]:
        with self._lock:
            rows = self.conn.execute(_SELECT + " ORDER BY discovered DESC").fetchall()
        return [MediaItem(*r) for r in rows]

    def get(self, media_id: str) -> MediaItem | None:
        with self._lock:
            r = self.conn.execute(_SELECT + " WHERE media_id=?",
                                  (media_id,)).fetchone()
        return MediaItem(*r) if r else None

    def delete(self, media_id: str) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM items WHERE media_id=?", (media_id,))
            self.conn.commit()

    def stats(self) -> dict:
        with self._lock:
            cur = self.conn.execute("SELECT status, COUNT(*) FROM items GROUP BY status")
            return dict(cur.fetchall())

    # ---- 忽略名单：清掉的作品不再被扫描重新发现 ----

    def ignored_ids(self) -> set[str]:
        with self._lock:
            rows = self.conn.execute("SELECT media_id FROM ignored").fetchall()
        return {r[0] for r in rows}

    def ignore_many(self, media_ids: list[str]) -> int:
        if not media_ids:
            return 0
        now = time.time()
        with self._lock:
            self.conn.executemany(
                "INSERT OR REPLACE INTO ignored(media_id, ts) VALUES(?,?)",
                [(m, now) for m in media_ids])
            self.conn.commit()
        return len(media_ids)

    def unignore_all(self) -> int:
        with self._lock:
            cur = self.conn.execute("DELETE FROM ignored")
            self.conn.commit()
            return cur.rowcount

    def delete_many(self, media_ids: list[str]) -> int:
        if not media_ids:
            return 0
        with self._lock:
            self.conn.executemany("DELETE FROM items WHERE media_id=?", 
                                  [(m,) for m in media_ids])
            self.conn.commit()
        return len(media_ids)

    def clear_items(self) -> int:
        with self._lock:
            cur = self.conn.execute("DELETE FROM items")
            self.conn.commit()
            return cur.rowcount

    def purge_unfinished(self) -> int:
        """删掉没有完成的记录（待下载/失败等），只保留已下载的，用于每次启动时保持列表干净"""
        with self._lock:
            cur = self.conn.execute("DELETE FROM items WHERE status <> '已完成'")
            self.conn.commit()
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            try:
                self.conn.close()
            except Exception:  # noqa: BLE001
                pass

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
