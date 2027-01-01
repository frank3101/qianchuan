# -*- coding: utf-8 -*-
"""任务台账：SQLite 持久化，可导出 Excel"""
import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager

try:
    import app_settings
    BASE = app_settings.app_dir()
except ImportError:
    BASE = os.path.dirname(os.path.abspath(__file__))

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(
  seq INTEGER PRIMARY KEY,
  name TEXT,
  user_data_dir TEXT,
  douyin_id TEXT DEFAULT '',
  nickname TEXT DEFAULT '',
  fans INTEGER,
  fans_source TEXT DEFAULT '',
  publish_count INTEGER,
  status TEXT DEFAULT '待采集粉丝数',
  current_step TEXT DEFAULT '',
  published_video_ids TEXT DEFAULT '[]',
  qc_plan_ids TEXT DEFAULT '[]',
  last_run TEXT DEFAULT '',
  error TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS run_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  seq INTEGER,
  step TEXT,
  ok INTEGER,
  detail TEXT
);
CREATE TABLE IF NOT EXISTS products(
  pid TEXT PRIMARY KEY,
  fx_video TEXT DEFAULT '',
  video_count INTEGER DEFAULT 0,
  fx_used_count INTEGER DEFAULT 0,
  last_used TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS qc_ignore(
  seq INTEGER,
  pid TEXT,
  ts TEXT,
  note TEXT DEFAULT '',
  PRIMARY KEY(seq,pid)
);
CREATE TABLE IF NOT EXISTS qc_redo(
  seq INTEGER,
  pid TEXT,
  ts TEXT,
  note TEXT DEFAULT '',
  PRIMARY KEY(seq,pid)
);
CREATE TABLE IF NOT EXISTS qc_deleted(
  seq INTEGER,
  pid TEXT,
  ts TEXT,
  note TEXT DEFAULT '',
  PRIMARY KEY(seq,pid)
);
CREATE TABLE IF NOT EXISTS alloc_reserve(
  pid TEXT,
  seq INTEGER,
  ts REAL,
  PRIMARY KEY(pid, seq)
);
"""

# 已存在的旧库需要补列
_EXTRA_COLS = {
    "fans_updated": "TEXT DEFAULT ''",
    "manual_count": "INTEGER",
    "extra_today": "INTEGER DEFAULT 0",        # 今日手动已发登记（软件外发的）
    "extra_today_date": "TEXT DEFAULT ''",     # 登记日期（隔天自动失效）
}

# products 表动态补列（2026-12-01 特效视频轮换：记录该商品发过哪些特效视频）
_PRODUCT_EXTRA_COLS = {
    "used_fx": "TEXT DEFAULT '[]'",
}


class Ledger:
    def __init__(self, cfg):
        self.path = os.path.join(BASE, cfg.get("db_file", "ledger.db"))
        self._ensure()

    def _new_conn(self):
        """并发发布（多账号 worker 同时写台账）：WAL + 30s 忙等，避免
        database is locked；所有连接统一走这里。"""
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            c.execute("PRAGMA busy_timeout=30000")
        except Exception:
            pass
        return c

    def _ensure(self):
        # 建表 / 补列 / 开 WAL 只在每个进程第一次建 Ledger 时做一次；
        # 之前每次 conn() 都 executescript(SCHEMA) 会写锁，多 worker 并发必抢。
        # 再加跨进程初始化锁：几个账号 worker 同时启动时排队建表/补列，
        # 避免同时 ALTER TABLE 撞「duplicate column / 写锁」报错。
        from flock_util import file_lock
        with file_lock(self.path + ".init.lock", timeout=180):
            c = self._new_conn()
            try:
                try:
                    c.execute("PRAGMA journal_mode=WAL")
                except Exception:
                    pass
                for attempt in range(5):
                    try:
                        c.executescript(SCHEMA)
                        break
                    except sqlite3.OperationalError:
                        if attempt == 4:
                            raise
                        time.sleep(0.5)
                for table, extras in (("accounts", _EXTRA_COLS),
                                      ("products", _PRODUCT_EXTRA_COLS)):
                    cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
                    for col, ddl in extras.items():
                        if col not in cols:
                            try:
                                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                                c.commit()
                            except sqlite3.OperationalError as e:
                                # 另一个进程刚好同时补了同一列：忽略
                                if "duplicate column" not in str(e).lower():
                                    raise
            finally:
                c.close()

    @contextmanager
    def conn(self):
        c = self._new_conn()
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

    def sync_accounts(self, accounts):
        with self.conn() as c:
            for a in accounts:
                c.execute(
                    "INSERT INTO accounts(seq,name,user_data_dir) VALUES(?,?,?) "
                    "ON CONFLICT(seq) DO UPDATE SET name=excluded.name, "
                    "user_data_dir=excluded.user_data_dir",
                    (a["seq"], a["name"], a["user_data_dir"]))

    def update(self, seq, **kw):
        if not kw:
            return
        cols = ",".join(f"{k}=?" for k in kw)
        with self.conn() as c:
            c.execute(f"UPDATE accounts SET {cols} WHERE seq=?",
                      (*kw.values(), seq))

    def get(self, seq):
        with self.conn() as c:
            r = c.execute("SELECT * FROM accounts WHERE seq=?", (seq,)).fetchone()
            return dict(r) if r else None

    def all(self):
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM accounts ORDER BY seq")]

    # ------------------------------------------------ 今日手动已发登记
    def set_extra_today(self, seq, n):
        """登记该号今天在软件外已发的条数（只对今天有效，隔天自动失效）。
        用 upsert 而非 UPDATE：迁移/清库后账号可能还没同步进台账，
        避免 UPDATE 影响 0 行导致「点了存却没反应」。"""
        n = max(0, int(n or 0))
        day = time.strftime("%Y-%m-%d")
        with self.conn() as c:
            c.execute(
                "INSERT INTO accounts(seq,extra_today,extra_today_date) "
                "VALUES(?,?,?) ON CONFLICT(seq) DO UPDATE SET "
                "extra_today=excluded.extra_today, "
                "extra_today_date=excluded.extra_today_date",
                (seq, n, day))

    def extra_today(self, seq):
        """该号今天登记的手动已发条数；登记日期不是今天则视为 0"""
        r = self.get(seq) or {}
        if (r.get("extra_today_date") or "") != time.strftime("%Y-%m-%d"):
            return 0
        try:
            return int(r.get("extra_today") or 0)
        except (TypeError, ValueError):
            return 0

    def published_today(self, seq):
        """今天该号通过软件真实发布的抖音作品数（视频+图文，不含演练）"""
        try:
            with self.conn() as c:
                rows = [r[0] or "" for r in c.execute(
                    "SELECT detail FROM run_log WHERE seq=? AND "
                    "step IN ('step1_publish','step1_image_publish') AND ok=1 AND "
                    "date(ts)=date('now','localtime')", (seq,))]
        except Exception:
            return 0
        return sum(1 for d in rows if not d.startswith("[演练]"))

    def record_cart_add(self, seq, pid):
        """记录一次成功添加购物车（健康分账号受日/周次数限制）。"""
        self.log(seq, "step1_cart_add", True, str(pid))

    def _cart_log_count(self, seq, where="", params=()):
        try:
            with self.conn() as c:
                return int(c.execute(
                    "SELECT COUNT(*) FROM run_log WHERE seq=? AND "
                    "step='step1_cart_add' AND ok=1 " + where,
                    (seq, *params)).fetchone()[0])
        except Exception:
            return 0

    def _published_count_since(self, seq, where="", params=()):
        try:
            with self.conn() as c:
                rows = [r[0] or "" for r in c.execute(
                    "SELECT detail FROM run_log WHERE seq=? AND "
                    "step IN ('step1_publish','step1_image_publish') AND ok=1 " + where,
                    (seq, *params))]
        except Exception:
            return 0
        return sum(1 for d in rows if not d.startswith("[演练]"))

    def cart_usage(self, seq):
        """返回健康分账号购物车用量：(今日, 本周)。

        周配额按自然周计算（周一 00:00 重置）。新流程在购物车真正添加成功后
        记 step1_cart_add；旧数据没有该日志，用真实发布成功数兜底（能发布成功
        的作品必然已完成挂车）。两者取较大值，避免同一次“挂车后发布成功”
        被重复计数。
        """
        today_cart = self._cart_log_count(
            seq, "AND date(ts)=date('now','localtime')")
        week_cart = self._cart_log_count(
            seq, "AND datetime(ts)>=datetime('now','localtime',"
                 "'weekday 0','-6 days')")
        today_pub = self.published_today(seq)
        week_pub = self._published_count_since(
            seq, "AND datetime(ts)>=datetime('now','localtime',"
                 "'weekday 0','-6 days')")
        return max(today_cart, today_pub), max(week_cart, week_pub)

    def query(self, sql, params=()):
        """只读查询，返回第一行的第0列或 None"""
        with self.conn() as c:
            r = c.execute(sql, params).fetchone()
            return tuple(r) if r else None

    def log(self, seq, step, ok, detail=""):
        with self.conn() as c:
            c.execute("INSERT INTO run_log(ts,seq,step,ok,detail) VALUES(?,?,?,?,?)",
                      (time.strftime("%Y-%m-%d %H:%M:%S"), seq, step,
                       1 if ok else 0, str(detail)[:500]))

    def last_log_id(self):
        """当前最后一条日志 id —— 做「本次运行」汇总的起点"""
        with self.conn() as c:
            r = c.execute("SELECT MAX(id) AS m FROM run_log").fetchone()
        return (r["m"] or 0) if r else 0

    def logs_since(self, since_id, seq=None):
        """取 id > since_id 的日志（本次运行产生的），按时间顺序"""
        with self.conn() as c:
            if seq is None:
                rows = c.execute(
                    "SELECT ts,seq,step,ok,detail FROM run_log "
                    "WHERE id>? ORDER BY id", (since_id,)).fetchall()
            else:
                rows = c.execute(
                    "SELECT ts,seq,step,ok,detail FROM run_log "
                    "WHERE id>? AND seq=? ORDER BY id",
                    (since_id, seq)).fetchall()
        return [dict(r) for r in rows]

    def sync_products(self, products):
        """products: [{"pid","fx_video","video_count"}]"""
        with self.conn() as c:
            for p in products:
                c.execute(
                    "INSERT INTO products(pid,fx_video,video_count) VALUES(?,?,?) "
                    "ON CONFLICT(pid) DO UPDATE SET fx_video=excluded.fx_video, "
                    "video_count=excluded.video_count",
                    (p["pid"], p["fx_video"], p["video_count"]))

    def used_pids(self, seq):
        """该账号历史上发布成功过的商品编号（演练不算，含白天视频/图文+夜间补发）。
        用于分配时优先跳过：一个商品这个号发过了，就让给下一个号。"""
        out = set()
        try:
            with self.conn() as c:
                for (detail,) in c.execute(
                        "SELECT detail FROM run_log WHERE seq=? AND "
                        "step IN ('step1_publish','step1_image_publish',"
                        "'step1_night_publish') AND ok=1",
                        (seq,)):
                    detail = detail or ""
                    if detail.startswith("[演练]"):
                        continue
                    m = re.match(r"(\d{8,25})\s", detail)
                    if m:
                        out.add(m.group(1))
        except Exception:
            pass
        return out

    def published_map(self):
        """{pid: [seq,...]} 各商品被哪些账号真实发布过（演练不算，去重保序，含夜间补发）"""
        out = {}
        try:
            with self.conn() as c:
                for seq, detail in c.execute(
                        "SELECT seq, detail FROM run_log WHERE "
                        "step IN ('step1_publish','step1_image_publish',"
                        "'step1_night_publish') "
                        "AND ok=1 ORDER BY id"):
                    detail = detail or ""
                    if detail.startswith("[演练]"):
                        continue
                    m = re.match(r"(\d{8,25})\s", detail)
                    if m:
                        lst = out.setdefault(m.group(1), [])
                        if seq not in lst:
                            lst.append(seq)
        except Exception:
            pass
        return out

    def alloc_products(self, count, valid=None, avoid=None,
                       pub_map=None, max_pubs=3, reserve_seq=None,
                       reserve_ttl=6 * 3600):
        """按「发布过的账号数」从少到多分配商品，其次全局使用次数。
        valid: 可用的 pid 白名单（素材目录已消失的不再占用名额）
        avoid: 该账号已发过的 pid，优先跳过（商品池不够发时才回补旧的）
        pub_map: {pid: [seq,...]} 各商品被哪些账号发过（published_map）。
                 发布账号数已达 max_pubs 的商品排到最后——池子不够发
                 才轮到它们，保证每条作品最多被 max_pubs 个号发、
                 没发过/发得少的作品优先。
        reserve_seq: 多账号并行发布时传本账号 seq：分配结果写入
                 alloc_reserve 预约表（跨进程互斥）；其他并发账号分配时
                 把「别人已预约、还没发布完」的商品也算作已占用一个账号名额，
                 避免两个号同时选中同一批商品；账号跑完 clear_reserve(seq)。
        """
        if valid is not None and not valid:
            return []
        from flock_util import file_lock
        # 跨进程互斥：读 pub_map/预约 → 选品 → 写预约 必须原子
        with file_lock(self.path + ".alloc.lock", timeout=120):
            with self.conn() as c:
                where, params = "", []
                if valid is not None:
                    where = ("WHERE pid IN ("
                             + ",".join("?" for _ in valid) + ") ")
                    params = list(valid)
                rows = [dict(r) for r in c.execute(
                    f"SELECT pid, fx_video, video_count, fx_used_count "
                    f"FROM products {where}", params)]
                pub_map = pub_map or {}
                res_map = {}
                now = time.time()
                if reserve_seq is not None:
                    c.execute("DELETE FROM alloc_reserve WHERE ts < ?",
                              (now - reserve_ttl,))
                    for r in c.execute(
                            "SELECT pid, seq FROM alloc_reserve WHERE ts >= ?",
                            (now - reserve_ttl,)):
                        res_map.setdefault(r["pid"], set()).add(r["seq"])

                def npubs(r):
                    s = set(pub_map.get(r["pid"], [])) | res_map.get(
                        r["pid"], set())
                    return len(s)

                # 统一排序：发布账号数少的优先 → 全局使用次数少的优先 → 编号
                rows.sort(key=lambda r: (npubs(r), r["fx_used_count"], r["pid"]))
                avoid = avoid or set()
                # 第一轮：这个号没发过、且发布账号数未满的
                chosen = [r for r in rows
                          if r["pid"] not in avoid and npubs(r) < max_pubs][:count]
                # 第二轮：这个号没发过、但发布账号数已满的（放宽上限，仍按少的优先）
                if len(chosen) < count:
                    taken = {r["pid"] for r in chosen}
                    chosen += [r for r in rows if r["pid"] not in avoid
                               and r["pid"] not in taken][:count - len(chosen)]
                # 第三轮：这个号发过的（复用），发布账号数/使用次数少的优先
                if len(chosen) < count:
                    taken = {r["pid"] for r in chosen}
                    chosen += [r for r in rows if r["pid"] in avoid
                               and r["pid"] not in taken][:count - len(chosen)]
                out = []
                for r in chosen:
                    c.execute("UPDATE products SET fx_used_count=fx_used_count+1, "
                              "last_used=? WHERE pid=?",
                              (time.strftime("%Y-%m-%d %H:%M:%S"), r["pid"]))
                    out.append(r)
                if reserve_seq is not None and out:
                    c.execute("DELETE FROM alloc_reserve WHERE seq=?",
                              (reserve_seq,))
                    for r in out:
                        c.execute("INSERT OR REPLACE INTO alloc_reserve"
                                  "(pid, seq, ts) VALUES(?,?,?)",
                                  (r["pid"], reserve_seq, now))
            return out

    def clear_reserve(self, seq, pid=None):
        """账号发布流程结束后清除该账号的商品分配预约（并行发布用）"""
        from flock_util import file_lock
        with file_lock(self.path + ".alloc.lock", timeout=120):
            with self.conn() as c:
                if pid:
                    c.execute("DELETE FROM alloc_reserve WHERE seq=? AND pid=?",
                              (seq, pid))
                else:
                    c.execute("DELETE FROM alloc_reserve WHERE seq=?", (seq,))

    def usage(self):
        with self.conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT * FROM products ORDER BY fx_used_count DESC, pid")]

    # ------------------------------------------- 特效视频轮换（不重复发布）
    def used_fx_names(self, pid):
        """该商品已发布过的特效视频文件名列表"""
        with self.conn() as c:
            row = c.execute("SELECT used_fx FROM products WHERE pid=?",
                            (pid,)).fetchone()
            try:
                return json.loads(row["used_fx"] or "[]") if row else []
            except Exception:
                return []

    def unused_fx(self, pid, fx_list):
        """该商品特效视频列表里还没发布过的部分（2026-12-01 轮换用）"""
        used = set(self.used_fx_names(pid))
        return [f for f in (fx_list or [])
                if f and os.path.basename(f) not in used]

    def pick_fx(self, pid, fx_list):
        """2026-12-01 用户规则：每次发布选不同的特效视频，同一特效视频
        不能多次发布。从该商品的特效视频列表里挑一条没用过的（按列表
        顺序=修改时间升序，旧的先用）；全部用过则挑最久没用的（used_fx
        里最早记录的那个）。选择追加进 used_fx（保留最近 50 条），并把
        products.fx_video 更新为本次所选（商品池页面显示用）。
        返回所选完整路径；列表为空返回空串。"""
        fx_list = [f for f in (fx_list or []) if f]
        if not fx_list:
            return ""
        with self.conn() as c:
            row = c.execute("SELECT used_fx FROM products WHERE pid=?",
                            (pid,)).fetchone()
            try:
                used = json.loads(row["used_fx"] or "[]") if row else []
            except Exception:
                used = []
            names = {os.path.basename(f): f for f in fx_list}
            pick = next((f for f in fx_list
                         if os.path.basename(f) not in used), None)
            if pick is None:
                # 全都发过：挑 used_fx 里最早出现的（最久没用）
                pick = next((names[n] for n in used if n in names),
                            fx_list[0])
            used.append(os.path.basename(pick))
            used = used[-50:]
            c.execute("UPDATE products SET used_fx=?, fx_video=? "
                      "WHERE pid=?",
                      (json.dumps(used, ensure_ascii=False), pick, pid))
        return pick

    # ---------------------------------------------------- 补建千川：忽略名单
    def qc_ignored(self, seq=None):
        """手动忽略的补建项（比如千川里已手动建过计划）。
        不传 seq 返回 {seq: {pid}}；传了返回该号的 set。"""
        with self.conn() as c:
            if seq is None:
                out = {}
                for r in c.execute("SELECT seq, pid FROM qc_ignore"):
                    out.setdefault(r["seq"], set()).add(r["pid"])
                return out
            return {r["pid"] for r in c.execute(
                "SELECT pid FROM qc_ignore WHERE seq=?", (seq,))}

    def qc_ignore_add(self, seq, pids, note=""):
        pids = [str(p) for p in pids if str(p).strip()]
        with self.conn() as c:
            for pid in pids:
                c.execute(
                    "INSERT INTO qc_ignore(seq,pid,ts,note) VALUES(?,?,?,?) "
                    "ON CONFLICT(seq,pid) DO UPDATE SET ts=excluded.ts, "
                    "note=excluded.note",
                    (seq, pid, time.strftime("%Y-%m-%d %H:%M:%S"), note))
        return len(pids)

    def qc_ignore_remove(self, seq, pids):
        pids = [str(p) for p in pids if str(p).strip()]
        with self.conn() as c:
            for pid in pids:
                c.execute("DELETE FROM qc_ignore WHERE seq=? AND pid=?",
                          (seq, pid))
        return len(pids)

    # ------------------------------------------- 补建千川：打回待补清单
    # 计划建好后在千川后台被手动删除/作废时用：打回标记的时间晚于
    # 最后一次「建计划成功」的记录，pending_qc 就会把这个商品重新算成待补建。
    # 重新建成功后会自动失效（新的成功记录时间更晚），不用手动清。
    def qc_redo_add(self, seq, pids, note=""):
        pids = [str(p) for p in pids if str(p).strip()]
        with self.conn() as c:
            for pid in pids:
                c.execute(
                    "INSERT INTO qc_redo(seq,pid,ts,note) VALUES(?,?,?,?) "
                    "ON CONFLICT(seq,pid) DO UPDATE SET ts=excluded.ts, "
                    "note=excluded.note",
                    (seq, pid, time.strftime("%Y-%m-%d %H:%M:%S"), note))
        return len(pids)

    def qc_redo_remove(self, seq, pids):
        pids = [str(p) for p in pids if str(p).strip()]
        with self.conn() as c:
            for pid in pids:
                c.execute("DELETE FROM qc_redo WHERE seq=? AND pid=?",
                          (seq, pid))
        return len(pids)

    def qc_redone(self, seq):
        """{pid: 打回时间} 被手动打回待补建清单的商品"""
        with self.conn() as c:
            return {r["pid"]: (r["ts"] or "") for r in c.execute(
                "SELECT pid, ts FROM qc_redo WHERE seq=?", (seq,))}

    # ---- 「删除」：从补建清单彻底移出（和「忽略」不同，忽略能恢复，这里不恢复）
    def qc_delete_add(self, seq, pids, note=""):
        pids = [str(p) for p in pids if str(p).strip()]
        with self.conn() as c:
            for pid in pids:
                c.execute(
                    "INSERT INTO qc_deleted(seq,pid,ts,note) VALUES(?,?,?,?) "
                    "ON CONFLICT(seq,pid) DO UPDATE SET ts=excluded.ts, "
                    "note=excluded.note",
                    (seq, pid, time.strftime("%Y-%m-%d %H:%M:%S"), note))
        return len(pids)

    def qc_delete_remove(self, seq, pids):
        pids = [str(p) for p in pids if str(p).strip()]
        with self.conn() as c:
            for pid in pids:
                c.execute("DELETE FROM qc_deleted WHERE seq=? AND pid=?",
                          (seq, pid))
        return len(pids)

    def qc_deleted(self, seq=None):
        """被从补建清单删掉（彻底移出）的商品集合"""
        with self.conn() as c:
            if seq is None:
                return {(r["seq"], r["pid"])
                        for r in c.execute("SELECT seq, pid FROM qc_deleted")}
            return {r["pid"] for r in c.execute(
                "SELECT pid FROM qc_deleted WHERE seq=?", (seq,))}

    def export_xlsx(self, path):
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.utils import get_column_letter
        rows = self.all()
        cols = ["seq", "name", "douyin_id", "nickname", "fans", "publish_count",
                "status", "current_step", "last_run", "error"]
        heads = ["序号", "账号快捷方式", "抖音号", "昵称", "粉丝数", "应发布条数",
                 "状态", "当前环节", "上次执行", "失败原因"]
        wb = Workbook()
        ws = wb.active
        ws.title = "账号列表"
        ws.append(heads)
        for r in rows:
            ws.append([r.get(c) for c in cols])
        hf = PatternFill("solid", fgColor="E8EEF7")
        for cell in ws[1]:
            cell.font = Font(bold=True)
            cell.fill = hf
            cell.alignment = Alignment(horizontal="center", vertical="center")
        bad = PatternFill("solid", fgColor="FDE7E7")
        warn = PatternFill("solid", fgColor="FAEEDA")
        for i, r in enumerate(rows, start=2):
            st = str(r.get("status") or "")
            fill = bad if ("失败" in st or "错误" in st) else (warn if st != "全部完成" else None)
            if fill:
                for cell in ws[i]:
                    cell.fill = fill
        for idx, h in enumerate(heads, start=1):
            ws.column_dimensions[get_column_letter(idx)].width = max(len(h) + 6, 12)
        ws.column_dimensions["B"].width = 20
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        wb.save(path)
