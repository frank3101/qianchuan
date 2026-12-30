# -*- coding: utf-8 -*-
"""爆款商品发布 · 批量执行器（后台任务，由 Web 页面「爆款商品发布」启动）。

两种模式（商品库 hot_publish.db）：
  --mode collect  「开始采集」：采集所有「待采集」商品的源素材
       batch_download.py --only <ID> --source auto --no-fx --no-cart-del --switch-account
       → 罗盘/蝉选搜源素材下载到 发布素材/<商品ID>/（视频-N.mp4 + 商品主图）
       → 不在选品表的商品自动补录（来源=爆款补录）
       → 没搜到素材的商品：直接从商品库删除 + 从选品表删除该商品，企微通知
  --mode publish  「开始批量发布」（--distribute rotate|single|multi 分配方式）：
       如还有待采集商品先自动采集（同上，无素材即删除商品库+选品表）
       再按分配方式把「待发布」商品分给账号 → run.py publish --pid ... --real
       --no-fill（按账号管理「发布类型」：图文=AI 商品图挂车 / 视频=账号模板视频挂车 → 千川源素材建计划 → 设私密）
  --mode both     「一键采集+发布」：一步完成「采集商品库全部待采集商品 → 立即批量发布」
       （第 1 步同 collect；第 2 步同 publish，发布方式/分配方式规则一致）
       rotate 轮转分摊：商品轮流分给各账号（每商品只发 1 个号，按剩余额度轮转）
       single 单商品单号：按账号剩余额度分配，余额多者多接，同商品不重复上多个号
       multi  单商品多号：每个商品把所有账号都发过，再轮到下一个商品
            （同一商品不同账号：AI 图按账号各自生成一批、文案库一条只用一次，
              保证作品不重复/雷同）
  发布并发：账号级并发（默认 3 个账号同时跑，--workers）；每个账号按顺序把
       自己的商品队列分批发（每批最多 3 个商品，--acc-batch）：同一批先全部
       发抖音 → 只等一次 240 秒 → 逐个建千川计划+设私密，再下一批。
       每个账号一个独立 run.py 子进程（独立进程组，停止时整组终止）；
       共享数据（台账/文案/AI 图批次/素材段）已加锁或开 WAL。

用法: python hot_publish.py --mode publish --accounts all|1,3,5 --distribute rotate
"""
import argparse
import json
import os
import queue
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))          # /app/dymatrix
ROOT = os.path.dirname(BASE)                               # /app
XP_DIR = os.path.join(ROOT, "xuanpin")
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import hot_lib  # noqa: E402

PY = sys.executable
CHILD = {"proc": None}
COLLECT_CHUNK = 5          # 采集内部每批拉几个商品跑 batch_download（不暴露给界面）
WORKERS = 3                # 账号级并发数：同时最多几个账号在发布（--workers）
ACC_BATCH = 3              # 每个账号每批最多连续发几个商品（--acc-batch，每批只等一次 240 秒）
_ACTIVE = set()            # 正在跑的并行 worker 子进程（Popen）
_ACTIVE_LOCK = threading.Lock()
DIST_LABELS = {"rotate": "轮转分摊", "single": "单商品单号",
               "multi": "单商品多号"}
_STATS = {"done": [], "published": [], "failed": [], "deleted": [],
          "no_material": []}
_ID_RE = re.compile(r"[?&]id=(\d{15,25})")


def say(msg=""):
    print(msg, flush=True)


def _on_term(_sig, _frm):
    raise SystemExit(143)


# ---------------------------------------------------------------- 环境 / 配置
def _child_env(phase):
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    try:
        pp = os.path.join(os.environ.get("PIPE_DATA_DIR", "/data"),
                          "pipeline_settings.json")
        s = json.load(open(pp, encoding="utf-8"))
        if s.get("xp_xlsx"):
            env["XP_XLSX"] = s["xp_xlsx"]
        if s.get("xp_out_root"):
            env["XP_OUT_ROOT"] = s["xp_out_root"]
        if s.get("xp_api_key"):
            env["XP_API_KEY"] = s["xp_api_key"]
    except Exception:
        pass
    if phase == "collect":
        env["XP_SWITCH_ACC"] = "1"     # 罗盘多账号：配额用尽自动切下一个账号
        env["XP_AUTOCLEAN"] = "0"      # 别把刚采到(≤3条视频)的目录当空壳清走
        env["AI_WEB_AUTO"] = "0"       # 不跑网页 AI 批量文案，发布时按需生成
    return env


def _load_cfg():
    import app_settings
    return app_settings.load_config()


def _assets_root():
    try:
        return _load_cfg().get("assets_root") or os.environ.get("XP_OUT_ROOT") or ""
    except Exception:
        return os.environ.get("XP_OUT_ROOT") or ""


def _video_files(pid):
    d = os.path.join(_assets_root(), pid)
    if not os.path.isdir(d):
        return []
    try:
        return sorted(f for f in os.listdir(d)
                      if f.startswith("视频-") and f.lower().endswith(".mp4"))
    except OSError:
        return []


def _has_cover(pid):
    d = os.path.join(_assets_root(), pid)
    try:
        import agnes_img
        return bool(agnes_img.find_main_image(d, pid))
    except Exception:
        if not os.path.isdir(d):
            return False
        return any(f.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
                   for f in os.listdir(d))


def _clear_stale_marker(pid):
    """目录里没有视频却留着 _done.txt（之前 not_on_rank 跳过标记）→ 清掉，
    否则 batch_download 会当「已完成」直接跳过，重试也搜不到素材。"""
    d = os.path.join(_assets_root(), pid)
    mk = os.path.join(d, "_done.txt")
    if os.path.isdir(d) and os.path.exists(mk) and not _video_files(pid):
        try:
            txt = open(mk, encoding="utf-8").read()
            os.remove(mk)
            say(f"    [重试] 清除 {pid} 旧的跳过标记: "
                f"{(txt.strip().splitlines() or [''])[0][:40]}")
        except Exception as e:
            say(f"    [warn] 清除跳过标记失败 {pid}: {e}")


def _sel_seqs(accounts):
    from accounts_mgr import load_accounts
    accs = load_accounts() or []
    if str(accounts).strip().lower() == "all":
        return [int(a["seq"]) for a in accs]
    return [int(x) for x in re.findall(r"\d+", str(accounts))]


# ---------------------------------------------------------------- 子进程
def run_cmd(cmd, cwd, env):
    say("$ " + " ".join(cmd))
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                         errors="replace", bufsize=1)
    CHILD["proc"] = p
    lines = []
    try:
        for line in p.stdout:
            line = line.rstrip("\r\n")
            print(line, flush=True)
            lines.append(line)
            if len(lines) > 6000:
                del lines[:2000]
        rc = p.wait()
    finally:
        CHILD["proc"] = None
    return rc, lines


def _run_worker_cmd(cmd, cwd, env, tag):
    """并行账号 worker 的子进程：独立进程组（停止时整组 SIGTERM/SIGKILL，
    连它启动的 Chrome 一起清掉）；输出逐行加 [账号X·批] 前缀便于分辨。
    返回 (rc, lines)；启动失败 rc=None。"""
    say(f"{tag} $ " + " ".join(cmd))
    try:
        p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                             errors="replace", bufsize=1, start_new_session=True)
    except Exception as e:
        return None, [f"[启动失败] {e}"]
    with _ACTIVE_LOCK:
        _ACTIVE.add(p)
    lines = []
    try:
        for line in p.stdout:
            line = line.rstrip("\r\n")
            print(f"{tag} {line}", flush=True)
            lines.append(line)
            if len(lines) > 6000:
                del lines[:2000]
        rc = p.wait()
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE.discard(p)
    return rc, lines


def _signal_worker(p, sig):
    """给 worker 整个进程组发信号（Linux：连它启动的 Chrome 一起终止）；
    无进程组接口的平台（本地 Windows 测试）退化为终止 worker 本身。"""
    try:
        os.killpg(os.getpgid(p.pid), sig)
    except Exception:
        try:
            if sig == getattr(signal, "SIGKILL", None):
                p.kill()
            else:
                p.terminate()
        except Exception:
            pass


def _kill_active_workers():
    """终止所有并行 worker（各自进程组）：先 SIGTERM 给 run.py 收尾机会，
    等不到退出再 SIGKILL。用户点「停止」/异常退出时调用，避免残留继续发。"""
    with _ACTIVE_LOCK:
        procs = list(_ACTIVE)
    for p in procs:
        _signal_worker(p, signal.SIGTERM)
    t0 = time.time()
    # 给 run.py 的 SIGTERM 收尾（pool.stop 关闭该账号 Chrome）留时间；
    # 超时仍未退出的再整组 SIGKILL。总耗时控制在 webui 的 10 秒强杀之前。
    while time.time() - t0 < 6 and any(p.poll() is None for p in procs):
        time.sleep(0.2)
    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
    for p in procs:
        if p.poll() is None:
            _signal_worker(p, sigkill)


# ---------------------------------------------------------------- 企业微信
def notify(msg):
    try:
        wp = os.path.join(ROOT, "webui")
        if wp not in sys.path:
            sys.path.insert(0, wp)
        import wecom
        r = wecom.send_text(msg) or {}
        say("[企微通知] " + ("已发送" if r.get("ok") else
                            f"未发送: {r.get('msg', '')}"))
    except Exception as e:
        say(f"[企微通知] 失败: {type(e).__name__} {str(e)[:120]}")


# ---------------------------------------------------------------- 选品表补录
def _sheet_path():
    return os.environ.get("XP_XLSX") or ""


def _sheet_titles(pids):
    """读选品表现有行: {pid: title}（按商品链接里的 id= 匹配）"""
    path = _sheet_path()
    out = {}
    if not path or not os.path.exists(path) or not pids:
        return out
    try:
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        wb.close()
        if not rows:
            return out
        head = rows[0]
        tcol = next((i for i, h in enumerate(head)
                     if h and ("标题" in str(h) or "商品名" in str(h))), 0)
        lcol = next((i for i, h in enumerate(head)
                     if h and ("链接" in str(h) or "url" in str(h).lower())), 1)
        want = set(str(p) for p in pids)
        for r in rows[1:]:
            if not r or len(r) <= max(tcol, lcol):
                continue
            m = _ID_RE.search(str(r[lcol] or ""))
            if m and m.group(1) in want and m.group(1) not in out:
                out[m.group(1)] = str(r[tcol] or "").strip()
    except Exception as e:
        say(f"    [选品表] 读取失败: {type(e).__name__} {str(e)[:80]}")
    return out


def _fetch_buyin_titles(pids):
    """百应选品广场按商品ID搜标题（复用采集浏览器 9222）；失败返回 {}"""
    if not pids:
        return {}
    script = os.path.join(ROOT, "webui", "buyin_title_search.py")
    if not os.path.exists(script):
        return {}
    try:
        say(f"    [百应标题] 搜索 {len(pids)} 个缺标题商品…")
        r = subprocess.run([PY, script, json.dumps(list(pids))],
                           cwd=os.path.dirname(script), env=_child_env("title"),
                           capture_output=True, text=True, timeout=240)
        line = next((l for l in reversed((r.stdout or "").splitlines())
                     if l.strip().startswith("{")), "")
        if not line:
            say(f"    [百应标题] 无输出: {(r.stderr or '')[-120:]}")
            return {}
        out = json.loads(line)
        return {str(k): (v or "").strip() for k, v in out.items()}
    except Exception as e:
        say(f"    [百应标题] 获取失败: {type(e).__name__} {str(e)[:100]}")
        return {}


def _ensure_sheet_rows(entries):
    """确保商品已补录进选品表：entries = {pid: title}
    - 行已存在且标题为空、有新标题 → 补填标题
    - 行不存在 → 表尾追加 [标题, 链接, 时间, "爆款补录", 佣金空, 类目空...]
    返回 {"filled": n, "appended": n}"""
    path = _sheet_path()
    if not path or not os.path.exists(path) or not entries:
        return {"filled": 0, "appended": 0}
    import openpyxl
    import shutil
    bak = path + ".bak-爆款补录"
    if not os.path.exists(bak):
        try:
            shutil.copy2(path, bak)
        except Exception:
            pass
    wb = openpyxl.load_workbook(path)
    ws = wb.active
    head = [c.value for c in ws[1]] if ws.max_row >= 1 else []
    tcol = next((i for i, h in enumerate(head)
                 if h and ("标题" in str(h) or "商品名" in str(h))), 0)
    lcol = next((i for i, h in enumerate(head)
                 if h and ("链接" in str(h) or "url" in str(h).lower())), 1)
    seen = {}
    for row in ws.iter_rows(min_row=2):
        if len(row) <= lcol:
            continue
        m = _ID_RE.search(str(row[lcol].value or ""))
        if m and m.group(1) not in seen:
            seen[m.group(1)] = row
    filled = appended = 0
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    for pid, title in entries.items():
        pid = str(pid)
        title = (title or "").strip()
        if pid in seen:
            row = seen[pid]
            if title and len(row) > tcol and not str(row[tcol].value or "").strip():
                row[tcol].value = title
                filled += 1
            continue
        r = [""] * max(8, len(head))
        r[tcol] = title
        r[lcol] = ("https://haohuo.jinritemai.com/ecommerce/trade/detail/"
                   f"index.html?id={pid}")
        r[2] = ts
        r[3] = "爆款补录"
        ws.append(r)
        appended += 1
    if filled or appended:
        tmp = path + ".hot.tmp"
        ok = False
        for _ in range(4):
            try:
                wb.save(tmp)
                os.replace(tmp, path)
                ok = True
                break
            except PermissionError:
                time.sleep(2)
        if not ok:
            wb.save(path)
    try:
        wb.close()
    except Exception:
        pass
    return {"filled": filled, "appended": appended}


def _backfill_sheet(pids):
    if not pids:
        return
    have = _sheet_titles(pids)
    need_title = [p for p in pids if not have.get(p)]
    titles = {}
    if need_title:
        titles = _fetch_buyin_titles(need_title)
    entries = {p: (have.get(p) or titles.get(p) or "") for p in pids}
    res = _ensure_sheet_rows(entries)
    msg = (f"    [选品表补录] 新增 {res['appended']} 行，补标题 {res['filled']} 行")
    if need_title:
        msg += f"（百应搜到标题 {sum(1 for p in need_title if titles.get(p))} 个）"
    say(msg)
    for p in pids:
        if entries.get(p):
            hot_lib.update(p, title=entries[p])


def _sheet_delete_rows(pids):
    """从选品表删除指定商品ID对应的行（采集确认无素材时同步清理）。
    改表前先备份 选品表.xlsx.bak-爆款删除；返回 {"deleted": n}。"""
    path = _sheet_path()
    want = set(str(p) for p in (pids or []) if str(p).strip())
    if not path or not want or not os.path.exists(path):
        return {"deleted": 0}
    try:
        import openpyxl
        import shutil
        bak = path + ".bak-爆款删除"
        if not os.path.exists(bak):
            try:
                shutil.copy2(path, bak)
            except Exception:
                pass
        wb = openpyxl.load_workbook(path)
        ws = wb.active
        head = [c.value for c in ws[1]] if ws.max_row >= 1 else []
        lcol = next((i for i, h in enumerate(head)
                     if h and ("链接" in str(h) or "url" in str(h).lower())), 1)
        todel = []
        for r in range(2, ws.max_row + 1):
            if lcol + 1 > ws.max_column:
                break
            m = _ID_RE.search(str(ws.cell(r, lcol + 1).value or ""))
            if m and m.group(1) in want:
                todel.append(r)
        for r in reversed(todel):
            ws.delete_rows(r, 1)
        if todel:
            tmp = path + ".hot.tmp"
            ok = False
            for _ in range(4):
                try:
                    wb.save(tmp)
                    os.replace(tmp, path)
                    ok = True
                    break
                except PermissionError:
                    time.sleep(2)
            if not ok:
                wb.save(path)
        try:
            wb.close()
        except Exception:
            pass
        return {"deleted": len(todel)}
    except Exception as e:
        say(f"    [选品表删除] 失败: {type(e).__name__} {str(e)[:100]}")
        return {"deleted": 0}


# ---------------------------------------------------------------- 采集阶段
def _pid_block(lines, pid):
    out, on = [], False
    for l in lines:
        s = l.strip()
        if re.match(r"^\[\d+/\d+\]\s+" + re.escape(str(pid)) + r"\b", s):
            on = True
            continue
        if on and re.match(r"^\[\d+/\d+\]\s", s):
            break
        if on:
            out.append(l)
    return out


def _pid_reason(block):
    for l in block:
        s = l.strip()
        if (s.startswith("x ") or "未命中" in s or "未搜到" in s
                or "未取到" in s or "失败" in s or "排除" in s):
            return s[:140]
    return "罗盘/蝉选均未搜到可用素材"


def collect_batch(items):
    """采集本批商品素材。返回 (collected_pids, pause_flag)。
    pause_flag=True 表示遇到配额/解析接口异常，整轮暂停。"""
    pids = [it["pid"] for it in items]
    say("\n" + "=" * 70)
    say(f"【步骤1/2 采集源素材】本批 {len(pids)} 个商品：{', '.join(pids)}")
    say("=" * 70)
    collected, nomat, failed = [], [], []
    need_dl = []
    for pid in pids:
        _clear_stale_marker(pid)
        nv = len(_video_files(pid))
        if nv:
            say(f"  {pid}: 素材目录已有 {nv} 条视频，跳过采集")
            hot_lib.update(pid, state="collected",
                           detail=f"素材已就绪：已有 {nv} 条视频，待发布")
            collected.append(pid)
        else:
            need_dl.append(pid)

    if need_dl:
        hot_lib.update_many(need_dl, state="collecting",
                            detail="采集中：罗盘/蝉选搜源素材并下载…")
        cmd = [PY, "batch_download.py", "--only", ",".join(need_dl),
               "--source", "auto", "--no-fx", "--no-cart-del",
               "--switch-account"]
        try:
            rc, lines = run_cmd(cmd, XP_DIR, _child_env("collect"))
        except Exception as e:
            hot_lib.update_many(
                need_dl, state="pending",
                detail=f"采集启动失败（{str(e)[:100]}），可重试")
            say(f"[采集] 启动失败: {e}")
            return collected, True
        say(f"[采集] batch_download 结束 rc={rc}")
        if rc in (4, 5):
            msg = ("第三方原画解析接口额度用尽或卡密失效" if rc == 5
                   else "罗盘配额已用完（仅罗盘模式）")
            hot_lib.update_many(need_dl, state="pending",
                                detail=f"采集暂停（{msg}），稍后重新开始继续")
            say(f"[采集] 暂停：{msg}，本批未完成商品保留在「待采集」")
            return collected, True
        # 有视频但缺商品主图 → 试一次 --fix-cover（蝉选详情自带商品图，不受罗盘详情限次）
        if any(_video_files(p) and not _has_cover(p) for p in need_dl):
            say("  [主图] 有商品缺主图，执行 batch_download --fix-cover 补图…")
            try:
                run_cmd([PY, "batch_download.py", "--fix-cover", "--source", "auto"],
                        XP_DIR, _child_env("collect"))
            except Exception as e:
                say(f"  [主图] 补图失败: {e}")
        for pid in need_dl:
            vids = _video_files(pid)
            cover = _has_cover(pid)
            if vids and cover:
                collected.append(pid)
                hot_lib.update(pid, state="collected",
                               detail=f"素材已就绪：{len(vids)} 条视频 + 商品主图，待发布")
                say(f"  {pid}: 素材已就绪（{len(vids)} 条视频）")
                continue
            if vids and not cover:
                failed.append(pid)
                hot_lib.update(pid, state="failed",
                               detail=f"已下 {len(vids)} 条视频但缺商品主图（无法生成AI图），可重试")
                say(f"  {pid}: 缺商品主图 → 失败（可重试）")
                continue
            block = _pid_block(lines, pid)
            seg = "\n".join(block)
            reason = _pid_reason(block)
            mk = os.path.join(_assets_root(), pid, "_done.txt")
            mk_txt = ""
            if os.path.exists(mk):
                try:
                    mk_txt = open(mk, encoding="utf-8").read()
                except Exception:
                    mk_txt = ""
            if "临时故障" in seg:
                failed.append(pid)
                hot_lib.update(pid, state="failed",
                               detail=f"采集临时故障（{reason}），可重试")
                say(f"  {pid}: 采集临时故障 → 失败（可重试）")
            elif "not_on_rank" in mk_txt or not vids:
                nomat.append((pid, reason))
                say(f"  {pid}: 没搜到源素材 → 从商品库删除（{reason}）")
            else:
                failed.append(pid)
                hot_lib.update(pid, state="failed",
                               detail=f"采集未完成（{reason}），可重试")
        if nomat:
            nomat_pids = [p for p, _ in nomat]
            # 没搜到素材：直接从商品库删除 + 从选品表同步删除该商品
            for p in nomat_pids:
                try:
                    hot_lib.remove(p)
                except Exception as e:
                    say(f"  [warn] 删除商品库条目失败 {p}: {e}")
            delres = _sheet_delete_rows(nomat_pids)
            _STATS["deleted"].extend(nomat_pids)
            say(f"  [清理] 无素材商品已从商品库删除 {len(nomat_pids)} 个；"
                f"选品表同步删除 {delres.get('deleted', 0)} 行")
            msg = [f"【爆款商品发布】以下 {len(nomat_pids)} 个商品没搜到源素材，"
                   f"已从商品库删除"
                   + (f"（选品表同步删除 {delres.get('deleted', 0)} 行）"
                      if delres.get("deleted") else "") + "："]
            for pid, reason in nomat:
                msg.append(f"· {pid}（{reason[:60]}）")
            if failed:
                msg.append(f"另有 {len(failed)} 个采集失败（可在页面重试）")
            notify("\n".join(msg))

    # 选品表补录（不在表里的写进表；缺标题的用百应选品广场搜索补齐）
    if collected:
        try:
            _backfill_sheet(collected)
        except Exception as e:
            say(f"    [warn] 选品表补录失败（不影响发布）: {type(e).__name__} {e}")
    return collected, False


# ---------------------------------------------------------------- 发布阶段
def _last_log_id(cfg):
    db = os.path.join(BASE, cfg.get("db_file", "ledger.db"))
    try:
        c = sqlite3.connect(db, timeout=30)
        try:
            c.execute("PRAGMA busy_timeout=30000")
            r = c.execute("SELECT COALESCE(MAX(id),0) FROM run_log").fetchone()
            return int(r[0] or 0)
        finally:
            c.close()
    except Exception:
        return 0


def _pub_detail(detail, step):
    if not detail or detail.startswith("[演练]"):
        return None
    if step not in ("step1_publish", "step1_image_publish"):
        return None
    return detail


def _plan_pid(detail):
    if not detail or detail.startswith("[演练]"):
        return None
    m = re.search(r"(?:pid|商品)[=：](\d{8,25})", detail)
    return m.group(1) if m else None


def _eval_item(pid, since, lines, seqs, cfg, rc):
    sel = set(int(s) for s in seqs)
    db = os.path.join(BASE, cfg.get("db_file", "ledger.db"))
    hist_pub = {}       # seq -> vid
    plan_seqs = set()
    errs_new = []
    new_pub = False     # 本次调用(since 之后)是否真发布了该商品
    try:
        c = sqlite3.connect(db, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            c.execute("PRAGMA busy_timeout=30000")
            for r in c.execute(
                    "SELECT id, seq, step, ok, detail, ts FROM run_log "
                    "WHERE step IN ('step1_publish','step1_image_publish',"
                    "'step2_publish_plan') ORDER BY id"):
                seq = int(r["seq"] or 0)
                if seq not in sel:
                    continue
                if r["step"] == "step2_publish_plan":
                    if int(r["ok"] or 0) == 1 and _plan_pid(r["detail"]) == pid:
                        plan_seqs.add(seq)
                    continue
                d = _pub_detail(r["detail"], r["step"])
                if d is None or int(r["ok"] or 0) != 1:
                    continue
                m = re.match(r"(\d{8,25})\s", d)
                if m and m.group(1) == pid:
                    v = re.search(r"vid=(\d+)", d)
                    hist_pub[seq] = v.group(1) if v else ""
                    if int(r["id"] or 0) > int(since or 0):
                        new_pub = True
            for r in c.execute(
                    "SELECT seq, step, detail FROM run_log WHERE id>? AND ok=0 "
                    "ORDER BY id", (since,)):
                # 并发发布：只认本账号（sel）的失败记录，别把其它账号 worker
                # 同时写的同商品失败算到本账号头上
                if int(r["seq"] or 0) not in sel:
                    continue
                d = r["detail"] or ""
                if pid in d:
                    errs_new.append((int(r["seq"] or 0), r["step"], d))
        finally:
            c.close()
    except Exception as e:
        say(f"    [warn] 读取台账失败: {e}")

    joined = "\n".join(lines)
    # 本次没发出去但页面提示今日条数用完：即使历史上其它号发过该商品，
    # 也不能当「已完成」（可能是重新加入想给别的号补发）→ 保留待发布
    if hist_pub and not (not new_pub
                         and "今天的抖音发布条数已用完" in joined):
        pub_seqs = sorted(hist_pub)
        missing = [s for s in pub_seqs if s not in plan_seqs]
        vid = hist_pub[pub_seqs[0]]
        if not missing:
            return {"state": "done", "vid": vid,
                    "detail": f"已发布作品（账号 {','.join(map(str, pub_seqs))}）"
                              f" + 千川计划已建"}
        note = ""
        for _s, step, d in reversed(errs_new):
            if step == "step2_publish_plan":
                note = d.split(":", 1)[-1].strip()[:110]
                break
        return {"state": "published", "vid": vid,
                "detail": f"已发布作品（账号 {','.join(map(str, pub_seqs))}），"
                          f"千川未建：账号 {','.join(map(str, missing))}"
                          + (f"（{note}）" if note else "（可到「千川添素材」补建）")}

    # 本次没发出去：找原因 / 今日发布上限
    if "今天的抖音发布条数已用完" in joined:
        return {"state": "collected", "vid": "", "limit_hit": True,
                "detail": "今日发布上限已用完，保留「待发布」，下次开始执行继续"}
    # 该商品本轮是否真的被尝试过（有它的失败台账 / 失败行）；没有则是
    # 「今日剩余名额只够发前面的商品」，保留待发布不能算失败
    attempted = bool(errs_new) or any(
        re.search(r"\[失败\]\s*" + re.escape(pid) + r"\b", l) for l in lines)
    strong = ""
    for pat, msg in (
            ("健康分不足", "健康分不足/购物车限额，本轮跳过"),
            ("验证码", "发布弹出手机验证码，需人工验证后继续"),
            ("已标记「封禁」", "账号已标记封禁，本轮跳过"),
            ("指定商品都不在素材库", "素材目录缺失（采集可能失败）"),
            ("商品需开票资质", "商品需开票资质，无法挂车（已自动清理）"),
            ("商品推广状态已关闭", "商品推广状态已关闭，无法挂车（已自动清理）"),
            ("商品主图缺失", "商品主图缺失，无法生成AI商品图"),
            ("未找到可用", "文案生成失败"),
            ("AI 商品图生成失败", "AI 商品图生成失败"),
            ("未绑定开头模板", "视频账号未绑定开头模板，无法发布"),
            ("模板拼接失败", "账号模板视频拼接失败"),
    ):
        if pat in joined:
            strong = msg
            break
    if not attempted and rc == 0 and not strong:
        return {"state": "collected", "vid": "", "limit_hit": True,
                "detail": "本轮未轮到（账号今日剩余名额先给了其它商品），"
                          "保留「待发布」，下次开始继续"}
    # 同一账号一批多个商品时：前面的商品触发账号级停发（健康分/限额/验证码/
    # 封禁），后面的商品还没轮到、没有任何属于它的失败记录 → 保留「待发布」，
    # 不能因为同一批日志里有这些字样就把它标成失败
    if not attempted and any(k in joined for k in (
            "健康分不足", "验证码", "已标记「封禁」",
            "购物车视频数量已经达到限额", "今天的抖音发布条数已用完")):
        return {"state": "collected", "vid": "", "limit_hit": True,
                "detail": "账号本轮提前停止（健康分/限额/需验证等），"
                          "本商品保留「待发布」，下次开始继续"}
    # 账号级平台购物车限额（抖音提示"购物车视频数量已经达到限额"）：不是商品
    # 的问题，保留「待发布」等明天再发，不要让用户以为商品失败
    _quota_txt = "购物车视频数量已经达到限额"
    if any(_quota_txt in (d or "") for _, _, d in errs_new) or _quota_txt in joined:
        _qseq = ""
        for _s, _st, d in errs_new:
            if _quota_txt in (d or ""):
                _qseq = _s
                break
        return {"state": "collected", "vid": "", "limit_hit": True,
                "detail": f"账号{_qseq or '?'} 抖音平台购物车视频限额已满，"
                          f"保留「待发布」，明天再点开始继续"}
    reason = ""
    for seq, step, d in reversed(errs_new):
        if step in ("step1_image_publish", "step1_publish"):
            reason = d.split(":", 1)[-1].strip()[:140]
            if reason:
                reason = f"账号{seq}: {reason}"
                break
    if not reason and strong:
        reason = strong
    if not reason:
        for l in lines:
            if pid in l and ("失败" in l or "异常" in l):
                reason = l.strip()[-140:]
                break
    if not reason:
        reason = f"未发布成功（run.py 退出码 {rc}，详见运行日志）"
    return {"state": "failed", "vid": "", "detail": reason}


# ---------------------------------------------------------------- 账号额度 / 分配
def _quota_cached(ledger, seq, cfg):
    """是否已有可用的今日上限缓存（有则不用开浏览器采粉丝）。"""
    info = ledger.get(seq) or {}
    if info.get("manual_count"):
        return True
    if info.get("fans_updated"):
        try:
            age = time.time() - time.mktime(
                time.strptime(info["fans_updated"], "%Y-%m-%d"))
            if age <= int(cfg.get("fans_refresh_days", 7)) * 86400 \
                    and info.get("publish_count"):
                return True
        except Exception:
            pass
    return False


def _account_plan(seqs, cfg):
    """算每个账号今日上限/已发/剩余额度 + 该号历史上发过的商品集合。
    返回 (plan, ledger, runmod)；plan 元素含 seq/name/count/src/done/left/used。"""
    import accounts_mgr
    from ledger import Ledger
    import run as runmod
    accs = {int(a["seq"]): a for a in (accounts_mgr.load_accounts() or [])}
    ledger = Ledger(cfg)
    try:
        ledger.sync_accounts(accounts_mgr.load_accounts())
    except Exception:
        pass
    pool = None
    plan = []
    for seq in seqs:
        seq = int(seq)
        acc = accs.get(seq)
        if not acc:
            continue
        if accounts_mgr.banned(acc):
            count, src = 0, "封禁"
        elif accounts_mgr.health_low(acc):
            # 2026-12-30：健康分不足账号不自动发布作品（留给主人手动发布），
            # 分配时直接按 0 额度处理，商品让给其它正常账号。
            count, src = 0, "健康分不足（不自动发布，需手动发布）"
        elif _quota_cached(ledger, seq, cfg):
            count, src = runmod.decide_publish_count(None, acc, ledger, cfg)
        else:
            try:
                if pool is None:
                    from browser import BrowserPool
                    pool = BrowserPool(cfg)
                with pool.session(acc) as page:
                    count, src = runmod.decide_publish_count(
                        page, acc, ledger, cfg)
            except Exception as e:
                count, src = 0, f"粉丝获取失败({str(e)[:50]})"
        done = runmod.today_published(ledger, seq)
        plan.append({"seq": seq, "name": acc.get("name", ""),
                     "count": int(count or 0), "src": src,
                     "done": int(done),
                     "left": max(0, int(count or 0) - int(done)),
                     "used": ledger.used_pids(seq),
                     "skip": bool(accounts_mgr.banned(acc)
                                  or accounts_mgr.health_low(acc))})
    return plan, ledger, runmod


def _distribute(items, plan, mode):
    """rotate/single 分配：每个商品只分给一个账号（按账号剩余额度）。
    返回 (assign=[(seq, [pids])...], leftover_items)。"""
    order = [p["seq"] for p in plan]
    rem = {p["seq"]: p["left"] for p in plan}
    used = {p["seq"]: p["used"] for p in plan}
    assign = {s: [] for s in order}
    leftover = []
    if not order:
        return [], list(items)
    if mode == "rotate":
        # 轮转分摊：商品按顺序轮流分给账号（每个商品只发 1 个号，额度用完跳过）
        pos = 0
        for it in items:
            pid = it["pid"]
            pick = None
            for _ in range(len(order)):
                s = order[pos]
                pos = (pos + 1) % len(order)
                if rem[s] > 0 and pid not in used[s]:
                    pick = s
                    break
            if pick is None:
                leftover.append(it)
                continue
            assign[pick].append(pid)
            rem[pick] -= 1
    else:
        # 单商品单号：谁剩余额度多谁接（余额相同 → 分到少的优先 → 序号小优先）
        for it in items:
            pid = it["pid"]
            cand = [s for s in order if rem[s] > 0 and pid not in used[s]]
            if not cand:
                leftover.append(it)
                continue
            pick = max(cand, key=lambda s: (rem[s], -len(assign[s]),
                                            -order.index(s)))
            assign[pick].append(pid)
            rem[pick] -= 1
    return [(s, assign[s]) for s in order if assign[s]], leftover


def _publish_cmd(pids, account_arg):
    """调 run.py publish 指定商品（不传 --post-type，按账号管理里的发布类型走：
    image=AI 商品图→图文，video=账号模板视频；失败不补分）；返回 (cfg, since, rc, lines)。"""
    cfg = _load_cfg()
    since = _last_log_id(cfg)
    cmd = [PY, "run.py", "publish", "--pid", ",".join(pids), "--real",
           "--no-fill"]
    if str(account_arg).strip().lower() == "all":
        cmd.append("--all")
    else:
        cmd += ["--account", str(account_arg).strip()]
    try:
        rc, lines = run_cmd(cmd, BASE, _child_env("publish"))
    except Exception as e:
        return cfg, since, None, [f"[启动失败] {e}"]
    return cfg, since, rc, lines


def _record_eval(pid, ev):
    st = ev["state"]
    if ev.get("limit_hit"):
        pass
    elif st == "done":
        _STATS["done"].append(pid)
    elif st == "published":
        _STATS["published"].append(pid)
    elif st == "failed":
        _STATS["failed"].append(pid)
    elif st == "collected":
        _STATS["failed"].append(pid)
    say(f"  {pid} -> {hot_lib.STATE_LABELS.get(st, st)}：{ev['detail']}")
    hot_lib.update(pid, state=st, detail=ev["detail"], vid=ev.get("vid") or "")


def _lefts_now(plan, ledger, runmod):
    return {p["seq"]: max(0, p["count"] - runmod.today_published(ledger, p["seq"]))
            for p in plan}


def _build_queues(items, plan, mode):
    """按账号生成待发布队列（每个账号按顺序的 pid 列表）+ 未分配到的商品。
    - rotate/single：沿用 _distribute（每个商品只分给 1 个账号）
    - multi：每个商品依次分给所有还有剩余额度、且没发过该商品的账号
      （等价于旧版 run.py --account all 的动态分配，只是改为按账号排队执行）
    返回 ([(seq, [pid...])...], leftover_items)。"""
    order = [p["seq"] for p in plan]
    assign = {s: [] for s in order}
    leftover = []
    if not order:
        return [], list(items)
    if mode in ("rotate", "single"):
        pairs, leftover = _distribute(items, plan, mode)
        for s, pids in pairs:
            assign[s] = list(pids)
    else:
        rem = {p["seq"]: p["left"] for p in plan}
        used = {p["seq"]: set(p["used"]) for p in plan}
        for it in items:
            pid = it["pid"]
            got = False
            for s in order:
                if rem[s] > 0 and pid not in used[s]:
                    assign[s].append(pid)
                    rem[s] -= 1
                    got = True
            if not got:
                leftover.append(it)
    return [(s, assign[s]) for s in order if assign[s]], leftover


def _aggregate_ev(pid, seqs, evs):
    """把同一商品在各账号 worker 的判定结果合并成一个商品库状态。
    - 有账号发布成功：全部已发账号千川计划都建好 → done；有缺计划 → published
    - 都没发出去：有账号 failed → failed；否则保留 collected（下次继续）"""
    pub_seqs = sorted(s for s in seqs
                      if (evs.get(s) or {}).get("state") in ("done", "published"))
    if pub_seqs:
        missing = [s for s in pub_seqs if evs[s]["state"] == "published"]
        vid = ""
        for s in pub_seqs:
            if evs[s].get("vid"):
                vid = evs[s]["vid"]
                break
        pub_txt = ",".join(map(str, pub_seqs))
        if not missing:
            return {"state": "done", "vid": vid,
                    "detail": f"已发布作品（账号 {pub_txt}） + 千川计划已建"}
        return {"state": "published", "vid": vid,
                "detail": f"已发布作品（账号 {pub_txt}），"
                          f"千川未建：账号 {','.join(map(str, missing))}"
                          f"（可到「千川添素材」补建）"}
    for s in sorted(seqs):
        ev = evs.get(s) or {}
        if ev.get("state") == "failed":
            return {"state": "failed", "vid": "",
                    "detail": ev.get("detail") or "发布失败"}
    for s in sorted(seqs):
        ev = evs.get(s) or {}
        if ev.get("state") == "collected":
            return {"state": "collected", "vid": "", "limit_hit": True,
                    "detail": ev.get("detail") or "保留「待发布」，下次开始继续"}
    return {"state": "collected", "vid": "", "limit_hit": True,
            "detail": "保留「待发布」，下次开始继续"}


def _account_worker(seq, pids, cfg, results, res_lock):
    """一个账号 worker：按顺序把自己的商品分批发（每批 ≤ ACC_BATCH 个）：
    同一批交给一次 run.py（发完本批全部抖音 → 只等一次 240 秒 → 逐个建千川
    计划+设私密），再下一批。每个账号始终只在一个 worker 里跑，不会同号并发。"""
    total = (len(pids) + ACC_BATCH - 1) // ACC_BATCH
    for ci, start in enumerate(range(0, len(pids), ACC_BATCH), 1):
        chunk = pids[start:start + ACC_BATCH]
        tag = f"[账号{seq}·{ci}/{total}批]"
        hot_lib.update_many(
            chunk, state="publishing",
            detail=f"发布中（账号{seq} 第{ci}/{total}批，本批{len(chunk)}个）："
                   f"按账号发布类型（图文/视频）→ 千川建计划…")
        since = _last_log_id(cfg)
        cmd = [PY, "run.py", "publish", "--pid", ",".join(chunk),
               "--real", "--no-fill", "--account", str(seq)]
        rc, lines = _run_worker_cmd(cmd, BASE, _child_env("publish"), tag)
        say(f"{tag} run.py 结束 rc={rc}，读取台账判定本批 {len(chunk)} 个商品…")
        if rc is None:
            # 子进程根本没启动（异常）：保留待发布，下次可继续
            with res_lock:
                for pid in chunk:
                    results[(pid, seq)] = {
                        "state": "collected", "vid": "", "limit_hit": True,
                        "detail": f"发布启动失败（{(lines[0] if lines else '')[:100]}），"
                                  f"保留「待发布」"}
            continue
        for pid in chunk:
            try:
                ev = _eval_item(pid, since, lines, [seq], cfg,
                                rc if rc is not None else 1)
            except Exception as e:
                ev = {"state": "collected", "vid": "",
                      "detail": f"发布结果判定异常（{str(e)[:80]}），保留「待发布」"}
            with res_lock:
                results[(pid, seq)] = ev


def _worker_loop(q, cfg, results, res_lock):
    while True:
        try:
            seq, pids = q.get(block=False)
        except queue.Empty:
            return
        try:
            _account_worker(seq, pids, cfg, results, res_lock)
        except Exception as e:
            say(f"[账号{seq}] worker 异常: {type(e).__name__}: {str(e)[:160]}")


def publish_flow(items, accounts, mode):
    """按分配方式把「待发布」商品分给账号，账号级并发发布（默认 3 个账号同时）。
    返回 'limit' / ''。"""
    mode = mode if mode in DIST_LABELS else "rotate"
    seqs = _sel_seqs(accounts)
    cfg = _load_cfg()
    say("\n" + "=" * 70)
    say(f"【发布作品+千川】待发布 {len(items)} 个商品，分配方式：{DIST_LABELS[mode]}")
    say(f"    并发：同时最多 {WORKERS} 个账号；每个账号每批最多 {ACC_BATCH} 个商品"
        f"（一批发完只等一次 240 秒后统一建计划）")
    say("    方式：按账号管理的「发布类型」（图文=AI 商品图挂车 / 视频=账号模板视频挂车）→ 千川添加源素材(本地视频)建计划")
    say("=" * 70)
    plan, ledger, runmod = _account_plan(seqs, cfg)
    for p in plan:
        say(f"    账号{p['seq']} {p['name']}：今日上限 {p['count']}({p['src']})，"
            f"已发 {p['done']}，剩余 {p['left']}")
    if not plan:
        say("[发布] 没有可用账号")
        return "done"
    all_seqs = [p["seq"] for p in plan]

    queues, leftover = _build_queues(items, plan, mode)
    say(f"\n[{DIST_LABELS[mode]}] 分配结果（按账号执行，每账号每批 ≤{ACC_BATCH} 个）：")
    got = {seq for seq, _ in queues}
    for seq, pids in queues:
        batches = [pids[i:i + ACC_BATCH] for i in range(0, len(pids), ACC_BATCH)]
        say(f"    账号{seq} ← {len(pids)} 个（{len(batches)} 批）：{', '.join(pids)}")
        for bi, b in enumerate(batches, 1):
            say(f"      第{bi}批：{', '.join(b)}")
    for seq in all_seqs:
        if seq not in got:
            say(f"    账号{seq} ← 0 个")
    if leftover:
        say(f"    未分配到（今日额度为 0 或该号已发过）：{len(leftover)} 个")

    assigned_by_pid = {}
    for seq, pids in queues:
        for pid in pids:
            assigned_by_pid.setdefault(pid, []).append(seq)
    for pid, sks in assigned_by_pid.items():
        hot_lib.update(
            pid, state="publishing",
            detail=f"发布中：{len(sks)} 个账号并发（每账号每批≤{ACC_BATCH}个）"
                   f" → 千川建计划…")

    results = {}
    res_lock = threading.Lock()
    if queues:
        q = queue.Queue()
        for seq, pids in queues:
            q.put((seq, pids))
        nworkers = max(1, min(WORKERS, len(queues)))
        threads = []
        try:
            for i in range(nworkers):
                t = threading.Thread(target=_worker_loop,
                                     args=(q, cfg, results, res_lock),
                                     name=f"hot-acc-{i}", daemon=True)
                t.start()
                threads.append(t)
            while any(t.is_alive() for t in threads):
                time.sleep(0.2)
        finally:
            # 停止/异常：把还在跑的 worker 进程组（含其 Chrome）整组终止，
            # 否则用户点「停止」后它们可能继续发作品
            _kill_active_workers()
            t0 = time.time()
            while any(t.is_alive() for t in threads) and time.time() - t0 < 3:
                time.sleep(0.1)

    # 所有账号 worker 结束（或被停止）后，按商品聚合各账号结果写回商品库
    for pid, sks in assigned_by_pid.items():
        evs = {}
        for s in sks:
            ev = results.get((pid, s))
            if ev is None:
                ev = {"state": "collected", "vid": "", "limit_hit": True,
                      "detail": "发布中断，保留「待发布」，下次开始继续"}
            evs[s] = ev
        _record_eval(pid, _aggregate_ev(pid, sks, evs))

    if leftover:
        # 未分配到的：有账号还没发过但今日没额度 → 保留「待发布」等下次；
        # 所有选中账号都已发过 → 读台账判定（已完成/已发布待补建）
        since0 = _last_log_id(cfg)
        used_map = {p["seq"]: p["used"] for p in plan}
        required = [p["seq"] for p in plan if not p.get("skip")]
        for it in leftover:
            pid = it["pid"]
            lacking = [s for s in required if pid not in used_map.get(s, set())]
            if lacking:
                ev = {"state": "collected", "vid": "", "limit_hit": True,
                      "detail": f"今日剩余额度已用完，保留「待发布」"
                                f"（未发账号 {','.join(map(str, lacking))}）"}
            else:
                ev = _eval_item(pid, since0, [], all_seqs, cfg, 0)
            _record_eval(pid, ev)
    return "limit" if hot_lib.count_state("collected") > 0 else ""


def _collect_pending():
    """采集商品库里所有「待采集」商品（无素材从商品库+选品表删除）。
    返回 'done'/'paused'。"""
    while True:
        pend = hot_lib.claim("pending", "collecting", COLLECT_CHUNK,
                             "采集中：罗盘/蝉选搜源素材并下载…")
        if not pend:
            return "done"
        _, pause = collect_batch(pend)
        if pause:
            return "paused"


# ---------------------------------------------------------------- 主循环
def _loop(accounts, mode, distribute):
    if mode == "collect":
        return _collect_pending()
    # 「开始批量发布」/「一键采集+发布」：发布前若有未采集商品，先自动采集（同「开始采集」逻辑：无素材即删除）
    pend_n = hot_lib.count_state("pending")
    if mode == "both":
        say("\n" + "=" * 70)
        say("【一键采集+发布 · 第 1 步】采集商品库所有「待采集」商品"
            + (f"（当前 {pend_n} 个）" if pend_n else "（当前没有待采集商品，跳过采集）"))
        say("=" * 70)
    if pend_n:
        say(f"[发布] 还有 {pend_n} 个未采集商品，先自动采集（无素材自动删除）…")
        r = _collect_pending()
        if r == "paused":
            return "paused"
    if mode == "both":
        say("\n" + "=" * 70)
        say("【一键采集+发布 · 第 2 步】开始批量发布「待发布」商品")
        say("=" * 70)
    items = [it for it in hot_lib.list_items() if it["state"] == "collected"]
    if not items:
        say("[发布] 商品库没有「待发布」的商品（可能未采集到素材或已全部发完）")
        return "done"
    return publish_flow(items, accounts, distribute)


def _summary_notify(result, mode="publish"):
    if mode == "collect":
        col = hot_lib.count_state("collected")
        pend = hot_lib.count_state("pending")
        fail = hot_lib.count_state("failed")
        deleted = _STATS["deleted"]
        if not (col or pend or fail or deleted) and result not in ("paused", "error"):
            say("[爆款商品发布·采集] 商品库没有待采集的商品")
            return
        lines = ["【爆款商品发布·采集结束】"]
        if result == "paused":
            lines.append("⏸ 采集暂停（配额/解析接口异常）：剩余商品保留「待采集」，可稍后重新点开始采集")
        elif result == "error":
            lines.append("❌ 采集异常结束，详见运行日志")
        lines.append(f"✅ 素材已就绪（待发布）{col} 个")
        if deleted:
            show = "、".join(deleted[:8]) + (f" 等{len(deleted)}个" if len(deleted) > 8 else "")
            lines.append(f"🗑 没搜到素材已删除（商品库+选品表）{len(deleted)}：{show}")
        if fail:
            lines.append(f"❌ 采集失败（可重试）{fail} 个")
        if pend:
            lines.append(f"⏳ 仍待采集 {pend} 个")
        notify("\n".join(lines))
        return
    total = sum(len(_STATS[k]) for k in _STATS)
    if total == 0 and result not in ("paused", "limit"):
        say({"stopped": "[爆款商品发布] 已停止（本次没有完成的商品）",
             "error": "[爆款商品发布] 异常结束，详见运行日志"}.get(
                 result, "[爆款商品发布] 商品库没有待处理商品"))
        return
    lines = ["【爆款商品发布·一键采集+发布】批量任务结束" if mode == "both"
             else "【爆款商品发布】批量任务结束"]
    if result == "limit":
        lines.append("⏸ 今日发布上限已用完：剩余商品保留「待发布」，明天再点开始执行继续")
    elif result == "paused":
        lines.append("⏸ 采集暂停（配额/解析接口异常）：剩余商品保留待处理，可稍后重试")

    def fmt(name, arr):
        if arr:
            show = "、".join(arr[:8]) + (f" 等{len(arr)}个" if len(arr) > 8 else "")
            lines.append(f"{name} {len(arr)}：{show}")

    fmt("✅ 已完成(抖音作品+千川计划)", _STATS["done"])
    fmt("⚠️ 已发布·待补建千川", _STATS["published"])
    fmt("❌ 失败", _STATS["failed"])
    fmt("🗑 没搜到素材已删除（商品库+选品表）", _STATS["deleted"])
    left = hot_lib.count_state("collected")
    if left and result != "limit":
        lines.append(f"⏳ 待发布剩余 {left} 个")
    notify("\n".join(lines))


def main():
    global WORKERS, ACC_BATCH
    ap = argparse.ArgumentParser()
    ap.add_argument("--accounts", default="all",
                    help="all 或账号序号逗号分隔（如 1,3,5）")
    ap.add_argument("--mode", choices=["publish", "collect", "both"], default="publish",
                    help="collect=只采集（开始采集）；publish=开始批量发布；both=一键采集+发布（先采集再发布）")
    ap.add_argument("--distribute", choices=list(DIST_LABELS), default="rotate",
                    help="publish 分配方式：rotate 轮转分摊 / single 单商品单号 / multi 单商品多号")
    ap.add_argument("--workers", type=int, default=WORKERS,
                    help="账号级并发数（默认 %d：同时最多几个账号在发布）" % WORKERS)
    ap.add_argument("--acc-batch", type=int, default=ACC_BATCH,
                    help="每个账号每批最多连续发几个商品（默认 %d，一批发完只等一次 240 秒）" % ACC_BATCH)
    ap.add_argument("--batch-size", type=int, default=5,
                    help="兼容旧参数（已不使用，采集内部固定每批 %d 个）" % COLLECT_CHUNK)
    args = ap.parse_args()
    mode = args.mode if args.mode in ("publish", "collect", "both") else "publish"
    distribute = args.distribute if args.distribute in DIST_LABELS else "rotate"
    WORKERS = max(1, min(10, int(args.workers or WORKERS)))
    ACC_BATCH = max(1, min(10, int(args.acc_batch or ACC_BATCH)))
    signal.signal(signal.SIGTERM, _on_term)
    try:
        signal.signal(signal.SIGINT, _on_term)
    except Exception:
        pass
    hot_lib.reset_inflight()
    hot_lib.kv_set("run_state", "running")
    hot_lib.kv_set("run_mode", mode)
    hot_lib.kv_set("run_started", time.strftime("%Y-%m-%d %H:%M:%S"))
    result = "error"
    try:
        if mode == "collect":
            say("[爆款商品发布] 启动「开始采集」：采集商品库所有待采集商品的源素材"
                "（无素材的从商品库+选品表删除）")
        else:
            hot_lib.kv_set("last_distribute", distribute)
            label = "一键采集+发布" if mode == "both" else "开始批量发布"
            say(f"[爆款商品发布] 启动「{label}」：账号={args.accounts}，"
                f"分配方式={DIST_LABELS[distribute]}，并发={WORKERS}个账号，"
                f"每账号每批≤{ACC_BATCH}个商品")
        result = _loop(args.accounts, mode, distribute)
    except SystemExit:
        say("\n[停止] 收到停止信号：已中断当前子任务，未完成商品保留在库中，下次继续")
        result = "stopped"
        raise
    except Exception as e:
        say(f"\n[异常] {type(e).__name__}: {e}")
        result = "error"
    finally:
        rst = hot_lib.reset_inflight()
        if rst["collecting"] or rst["publishing"]:
            say(f"[收尾] 中断商品退回待处理：采集 {rst['collecting']} 个，"
                f"发布 {rst['publishing']} 个")
        hot_lib.kv_set("run_state", "idle")
        hot_lib.kv_set("run_mode", "")
        hot_lib.kv_set("run_finished", time.strftime("%Y-%m-%d %H:%M:%S"))
        try:
            _summary_notify(result, mode)
        except Exception as e:
            say(f"[汇总通知] 失败: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
