# -*- coding: utf-8 -*-
"""爆款商品发布 · 批量执行器（后台任务，由 Web 页面「爆款商品发布」启动）。

按商品库（hot_lib / hot_publish.db）里待处理的商品ID 分批执行：
  1) 采集：batch_download.py --only <本批ID> --source auto --no-fx --no-cart-del
       → 罗盘/蝉选搜源素材下载到 发布素材/<商品ID>/（视频-N.mp4 + 商品主图）
       → 不在选品表的商品下载时自动补录（标题/链接/时间/类目）
       → 没搜到素材的商品：标记「无素材·已跳过」并发企业微信通知，继续其它商品
  2) 发布：run.py publish --pid <本批ID> --real --post-type image [--account/--all]
       → AI 商品图生成图文作品挂购物车发布（抖音）
       → 等 240 秒 → 千川添加商品（自动确认/改回公开）→ 自选素材上传本地源视频
         → 建计划 → 按设置暂停 → 作品设私密
每批「采集完立刻发布」，进度逐条写库；随时可停，下次点「开始批量发布」继续。

用法: python hot_publish.py --accounts all|1,3,5 --batch-size 5
"""
import argparse
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))          # /app/dymatrix
ROOT = os.path.dirname(BASE)                               # /app
XP_DIR = os.path.join(ROOT, "xuanpin")
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import hot_lib  # noqa: E402

PY = sys.executable
CHILD = {"proc": None}
_STATS = {"done": [], "published": [], "failed": [], "no_material": []}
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
                hot_lib.update(pid, state="no_material",
                               detail=f"没搜到源素材，已跳过（{reason}）")
                say(f"  {pid}: 没搜到源素材 → 跳过（{reason}）")
            else:
                failed.append(pid)
                hot_lib.update(pid, state="failed",
                               detail=f"采集未完成（{reason}），可重试")
        if nomat:
            _STATS["no_material"].extend(p for p, _ in nomat)
            msg = [f"【爆款商品发布】以下 {len(nomat)} 个商品没搜到源素材，已跳过："]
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
        c = sqlite3.connect(db)
        try:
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
    try:
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        try:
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
            for r in c.execute(
                    "SELECT seq, step, detail FROM run_log WHERE id>? AND ok=0 "
                    "ORDER BY id", (since,)):
                d = r["detail"] or ""
                if pid in d:
                    errs_new.append((int(r["seq"] or 0), r["step"], d))
        finally:
            c.close()
    except Exception as e:
        say(f"    [warn] 读取台账失败: {e}")

    joined = "\n".join(lines)
    if hist_pub:
        pub_seqs = sorted(hist_pub)
        missing = [s for s in pub_seqs if s not in plan_seqs]
        vid = hist_pub[pub_seqs[0]]
        if not missing:
            return {"state": "done", "vid": vid,
                    "detail": f"已发布图文（账号 {','.join(map(str, pub_seqs))}）"
                              f" + 千川计划已建"}
        note = ""
        for _s, step, d in reversed(errs_new):
            if step == "step2_publish_plan":
                note = d.split(":", 1)[-1].strip()[:110]
                break
        return {"state": "published", "vid": vid,
                "detail": f"已发布图文（账号 {','.join(map(str, pub_seqs))}），"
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
    ):
        if pat in joined:
            strong = msg
            break
    if not attempted and rc == 0 and not strong:
        return {"state": "collected", "vid": "", "limit_hit": True,
                "detail": "本轮未轮到（账号今日剩余名额先给了其它商品），"
                          "保留「待发布」，下次开始继续"}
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


def publish_batch(items, accounts):
    """发布本批商品（AI 图文挂车 + 千川建计划）。返回 limit_hit 布尔。"""
    pids = [it["pid"] for it in items]
    seqs = _sel_seqs(accounts)
    say("\n" + "=" * 70)
    say(f"【步骤2/2 发布作品+千川】本批 {len(pids)} 个商品：{', '.join(pids)}")
    say(f"    账号：{'全部账号 ' + str(seqs) if str(accounts).strip().lower() == 'all' else accounts}")
    say("    方式：AI 商品图 → 图文作品挂购物车发布 → 千川添加源素材(本地视频)建计划")
    say("=" * 70)
    cfg = _load_cfg()
    since = _last_log_id(cfg)
    hot_lib.update_many(pids, state="publishing",
                        detail="发布中：AI图文发布 → 千川建计划…")
    cmd = [PY, "run.py", "publish", "--pid", ",".join(pids), "--real",
           "--post-type", "image", "--no-fill"]
    if str(accounts).strip().lower() == "all":
        cmd.append("--all")
    else:
        cmd += ["--account", str(accounts).strip()]
    try:
        rc, lines = run_cmd(cmd, BASE, _child_env("publish"))
    except Exception as e:
        hot_lib.update_many(
            pids, state="collected",
            detail=f"发布中断（{str(e)[:100]}），可再次开始继续")
        say(f"[发布] 启动失败: {e}")
        return "abort"
    say(f"[发布] run.py 结束 rc={rc}，读取台账判定每个商品结果…")
    limit_hit = False
    for it in items:
        pid = it["pid"]
        ev = _eval_item(pid, since, lines, seqs, cfg, rc)
        st = ev["state"]
        if ev.get("limit_hit"):
            limit_hit = True
        if st == "done":
            _STATS["done"].append(pid)
        elif st == "published":
            _STATS["published"].append(pid)
        elif st == "failed":
            _STATS["failed"].append(pid)
        elif st == "collected" and not ev.get("limit_hit"):
            _STATS["failed"].append(pid)
        say(f"  {pid} -> {hot_lib.STATE_LABELS.get(st, st)}：{ev['detail']}")
        hot_lib.update(pid, state=st, detail=ev["detail"],
                       vid=ev.get("vid") or "")
    return "limit" if limit_hit else ""


# ---------------------------------------------------------------- 主循环
def _loop(accounts, batch_size):
    while True:
        pend = hot_lib.claim("pending", "collecting", batch_size,
                             "采集中：罗盘/蝉选搜源素材并下载…")
        if pend:
            collected, pause = collect_batch(pend)
            if pause:
                return "paused"
            if collected:
                pub_items = [hot_lib.get_item(p) for p in collected]
                pub_items = [x for x in pub_items if x]
                if pub_items:
                    res = publish_batch(pub_items, accounts)
                    if res in ("limit", "abort"):
                        return "limit" if res == "limit" else "paused"
            continue
        col = hot_lib.claim("collected", "publishing", batch_size,
                            "发布中：AI图文发布 → 千川建计划…")
        if col:
            res = publish_batch(col, accounts)
            if res in ("limit", "abort"):
                return "limit" if res == "limit" else "paused"
            continue
        return "done"


def _summary_notify(result):
    total = sum(len(_STATS[k]) for k in _STATS)
    if total == 0 and result not in ("paused", "limit"):
        say({"stopped": "[爆款商品发布] 已停止（本次没有完成的商品）",
             "error": "[爆款商品发布] 异常结束，详见运行日志"}.get(
                 result, "[爆款商品发布] 商品库没有待处理商品"))
        return
    lines = ["【爆款商品发布】批量任务结束"]
    if result == "limit":
        lines.append("⏸ 今日发布上限已用完：剩余商品保留「待发布」，明天再点开始执行继续")
    elif result == "paused":
        lines.append("⏸ 采集暂停（配额/解析接口异常）：剩余商品保留待处理，可稍后重试")

    def fmt(name, arr):
        if arr:
            show = "、".join(arr[:8]) + (f" 等{len(arr)}个" if len(arr) > 8 else "")
            lines.append(f"{name} {len(arr)}：{show}")

    fmt("✅ 已完成(图文+千川计划)", _STATS["done"])
    fmt("⚠️ 已发布·待补建千川", _STATS["published"])
    fmt("❌ 失败", _STATS["failed"])
    fmt("⏭ 没搜到素材已跳过", _STATS["no_material"])
    notify("\n".join(lines))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--accounts", default="all",
                    help="all 或账号序号逗号分隔（如 1,3,5）")
    ap.add_argument("--batch-size", type=int, default=5)
    args = ap.parse_args()
    signal.signal(signal.SIGTERM, _on_term)
    try:
        signal.signal(signal.SIGINT, _on_term)
    except Exception:
        pass
    hot_lib.reset_inflight()
    hot_lib.kv_set("run_state", "running")
    hot_lib.kv_set("run_started", time.strftime("%Y-%m-%d %H:%M:%S"))
    result = "error"
    try:
        say(f"[爆款商品发布] 启动：账号={args.accounts}，"
            f"每批 {max(1, min(20, int(args.batch_size or 5)))} 个商品")
        result = _loop(args.accounts, max(1, min(20, int(args.batch_size or 5))))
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
        hot_lib.kv_set("run_finished", time.strftime("%Y-%m-%d %H:%M:%S"))
        try:
            _summary_notify(result)
        except Exception as e:
            say(f"[汇总通知] 失败: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
