# -*- coding: utf-8 -*-
"""文案库：批量预生成的标题/简介/话题存档，发布时直接取用。

- 存 sqlite（output_dir/copies.db），一个商品可以有多条不同文案
- 发布时 peek 一条「未使用」的；发布成功后 mark_used，避免同一套文案重复发
- 没库存时才现场调用 AI（并回写文案库）
"""
import json
import os
import sqlite3
import time

import app_settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS copies (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    pid        TEXT NOT NULL,
    title      TEXT NOT NULL,
    body       TEXT,
    tag_seeds  TEXT,
    engine     TEXT,
    model      TEXT,
    created_at TEXT,
    used_seq   INTEGER,
    used_vid   TEXT,
    used_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_pid ON copies(pid);
"""


def db_path(cfg):
    return os.path.join(cfg.get("output_dir") or app_settings.app_dir(),
                        "copies.db")


def _conn(cfg):
    p = db_path(cfg)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    c = sqlite3.connect(p)
    c.executescript(SCHEMA)
    return c


def add(cfg, pid, content, model=""):
    """存入一条文案，返回 id"""
    c = _conn(cfg)
    cur = c.execute(
        "INSERT INTO copies(pid,title,body,tag_seeds,engine,model,created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (str(pid), content.get("title", ""), content.get("desc", ""),
         json.dumps(content.get("tag_seeds") or [], ensure_ascii=False),
         content.get("engine", ""), model,
         time.strftime("%Y-%m-%d %H:%M:%S")))
    c.commit()
    rid = cur.lastrowid
    c.close()
    return rid


def peek(cfg, pid):
    """取一条还没用过的文案，没有返回 None。"""
    c = _conn(cfg)
    row = c.execute(
        "SELECT id,pid,title,body,tag_seeds,engine FROM copies "
        "WHERE pid=? AND used_at IS NULL ORDER BY id LIMIT 1",
        (str(pid),)).fetchone()
    c.close()
    if not row:
        return None
    return {"id": row[0], "pid": row[1], "title": row[2], "desc": row[3] or "",
            "tag_seeds": json.loads(row[4] or "[]"), "engine": row[5] or "lib"}


def mark_used(cfg, copy_id, seq=None, vid=None):
    c = _conn(cfg)
    c.execute("UPDATE copies SET used_seq=?, used_vid=?, used_at=? WHERE id=?",
              (seq, vid, time.strftime("%Y-%m-%d %H:%M:%S"), copy_id))
    c.commit()
    c.close()


def count(cfg, pid=None):
    """(可用条数, 总条数)"""
    c = _conn(cfg)
    if pid is None:
        a = c.execute("SELECT COUNT(*) FROM copies WHERE used_at IS NULL"
                      ).fetchone()[0]
        t = c.execute("SELECT COUNT(*) FROM copies").fetchone()[0]
    else:
        a = c.execute("SELECT COUNT(*) FROM copies WHERE pid=? AND used_at IS NULL",
                      (str(pid),)).fetchone()[0]
        t = c.execute("SELECT COUNT(*) FROM copies WHERE pid=?", (str(pid),)
                      ).fetchone()[0]
    c.close()
    return a, t


def stats(cfg):
    """{pid: (可用, 总数)}"""
    c = _conn(cfg)
    rows = c.execute(
        "SELECT pid, SUM(CASE WHEN used_at IS NULL THEN 1 ELSE 0 END), COUNT(*) "
        "FROM copies GROUP BY pid").fetchall()
    c.close()
    return {r[0]: (r[1] or 0, r[2]) for r in rows}


def list_all(cfg, limit=500):
    c = _conn(cfg)
    rows = c.execute(
        "SELECT id,pid,title,body,tag_seeds,engine,created_at,used_at FROM copies "
        "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    c.close()
    return [{"id": r[0], "pid": r[1], "title": r[2], "body": r[3],
             "tag_seeds": json.loads(r[4] or "[]"), "engine": r[5],
             "created_at": r[6], "used_at": r[7]} for r in rows]


def delete_id(cfg, copy_id):
    """按条删除一条文案（不管用没用）。返回是否删到。"""
    c = _conn(cfg)
    n = c.execute("DELETE FROM copies WHERE id=?", (copy_id,)).rowcount
    c.commit()
    c.close()
    return n > 0


def clear_unused(cfg, pid=None):
    c = _conn(cfg)
    if pid:
        n = c.execute("DELETE FROM copies WHERE pid=? AND used_at IS NULL",
                      (str(pid),)).rowcount
    else:
        n = c.execute("DELETE FROM copies WHERE used_at IS NULL").rowcount
    c.commit()
    c.close()
    return n


if __name__ == "__main__":
    cfg = app_settings.load_config()
    print("文案库:", db_path(cfg))
    print("统计:", stats(cfg))
