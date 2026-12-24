# -*- coding: utf-8 -*-
"""统一入口：
  python run.py init                  生成 accounts.json 并同步台账
  python run.py fans  --account 1     单账号采集粉丝数
  python run.py fans  --all           全部账号依次采集（串行+节流）
  python run.py publish/qc/hide       各环节（演示后启用）
  python run.py status                控制台查看进度
  python run.py export                导出 Excel 台账
"""
import argparse
import json
import os
import random
import re
import sys
import time

import app_settings

# 打包成 exe 后 __file__ 在临时解压目录，程序目录要用 app_settings.app_dir()
BASE = app_settings.app_dir()
if not getattr(sys, "frozen", False):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import assets  # noqa: E402
import accounts_mgr  # noqa: E402
import copy_lib  # noqa: E402
from browser import BrowserPool, human_pause  # noqa: E402
from ledger import Ledger  # noqa: E402
import steps.step0_fans as step0  # noqa: E402
import steps.step1_publish as step1  # noqa: E402
import steps.step1_image_post as step1i  # noqa: E402
import steps.step1_card_post as step1c  # noqa: E402
import steps.step1_real_post as step1r  # noqa: E402
import health_assets  # noqa: E402
import real_pool  # noqa: E402
import steps.step2_qianchuan as step2  # noqa: E402
import steps.step3_hide as step3  # noqa: E402

from app_settings import load_config  # noqa: E402
CFG = load_config()


class _Tee:
    """同时写控制台和日志文件（exe 无控制台时也能在界面里看到进度）"""

    def __init__(self, *streams):
        self.streams = [s for s in streams if s]

    def write(self, s):
        for st in self.streams:
            try:
                st.write(s)
                st.flush()
            except Exception:
                pass
        return len(s)

    def flush(self):
        for st in self.streams:
            try:
                st.flush()
            except Exception:
                pass

    def isatty(self):
        return False


def load_accounts():
    p = os.path.join(BASE, CFG.get("accounts_file", "accounts.json"))
    if not os.path.exists(p):
        print("还没有账号：打开软件 → 底部「账号管理」→ 填数量 → 生成")
        sys.exit(1)
    return json.load(open(p, encoding="utf-8"))


def scan_products():
    """扫描素材目录：没有素材视频的商品跳过。
    2026-12-05 起特效视频不再预生成，发布时按账号模板 + 素材段现拼。"""
    return assets.scan(CFG)


def _acc_auto_hide(acc, flow=None):
    """该账号是否开启「抖音作品发布后设私密」。
    2026-12-20 起由账号管理里的账号级开关决定（默认开启，兼容旧数据）。"""
    return accounts_mgr.auto_hide(acc, (flow or {}).get("auto_hide", True))


MAX_PUBS_PER_PRODUCT = 3   # 每条作品最多被几个账号发布（发布账号数满了排最后）


def alloc_products(ledger, count, seq=None, extra_avoid=None):
    """扫描素材目录同步台账，再按「发布账号数少 → 使用次数少」分配。
    已从磁盘消失的商品目录不再占用名额；返回行带 dir/fx_video/videos。
    规则：
    1. 优先分「从没被发布过」的作品，其次发布账号数少的；
    2. 一条作品最多被 MAX_PUBS_PER_PRODUCT 个账号发布，
       满了的排到最后（商品池不够发了才轮到）；
    3. seq 给了就优先分这个号没发过的——发过的自动让给别的号；
    4. 商品池实在不够才复用该号发过的（选发布账号数/使用次数最少的）。
    extra_avoid：额外排除的商品ID（本次发布已失败过的，避免补发时重选）"""
    prods = scan_products()
    ledger.sync_products(
        [{"pid": p["pid"], "fx_video": p["fx_video"],
          "video_count": p["video_count"]} for p in prods])
    avoid = ledger.used_pids(seq) if seq else set()
    if extra_avoid:
        avoid = set(avoid) | {str(x) for x in extra_avoid}
    pub_map = ledger.published_map()
    rows = ledger.alloc_products(count, valid=[p["pid"] for p in prods],
                                 avoid=avoid, pub_map=pub_map,
                                 max_pubs=MAX_PUBS_PER_PRODUCT)
    reused = sum(1 for r in rows if r["pid"] in avoid)
    if seq and reused:
        print(f"    [提示] 商品池不够，其中 {reused} 个是账号{seq}以前发过的"
              f"（已选发布账号数最少的）")
    full = [r["pid"] for r in rows
            if len(pub_map.get(r["pid"], [])) >= MAX_PUBS_PER_PRODUCT]
    if full:
        print(f"    [提示] {len(full)} 条作品发布账号数已达上限"
              f"（{MAX_PUBS_PER_PRODUCT} 个），本次尽量避开")
    m = {p["pid"]: p for p in prods}
    for r in rows:
        p = m.get(r["pid"])
        if p:
            r["dir"] = p["dir"]
            r["fx_video"] = p["fx_video"]
            # 2026-12-01 特效视频轮换：全部候选带给 step1（发布前挑没用过的）
            r["fx_videos"] = p.get("fx_videos") or (
                [p["fx_video"]] if p["fx_video"] else [])
            r["videos"] = p["videos"]
            r["video_count"] = p["video_count"]
    return rows


def pending_qc(ledger, seq, only_pids=None, day=None, hours=168,
               include_ignored=False):
    """该账号「抖音发布成功、但千川计划没建成功」的商品。

    每日发布条数（5/10条）只限制抖音发作品，千川建计划/暂停不受这个数限制，
    也不受日期限制——所以这里默认回看 7 天，哪天发的都能补。
    day="2026-11-05" 则只看那一天。返回 [{"pid","vid","title","ts"}]。
    include_ignored=True 把「已忽略」的也带上（行里 ignored=True），
    界面用来展示和恢复；默认不返回已忽略的。
    """
    if day:
        cond, params = "date(ts)=?", [day]
    else:
        cond = "ts>=datetime('now','localtime','-%d hours')" % int(hours)
        params = []
    published, seen = [], set()
    try:
        with ledger.conn() as c:
            rows = [(r[0] or "", r[1] or "", r[2] or "") for r in c.execute(
                f"SELECT detail, ts, step FROM run_log WHERE seq=? AND "
                f"step IN ('step1_publish','step1_image_publish') AND ok=1 "
                f"AND {cond} ORDER BY id ASC",
                [seq] + params)]
    except Exception:
        rows = []
    for detail, ts, step in rows:
        if detail.startswith("[演练]"):
            continue
        m = re.match(r"(\d{8,25})\s", detail)
        if not m or m.group(1) in seen:
            continue
        pid = m.group(1)
        seen.add(pid)
        vid = re.search(r"vid=(\d+)", detail)
        t = re.search(r"标题=([^|]*)", detail)
        published.append({"pid": pid,
                          "vid": vid.group(1) if vid else "",
                          "title": (t.group(1).strip() if t else ""),
                          "ts": ts,
                          "post_type": ("image"
                                        if step == "step1_image_publish"
                                        else "video")})
    done = {}          # pid -> 最后一次「建计划成功」的时间
    try:
        with ledger.conn() as c:
            for detail, ts in [tuple(r) for r in c.execute(
                    f"SELECT detail, ts FROM run_log WHERE seq=? AND "
                    f"step='step2_publish_plan' AND ok=1 AND {cond}",
                    [seq] + params)]:
                detail = detail or ""
                if detail.startswith("[演练]"):
                    continue
                # 老记录写「商品=xxx」，新记录写「pid=xxx」，两种都算建好了
                m = re.search(r"(?:pid|商品)[=：](\d{8,25})", detail)
                if m:
                    old = done.get(m.group(1), "")
                    if (ts or "") > old:
                        done[m.group(1)] = ts or ""
    except Exception:
        pass
    # 计划建好后在千川后台被手动删掉/作废的商品：用户打了「打回待补」标记，
    # 标记时间晚于最后一次成功记录就等于计划已不存在，重新算待补建
    try:
        redo = ledger.qc_redone(seq) or {}
    except Exception:
        redo = {}
    for _pid, _ts in redo.items():
        if _pid in done and (_ts or "") >= (done.get(_pid) or ""):
            done.pop(_pid)

    out = [p for p in published if p["pid"] not in done]
    # 已忽略的不再提示补建（用户手动在千川建过计划就会忽略它）
    want = [str(x) for x in only_pids] if only_pids else []
    try:
        ign = ledger.qc_ignored(seq) or set()
    except Exception:
        ign = set()
    # 被「删除」的商品彻底移出清单：连显式点名也不再补建，
    # 只能去台账把 qc_deleted 里的记录删掉才会回来（提示一下，别让人困惑）
    try:
        dele = ledger.qc_deleted(seq) or set()
    except Exception:
        dele = set()
    if dele:
        for w in want:
            if w in dele:
                print(f"    [补建] {w} 已被「删除」移出补建清单，跳过"
                      f"（要恢复请用 qc_redo.py 或删 qc_deleted 记录）")
        out = [p for p in out if p["pid"] not in dele]
    for p in out:
        p["ignored"] = p["pid"] in ign
    if not include_ignored:
        # 显式点名要补的商品不受忽略名单限制（临时想再建一次也能建）
        out = [p for p in out if not p["ignored"] or p["pid"] in want]
    if only_pids:
        out = [p for p in out if p["pid"] in want] + [
            {"pid": w, "vid": "", "title": "", "ts": "",
             "ignored": w in ign} for w in want
            if w not in {p["pid"] for p in published} and w not in dele]
    return out


def today_published(ledger, seq):
    """今天这个号已经发出去的抖音作品数（不含演练）：
    软件真实发布数 + 界面里登记的「手动已发」条数。
    只用来扣减「每日发布条数」，千川建计划/暂停不参与计数。"""
    return ledger.published_today(seq) + ledger.extra_today(seq)


def decide_publish_count(page, acc, ledger, cfg):
    """确定今天发几条。优先级：封禁=0 > 健康分购物车配额 > 手动指定 >
    台账未过期 > 现场采集。返回 (count, 来源说明)。"""
    seq = acc["seq"]
    # 健康分不足：每天最多添加购物车 1 次、每周（自然周）最多 3 次。
    # 按实际挂车成功数计次（含后续发布失败/演练），不只是按成功发布数。
    if accounts_mgr.health_low(acc):
        used_today, used_week = ledger.cart_usage(seq)
        if used_today >= 1 or used_week >= 3:
            return 0, (f"健康分不足(购物车今日{used_today}/1、"
                       f"本周{used_week}/3，配额已用完)")
        return 1, "健康分不足(购物车限1次/天、3次/周)"
    refresh_days = int(cfg.get("fans_refresh_days", 7))
    info = ledger.get(seq) or {}
    if info.get("manual_count"):
        return info["manual_count"], "手动指定"
    if info.get("fans_updated"):
        try:
            age = time.time() - time.mktime(
                time.strptime(info["fans_updated"], "%Y-%m-%d"))
            if age <= refresh_days * 86400 and info.get("publish_count"):
                return info["publish_count"], f"台账缓存({info['fans_updated']})"
        except ValueError:
            pass
    # 过期或没有数据 -> 现场采集
    r = step0.run(page, acc, ledger, cfg)
    ledger.update(seq, fans_updated=time.strftime("%Y-%m-%d"))
    return r["publish_count"], f"刚采集(粉丝{r['fans']})"


def _pause_with_retry(pool, page, acc, ledger, seq):
    """批量暂停；建计划/补建中途浏览器可能被重启过，
    先拿活页面，失败再重启浏览器重试一次"""
    plan_type = accounts_mgr.qc_plan_type(acc)
    try:
        page = pool.current_page(acc)
    except Exception:
        pass
    try:
        step2.pause_all(page, ledger, seq, plan_type)
    except Exception as e:
        ledger.log(seq, "step2_pause_plan", False, str(e)[:200])
        print(f"    [暂停失败] {str(e)[:160]}，重启浏览器后重试…")
        try:
            page2 = pool.restart(acc)
            step2.pause_all(page2, ledger, seq, plan_type)
        except Exception as e2:
            ledger.log(seq, "step2_pause_plan", False, str(e2)[:200])
            print(f"    [暂停重试失败] {str(e2)[:160]}。"
                  f"请稍后单独补跑暂停，避免计划空耗预算")


def _make_pause_one(pool, acc, ledger, seq):
    """单条计划发布成功后立即暂停的回调（step2 每建完一条调一次）。
    页面挂死/加载失败时先重启浏览器再试一次，而不是干等后放弃；
    重启后仍失败才记日志——最后还有批量 pause_all 兜底。"""
    plan_type = accounts_mgr.qc_plan_type(acc)
    def _pause_one():
        try:
            page = pool.current_page(acc)   # 中途重启过浏览器时拿新页面
            step2.pause_running(page, ledger, seq, plan_type)
            return
        except Exception as e:
            msg = str(e)
            dead = ("Target page" in msg or "has been closed" in msg
                    or "加载失败" in msg or "ERR_" in msg)
            if not dead:
                ledger.log(seq, "step2_pause_plan", False,
                           f"(单条暂停失败，最后批量兜底) {msg[:150]}")
                print(f"    [单条暂停失败] {msg[:120]}"
                      f"（不中断，最后会再批量暂停兜底）")
                return
            # 页面挂了/反复加载失败：重启千川浏览器再试，而不是等死
            print(f"    [单条暂停失败] {msg[:110]}")
            print("    [千川] 重启浏览器后重新暂停…")
            try:
                page2 = pool.restart(acc)
                step2.pause_running(page2, ledger, seq, plan_type)
                ledger.log(seq, "step2_pause_plan", True,
                           "单条暂停：重启浏览器后成功")
                print("    [千川] 重启后暂停成功")
            except Exception as e2:
                ledger.log(seq, "step2_pause_plan", False,
                           f"(单条暂停失败含重启重试，最后批量兜底) {str(e2)[:150]}")
                print(f"    [单条暂停失败] 重启后仍失败: {str(e2)[:120]}"
                      f"（不中断，最后会再批量暂停兜底）")
    return _pause_one


class _StepDone(Exception):
    """该账号流程已提前走完（如逐条发布模式），直接跳到本次运行汇总。"""


def _one_by_one_run(page, acc, ledger, cfg, products, pool, flow, seq,
                    is_image=False):
    """逐条发布模式（账号管理里按号设置 one_by_one）。

    目的：有些号发完作品没多久就被判违规扣健康分 —— 把作品公开曝光
    时间压到最短。每条商品：
      抖音发 1 条（挂购物车；is_image=True 走 AI 商品图图文）→
      千川轮询等商品可添加 → 建计划 + 传素材 → 暂停（按开关）→
      立刻把这条作品设私密 → 再发下一条。
    添加商品时提示「已存在」等无法添加的：跳过上传素材、不建计划，
    只把作品设私密（step2 的 QcPlanExists / QcCannotAdd 分支处理）。

    返回 (published, qc_results)，口径与两阶段流程一致。
    """
    published, qc_all, failed = [], [], []
    vid_by_pid, hidden_ok = {}, set()
    hide_state = {"page": None}
    hide_on = _acc_auto_hide(acc, flow)

    def _cur_page():
        try:
            return pool.current_page(acc) or page
        except Exception:
            return page

    def _hide_page():
        """抖音主页专用的独立标签页（与千川页面互不干扰）。
        缓存复用；页面被浏览器重启带掉时重新开一个。
        注意：绝不能用 fresh_page——它会关掉旧页（=千川正在用的页面），
        2026-11-17 实测每次设私密后千川「页面已关闭」→ 重启重试 →
        重新传素材死循环，就是这个原因。"""
        hp = hide_state["page"]
        if hp is not None:
            try:
                if not hp.is_closed():
                    return hp
            except Exception:
                pass
            hide_state["page"] = None
        hp = pool.new_page(acc)
        hide_state["page"] = hp
        return hp

    def _drop_hide_page():
        """用完/出错时丢弃 hide 页（只关这个独立标签页，千川页面不受影响）"""
        hp = hide_state["page"]
        hide_state["page"] = None
        if hp is not None:
            try:
                if not hp.is_closed():
                    hp.close()
            except Exception:
                pass

    def _hide_pid(pid):
        """把该商品对应的抖音作品设私密（幂等：已隐藏的直接跳过）。
        失败时重开标签页（必要时重启浏览器）再试一次（2026-11-18 用户
        要求：报「Target page, context or browser has been closed」这类
        页面死亡错误时，不要直接放弃等兜底，当场自救重试）；
        两次都失败仍留给最后兜底隐藏。"""
        vid = vid_by_pid.get(pid)
        if not vid or not hide_on or vid in hidden_ok:
            return
        vids = [vid]                    # 待设私密的（重试时只剩失败的）
        for attempt in (1, 2):
            try:
                hp = _hide_page()
                if hp is None:
                    # 连标签页都开不出来 = 浏览器整个挂了：重启再试
                    print("    [设私密] 标签页开不出来（浏览器可能已退出），"
                          "重启浏览器再试…")
                    try:
                        hp = pool.restart(acc)
                    except Exception:
                        hp = None
                if hp is not None:
                    ok_h, fail_h = step3.run(hp, acc, ledger, cfg, vids)
                    if ok_h:
                        hidden_ok.update(ok_h)
                    if not fail_h:
                        return          # 全部成功
                    vids = list(fail_h)
            except Exception as e:
                print(f"    [设私密异常] {pid}: {str(e)[:120]}")
                vids = list(vids)
            if attempt == 1 and vids:
                print(f"    [设私密重试] {pid}: 第 1 次失败（{len(vids)} 个），"
                      "重新开浏览器标签页再试一次…")
                _drop_hide_page()       # 只关独立 hide 页，千川页面不受影响
        if vids:
            print(f"    [设私密] {pid}: 重试后仍未成功，留给最后兜底隐藏")

    def _unhide_pid(pid):
        """把该商品的作品改回公开（逐条模式自救：提前设私密后计划没提交成，
        千川重建要求作品公开 → 先改回公开，建成后再由 _hide_pid 重新设私密）"""
        vid = vid_by_pid.get(pid)
        if not vid or vid not in hidden_ok:
            return      # 本来就没设成私密（作品还是公开的），无需处理
        try:
            hp = _hide_page() or _cur_page()
            step3.set_public(hp, acc, ledger, vid)
            hidden_ok.discard(vid)   # 解除「已隐藏」标记：建成后会重新设私密
        except Exception:
            _drop_hide_page()
            raise    # 交给 step2 记台账并停止死等（提示手动改公开）

    total = len(products)
    dead_streak = 0
    for idx, p in enumerate(products, 1):
        pid = p["pid"]
        print(f"    --- 逐条模式 {idx}/{total}：{pid} ---")
        try:
            if is_image:
                r1 = step1i.run(_cur_page(), acc, ledger, cfg, [p])
            else:
                r1 = step1.run(_cur_page(), acc, ledger, cfg, [p])
        except Exception as e:
            print(f"    [逐条] 抖音发布异常：{str(e)[:160]}，这条跳过")
            failed.append(pid)
            continue
        if step1.health_low_hit:
            # 健康分不足（已企微通知）：停止该号后续发布；
            # 前面已发布的商品在逐条模式里已建完计划，这里直接收尾
            print("    [健康分不足/限额] 本号停止继续发布"
                  "（健康分不足或购物车日/周配额已用完）；"
                  "已发布作品的千川计划已建完")
            break
        one = [r for r in (r1 or []) if not r.get("dry_run")]
        if not one:
            if r1 and r1[0].get("dry_run"):
                print("    [逐条] 演练模式：第一条走到就绪即停"
                      "（不真发、不建计划、不设私密）")
                break
            print(f"    [逐条] {pid} 抖音没发出去，跳过千川建计划")
            failed.append(pid)
            continue
        rec = one[0]
        published.append(rec)
        vid_by_pid[pid] = rec.get("vid") or ""
        if not flow.get("auto_qc", True):
            continue        # 只发抖音不建计划：没有「可添加」这一步，直接下一条
        try:
            res = step2.run(
                _cur_page(), acc, ledger, cfg,
                [dict(p, _image_post=is_image)], pool=pool,
                pause_fn=_make_pause_one(pool, acc, ledger, seq)
                if flow.get("auto_pause", False) else None,
                after_fn=_hide_pid,
                hide_on_fail_fn=_hide_pid,   # 计划建不成也隐藏（避免公开违规）
                ready_wait_sec=600,          # 千川侧授权同步：最多等 10 分钟
                unhide_fn=_unhide_pid,       # 兼容旧逻辑（不再提前设私密）
                perm_forever=True)           # 权限未生效就一直等（走完本条才下一条）
        except Exception as e:
            ledger.log(seq, "step2_publish_plan", False, str(e)[:200])
            print(f"    [逐条] 千川建计划异常：{str(e)[:160]}（继续下一条）")
            # 无论如何建不成计划，作品也要隐藏（避免公开违规）
            try:
                _hide_pid(pid)
            except Exception as e3:
                print(f"    [逐条] 失败后隐藏作品也失败 {pid}: {str(e3)[:120]}")
            continue
        qc_all.extend(res or [])
        handled = any(r.get("built") or r.get("skip") or r.get("hidden")
                      for r in (res or []))
        dead_streak = 0 if handled else dead_streak + 1
        if dead_streak >= 3:
            print("    [逐条] 连续 3 条既没建成计划、也没确认隐藏（千川可能未登录"
                  "或页面不可用），继续跑意义不大，本次逐条流程提前停止；"
                  "登录千川后可用「补建千川」继续")
            break
        print(f"    [逐条] {pid} 处理完成（已发 {len(published)} 条）")
    if vid_by_pid:
        left = [pid for pid, v in vid_by_pid.items() if v and v not in hidden_ok]
        if left:
            print(f"    [逐条] 还有 {len(left)} 条作品没确认设私密：{left}"
                  f"（下面统一补一遍）")
            # 2026-11-24 用户规则：逐条模式本轮发布的作品全部要隐藏
            # （计划成不成都要藏，避免公开违规）——这里做最后兜底
            if hide_on:
                print(f"    === 抖音：兜底隐藏 {len(left)} 条作品 ===")
                for _p in left:
                    try:
                        _hide_pid(_p)
                    except Exception as eh:
                        print(f"    [兜底隐藏失败] {_p}: {str(eh)[:120]}")
    return published, qc_all, failed


_STEP_LABEL = {
    "step0_fans": "粉丝采集",
    "step1_publish": "抖音发布",
    "step1_image_publish": "图文发布",
    "step1_card_publish": "知识卡发布",
    "step1_real_publish": "实拍发布",
    "step2_publish_plan": "千川建计划",
    "step2_pause_plan": "千川暂停",
    "step3_hide_video": "抖音设私密",
    "rehearse": "演练",
    "fans": "粉丝采集",
    "publish": "发布流程",
    "qc": "补建千川",
    "qc-fix": "补建千川",
    "hide": "设私密",
}
_PID_RE = re.compile(r"(?:pid=)?(\d{15,25})")
_AWEME_RE = re.compile(r"aweme=([\d,]+)")


def _pid_of(detail):
    m = _PID_RE.search(str(detail or ""))
    return m.group(1) if m else ""


def qc_built_pids(ledger, seq, since_id, qc_result):
    """本次运行里「千川计划真的建成」的商品集合。

    设私密只对这里面的商品做——计划没建成的作品必须保持公开，
    否则千川侧会判「商品不可投」，下次补建永远卡在授权上。
    口径：
      - step2 返回里 built=True 的（真发布了 / 本来就有计划）；
      - 再和台账对一次（id > since_id 的本次日志），ok=1 且非「[演练]」；
      - 失败记录（ok=0）、演练、被忽略的一律不算。
    """
    built = set()
    for r in (qc_result or []):
        if r.get("built", True):
            pid = str(r.get("pid") or "").strip()
            if pid:
                built.add(pid)
    try:
        for row in ledger.logs_since(since_id, seq):
            if row.get("step") != "step2_publish_plan" or not row.get("ok"):
                continue
            detail = row.get("detail") or ""
            if detail.startswith("[演练]"):
                continue
            m = re.search(r"(?:pid|商品)[=：](\d{8,25})", detail)
            if m:
                built.add(m.group(1))
    except Exception:
        pass
    return built


def qc_skip_pids(qc_result):
    """本次运行里「按规则跳过建计划」的商品集合。

    商品不可投（重试仍失败）/ 素材视频全部上传失败：商品或素材本身的
    硬伤，建不成计划；按 2026-11-09 规则这些商品的作品也直接设私密
    （不再保持公开）。"""
    out = set()
    for r in (qc_result or []):
        if r.get("skip"):
            pid = str(r.get("pid") or "").strip()
            if pid:
                out.add(pid)
    return out


def _hidden_vids_since(ledger, seq, since_id):
    """本次运行（id > since_id）已确认隐藏成功的作品 ID 集合。

    数据来自台账 step3_hide_video 的成功记录（detail 里 aweme=1,2,3）。
    收尾阶段统一隐藏时用它跳过已隐藏的，避免重复操作。"""
    out = set()
    try:
        for row in ledger.logs_since(since_id, seq):
            if row.get("step") != "step3_hide_video" or not row.get("ok"):
                continue
            m = _AWEME_RE.search(row.get("detail") or "")
            if m:
                out.update(x for x in m.group(1).split(",") if x)
    except Exception:
        pass
    return out


def _hidden_vids_ever(ledger, seq):
    """账号历史上已确认隐藏成功的作品 ID。

    只认「已设私密 / 可能已私密」日志；排除 set_public 改回公开的记录
    （同样记 step3_hide_video 且 ok，但不是隐藏成功）。"""
    out = set()
    try:
        with ledger.conn() as c:
            rows = c.execute(
                "SELECT detail FROM run_log WHERE seq=? AND "
                "step='step3_hide_video' AND ok=1 ORDER BY id", (seq,))
            for (detail,) in rows.fetchall():
                detail = detail or ""
                if ("改回公开" in detail or "已在作品tab" in detail
                        or "无需改回" in detail):
                    continue
                if "已设私密" not in detail and "可能已私密" not in detail:
                    continue
                m = _AWEME_RE.search(detail)
                if m:
                    out.update(x for x in m.group(1).split(",") if x)
    except Exception:
        pass
    return out


def _night_vids_before_today(ledger, seq):
    """该账号「今天之前」发布的夜间无购物车作品 ID（时间正序、未隐藏的）。

    2026-12-19 用户规则：第二天跑正常发布流程时，自动把前一天发布的
    健康分不足夜间作品设私密；手动「设私密」仍保持原样（含夜间作品）。
    若之前某天漏了没隐藏，这里会一并补隐藏。"""
    out = []
    today = time.strftime("%Y-%m-%d")
    hidden = _hidden_vids_ever(ledger, seq)
    try:
        with ledger.conn() as c:
            rows = c.execute(
                "SELECT detail, ts FROM run_log WHERE seq=? AND "
                "step='step1_night_publish' AND ok=1 ORDER BY id ASC",
                (seq,)).fetchall()
    except Exception:
        return out
    for detail, ts in rows:
        detail = detail or ""
        if detail.startswith("[演练]"):
            continue
        day = str(ts or "")[:10]
        if not day or day >= today:
            continue
        m = re.search(r"vid=(\d+)", detail)
        if not m:
            continue
        vid = m.group(1)
        if vid not in hidden and vid not in out:
            out.append(vid)
    return out


def _hide_prev_night_vids(pool, page, acc, ledger, cfg, flow=None):
    """第二天发布时：自动把昨天（及更早漏隐藏的）夜间无购物车作品设私密。"""
    if flow is not None and not flow.get("auto_hide", True):
        return
    vids = _night_vids_before_today(ledger, acc["seq"])
    if not vids:
        return
    print(f"    [夜间作品] 自动隐藏昨天(及更早)无购物车作品 {len(vids)} 条: "
          f"{', '.join(vids)}")
    try:
        step3.run(page, acc, ledger, cfg, vids)
    except Exception as e:
        print(f"    [夜间作品隐藏失败] {str(e)[:140]}，重启浏览器后重试…")
        try:
            hp = pool.restart(acc)
            step3.run(hp, acc, ledger, cfg, vids)
        except Exception as e2:
            print(f"    [夜间作品隐藏重试失败] {str(e2)[:140]}"
                  "（下次发布继续尝试）")


def _unhide_vids(pool, acc, ledger, vids, state=None):
    """补建千川前把要补建商品的作品改回公开（2026-11-24 用户规则：
    批量模式最终会把作品全部隐藏，千川建计划要求作品公开）。
    2026-11-25 用户规则：不再一次性把全部待补建商品改公开，而是每条
    「公开→建→隐藏」循环，公开窗口缩到单条建计划的几分钟。
    幂等：作品本来就在作品 tab（公开）的 set_public 直接跳过。
    state: 可选 {"page": ...}，跨多次调用复用同一独立标签页
    （逐条补建几十条时避免每条都新开一个标签页）。
    用独立标签页操作抖音主页，绝不 fresh_page（会关掉千川正用的页面）；
    单条失败只记日志不中断——失败的商品补建会撞「商品不可投」，
    step2 按失败处理。"""
    vids = [v for v in dict.fromkeys(vids or []) if v]
    if not vids:
        return
    hp = None
    if state is not None:
        hp = state.get("page")
        try:
            if hp is not None and hp.is_closed():
                hp = None
        except Exception:
            hp = None
    if hp is None:
        hp = pool.new_page(acc)
        if hp is None:
            try:
                hp = pool.current_page(acc)
            except Exception:
                hp = None
    if state is not None:
        state["page"] = hp
    if hp is None:
        print("    [改公开] 页面打不开，跳过改公开"
              "（补建可能撞「商品不可投」，稍后再试）")
        return
    print(f"    [改公开] 补建前先把该商品 {len(vids)} 条作品改回公开…")
    for vid in vids:
        try:
            step3.set_public(hp, acc, ledger, vid)
        except Exception as e:
            print(f"    [改公开失败] {vid}: {str(e)[:140]}")


def _summarize_run(ledger, seq, since_id, acc=None, cfg=None):
    """本次运行汇总：发了几条、建了几条、失败在哪一步。

    数据全部来自 run_log（id > since_id，即本次运行新写的行），
    重启/换页面后重试成功的，不算失败。
    """
    try:
        rows = ledger.logs_since(since_id, seq)
    except Exception:
        return
    if not rows:
        return
    ok_keys = {(r["step"], _pid_of(r["detail"])) for r in rows if r["ok"]}
    pub, qc_ok, qc_fail, hidden, fails = set(), set(), set(), set(), []
    qc_exists = set()   # 「已存在计划跳过创建」的（成功但单独标注）
    for r in rows:
        step, detail, ok = r["step"], str(r["detail"] or ""), r["ok"]
        pid = _pid_of(detail)
        if ok:
            if step in ("step1_publish", "step1_image_publish") and pid:
                pub.add(pid)
            elif step == "step2_publish_plan" and pid:
                qc_ok.add(pid)
                if "已存在" in detail and "全域推商品" in detail:
                    qc_exists.add(pid)   # 已存在计划，跳过创建（标注）
            elif step == "step3_hide_video":
                m = _AWEME_RE.search(detail)
                if m:
                    hidden.update(x for x in m.group(1).split(",") if x)
            continue
        if pid and (step, pid) in ok_keys:
            continue                    # 重试后成功了，不算失败
        reason = detail
        if pid and reason.startswith(pid):
            reason = reason[len(pid):]
        reason = re.sub(r"（换页面.*?）$", "", reason).strip()
        reason = reason.lstrip(": ：").strip() or "未知原因"
        if step == "step2_publish_plan":
            qc_fail.add(pid or f"#{len(qc_fail)}")
        fails.append((pid or "（整体）", _STEP_LABEL.get(step, step),
                      reason[:90]))

    name = (acc or {}).get("name") or f"{seq}号"
    out = [f"================ 本次运行汇总（账号{seq} {name}） "
           f"================",
           f"抖音发布 {len(pub)} 条 ｜ 千川计划 成功 {len(qc_ok)} 条"
           + (f"（其中已存在跳过创建 {len(qc_exists)} 条）" if qc_exists else "")
           + f" / 失败 {len(qc_fail)} 条 ｜ 抖音设私密 {len(hidden)} 条"]
    if fails:
        out.append(f"失败明细（{len(fails)} 项）：")
        for pid, label, reason in fails:
            out.append(f"  · {pid}  [{label}] {reason}")
    else:
        out.append("全部成功，没有失败项")
    out.append("=" * 58)
    for ln in out:
        print("    " + ln)
    # 另存一份，方便只想看结果的时候直接打开
    try:
        import app_settings
        base = (cfg.get("output_dir") if isinstance(cfg, dict) else "") \
            or app_settings.app_dir()
        p = os.path.join(base, "data")
        os.makedirs(p, exist_ok=True)
        with open(os.path.join(p, "last_run_summary.txt"), "w",
                  encoding="utf-8") as f:
            f.write(time.strftime("汇总时间：%Y-%m-%d %H:%M:%S\n"))
            f.write("\n".join(out) + "\n")
    except Exception as e:
        print(f"    [warn] 汇总写文件失败: {e}")


def run_step(step_name, seqs, cfg, pid=None, day=None):
    import app_settings
    print("配置:", app_settings.brief(cfg.get("settings")))
    pool = BrowserPool(cfg)
    ledger = Ledger(cfg)
    # 迁移/清库后 accounts.json 可能保留账号但台账 accounts 表为空，
    # 会导致粉丝数/每日上限/手动登记 UPDATE 影响 0 行。每次发布前幂等同步。
    ledger.sync_accounts(load_accounts())
    sweep_jobs = []    # 发布流程收尾清单：每个发布过作品的账号记一条
    try:
        for seq in seqs:
            acc = next((a for a in load_accounts() if a["seq"] == seq), None)
            if not acc:
                print(f"[skip] 无序号 {seq}")
                continue
            # 2026-12-05 用户规则：账号被标记「封禁」时，
            # 即使全选账号一键发布，也不发布任何作品、直接跳过该号。
            # （「健康分不足」按购物车每天 1 次/每周 3 次限制，不再完全跳过）
            # 只拦会公开/发布作品的动作（publish / 演练 / 补建千川）；
            # 隐藏作品、暂停计划、粉丝采集不受限（安全操作，更该执行）。
            if accounts_mgr.banned(acc) and step_name in (
                    "publish", "rehearse", "qc", "qc-fix"):
                print(f"[跳过] 账号{seq} {acc['name']} 已标记「封禁」"
                      f"→ 不发布任何作品，本任务跳过该号"
                      f"（要恢复发布请到账号管理关掉该标记）")
                continue
            print(f"=== 账号{seq} {acc['name']} ===")
            since = ledger.last_log_id()    # 本次运行汇总的起点
            try:
                products = []
                with pool.session(acc) as page:
                    if step_name == "rehearse":
                        # 双保险：即使 cfg 传错（confirm=true），演练也绝不点发布
                        cfg.setdefault("publish", {})["confirm"] = False
                        prods = scan_products()
                        if pid:
                            prods = [p for p in prods if p["pid"] == str(pid)]
                        if not prods:
                            raise RuntimeError(f"没有可用商品 {pid or ''}")
                        p = prods[0]
                        print(f"    演练商品={p['pid']} 素材视频={p['video_count']}条")
                        print("    动作：上传特效视频 → 生成标题 → 加3个话题 → 挂购物车（不点发布）")
                        r = step1.run(page, acc, ledger, cfg, [p])
                        print(f"    结果: {r}")
                    elif step_name == "fans":
                        r = step0.run(page, acc, ledger, cfg)
                        ledger.update(seq, fans_updated=time.strftime("%Y-%m-%d"))
                        print(f"    粉丝={r['fans']} 应发布={r['publish_count']}")
                    elif step_name == "publish":
                        # 重置健康分信号：上一个号检测到的不影响本号判断
                        step1.reset_health_low()
                        # 2026-12-19 用户规则：第二天发布时，自动把前一天
                        # 健康分不足账号夜间发的无购物车作品设私密
                        _hide_prev_night_vids(
                            pool, page, acc, ledger, cfg,
                            {"auto_hide": _acc_auto_hide(
                                acc, cfg.get("flow"))})
                        if pid:
                            # 指定商品发布（爆款分发，可逗号分隔多个）：
                            # 不走智能分配，但「已发布过的账号跳过」，
                            # 且「每日发布条数上限」仍然生效。
                            pid_list = [x.strip() for x in str(pid).split(",")
                                        if x.strip()]
                            published_before = ledger.used_pids(seq)
                            skipped = [x for x in pid_list
                                       if x in published_before]
                            if skipped:
                                print(f"    [跳过] 账号{seq} 已发布过商品: "
                                      f"{', '.join(skipped)}")
                                pid_list = [x for x in pid_list
                                            if x not in published_before]
                            if not pid_list:
                                print("    [跳过] 指定商品均已发布过，"
                                      "本账号不再重复发布")
                                continue
                            prods_all = scan_products()
                            found = {p["pid"]: p for p in prods_all
                                     if p["pid"] in pid_list}
                            missing = [x for x in pid_list if x not in found]
                            if missing:
                                print(f"    [提示] {len(missing)} 个指定商品"
                                      f"不在素材库(跳过): {missing}")
                            if not found:
                                print("    x 指定商品都不在素材库"
                                      "（检查输出目录里是否有对应商品ID命名的"
                                      "文件夹，且里面有特效视频）")
                                continue
                            # 每日发布条数只限制「抖音发作品」：今天已发的要扣掉
                            count, src = decide_publish_count(page, acc, ledger, cfg)
                            done_today = today_published(ledger, seq)
                            left = max(0, count - done_today)
                            print(f"    每日发布上限={count} ({src})"
                                  + (f"，今天已发 {done_today} 条" if done_today else ""))
                            if left <= 0:
                                print("    今天的抖音发布条数已用完，"
                                      "指定商品本次不发布（明天再跑或先补发配额）")
                                continue
                            products = [found[x] for x in pid_list if x in found]
                            if len(products) > left:
                                products = products[:left]
                                print(f"    [提示] 指定 {len(found)} 条超过"
                                      f"今日剩余 {left} 条，本次只发前 {left} 条"
                                      "（其余明天再跑）")
                            print(f"    指定商品发布: {[p['pid'] for p in products]}"
                                  "（受每日上限限制）")
                        else:
                            # 每日发布条数只限制「抖音发作品」：今天已发的要扣掉，
                            # 千川建计划/暂停不参与这个数（见 qc-fix 分支）
                            count, src = decide_publish_count(page, acc, ledger, cfg)
                            done_today = today_published(ledger, seq)
                            left = max(0, count - done_today)
                            print(f"    每日发布上限={count} ({src})"
                                  + (f"，今天已发 {done_today} 条" if done_today else ""))
                            if left <= 0:
                                print("    今天的抖音发布条数已用完（上限只算抖音作品，"
                                      "千川计划可随时用「补建千川」单独建）")
                                continue
                            if done_today:
                                print(f"    本次还能发 {left} 条")
                            products = alloc_products(ledger, left, seq=seq)
                            print(f"    分配商品: {[p['pid'] for p in products]}")
                        # ---- 发布方式：按账号「发布类型」分流 ----
                        # image = AI 商品图 → 图文作品；video = 模板视频。
                        # 两者后续流程完全一致：千川建计划（添加商品/等权限/
                        # 自动暂停）→ 按开关设私密 → 收尾补建/兜底。
                        is_image = (accounts_mgr.post_type(acc)
                                    == accounts_mgr.POST_TYPE_IMAGE)
                        if is_image:
                            print("    === 图文发布模式（AI 商品图 → 图文作品）"
                                  "：与视频同流程，发完照常建千川/暂停/设私密 ===")
                        def _run_pub(page_, acc_, ledger_, cfg_, batch_):
                            if is_image:
                                return step1i.run(page_, acc_, ledger_, cfg_,
                                                  batch_)
                            return step1.run(page_, acc_, ledger_, cfg_,
                                             batch_)
                        # ---- 两阶段流程 ----
                        # 阶段1：抖音全部发布完（给千川授权留同步时间）
                        # 阶段2：按发布顺序逐条 千川建计划→暂停→该作品设私密
                        flow = dict(cfg.get("flow") or {})
                        flow.setdefault("auto_qc", True)
                        flow.setdefault("auto_pause", False)
                        flow.setdefault("auto_hide", True)
                        hide_on = _acc_auto_hide(acc, flow)
                        # ---- 逐条发布模式（账号管理里按号开启）----
                        # 有些号发完作品没多久就被判违规扣健康分 → 改成一条一条走：
                        # 发作品 → 等千川可添加 → 建计划 → 传素材 → 标题/主页可见
                        # → 发布计划 → 暂停计划 → 隐藏作品，再发下一条。
                        # （2026-11-24 修正：隐藏必须是最后一步；建计划失败也兜底隐藏）
                        # 千川关了（auto_qc=False）就没有「等商品可添加」这一步，
                        # 逐条模式无意义，仍走下面的批量流程。
                        if accounts_mgr.one_by_one(acc) and flow["auto_qc"]:
                            print("    === 逐条发布模式 ==="
                                  "（发一条 → 千川等商品可添加 → 建计划"
                                  " → 传素材 → 标题/主页可见 → 发布计划"
                                  " → 按设置暂停 → 隐藏作品 → 再发下一条）")
                            # 失败自动补发：没发满配额就继续补分新商品
                            # （最多补 3 轮，防止商品池整体异常时死循环）
                            quota, pub_total, qc_total = left, [], []
                            failed_pids, rounds = set(), 0
                            prods_round = products
                            while prods_round:
                                pub2, _qc2, fail2 = _one_by_one_run(
                                    page, acc, ledger, cfg, prods_round,
                                    pool, flow, seq, is_image=is_image)
                                pub_total.extend(pub2 or [])
                                qc_total.extend(_qc2 or [])
                                failed_pids.update(fail2 or [])
                                rounds += 1
                                if step1.health_low_hit:
                                    print("    [健康分不足] 停止补发分商品"
                                          "（已发布的计划已逐条建完）")
                                    break
                                deficit = quota - len(pub_total)
                                if deficit <= 0 or rounds >= 3:
                                    break
                                print(f"    [补发] 本轮 {len(fail2 or [])} 条没发成"
                                      f"（无法挂车/异常跳过），还差 {deficit} 条"
                                      " → 自动补分商品继续")
                                prods_round = alloc_products(
                                    ledger, deficit, seq=seq,
                                    extra_avoid=failed_pids)
                                if not prods_round:
                                    print("    [补发] 商品池没有可补的商品了")
                                    break
                                print(f"    补分商品: "
                                      f"{[p['pid'] for p in prods_round]}")
                            pub2, _qc2 = pub_total, qc_total
                            if pub2:
                                sweep_jobs.append(
                                    {"acc": acc, "seq": seq,
                                     "qc_sweep": False,
                                     "auto_hide": hide_on,
                                     "vids": {r["pid"]: r.get("vid")
                                              for r in pub_total if r.get("vid")},
                                     "already": _hidden_vids_since(ledger, seq,
                                                                   since)})
                            if not pub2:
                                print("    没有发布成功的商品，后续环节跳过")
                            elif flow["auto_pause"]:
                                print("    === 千川：批量暂停（逐条模式兜底） ===")
                                try:
                                    page_p = pool.current_page(acc) or page
                                except Exception:
                                    page_p = page
                                _pause_with_retry(pool, page_p, acc,
                                                  ledger, seq)
                            raise _StepDone()
                        # 失败自动补发：挂车失败/异常被跳过的商品不再占名额，
                        # 自动补分新商品直到发满配额（最多补 3 轮）。
                        # 2026-11-24 用户规则：每轮只发新补分的商品，
                        # 已发成功的绝不重发（同账号重复发作品=浪费配额）
                        attempted = []          # 本次累计参与过的商品（阶段2用）
                        batch = list(products)  # 本轮要发的商品（只含新的）
                        attempted.extend(batch)
                        published, failed_pids, rounds = [], set(), 0
                        while batch:
                            rounds += 1
                            r1 = _run_pub(page, acc, ledger, cfg, batch)
                            pub_round = [r for r in r1
                                         if not r.get("dry_run")]
                            published.extend(pub_round)
                            missed = ({p["pid"] for p in batch}
                                      - {r["pid"] for r in pub_round})
                            failed_pids.update(missed)
                            if step1.health_low_hit:
                                # 健康分不足（已企微通知）：停止该号继续发布/
                                # 补发；published 保留已发成功的，阶段2照常建计划
                                print("    [健康分不足/限额] 本号停止继续发布"
                                      "（健康分不足或购物车日/周配额已用完）；"
                                      "已发布作品的千川计划照常创建")
                                break
                            if any(r.get("dry_run") for r in (r1 or [])):
                                break        # 演练模式不补发
                            deficit = left - len(published)
                            if deficit <= 0 or rounds >= 3:
                                break
                            print(f"    [补发] 本轮 {len(missed)} 条没发成"
                                  f"（无法挂车/异常跳过），还差 {deficit} 条"
                                  " → 自动补分商品继续")
                            more = alloc_products(ledger, deficit, seq=seq,
                                                  extra_avoid=failed_pids)
                            if not more:
                                print("    [补发] 商品池没有可补的商品了")
                                break
                            print(f"    补分商品: {[p['pid'] for p in more]}")
                            batch = more          # 只发新补分的
                            attempted.extend(more)
                        pids = {r["pid"] for r in published}
                        if not published:
                            print("    没有发布成功的商品，后续环节跳过")
                            continue
                        qc_products = [dict(p, _image_post=is_image)
                                       for p in attempted
                                       if p["pid"] in pids]
                        qc_ok = None
                        # ---------- 阶段2：按发布顺序逐条 千川建计划→暂停→隐藏 ----------
                        # 抖音先全部发完，千川授权/挂车状态有时间同步；
                        # 再按发布顺序（发得最早的先建）逐条处理，
                        # 每条：建计划 → 立即暂停 → 立刻把这个作品设私密。
                        pub_vid = {r["pid"]: r.get("vid") for r in published
                                   if r.get("vid")}
                        hidden_ok = set()
                        hide_state = {"page": None}

                        def _hide_pid(pid):
                            """step2 每建完一条计划后回调：把该作品设私密。
                            在独立标签页操作抖音主页，不干扰千川页面；
                            任何异常只记日志，绝不打断建计划。"""
                            vid = pub_vid.get(pid)
                            if not vid or not hide_on:
                                return
                            try:
                                hp = hide_state["page"]
                                try:
                                    if hp is not None and hp.is_closed():
                                        hp = None
                                except Exception:
                                    hp = None
                                if hp is None:
                                    # 2026-11-24 用户规则：绝不 fresh_page——
                                    # 它会关掉千川正在用的页面，下一条计划必报
                                    # Target closed；用 new_page 另开标签页
                                    hp = pool.new_page(acc)
                                hide_state["page"] = hp
                                if hp is None:
                                    hp = pool.current_page(acc)
                                ok_h, fail_h = step3.run(hp, acc, ledger,
                                                         cfg, [vid])
                                if ok_h:
                                    hidden_ok.update(ok_h)
                                if fail_h:
                                    # 页面往往残留在批量模式，换个新标签页再 скры下一条
                                    hide_state["page"] = None
                            except Exception as e:
                                print(f"    [设私密异常] {pid}: "
                                      f"{str(e)[:120]}（最后统一补一遍）")
                                hide_state["page"] = None

                        if flow["auto_qc"]:
                            # 2026-12-24 用户要求：抖音发布完后等 240 秒
                            # （4 分钟）再建千川计划（作品同步/挂车生效需要时间，
                            # 立刻建会撞「暂无可投商品」「商品不可投」）。
                            # 只在真实发布时等——演练模式没有新作品，白等
                            # 纯浪费时间。分 10 秒一段睡：页面假死时
                            # wait_for_timeout 会抛异常，降级 time.sleep。
                            if (cfg.get("publish") or {}).get("confirm"):
                                print("    [等待] 抖音发布完成，等 240 秒"
                                      "让作品同步后再建千川计划…")
                                for _left in range(24, 0, -1):
                                    try:
                                        page.wait_for_timeout(10000)
                                    except Exception:
                                        time.sleep(10)
                                    if _left % 3 == 0 or _left == 1:
                                        print(f"    [等待] 还剩 "
                                              f"{(_left - 1) * 10} 秒")
                                print("    [等待] 240 秒到，开始建千川计划")
                            print("    === 千川：按发布顺序逐条建计划 ==="
                                  "（每条：建计划→该作品设私密）")
                            try:
                                qc_ok = step2.run(page, acc, ledger, cfg,
                                                  qc_products, pool=pool,
                                                  pause_fn=_make_pause_one(
                                                      pool, acc, ledger, seq)
                                                  if flow["auto_pause"] else None,
                                                  after_fn=_hide_pid)
                            except Exception as e:
                                # 建计划中途浏览器挂了不能直接结束流程：
                                # 重启后先把没建完的商品接着建完，
                                # 再兜底暂停（防扣费）+ 补设私密
                                ledger.log(seq, "step2_publish_plan", False,
                                           str(e)[:200])
                                print(f"    [千川中断] {str(e)[:140]}")
                                qc_ok = None
                                page = None
                                try:
                                    page = pool.restart(acc)
                                except Exception as e2:
                                    print(f"    [浏览器重启失败] "
                                          f"{str(e2)[:140]}")
                                if page is not None:
                                    try:
                                        rest_qc = pending_qc(ledger, seq)
                                        prods_map = {p["pid"]: p
                                                     for p in scan_products()}
                                        rest_products = [
                                            prods_map[r["pid"]]
                                            for r in rest_qc
                                            if r["pid"] in prods_map]
                                        if rest_products:
                                            print(f"    [千川] 中断时还有 "
                                                  f"{len(rest_products)} 个"
                                                  f"商品没建计划，继续补建…")
                                            qc_ok = step2.run(
                                                page, acc, ledger, cfg,
                                                rest_products, pool=pool,
                                                pause_fn=_make_pause_one(
                                                    pool, acc, ledger, seq)
                                                if flow["auto_pause"] else None,
                                                after_fn=_hide_pid) or []
                                    except Exception as e2:
                                        print(f"    [千川续建失败] "
                                              f"{str(e2)[:140]}，"
                                              f"稍后可用「补建千川」继续")
                        if flow["auto_pause"]:
                            if page is None:
                                print("    [跳过暂停] 浏览器重启失败，"
                                      "无法执行批量暂停（稍后请手动补暂停，"
                                      "避免计划空耗预算）")
                            else:
                                print("    === 千川：批量暂停计划（兜底） ===")
                                _pause_with_retry(pool, page, acc, ledger,
                                                  seq)
                        if hide_on:
                            # 2026-11-24 用户规则：批量模式最终也把本次发布的
                            # 全部作品设私密（和逐条模式一致，避免公开违规）。
                            # 单条回调已隐藏过的不重复；之后补建会先把作品
                            # 改回公开（见 qc 分支的 _unhide_vids）。
                            rest = [r["vid"] for r in published
                                    if r.get("vid")
                                    and r["vid"] not in hidden_ok]
                            if rest:
                                print(f"    === 抖音：补设私密 {len(rest)} 条 ===")
                                try:
                                    page_hide = pool.current_page(acc)
                                    step3.run(page_hide, acc, ledger, cfg, rest)
                                except Exception as e:
                                    # 浏览器死了就重启再试一次，不直接放弃
                                    print(f"    [补设私密失败] {str(e)[:140]}，"
                                          f"重启浏览器后重试…")
                                    try:
                                        page_hide = pool.restart(acc)
                                        step3.run(page_hide, acc, ledger,
                                                  cfg, rest)
                                    except Exception as e2:
                                        print(f"    [补设私密重试失败] "
                                              f"{str(e2)[:140]}")
                        # 登记收尾清单：全部账号跑完后统一补建/隐藏/暂停
                        sweep_jobs.append(
                            {"acc": acc, "seq": seq,
                             "auto_hide": hide_on,
                             "vids": {r["pid"]: r.get("vid") for r in published
                                      if r.get("vid")},
                             "already": _hidden_vids_since(ledger, seq, since)})
                    elif step_name in ("qc", "qc-fix"):
                        # 补建千川：只做 建计划→传视频→传素材→暂停，不碰抖音发布。
                        # 不受每日发布条数限制，也没有日期限制（默认回看 7 天）
                        flow = dict(cfg.get("flow") or {})
                        flow.setdefault("auto_pause", False)
                        want = [x.strip() for x in str(pid or "").split(",")
                                if x.strip()]
                        rows_qc = pending_qc(ledger, seq, only_pids=want or None,
                                             day=day)
                        if not rows_qc:
                            print("    没有要补建的商品：最近 7 天发布的作品都已建好"
                                  "千川计划，或者还没有发布成功的作品")
                            continue
                        print(f"    待补建 {len(rows_qc)} 个："
                              f"{[r['pid'] for r in rows_qc]}")
                        prods = {p["pid"]: p for p in scan_products()}
                        root = cfg.get("assets_root") or ""
                        todo = []
                        for r in rows_qc:
                            p = prods.get(r["pid"])
                            if not p:
                                d0 = os.path.join(root, r["pid"])
                                if not os.path.isdir(d0):
                                    print(f"    [跳过] {r['pid']}: 素材目录不存在"
                                          f"（素材已删的，在补建清单里"
                                          f"「忽略选中行」把它标掉）")
                                    continue
                                has_vid = any(
                                    f.startswith("视频-")
                                    and f.lower().endswith(".mp4")
                                    for f in os.listdir(d0))
                                if not has_vid:
                                    print(f"    [跳过] {r['pid']}: 文件夹里没有"
                                          f" 视频-x.mp4（空壳，可「清理空壳」"
                                          f"移入回收站，或「忽略选中行」标掉）")
                                    continue
                                print(f"    [warn] {r['pid']} 不在扫描结果里，"
                                      f"按 {d0} 试")
                                p = {"pid": r["pid"],
                                     "dir": d0,
                                     "fx_video": "", "videos": [],
                                     "video_count": 0}
                            todo.append(dict(
                                p,
                                _image_post=(r.get("post_type") == "image")))
                        print("    === 千川：补建计划 ===")
                        # 补建也走「建完计划→暂停→把该作品（特效视频）
                        # 设成私密/仅自己可见」，和正式发布流程一致：
                        # 计划已建好且已暂停，隐藏作品不影响投放，
                        # 但能避免作品继续在主页曝光
                        flow.setdefault("auto_hide", True)
                        hide_on = _acc_auto_hide(acc, flow)
                        pub_vid = {r["pid"]: r.get("vid") for r in rows_qc
                                   if r.get("vid")}
                        missing_vid = [r["pid"] for r in rows_qc
                                       if not r.get("vid")]
                        if missing_vid:
                            print(f"    [设私密] 这些商品台账里没有作品ID，"
                                  f"跳过：{missing_vid}")
                        hidden_ok = set()
                        hide_state = {"page": None}

                        def _hide_pid(pid):
                            """step2 每建完一条计划后回调：把该作品设私密。
                            用独立标签页操作抖音主页，不干扰千川页面；
                            异常只记日志，绝不打断建计划。"""
                            vid = pub_vid.get(pid)
                            if not vid or not hide_on:
                                return
                            try:
                                hp = hide_state["page"]
                                try:
                                    if hp is not None and hp.is_closed():
                                        hp = None
                                except Exception:
                                    hp = None
                                if hp is None:
                                    # 2026-11-24 用户规则：绝不 fresh_page——
                                    # 它会关掉千川正在用的页面；用 new_page
                                    hp = pool.new_page(acc)
                                hide_state["page"] = hp
                                if hp is None:
                                    hp = pool.current_page(acc)
                                ok_h, fail_h = step3.run(hp, acc, ledger,
                                                         cfg, [vid])
                                if ok_h:
                                    hidden_ok.update(ok_h)
                                if fail_h:
                                    hide_state["page"] = None
                            except Exception as e:
                                print(f"    [设私密异常] {pid}: "
                                      f"{str(e)[:120]}（最后统一补一遍）")
                                hide_state["page"] = None

                        # 2026-11-25 用户规则：不再把全部待补建商品一口气
                        # 改公开再逐条建（几十条作品同时公开，逐条 4~5 分钟
                        # 一条，公开窗口太长容易跳违规）。改成每条：公开该
                        # 商品作品 → 建这条计划 → 立刻隐藏 → 再轮下一条
                        unhide_state = {"page": None}

                        def _unhide_one(pid):
                            vid = pub_vid.get(pid)
                            if vid:
                                _unhide_vids(pool, acc, ledger, [vid],
                                             state=unhide_state)

                        qc_ok = step2.run(page, acc, ledger, cfg, todo,
                                          pool=pool,
                                          pause_fn=_make_pause_one(
                                              pool, acc, ledger, seq)
                                          if flow.get("auto_pause", False)
                                          else None,
                                          after_fn=_hide_pid,
                                          before_fn=_unhide_one)
                        if flow.get("auto_pause", False):
                            if not qc_ok:
                                print("    [跳过暂停] 一个计划都没建成"
                                      "（未登录、网络不通或页面加载失败），"
                                      "不执行批量暂停")
                            else:
                                print("    === 千川：批量暂停计划 ===")
                                _pause_with_retry(pool, page, acc, ledger, seq)
                        if hide_on:
                            # 2026-11-24 用户规则：补建前把作品改回了公开，
                            # 结束时全部再设回私密（无论计划建成与否）
                            rest = [v for p, v in pub_vid.items()
                                    if v and v not in hidden_ok]
                            if rest:
                                print(f"    === 抖音：补设私密 {len(rest)} 条"
                                      f"（仅自己可见）===")
                                try:
                                    page_hide = pool.current_page(acc)
                                    step3.run(page_hide, acc, ledger, cfg, rest)
                                except Exception as e:
                                    print(f"    [补设私密失败] {str(e)[:140]}，"
                                          f"重启浏览器后重试…")
                                    try:
                                        page_hide = pool.restart(acc)
                                        step3.run(page_hide, acc, ledger,
                                                  cfg, rest)
                                    except Exception as e2:
                                        print(f"    [补设私密重试失败] "
                                              f"{str(e2)[:140]}")
                    elif step_name == "hide":
                        ids = json.loads((ledger.get(seq) or {}).get("published_video_ids") or "[]")
                        step3.run(page, acc, ledger, cfg, ids)
                    elif step_name == "pause":
                        # 手动兜底：把这个号千川里所有投放中的计划全部暂停
                        print("    === 千川：批量暂停所有投放中的计划 ===")
                        _pause_with_retry(pool, page, acc, ledger, seq)
            except _StepDone:
                pass        # 该账号流程已提前走完（逐条模式），直接去汇总
            except NotImplementedError as e:
                ledger.update(seq, status="待演示校准", current_step=step_name, error=str(e)[:200])
                ledger.log(seq, step_name, False, str(e)[:200])
                print(f"    [待演示校准] {str(e)[:120]}")
            except Exception as e:
                ledger.update(seq, status=f"{step_name}失败", error=str(e)[:200])
                ledger.log(seq, step_name, False, e)
                print(f"    [失败] {e}")
            try:
                _summarize_run(ledger, seq, since, acc, cfg)
            except Exception as e:
                print(f"    [warn] 汇总输出失败: {e}")
            if len(seqs) > 1:
                human_pause(cfg, "account")

        # ---- 收尾阶段：全部账号的发布流程跑完后统一处理 ----
        # 1) 挨个号检查「抖音发布成功但千川计划还没建成」的商品（含最近
        #    7 天的漏网），能建的补建完 + 批量暂停；
        # 2) 最后把本次运行发布的全部特效视频统一隐藏——能建的都已经
        #    建过一遍了，还建不成的商品再等也是同样结果，作品统一收
        #    私密不再公开曝光。
        if step_name == "publish" and sweep_jobs:
            flow_s = dict(cfg.get("flow") or {})
            flow_s.setdefault("auto_qc", True)
            flow_s.setdefault("auto_pause", False)
            flow_s.setdefault("auto_hide", True)
            print("\n=== 收尾阶段 1/3：逐账号检查千川待补建商品 ===")
            for job in sweep_jobs:
                acc_j, seq_j = job["acc"], job["seq"]
                job["extra_vids"] = []
                if not job.get("qc_sweep", True):
                    print(f"    账号{seq_j}: 逐条模式作品已全部隐藏，"
                          f"补建必撞「商品不可投」，跳过补建检查")
                    continue
                rows = pending_qc(ledger, seq_j) if flow_s["auto_qc"] else []
                if not rows:
                    print(f"    账号{seq_j}: 没有待补建的商品")
                    continue
                print(f"    账号{seq_j}: 还有 {len(rows)} 个商品没建成计划："
                      f"{[r['pid'] for r in rows]}，补建…")
                prods_map = {p["pid"]: p for p in scan_products()}
                root = cfg.get("assets_root") or ""
                todo = []
                for r in rows:
                    p = prods_map.get(r["pid"])
                    if not p:
                        d0 = os.path.join(root, r["pid"])
                        if not os.path.isdir(d0):
                            print(f"    [跳过] {r['pid']}: 素材目录不存在"
                                  f"（可在补建清单里「忽略选中行」标掉）")
                            continue
                        if not any(f.startswith("视频-")
                                   and f.lower().endswith(".mp4")
                                   for f in os.listdir(d0)):
                            print(f"    [跳过] {r['pid']}: 没有 视频-x.mp4")
                            continue
                        p = {"pid": r["pid"], "dir": d0, "fx_video": "",
                             "videos": [], "video_count": 0}
                    todo.append(dict(
                        p, _image_post=(r.get("post_type") == "image")))
                if not todo:
                    continue
                # 2026-11-25 用户规则：逐条「公开→建→隐藏」循环，不把全部
                # 待补建商品一口气改公开；建完一条就立刻把该作品设回私密
                vid_map = {r["pid"]: r["vid"] for r in rows if r.get("vid")}
                hidden_s = set()
                ustate_s = {"page": None}
                hstate_s = {"page": None}
                hide_s = _acc_auto_hide(acc_j, flow_s)

                def _unhide_one_s(pid, _vm=vid_map):
                    vid = _vm.get(pid)
                    if vid:
                        _unhide_vids(pool, acc_j, ledger, [vid],
                                     state=ustate_s)

                def _hide_one_s(pid, _vm=vid_map):
                    """建完一条计划立刻把该作品设回私密（同逐条补建）"""
                    vid = _vm.get(pid)
                    if not vid or not hide_s:
                        return
                    try:
                        hp = hstate_s["page"]
                        try:
                            if hp is not None and hp.is_closed():
                                hp = None
                        except Exception:
                            hp = None
                        if hp is None:
                            hp = pool.new_page(acc_j)
                        hstate_s["page"] = hp
                        if hp is None:
                            hp = pool.current_page(acc_j)
                        ok_h, fail_h = step3.run(hp, acc_j, ledger, cfg,
                                                 [vid])
                        if ok_h:
                            hidden_s.update(ok_h)
                        if fail_h:
                            hstate_s["page"] = None
                    except Exception as e:
                        print(f"    [设私密异常] {pid}: {str(e)[:120]}"
                              "（收尾阶段会统一补一遍）")
                        hstate_s["page"] = None

                qc_s = None
                try:
                    with pool.session(acc_j) as page_s:
                        qc_s = step2.run(page_s, acc_j, ledger, cfg, todo,
                                         pool=pool,
                                         pause_fn=_make_pause_one(
                                             pool, acc_j, ledger, seq_j)
                                         if flow_s["auto_pause"] else None,
                                         before_fn=_unhide_one_s,
                                         after_fn=_hide_one_s)
                        if flow_s["auto_pause"] and qc_s:
                            print(f"    账号{seq_j}: === 批量暂停（收尾兜底） ===")
                            _pause_with_retry(pool, page_s, acc_j,
                                              ledger, seq_j)
                except Exception as e:
                    print(f"    [收尾补建失败] 账号{seq_j}: {str(e)[:140]}")
                # 逐条已把建成的作品设回私密（hidden_s）；记入 already，
                # 收尾统一隐藏时跳过，只补隐藏仍公开的（建计划失败的那部分）
                job["already"] = (job.get("already") or set()) | hidden_s
                job["extra_vids"] = [r["vid"] for r in rows if r.get("vid")]

            print("\n=== 收尾阶段 2/3：统一隐藏本次发布的全部特效视频（按账号「发布后设私密」） ===")
            for job in sweep_jobs:
                acc_j, seq_j = job["acc"], job["seq"]
                if not _acc_auto_hide(acc_j, flow_s):
                    print(f"    账号{seq_j}: 未开启「发布后设私密」，跳过隐藏")
                    continue
                already = job.get("already") or set()
                targets = [v for v in dict.fromkeys(
                    list(job["vids"].values())
                    + list(job.get("extra_vids") or [])) if v]
                targets = [v for v in targets if v not in already]
                if not targets:
                    print(f"    账号{seq_j}: 本次发布的作品都已隐藏，跳过")
                    continue
                print(f"    账号{seq_j}: 隐藏 {len(targets)} 条"
                      f"（仅自己可见）")
                try:
                    with pool.session(acc_j) as page_h:
                        step3.run(page_h, acc_j, ledger, cfg, targets)
                except Exception as e:
                    print(f"    [隐藏失败] {str(e)[:140]}，"
                          f"重启浏览器后重试…")
                    try:
                        with pool.session(acc_j) as page_h2:
                            step3.run(page_h2, acc_j, ledger, cfg, targets)
                    except Exception as e2:
                        print(f"    [隐藏重试失败] {str(e2)[:140]}")
            if flow_s["auto_pause"]:
                # 最终兜底：中途单条暂停失败/漏暂停的计划在这里全部补暂停，
                # 确保所有账号今天建的计划没有一条还在裸跑扣费。
                print("\n=== 收尾阶段 3/3：全账号批量暂停（最终兜底） ===")
                done_seq = set()
                for job in sweep_jobs:
                    acc_j, seq_j = job["acc"], job["seq"]
                    if seq_j in done_seq:
                        continue
                    done_seq.add(seq_j)
                    print(f"    账号{seq_j}: 批量暂停所有计划…")
                    try:
                        with pool.session(acc_j) as page_p:
                            _pause_with_retry(pool, page_p, acc_j,
                                              ledger, seq_j)
                    except Exception as e:
                        print(f"    [最终暂停失败] 账号{seq_j}: "
                              f"{str(e)[:140]}，请手动到千川后台检查暂停")
                print("=== 收尾阶段结束 ===")
    finally:
        pool.stop()


def _notify_night_result(account, ok):
    """企业微信通知单个账号的夜间补发结果；推送失败不影响发布流程。"""
    name = (account or {}).get("name") or f"{(account or {}).get('seq')}号"
    msg = f"【{name}】补健康分作品{'已发布' if ok else '失败'}"
    try:
        webui_dir = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "webui")
        if webui_dir not in sys.path:
            sys.path.insert(0, webui_dir)
        import wecom
        r = wecom.send_text(msg)
        print(f"    [企微] 夜间发布通知已推送: {msg} -> {r}")
    except Exception as e:
        print(f"    [企微] 夜间发布通知推送失败: {e}")


def _night_pick_product(prods, ledger, seq, picked_tonight, ptype):
    """夜间补健康分选品（绝不重复）：
      - 跳过该账号历史上发过的商品（白天视频/图文 + 夜间）→ 同账号不重发；
      - 跳过今晚其他账号已选过的商品 → 同夜多账号不撞品；
      - 优先全库从没被任何账号发过的商品，不够才放宽（仍保证本号没发过/今晚没选过）；
      - 图文号必须有商品主图（要 AI 重绘）；视频号素材段必须是真实素材视频
        （绝不用主图兜底动画段——用图片段补健康分仍会被扣分）。
    返回商品 dict，没有可用返回 None。"""
    import tpl_fx
    import agnes_img
    used_acc = ledger.used_pids(seq)
    pub_map = ledger.published_map()
    pool = []
    for p in prods:
        pid = p["pid"]
        if pid in used_acc or pid in picked_tonight:
            continue
        if ptype == accounts_mgr.POST_TYPE_IMAGE:
            if not agnes_img.find_main_image(p["dir"], pid):
                continue
        else:
            if not tpl_fx.has_video_material(p["dir"], pid):
                continue
        pool.append(p)
    if not pool:
        return None
    fresh_pool = [p for p in pool if not pub_map.get(p["pid"])]
    return random.choice(fresh_pool or pool)


def _night_done_today(ledger, seq):
    """今天是否已成功发过夜间作品（视频/图文/知识卡/实拍都算，容器重启防重）。"""
    hit = ledger.query(
        "SELECT COUNT(*) FROM run_log WHERE seq=? AND "
        "step IN ('step1_night_publish','step1_card_publish','step1_real_publish') "
        "AND ok=1 AND detail NOT LIKE '[演练]%' AND "
        "date(ts)=date('now','localtime')", (seq,))
    return bool(hit and hit[0])


def _night_publish_card(acc, ledger, cfg, pool):
    """夜间补健康分 · 知识卡模式：选主题 → 生成 4 张知识卡 → 图文发布（不挂车）。"""
    seq = acc["seq"]
    root_dir = health_assets.root(cfg)
    date_str = time.strftime("%Y-%m-%d")
    month = int(time.strftime("%m"))
    topic = health_assets.pick_topic(root_dir, seq, date_str, month=month)
    if topic is None:
        raise RuntimeError("养号主题池没有可用主题（未重复主题用尽或文案重复），不重复发")
    run_cfg = json.loads(json.dumps(cfg))
    run_cfg.setdefault("publish", {})["confirm"] = True
    print(f"    选主题: {topic['id']} 《{topic.get('title')}》"
          f"（{topic.get('domain')}）→ 4 张知识卡，标题=主题标题，不挂车直接发布")
    with pool.session(acc) as page:
        r = step1c.publish_card(page, acc, ledger, run_cfg, topic,
                                root_dir=root_dir, date_str=date_str, dry=False)
    print(f"    [完成] 账号{seq}: 知识卡 topic={r.get('topic')} vid={r.get('vid')} "
          f"版式={r.get('variant')}")
    return r


def _night_publish_real(acc, ledger, cfg, pool):
    """夜间补健康分 · 实拍模式：自拍素材池 → 自动剪辑成片 → 视频发布（不挂车）。"""
    seq = acc["seq"]
    root_dir = health_assets.root(cfg)
    date_str = time.strftime("%Y-%m-%d")
    month = int(time.strftime("%m"))
    info = real_pool.ingest(root_dir, cfg)
    print(f"    实拍素材池: 原片 {info['raw_files']} 个 / 有效 {info['sources_total']} 段 / "
          f"未用 {info['sources_unused']} 段 / 可用 {info['sources_available']} 段 / "
          f"已出成片 {info['outputs']} 条")
    min_k = int(real_pool.real_cfg(cfg).get("min_clips") or 2)
    if info["sources_available"] < min_k:
        raise RuntimeError(
            f"实拍素材池可用素材不足（可用 {info['sources_available']} 段，至少需 {min_k} 段）："
            "请把自拍原片放进 养号素材/实拍/视频/ 后重试，不重复发")
    topic = health_assets.pick_topic(root_dir, seq, date_str, month=month)
    if topic is None:
        raise RuntimeError("养号主题池没有可用主题（未重复主题用尽或文案重复），不重复发")
    run_cfg = json.loads(json.dumps(cfg))
    run_cfg.setdefault("publish", {})["confirm"] = True
    print(f"    选主题: {topic['id']} 《{topic.get('title')}》"
          f"（{topic.get('domain')}）→ 自拍素材自动剪辑成片，"
          f"标题=主题标题，不挂车直接发布")
    gen = real_pool.generate_video(root_dir, topic, seq, date_str, cfg=cfg, dry=False)
    print(f"    [实拍剪辑] 版式={gen['variant']['key']} 时长={gen.get('duration')}s "
          f"素材={[c['name'] for c in (gen.get('plan') or [])]} "
          f"-> {os.path.basename(gen['out_dir'])}")
    with pool.session(acc) as page:
        r = step1r.publish_real(page, acc, ledger, run_cfg, topic, gen,
                                root_dir=root_dir, date_str=date_str, dry=False)
    print(f"    [完成] 账号{seq}: 实拍 topic={r.get('topic')} vid={r.get('vid')} "
          f"版式={r.get('variant')}")
    return r


def run_night_health(seqs, cfg):
    """每晚 22:00 补健康分（无购物车作品）：每个开启「夜间补发」且未封禁的账号各发 1 条。

    按账号「补健康分」形式（health_mode）分流：
      - card（默认）：养号知识卡图文（4 张自产排版图，无商品/无购物车/不建千川），
        主题全库唯一、版式 54 组合轮换、图片 sha256 去重、文案相似度查重、
        多账号随机错峰发布；
      - real：自拍素材池（养号素材/实拍/视频/ 里丢原片）自动剪辑成片发布——
        多段原片随机拼接/裁剪/镜像/调色 + 主题文字贴片，每段原片默认全库只用
        一次，成片 sha256 与组合签名双重去重，主题与知识卡共用主题池；
      - image：AI 重绘商品图图文（每次强制全新批次 + sha256 去重）；
      - video：模板拼接真实素材视频段（不用图片兜底动画段）。
    同一账号当天已成功发过（夜间视频/图文/知识卡/实拍）则跳过（容器重启防重）。
    """
    try:
        accounts_mgr.ensure_account_flags()   # 旧数据一次性补齐账号级开关
    except Exception:
        pass
    want = {int(x) for x in seqs}
    accs = load_accounts()
    targets = [a for a in accs if int(a.get("seq", 0)) in want]
    health = []
    for a in targets:
        if not accounts_mgr.night_post_enabled(a):
            print(f"[skip] 账号{a.get('seq')} 未开启「夜间补发」，跳过")
        elif accounts_mgr.banned(a):
            print(f"[skip] 账号{a.get('seq')} 已标记封禁，跳过夜间发布")
        else:
            health.append(a)
    if not health:
        print("[夜间发布] 没有已开启「夜间补发」的账号")
        return
    need_products = any(accounts_mgr.health_mode(a)
                        in (accounts_mgr.HEALTH_MODE_IMAGE, accounts_mgr.HEALTH_MODE_VIDEO)
                        for a in health)
    prods = scan_products() if need_products else []
    if need_products and not prods:
        print("[夜间发布] 素材库没有可用商品（商品目录需含 视频-x.mp4）")
        return
    ledger = Ledger(cfg)
    ledger.sync_accounts(accs)
    title = time.strftime("%Y-%m-%d")
    pool = BrowserPool(cfg)
    ok_n = 0
    picked_tonight = set()   # 今晚已经选过的商品ID（多账号不撞品）
    stagger_max = int(((cfg.get("card") or {}).get("stagger_max_sec", 180)) or 0)
    try:
        first = True
        for acc in health:
            seq = acc["seq"]
            hmode = accounts_mgr.health_mode(acc)
            print(f"=== 夜间补健康分 账号{seq} {acc.get('name', '')} "
                  f"方式={accounts_mgr.HEALTH_MODE_LABELS.get(hmode, hmode)} ===")
            log_step = {accounts_mgr.HEALTH_MODE_CARD: "step1_card_publish",
                        accounts_mgr.HEALTH_MODE_REAL: "step1_real_publish",
                        }.get(hmode, "step1_night_publish")
            try:
                if _night_done_today(ledger, seq):
                    print(f"    账号{seq} 今天已发过夜间作品，跳过（防重复）")
                    continue
                # 账号之间随机错峰：发布节奏别扎堆（降低多账号批量同质特征）
                if not first and stagger_max > 0:
                    wait = random.randint(0, stagger_max)
                    if wait >= 15:
                        print(f"    [错峰] 随机等待 {wait} 秒后发布…")
                        time.sleep(wait)
                first = False
                if hmode == accounts_mgr.HEALTH_MODE_CARD:
                    _night_publish_card(acc, ledger, cfg, pool)
                    ok_n += 1
                    _notify_night_result(acc, True)
                    continue
                if hmode == accounts_mgr.HEALTH_MODE_REAL:
                    _night_publish_real(acc, ledger, cfg, pool)
                    ok_n += 1
                    _notify_night_result(acc, True)
                    continue
                # ---- 商品型（image=AI 商品图 / video=素材视频） ----
                run_cfg = json.loads(json.dumps(cfg))
                run_cfg.setdefault("publish", {})["confirm"] = True
                ptype = (accounts_mgr.POST_TYPE_IMAGE
                         if hmode == accounts_mgr.HEALTH_MODE_IMAGE
                         else accounts_mgr.POST_TYPE_VIDEO)
                p = _night_pick_product(prods, ledger, seq, picked_tonight, ptype)
                if p is None:
                    raise RuntimeError(
                        "没有可用的未重复商品：夜间补健康分不重复发布"
                        + ("（视频号还需「素材段=真实素材视频剪辑」）"
                           if ptype != accounts_mgr.POST_TYPE_IMAGE
                           else "（图文号商品需有主图）"))
                picked_tonight.add(p["pid"])
                if ptype == accounts_mgr.POST_TYPE_IMAGE:
                    print(f"    选品: {p['pid']}（图文：全新 AI 商品图，"
                          f"标题={title}，不挂购物车直接发布）")
                    with pool.session(acc) as page:
                        r = step1i.publish_night(page, acc, ledger, run_cfg,
                                                 p, title=title)
                else:
                    print(f"    选品: {p['pid']}（视频：模板拼接，"
                          f"标题={title}，不挂购物车直接发布）")
                    with pool.session(acc) as page:
                        r = step1.publish_night(page, acc, ledger, run_cfg, p,
                                                title=title)
                print(f"    [完成] 账号{seq}: {r}")
                ok_n += 1
                _notify_night_result(acc, True)
            except Exception as e:
                try:
                    ledger.log(seq, log_step, False, str(e)[:300])
                except Exception:
                    pass
                print(f"    [失败] 账号{seq}: {str(e)[:240]}")
                _notify_night_result(acc, False)
    finally:
        pool.stop()
    print(f"[夜间发布] 完成 {ok_n}/{len(health)} 个夜间补发账号")


def main():
    # 后台运行/被界面捕获时输出也能实时刷出来
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["init", "fans", "publish", "qc", "qc-fix",
                                    "hide", "pause", "rehearse", "setcount",
                                    "status", "export", "settings",
                                    "gen-copy", "copies", "gen-fx", "stats",
                                    "night-health"])
    ap.add_argument("--account", help="账号序号：单个或逗号分隔多个（如 1,3,5）")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--count", type=int, help="setcount 用：每日发布条数")
    ap.add_argument("--auto", action="store_true", help="setcount 用：恢复自动")
    ap.add_argument("--pid", help="rehearse/gen-copy 用：指定商品编号；"
                                  "qc-fix 支持逗号分隔多个；"
                                  "publish 用：指定商品(逗号分隔多个)，"
                                  "每个账号都发这些商品（不走智能分配，"
                                  "但每日发布上限仍然生效）")
    ap.add_argument("--force", action="store_true",
                    help="gen-copy 用：已有文案也重新生成")
    ap.add_argument("--show", action="store_true", help="把浏览器窗口显示在屏幕上")
    ap.add_argument("--real", action="store_true",
                    help="本次真正点发布（覆盖 config.publish.confirm）")
    ap.add_argument("--dry", action="store_true",
                    help="本次只准备不提交（演练），覆盖 config.publish.confirm。"
                         "GUI 不勾「真实发布」时传这个——不勾必须是真演练，"
                         "2026-11-12 之前不勾只是不覆盖 config，config=true "
                         "时照样真发，是个坑")
    ap.add_argument("--log", help="运行日志同时写入这个文件（软件界面读它显示进度）")
    ap.add_argument("--day", help="qc-fix 用：补哪天的作品（YYYY-MM-DD），默认今天")
    args = ap.parse_args()

    if args.log:
        try:
            fh = open(args.log, "a", encoding="utf-8", buffering=1)
            sys.stdout = _Tee(sys.stdout, fh)
            sys.stderr = _Tee(sys.stderr, fh)
        except Exception:
            pass

    if args.cmd == "settings":
        import settings_gui
        settings_gui.main()
        return

    if args.cmd == "gen-copy":
        import batch_copy
        import copy_lib
        ps = [str(args.pid)] if args.pid else assets.pids(CFG, verbose=True)
        per = args.count or int((CFG.get("content") or {}).get(
            "copy_per_product", 2))
        if not ps:
            print("素材目录里没有可用商品（检查设置里的素材根目录）")
            return
        print(f"待生成 {len(ps)} 个商品 × {per} 条")
        r = batch_copy.generate(
            CFG, ps, per_product=per, force=args.force,
            cb=lambda d: print(f"  [{d['idx']}/{d['total']}] {d['msg']}"
                               f" -> {d['title']}"[:120]))
        print(f"完成: 成功 {r['ok']} 失败 {r['fail']} 跳过 {r['skip']}")
        a, t = copy_lib.count(CFG)
        print(f"文案库: 可用 {a} 条 / 共 {t} 条 -> {copy_lib.db_path(CFG)}")
        return

    if args.cmd == "gen-fx":
        # 2026-12-05 起 gen-fx = 批量补齐商品素材段（旧特效视频生成器已下线）
        import batch_fx, assets as _assets
        ps = [str(args.pid)] if args.pid else _assets.pids(CFG, verbose=False)
        if not ps:
            print("素材目录里没有可用商品")
            return
        print(f"待补素材段 {len(ps)} 个商品（已有也重做 = {bool(args.force)}）")
        r = batch_fx.generate_all(CFG, ps, force=args.force,
                                  cb=lambda d: print(
                                      f"  [{d['idx']}/{d['total']}] {d['pid']} "
                                      f"-> {d['msg']} ({d['elapsed']:.0f}s)"))
        print(f"完成: 成功 {r['ok']} 失败 {r['fail']}"
              f"{' 已停止' if r['stopped'] else ''}")
        return

    if args.cmd == "stats":
        import stats
        stats.report(CFG, str(args.pid) if args.pid else None)
        return

    if args.cmd == "copies":
        import copy_lib
        st = copy_lib.stats(CFG)
        print(f"文案库: {copy_lib.db_path(CFG)}")
        if not st:
            print("  还是空的，运行: python run.py gen-copy")
        for pid, (avail, total) in sorted(st.items()):
            print(f"  {pid}  可用 {avail} / 共 {total}")
        return

    if args.cmd == "init":
        subprocess_init()
        return

    ledger = Ledger(CFG)

    # setcount：手动指定每日发布条数（不依赖粉丝采集）
    if args.cmd == "setcount":
        if args.count is None and not args.auto:
            print("用法: run.py setcount --account 1 --count 5   （指定条数）")
            print("      run.py setcount --all --count 3        （全部账号统一条数）")
            print("      run.py setcount --account 1 --auto     （恢复按粉丝数自动）")
            return
        targets = [a["seq"] for a in load_accounts()] if args.all else \
            ([int(str(args.account).split(",")[0])] if args.account else [])
        for s in targets:
            if args.auto:
                ledger.update(s, manual_count=None, fans_updated="",
                              error="")
                print(f"账号{s}: 已恢复自动（下次发布前按规则重新确认粉丝数）")
            else:
                ledger.update(s, manual_count=args.count, status="待发布")
                print(f"账号{s}: 每日发布条数={args.count} (手动)")
        return

    if args.cmd == "status":
        for r in ledger.all():
            print(f"{r['seq']:>3} {r['name']:<14} 粉丝={r['fans']} 应发={r['publish_count']} "
                  f"状态={r['status']} 环节={r['current_step']} {r['error'][:40]}")
        return
    if args.cmd == "export":
        out = os.path.join(BASE, CFG.get("export_xlsx", "任务台账.xlsx"))
        ledger.export_xlsx(out)
        print("已导出:", out)
        return

    accs = load_accounts()
    if args.all:
        seqs = [a["seq"] for a in accs]
    elif args.account:
        seqs = []
        for x in str(args.account).replace("，", ",").split(","):
            x = x.strip()
            if not x:
                continue
            try:
                seqs.append(int(x))
            except ValueError:
                print(f"[skip] 看不懂的账号序号: {x}")
        if not seqs:
            print("指定 --account 1 或 1,3,5，或 --all")
            return
    else:
        print("指定 --account 1 或 1,3,5，或 --all")
        return

    # 发布顺序：批量(非逐条)账号优先，逐条(one_by_one)账号排最后——
    # 等所有批量号全部发完，再依次发逐条号（公开时间最短优先保批量号）。
    _m = {int(a.get("seq", 0)): a for a in accs}
    def _obi(s):
        a = _m.get(int(s))
        return bool(accounts_mgr.one_by_one(a)) if a else False
    if len(seqs) > 1 and any(_obi(s) for s in seqs):
        batch = [s for s in seqs if not _obi(s)]
        one = [s for s in seqs if _obi(s)]
        print(f"[顺序] 批量账号 {batch} 先发，逐条账号 {one} 排最后")
        seqs = batch + one

    if args.cmd == "night-health":
        # 健康分不足账号每晚 22:00 无购物车自动发 1 条（始终真实发布）
        run_night_health(seqs, CFG)
        return

    if args.cmd == "rehearse":
        # 演练 = 永远不点发布按钮。不管命令行带没带 --real/--dry，
        # 一律强制走 dry（2026-11-23：演练却真发布了的事故）。
        args.dry = True
        args.real = False
    if args.show or args.real or args.dry:
        cfg = json.loads(json.dumps(CFG))
        if args.show:
            cfg["browser"]["offscreen"] = False
        if args.real:
            cfg.setdefault("publish", {})["confirm"] = True
            print("[!!] 本次为真实发布：会点击「发布」按钮")
        elif args.dry:
            cfg.setdefault("publish", {})["confirm"] = False
            print("[演练] 本次只准备不提交（不点发布按钮）")
    else:
        cfg = CFG
    run_step(args.cmd, seqs, cfg, pid=args.pid, day=args.day)


def subprocess_init():
    """旧模式：从快捷方式目录生成账号清单。
    现在推荐直接用界面里的「账号管理」（按数量生成）。"""
    import accounts_mgr
    lnk = CFG.get("lnk_dir") or ""
    if lnk and os.path.isdir(lnk):
        import gen_accounts
        gen_accounts.main()
    else:
        rows = accounts_mgr.load_accounts()
        if not rows:
            print("还没有账号：打开软件 → 底部「账号管理」→ 填数量 → 生成")
            return
        print(f"已有 {len(rows)} 个账号")
    lg = Ledger(CFG)
    lg.sync_accounts(json.load(open(os.path.join(BASE, CFG["accounts_file"]),
                                    encoding="utf-8")))
    print("台账已同步")


if __name__ == "__main__":
    main()
