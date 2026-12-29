# -*- coding: utf-8 -*-
"""文案库：批量预生成的标题/简介/话题存档，发布时直接取用。

- 存 sqlite（output_dir/copies.db），一个商品可以有多条不同文案
- 发布时 peek 一条「未使用」的；发布成功后 mark_used，避免同一套文案重复发
- 没库存时才现场调用 AI（并回写文案库）
"""
import json
import os
import sqlite3
import threading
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


_INIT_PATHS = set()
_INIT_LOCK = threading.Lock()


def _conn(cfg):
    """并发发布安全：WAL + busy_timeout，schema 每个进程只初始化一次
    （之前每次连接 executescript(SCHEMA) 会抢写锁）；初始化再加跨进程锁，
    避免多个 worker 同时建表/切 WAL 互相干扰。初始化用独立连接、完成后再
    打开业务连接（避免 WAL 切换时已有其它连接开着导致失败）。"""
    p = db_path(cfg)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if p not in _INIT_PATHS:
        with _INIT_LOCK:
            if p not in _INIT_PATHS:
                from flock_util import file_lock
                with file_lock(p + ".init.lock", timeout=180):
                    c0 = sqlite3.connect(p, timeout=30)
                    try:
                        c0.execute("PRAGMA busy_timeout=30000")
                        try:
                            c0.execute("PRAGMA journal_mode=WAL")
                        except Exception:
                            pass
                        for attempt in range(5):
                            try:
                                c0.executescript(SCHEMA)
                                break
                            except sqlite3.OperationalError:
                                if attempt == 4:
                                    raise
                                time.sleep(0.5)
                    finally:
                        c0.close()
                _INIT_PATHS.add(p)
    c = sqlite3.connect(p, timeout=30)
    c.execute("PRAGMA busy_timeout=30000")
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


def peek(cfg, pid, reserve_seq=None):
    """取一条还没用过的文案，没有返回 None。

    reserve_seq 给了时是「原子领取」：在同一个写事务里取出并立刻标记
    used_seq / used_at（used_vid 留空，发布成功后由 mark_used 补上）。
    并发发布同一商品时，不同账号不会拿到同一条文案（谁先领谁得，其余
    返回 None 由调用方现场 AI 生成新文案）。
    """
    c = _conn(cfg)
    try:
        if reserve_seq is not None:
            c.isolation_level = None
            c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT id,pid,title,body,tag_seeds,engine FROM copies "
            "WHERE pid=? AND used_at IS NULL ORDER BY id LIMIT 1",
            (str(pid),)).fetchone()
        if reserve_seq is not None:
            if row:
                c.execute(
                    "UPDATE copies SET used_seq=?, used_vid='', used_at=? "
                    "WHERE id=? AND used_at IS NULL",
                    (reserve_seq, time.strftime("%Y-%m-%d %H:%M:%S"),
                     row[0]))
                c.execute("COMMIT")
            else:
                c.execute("ROLLBACK")
    finally:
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
