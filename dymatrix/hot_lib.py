# -*- coding: utf-8 -*-
"""爆款商品发布 · 商品库（SQLite 持久化）。

页面「爆款商品发布」把批量商品ID 存进这里；后台执行器 hot_publish.py
按批次（采集素材 → 按账号发布类型发布（图文/视频）→ 千川建计划）推进并回写每个商品状态，
随时可停、下次继续，不会因为断线/重启丢进度。
"""
import os
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager

try:
    import app_settings
except ImportError:                       # 允许被单独 import（如测试脚本）
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import app_settings

STATES = ("pending", "collecting", "collected", "publishing",
          "done", "published", "no_material", "failed")
STATE_LABELS = {
    "pending": "待采集",
    "collecting": "采集中",
    "collected": "待发布",
    "publishing": "发布中",
    "done": "已完成",
    "published": "已发布·待补建",
    "no_material": "无素材·已跳过",
    "failed": "失败",
}
INFLIGHT = ("collecting", "publishing")
FINISHED = ("done", "published", "no_material", "failed")

SCHEMA = """
CREATE TABLE IF NOT EXISTS hot_items(
  pid TEXT PRIMARY KEY,
  title TEXT DEFAULT '',
  state TEXT DEFAULT 'pending',
  detail TEXT DEFAULT '',
  vid TEXT DEFAULT '',
  tries INTEGER DEFAULT 0,
  added_at TEXT DEFAULT '',
  updated_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS hot_kv(
  k TEXT PRIMARY KEY,
  v TEXT DEFAULT ''
);
"""


def db_path():
    return os.path.join(app_settings.data_dir(), "hot_publish.db")


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


_INIT_PATHS = set()
_INIT_LOCK = threading.Lock()


def _new_conn():
    """WAL + busy_timeout；schema 每个进程只初始化一次（多账号 worker 线程
    会同时 update_many，不能每次连接都 executescript 抢写锁）。初始化用独立
    连接、完成后再开业务连接，避免 WAL 切换时已有其它连接开着导致失败。"""
    p = db_path()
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
                                time.sleep(0.3)
                    finally:
                        c0.close()
                _INIT_PATHS.add(p)
    c = sqlite3.connect(p, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c


@contextmanager
def _conn():
    c = _new_conn()
    try:
        yield c
        c.commit()
    except Exception:
        try:
            c.rollback()
        except Exception:
            pass
        raise
    finally:
        c.close()


def _row(r):
    d = dict(r)
    d["state_label"] = STATE_LABELS.get(d.get("state"), d.get("state") or "")
    return d


def add_items(pids):
    """加入商品库（按商品ID去重）：只新增没加过的商品为 pending。
    已添加过的（不管什么状态：待采集/处理中/待发布/已完成/失败/无素材…）
    一律跳过，不重新打开、不重新采集；需要重试或补发请用页面上的
    「重试 / 补发选中」按钮。"""
    pids = [str(p).strip() for p in (pids or []) if str(p).strip()]
    added, skipped = [], []
    now = _now()
    with _conn() as c:
        for pid in pids:
            r = c.execute("SELECT state FROM hot_items WHERE pid=?",
                          (pid,)).fetchone()
            if r is not None:
                skipped.append(pid)
                continue
            c.execute(
                "INSERT INTO hot_items(pid,title,state,detail,vid,tries,"
                "added_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (pid, "", "pending", "已加入商品库，等待采集素材", "", 0,
                 now, now))
            added.append(pid)
    return {"added": added, "reopened": [], "skipped": skipped}


def get_item(pid):
    with _conn() as c:
        r = c.execute("SELECT * FROM hot_items WHERE pid=?",
                      (str(pid),)).fetchone()
    return _row(r) if r else None


def list_items():
    with _conn() as c:
        rows = c.execute(
            "SELECT pid,title,state,detail,vid,tries,added_at,updated_at "
            "FROM hot_items ORDER BY rowid").fetchall()
    return [_row(r) for r in rows]


def summary():
    out = {k: 0 for k in STATES}
    with _conn() as c:
        for r in c.execute("SELECT state, COUNT(*) n FROM hot_items "
                           "GROUP BY state"):
            if r["state"] in out:
                out[r["state"]] = int(r["n"])
    out["total"] = sum(out[k] for k in STATES)
    return out


def count_state(state):
    with _conn() as c:
        return int(c.execute("SELECT COUNT(*) FROM hot_items WHERE state=?",
                             (state,)).fetchone()[0])


def claim(state_from, state_to, limit, detail=""):
    """按入库顺序取最多 limit 个 state_from 的商品，原子改成 state_to。"""
    now = _now()
    out = []
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM hot_items WHERE state=? ORDER BY rowid LIMIT ?",
            (state_from, int(limit))).fetchall()
        for r in rows:
            tries = int(r["tries"] or 0) + 1
            c.execute(
                "UPDATE hot_items SET state=?, detail=?, tries=?, updated_at=? "
                "WHERE pid=? AND state=?",
                (state_to, detail, tries, now, r["pid"], state_from))
            d = dict(r)
            d.update(state=state_to, detail=detail, tries=tries,
                     updated_at=now)
            out.append(_row(d))
    return out


def update(pid, state=None, detail=None, vid=None, title=None):
    sets, args = [], []
    if state is not None:
        sets.append("state=?")
        args.append(state)
    if detail is not None:
        sets.append("detail=?")
        args.append(str(detail)[:800])
    if vid is not None:
        sets.append("vid=?")
        args.append(str(vid))
    if title is not None:
        sets.append("title=?")
        args.append(str(title)[:300])
    if not sets:
        return
    sets.append("updated_at=?")
    args.append(_now())
    args.append(str(pid))
    with _conn() as c:
        c.execute("UPDATE hot_items SET " + ", ".join(sets) + " WHERE pid=?",
                  args)


def update_many(pids, state=None, detail=None):
    for pid in pids or []:
        update(pid, state=state, detail=detail)


def reset_inflight():
    """把上次中断残留在「采集中/发布中」的条目退回待处理（可续跑）。"""
    now = _now()
    with _conn() as c:
        n1 = c.execute(
            "UPDATE hot_items SET state='pending', detail=?, updated_at=? "
            "WHERE state='collecting'",
            ("上次采集中断，等待重试", now)).rowcount
        n2 = c.execute(
            "UPDATE hot_items SET state='collected', detail=?, updated_at=? "
            "WHERE state='publishing'",
            ("上次发布中断，等待继续", now)).rowcount
    return {"collecting": int(n1 or 0), "publishing": int(n2 or 0)}


def retry_items(pids):
    """重试选中：失败/无素材/已完成等退回 pending 重新排队。
    「已发布·待补建」（需要千川补建，不是重新发抖音）与处理中的不支持。"""
    reset, skipped = [], []
    now = _now()
    with _conn() as c:
        for pid in pids or []:
            pid = str(pid)
            r = c.execute("SELECT state FROM hot_items WHERE pid=?",
                          (pid,)).fetchone()
            if r is None:
                continue
            st = r["state"]
            if st in INFLIGHT or st == "published":
                skipped.append({"pid": pid, "state": st})
                continue
            c.execute(
                "UPDATE hot_items SET state='pending', detail=?, vid='', "
                "updated_at=? WHERE pid=?",
                ("手动重试，等待处理", now, pid))
            reset.append(pid)
    return {"reset": reset, "skipped": skipped}


def delete_items(pids):
    deleted, skipped = [], []
    with _conn() as c:
        for pid in pids or []:
            pid = str(pid)
            r = c.execute("SELECT state FROM hot_items WHERE pid=?",
                          (pid,)).fetchone()
            if r is None:
                continue
            if r["state"] in INFLIGHT:
                skipped.append({"pid": pid, "state": r["state"]})
                continue
            c.execute("DELETE FROM hot_items WHERE pid=?", (pid,))
            deleted.append(pid)
    return {"deleted": deleted, "skipped": skipped}


def remove(pid):
    """无条件删除一个商品条目（「开始采集」确认无素材时用）。"""
    with _conn() as c:
        n = c.execute("DELETE FROM hot_items WHERE pid=?", (str(pid),)).rowcount
    return n > 0


def clear_items(scope="finished"):
    with _conn() as c:
        if scope == "all":
            n = c.execute(
                "DELETE FROM hot_items WHERE state NOT IN "
                "('collecting','publishing')").rowcount
        else:
            n = c.execute(
                "DELETE FROM hot_items WHERE state IN "
                "('done','published','no_material','failed')").rowcount
    return {"deleted": int(n or 0)}


def kv_get(k, default=""):
    try:
        with _conn() as c:
            r = c.execute("SELECT v FROM hot_kv WHERE k=?", (k,)).fetchone()
        return r["v"] if r else default
    except Exception:
        return default


def kv_set(k, v):
    with _conn() as c:
        c.execute(
            "INSERT INTO hot_kv(k,v) VALUES(?,?) "
            "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))
