# -*- coding: utf-8 -*-
"""Step2：巨量千川——全域投放建计划（正式版，全流程自动化）。

每个商品一个计划，流程（test_qc_flow.py 实测提炼）：
  千川首页 -> 竞价投放 -> 全域投放 -> 新建计划（URL 自动带当前账号的 aavid）
  -> 添加商品(按ID搜索) -> 日预算300 -> 自选投放素材 -> 选择商品下拉
  -> 添加视频 -> 「我的视频」等审核同步 -> 按标题/作品ID选中特效视频
  -> 上传该商品全部素材视频 -> 等上传100% -> 确定
  -> 标题(=抖音发布的 标题+话题, ≤55字) -> 主页始终可见 -> 发布计划

页面经验（勿改）：
  商品搜索框必须用精确 placeholder「请输入商品名称/ID搜索」+ 逐字键入
  「我的视频」卡片 .oc-create-material-card-wrapper（itemid=作品ID title=作品标题）
  上传用 expect_file_chooser 拦「点击上传」注入；完成=进度集合稳定60秒且文件行数齐
  计划列表默认「控成本投放」是空的，必须切「放量投放」标签
  「确定」「发布计划」按钮要用 visible 过滤（页面有隐藏残留）
"""
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from steps import guide_killer   # 首次引导遮罩清理（换电脑后必弹）
import accounts_mgr  # noqa: E402  账号级千川计划类型（全域投放/乘方）

T = 20000
# 用裸域名进入：千川是单页应用，进去后前端路由自己落到工作台。
# 不直接拼 /home——部分网络环境下带路径的整页导航更容易触发 ERR_FAILED，
# 裸域名先落地再由站内跳转，实测更稳。
HOME_URL = "https://qianchuan.jinritemai.com/"
SYNC_WAIT_SEC = 600          # 等抖音作品审核同步进「我的视频」的最长时间
UPLOAD_WAIT_SEC = 2400       # 等素材视频上传/转码的最长时间
UNHID_WAIT_SEC = 360         # 刚把被隐藏作品改回公开后，等千川挂车状态同步的预算


class QcNotLoggedIn(RuntimeError):
    """千川没登录。同一个号后面所有商品都必然失败，立刻整体中止，
    不要每个商品再等 30 秒超时。"""


class QcNavError(RuntimeError):
    """千川页面反复加载失败（chrome-error）。浏览器重启后通常能恢复。"""


class QcPlanExists(RuntimeError):
    """该商品在此抖音号下已有投放计划（如手动建过），无需重复创建。
    记为成功，不算失败。"""


class QcPermPending(RuntimeError):
    """商品搜得到，但卡上提示「暂无使用所选抖音号投放商品所属店铺的
    全域投放权限，请耐心等待权限配置生效」——抖音作品发布后商家授权
    需要时间，权限还在生效中。run() 里处理：每 60 秒刷新重试（预算内），
    权限一生效立刻接着添加；等满预算仍提示则留到最后再试。"""


class QcCannotAdd(RuntimeError):
    """商品搜到了但千川不允许添加（「已存在」以外的「无法添加/不可添加/
    该商品已添加过」等）。这些情况再试也是同样结果：
    按用户规则 → 不再上传素材，直接跳过建计划并把作品设私密。"""


# ================================================================ 入口
def _net_ok(host="qianchuan.jinritemai.com", port=443, timeout=8):
    """快速探测千川域名是否连得通（连不通就不用开浏览器白跑了）"""
    try:
        import socket
        socket.create_connection((host, port), timeout=timeout).close()
        return True
    except Exception:
        return False


# 这两类失败是商品/素材本身的硬伤，重试也是同样结果：
# 按规则跳过建计划，直接把该作品设私密（2026-11-09 用户规则）
SKIP_FAIL_MARKS = ("商品不可投", "素材视频全部上传失败")


def is_skip_failure(msg):
    """商品不可投 / 素材视频全部上传失败 → 不再重试建计划。"""
    return any(m in (msg or "") for m in SKIP_FAIL_MARKS)


def run(page, account, ledger, cfg, products, pool=None, pause_fn=None,
        after_fn=None, early_hide_fn=None, ready_wait_sec=60, unhide_fn=None,
        perm_forever=False, hide_on_fail_fn=None, before_fn=None):
    """对 products 里每个商品建一个千川计划。
    依赖 step1 已把商品发布出去（标题/作品ID 从台账取）。
    pool: BrowserPool 实例——导航反复失败时可重启浏览器自救。
    pause_fn: 每条计划发布成功后立刻调用的暂停回调（避免计划裸跑扣费）。
              回调内部自行吞掉异常，失败不影响后续建计划。
    after_fn: 每条计划「真的建成」（发布成功 / 已有计划）后调用 after_fn(pid)，
              用于「建计划→暂停→立刻隐藏该作品」这类逐条后续动作。
              「商品不可投（重试仍败）/素材全部上传失败/无法添加」也调用——
              这几类按规则直接跳过建计划并隐藏作品；
              其余失败绝不调用（作品保持公开），演练模式也不调用。
              回调内部自行吞掉异常，失败不影响后续建计划。
    early_hide_fn: （已废弃，2026-11-24 起逐条模式不再提前设私密）
              旧逻辑：「素材上传完成并校验通过」后、提交计划之前调用
              early_hide_fn(pid)。新规则：隐藏作品必须是整条流程的最后一步
              （发布计划→暂停→隐藏），否则计划没建成时作品已私密，
              千川补建会判「商品不可投」，形成死锁。
    hide_on_fail_fn: 逐条模式专用。计划无论如何没建成（权限始终未生效 /
              发布无响应 / 其他失败）时调用 hide_on_fail_fn(pid)，
              把作品隐藏（设私密）避免公开违规（2026-11-24 用户规则）。
              代价：隐藏后补建会判「商品不可投」，需先改回公开再补建。
    ready_wait_sec: 商品「还不可添加」（商品不可投 / 搜索结果无商品）时，
              最多花多少秒反复「等 60 秒 + 刷新重试」。逐条模式刚发完作品，
              千川侧授权/挂车同步需要几分钟，这里给足等待预算（默认 60 秒
              沿用补建流程的旧行为）。
    unhide_fn: 提前设私密的商品重建时遇「商品不可投」→ 千川要求作品公开
              才能添加 → 调 unhide_fn(pid) 把作品改回公开再重试；
              建成后 after_fn 会重新设私密。改回公开失败则按失败处理。
    before_fn: 每条商品「添加商品」之前调用 before_fn(pid)（2026-12-26 用户
              规则，所有账号所有商品）：先到抖音页面确认该商品挂车的作品
              是否被隐藏，被隐藏则先设为公开，再回千川添加商品，避免
              「商品不可投/暂无可选商品」。逐条模式仍是「公开这一条 →
              添加商品/建计划 → after_fn 立刻隐藏 → 下一条」，单条作品
              公开时间最短。回调内部自行吞掉异常，失败不影响建计划
              （千川撞「商品不可投」时会走原有重试/失败路径）。
    perm_forever: 「店铺全域投放权限还没生效」时一直等下去（每 60 秒刷新
              重试，无预算上限），直到能添加为止——逐条模式专用
              （2026-11-17 用户规则：这条流程走完才轮到下一条作品）。
              「已存在/无法添加」这类不受影响，照旧放弃并隐藏作品。
              默认 False = 普通流程 5 分钟预算 + 留到最后的老规则。
    返回：建成记录列表，每项 {"pid","title","videos","built": True/False}，
          built=False 表示演练（没真提交，计划不存在）；
          另有 skip=True 表示「按规则跳过建计划」（作品要直接设私密）。"""
    plan_type = accounts_mgr.qc_plan_type(account)
    plan_label = accounts_mgr.QC_PLAN_LABELS[plan_type]
    print(f"    [千川] 账号{account.get('seq')} 计划类型：{plan_label}")
    qc = cfg.setdefault("qianchuan", {})
    budget = str(qc.get("daily_budget", 100))
    real = bool((cfg.get("publish") or {}).get("confirm"))
    # 开跑前先探测网络：整个域名都连不上时，重启浏览器也没用，直接失败退出
    if not _net_ok():
        raise RuntimeError(
            "网络连不上千川（qianchuan.jinritemai.com:443 连接失败）。"
            "请先检查电脑网络是否正常（能不能打开浏览器网页），"
            "稍后网络恢复再点「补建千川」")
    create_url = ""
    results = []
    todo = list(products)
    restarts = 0               # 浏览器自愈重启额度（一轮最多 3 次）
    retried = set()          # 「商品不可投」自动重试一次（可能是同步延迟）
    form_retried = set()     # 「表单被重置」也自动重试一次（页面抽风）
    perm_waited = {}         # 「全域投放权限未生效」已累计等待秒数（按 60s 轮询）
    perm_deferred = set()    # 等满预算仍提示 → 已留到最后的
    perm_budget = max(300, ready_wait_sec)
    #    权限等待预算：普通流程 5 分钟；逐条模式 ready_wait_sec=600 → 10 分钟。
    #    2026-11-17 用户要求：不要一口气干等 5 分钟，每 60 秒刷新一次页面重试，
    #    权限一生效立刻接着添加商品（后续上传素材/发布/暂停/设私密自动跟上）。
    timeout_retries = {}     # 「Timeout …exceeded」已刷新重试次数（每商品最多 2 次）
    timeout_tail = set()     # 刷新重试用完仍超时 → 已排到队尾的
    ready_waited = {}        # 「商品还不可添加」已累计等待秒数（ready_wait_sec 预算）
    early_hidden = set()     # 已按逐条模式「素材传完就设私密」的商品

    def _fmt_left(sec):
        """把已等待秒数格式化成「X分Y秒」（perm_forever 无上限时用）"""
        m, s = divmod(int(sec), 60)
        return f"{m}分{s:02d}秒" if m else f"{s} 秒"

    def _sleep(sec):
        """分段等待（页面假死时降级 time.sleep，等待不能断）"""
        left = int(sec)
        while left > 0:
            chunk = min(30, left)
            try:
                page.wait_for_timeout(chunk * 1000)
            except Exception:
                time.sleep(chunk)
            left -= chunk

    while todo:
        p = todo[0]
        if p.get("_wait_sync"):
            # 上次因「商品不可投」排队尾等授权同步的：多等一会儿再试
            secs = int(p.get("_wait_sync_sec") or 60)
            print(f"    [等待] 商品授权/挂车状态同步中，{secs} 秒后重试…")
            _sleep(secs)
        pid = p["pid"]
        try:
            if plan_type == accounts_mgr.QC_PLAN_CHENGFANG:
                # 乘方每次从首页重新进入，避免复用旧表单 URL 带回上一条内容
                create_url = _open_chengfang_page(page)
            elif not create_url:
                create_url = _open_create_page(page)
            else:
                _goto_create(page, create_url)
            title = _qc_title(ledger, cfg, pid, p)
            vids = _upload_materials(cfg, p)     # 该商品全部素材视频（全域/乘方一致）
            # 2026-12-26 用户规则（所有账号所有商品）：添加商品前，先到抖音
            # 页面确认该商品挂车的作品是否被隐藏——被隐藏则先设为公开，
            # 再回千川添加商品（作品私密时千川必报「商品不可投/暂无可选商品」）。
            if before_fn:
                try:
                    if before_fn(pid):      # 刚把被隐藏的作品改回公开
                        p["_just_unhid"] = True
                except Exception as e_b:
                    print(f"    [添加前查公开失败] {pid}: {str(e_b)[:120]}")
            display_id = _add_product(page, pid)  # 添加商品及搜不到/已存在/不可投处理完全共用
            is_cf = plan_type == accounts_mgr.QC_PLAN_CHENGFANG
            if is_cf:
                # 乘方唯一多出的一步：添加商品 → 添加自选素材（弹窗）
                _open_chengfang_materials(page)
            else:
                _set_budget(page, budget)
                _material_mode(page)
                _pick_product_dropdown(page, pid, p, alt_id=display_id)
            if is_cf:
                # 上传/确定与全域一致：只传素材，不从「我的视频」选主页作品
                n_ok = _upload_videos(page, vids, fx_ok=False)
                expect_n = n_ok
            else:
                if p.get("_image_post"):
                    # 图文作品（/note/）不是视频素材，不能从「我的视频」选：
                    # 只打开「添加视频」弹窗，上传商品目录的素材视频
                    page.get_by_text("添加视频", exact=True).first.click(
                        timeout=T)
                    page.wait_for_timeout(2500)
                    fx_ok = False
                else:
                    fx_ok = _pick_fx_video(page, ledger, pid, title)
                n_ok = _upload_videos(page, vids, fx_ok)
                # 素材数 = 主页视频(选中了才+1) + 上传成功的素材
                # （提示"尺寸比例不符"的素材是素材本身问题，不算在内）
                expect_n = (1 if fx_ok else 0) + n_ok
            _confirm_dialog(page)      # 上传「添加视频」弹窗的确定（全域/乘方一致）
            # 上传的素材一条都没成功 → 不建计划（素材本身的通病，
            # 补建也是同样结果，只是白白建个空计划）
            if n_ok <= 0:
                _shot(page, "qc_material_missing")
                raise RuntimeError("素材视频全部上传失败（尺寸比例不符等），"
                                   "没有可用素材，不建计划")
            # 2026-11-24 用户规则（修正旧流程）：素材传完后不再立刻设私密，
            # 正确顺序是「添加素材 → 添加标题 → 主页始终可见 → 发布计划
            # → 暂停计划 → 隐藏作品」。隐藏放最后，计划没建成时作品仍公开，
            # 不会出现「作品已私密 → 补建判商品不可投」的死锁。
            if is_cf:
                # 乘方差异点：标题和主页可见也在「添加自选素材」弹窗里完成，
                # 校验通过后点确定关闭该弹窗，再回页面核对素材并发布。
                _set_title(page, title)
                _visibility(page)
                _preflight(page)
                _confirm_material_dialog(page)
                _verify_materials(page, expect_n, is_chengfang=True)
                _soft_dismiss(page)
            else:
                _verify_materials(page, expect_n)
                _set_title(page, title)
                _visibility(page)
                # 发布前清场改为「只隐藏不点击」：dismiss_popup 会去点
                # 「暂不开启/关闭」等按钮，两次实测正是点完之后页面把
                # 素材/标题/可见性整块重置的（见 _soft_dismiss 注释）
                _soft_dismiss(page)
                _preflight(page)      # 标题/主页可见没真正生效就不许发布
            if real:
                _publish_plan(page, title, title_recheck=not is_cf)
                ledger.log(account["seq"], "step2_publish_plan", True,
                           f"pid={pid} 类型={plan_label} 预算={budget if plan_type == accounts_mgr.QC_PLAN_QUANYU else '默认'} "
                           f"素材视频={len(vids)}条 特效={1 if plan_type == accounts_mgr.QC_PLAN_QUANYU else 0} "
                           f"标题={title[:40]}")
                print(f"    [千川] 计划已发布 pid={pid}")
                # 立刻暂停刚发布的计划：后续每条要 4~5 分钟，
                # 不暂停的话这条计划一直在投放扣费
                if pause_fn:
                    print("    [千川] 立即暂停该计划（避免裸跑扣费）…")
                    pause_fn()
                    # pause_fn 内部可能在页面挂死时重启了浏览器，
                    # 同步本地 page，避免后续操作一直在死页面上报错
                    if pool is not None:
                        try:
                            page = pool.current_page(account)
                        except Exception:
                            pass
            else:
                ledger.log(account["seq"], "step2_publish_plan", True,
                           f"[演练] pid={pid} 类型={plan_label} 计划已就绪未提交 素材视频={len(vids)}条")
                print(f"    [千川] 演练：计划就绪未提交 pid={pid}"
                      "（没真建计划 → 作品保持公开，不设私密）")
            results.append({"pid": pid, "title": title, "videos": len(vids),
                            "built": bool(real)})
            # 只有「计划真的建成」才做后续动作（设私密等）：
            # 建计划失败的商品作品必须保持公开，否则千川侧会判「商品不可投」，
            # 下次补建会一直卡在授权上
            if after_fn and real:
                try:
                    after_fn(pid)
                except Exception as e2:
                    print(f"    [后续处理失败] {pid}: {str(e2)[:120]}")
            todo.pop(0)
        except QcNotLoggedIn as e:
            _shot(page, "qc_fail")
            ledger.log(account["seq"], "step2_publish_plan", False,
                       f"{pid}: {e}")
            print(f"    [千川中止] {e}")
            print("    [千川] 后面的商品不再逐个试了（都会同样失败）；"
                  "登录千川后点「补建千川」即可继续")
            break
        except QcPlanExists as e:
            # 商品已有计划（手动建过 / 上次已建成）：记成功并在汇总里
            # 单独标注「已存在跳过」，台账有了就不再进待补列表
            ledger.log(account["seq"], "step2_publish_plan", True,
                       f"pid={pid} {e}（已存在跳过创建）")
            print(f"    [千川] {pid}: 计划已存在，跳过创建（按成功计，"
                  "直接去隐藏该作品）")
            # 计划本来就存在 = 这条是建成的，后续动作（设私密）照做
            results.append({"pid": pid,
                            "title": p.get("title") or "",
                            "videos": 0, "built": True, "exists": True})
            if after_fn:
                try:
                    after_fn(pid)
                except Exception as e2:
                    print(f"    [后续处理失败] {pid}: {str(e2)[:120]}")
            todo.pop(0)
            create_url = ""
        except QcCannotAdd as e:
            # 搜到了但千川不让加（「无法添加/不可添加/该商品已添加过」等）：
            # 按 2026-11-17 用户规则 → 不再上传素材、不建计划，
            # 直接把该作品设私密（早于素材上传就判出来，素材一条都不会传）
            ledger.log(account["seq"], "step2_publish_plan", False,
                       f"pid={pid} {e}（无法添加，跳过建计划）")
            print(f"    [千川] {pid}: {e} → 跳过上传素材/建计划，"
                  f"直接去抖音把该作品设私密")
            results.append({"pid": pid, "title": p.get("title") or "",
                            "videos": 0, "built": False, "skip": True})
            if after_fn and real:
                try:
                    after_fn(pid)
                except Exception as e2:
                    print(f"    [后续处理失败] {pid}: {str(e2)[:120]}")
            todo.pop(0)
            create_url = ""
        except QcNavError as e:
            # 页面反复加载失败：先换新标签页（快、不易触发风控），
            # 不行再重启整个浏览器，从当前商品继续
            if pool is not None and restarts < 3:
                restarts += 1
                ledger.log(account["seq"], "step2_publish_plan", False,
                           f"{pid}: {str(e)[:120]}（换页面/重启后重试）")
                page2 = None
                if hasattr(pool, "fresh_page"):
                    page2 = pool.fresh_page(account, page)
                if page2 is not None:
                    print("    [千川] 导航反复失败，换新标签页重试…")
                    page = page2
                else:
                    print("    [千川] 导航反复失败，重启浏览器后重试…")
                    try:
                        page = pool.restart(account)
                    except Exception as e2:
                        print(f"    [千川] 浏览器重启失败: {str(e2)[:140]}")
                        page = None
                if page is not None:
                    create_url = ""
                    try:
                        page.wait_for_timeout(12000)
                    except Exception:
                        pass    # 页面恰好在等待间隙死掉：下轮循环会再自愈
                    continue
            _shot(page, "qc_fail")
            ledger.log(account["seq"], "step2_publish_plan", False,
                       f"{pid}: {e}")
            print(f"    [千川中止] {e}")
            break
        except QcPermPending as e:
            # 商品搜得到但提示「暂无…全域投放权限，请耐心等待权限配置生效」
            # （2026-11-13 用户规则）：抖音作品发布后商家授权需要时间。
            # 每 60 秒刷新一次页面重试，权限一生效立刻接着添加。
            # 逐条模式 perm_forever=True：一直等下去，这条流程走完
            # （建成+暂停+设私密）才轮到下一条（2026-11-17 用户规则）；
            # 普通流程：等满 perm_budget 仍提示 → 留到最后再试 → 最终失败
            # 作品保持公开等补建。
            waited = perm_waited.get(pid, 0)
            # 2026-11-24 用户规则：逐条模式的无限等待改为 30 分钟上限，
            # 等满仍未生效 → 判这条失败、隐藏作品、继续下一条，
            # 避免商家授权一直不生效时整批卡死浪费配额。
            # 之后想建计划走「补建千川」：会先把作品改回公开再建。
            forever_budget = 1800
            still_wait = ((waited < forever_budget) if perm_forever
                          else (waited < perm_budget))
            if still_wait:
                chunk = 60 if perm_forever else min(60, perm_budget - waited)
                perm_waited[pid] = waited + chunk
                if waited == 0:      # 第一次遇到才记一笔台账
                    ledger.log(account["seq"], "step2_publish_plan", False,
                               f"pid={pid} {e}")
                _left = (f"{waited + chunk} 秒（上限 "
                         f"{forever_budget // 60} 分钟）" if perm_forever else
                         f"{waited + chunk}/{perm_budget} 秒")
                print(f"    [千川] {pid}: 店铺全域投放权限还没生效"
                      f"（抖音作品发布后商家授权需要时间），"
                      f"等 {chunk} 秒后刷新重试（已等 {_left}）…")
                _sleep(chunk)
                create_url = ""      # 重新走一遍完整导航 = 刷新页面
                continue             # 不 pop，同一商品立刻重试
            if perm_forever:
                # 逐条模式：等满 30 分钟权限仍未生效 → 直接判失败并隐藏，
                # 不再像批量那样「留到最后再试一次」（逐条是单条循环，
                # 留到最后等于马上重试，没有意义）
                todo.pop(0)
                create_url = ""
                ledger.log(account["seq"], "step2_publish_plan", False,
                           f"pid={pid} 等了 {waited} 秒（{forever_budget // 60}"
                           " 分钟上限）权限仍未生效，判失败并隐藏作品")
                # 2026-11-24 用户规则：无论如何建不成计划，最后也要隐藏作品
                if hide_on_fail_fn and real:
                    print(f"    [千川失败] {pid}: 等了 30 分钟权限仍未生效，"
                          "计划没建成 → 已隐藏该作品（避免公开违规；"
                          "补建前需先在抖音改回公开）")
                    results.append({"pid": pid, "title": p.get("title") or "",
                                    "videos": 0, "built": False,
                                    "hidden": True})
                    try:
                        hide_on_fail_fn(pid)
                    except Exception as e2:
                        print(f"    [后续处理失败] {pid}: {str(e2)[:120]}")
                else:
                    print(f"    [千川失败] {pid}: 等了 30 分钟权限仍未生效，"
                          "计划没建成 → 该作品保持公开（不设私密，等补建）")
                continue
            if pid not in perm_deferred:
                perm_deferred.add(pid)
                todo.pop(0)
                todo.append(p)       # 留到最后
                ledger.log(account["seq"], "step2_publish_plan", False,
                           f"pid={pid} 等了 {perm_budget} 秒权限仍未生效，"
                           f"留到最后处理")
                print(f"    [千川] {pid}: 等了 {perm_budget} 秒权限仍未生效，"
                      "留到最后添加和创建计划")
                create_url = ""
                continue
            ledger.log(account["seq"], "step2_publish_plan", False,
                       f"pid={pid} {e}（留到最后重试仍失败）")
            todo.pop(0)
            create_url = ""
            # 2026-11-24 用户规则：无论如何建不成计划，最后也要隐藏作品
            # （避免公开受到违规处罚）；代价是补建前需先改回公开
            if hide_on_fail_fn and real:
                print(f"    [千川失败] {pid}: 权限始终未生效，计划没建成 → "
                      "已隐藏该作品（避免公开违规；补建前需先在抖音改回公开）")
                results.append({"pid": pid, "title": p.get("title") or "",
                                "videos": 0, "built": False, "hidden": True})
                try:
                    hide_on_fail_fn(pid)
                except Exception as e2:
                    print(f"    [后续处理失败] {pid}: {str(e2)[:120]}")
            else:
                print(f"    [千川失败] {pid}: 权限始终未生效，计划没建成 → "
                      "该作品保持公开（不设私密，等权限生效后补建）")
        except Exception as e:
            msg = str(e)
            # 浏览器/页面已经死掉（Target closed）：和导航失败一样自愈重启，
            # 从当前商品继续，而不是当普通失败跳过或把异常漏到外层
            if pool is not None and restarts < 3 and (
                    "Target page" in msg or "has been closed" in msg):
                restarts += 1
                ledger.log(account["seq"], "step2_publish_plan", False,
                           f"{pid}: {msg[:120]}（浏览器已关闭，重启后重试）")
                print("    [千川] 浏览器/页面已关闭，重启后重试当前商品…")
                try:
                    page = pool.restart(account)
                    create_url = ""
                    page.wait_for_timeout(12000)
                except Exception as e2:
                    print(f"    [千川] 浏览器重启失败: {str(e2)[:140]}")
                continue        # 不 pop，当前商品重试
            # 「Timeout 20000ms exceeded」等元素超时（2026-11-13 用户规则）：
            # 多半是页面卡住/渲染慢，不是商品本身的问题 → 刷新页面后
            # 重新导航，原地重建这条计划（每个商品最多 2 次；
            # 仍超时再排到队尾试最后一次，见下面的队尾分支）
            if "Timeout" in msg and "exceeded" in msg \
                    and timeout_retries.get(pid, 0) < 2:
                timeout_retries[pid] = timeout_retries.get(pid, 0) + 1
                n = timeout_retries[pid]
                ledger.log(account["seq"], "step2_publish_plan", False,
                           f"pid={pid}: {msg[:120]}（超时，刷新页面重试第 {n}/2 次）")
                print(f"    [千川] {pid}: 等元素超时，刷新页面后"
                      f"重建这条计划（第 {n}/2 次）…")
                try:
                    page.reload(wait_until="domcontentloaded")
                    page.wait_for_timeout(8000)
                    if plan_type == accounts_mgr.QC_PLAN_QUANYU:
                        _ensure_qc_list(page)   # 乘方无全域列表标签，直接重新进首页
                except Exception:
                    pass    # reload 失败也无妨：下一轮会完整重新导航
                create_url = ""
                continue        # 不 pop，当前商品重试
            # 商品「还不可添加」（刚发布的作品在千川侧授权/挂车同步要几分钟）：
            # 在 ready_wait_sec 预算内反复「等 60 秒 → 重新导航重试」，
            # 预算用完才按原规则判失败。逐条发布模式会把这个预算给到 10 分钟，
            # 这样发完一条就能一直轮询等到千川能加上商品为止（2026-11-17 用户要求）
            if ready_wait_sec > 0 and ("商品不可投" in msg
                                       or "搜索结果无商品" in msg):
                # 提前设私密的自救（2026-11-17）：素材传完就把作品设私密了、
                # 但计划没提交成 → 重建时千川要求「作品公开」才能添加商品，
                # 死等是等不来的 → 先自动把作品改回公开再重试；
                # 计划建成之后 after_fn 会再把它设回私密
                if pid in early_hidden and unhide_fn is not None:
                    print(f"    [千川] {pid} 之前已提前设私密 → 千川要求作品"
                          "公开才能添加，自动改回公开后重试…")
                    try:
                        unhide_fn(pid)
                        early_hidden.discard(pid)
                    except Exception as eu:
                        print(f"    [千川] {pid} 作品改回公开失败："
                              f"{str(eu)[:140]} → 不再死等，请手动在抖音把该"
                              "作品设为公开后用「补建千川」继续")
                        _shot(page, "qc_unhide_fail")
                        ledger.log(account["seq"], "step2_publish_plan", False,
                                   f"pid={pid} 提前私密后重建失败，且改回公开"
                                   f"失败：{str(eu)[:120]}")
                        todo.pop(0)
                        create_url = ""
                        continue
                waited = ready_waited.get(pid, 0)
                # 刚把被隐藏的作品改回公开 → 千川挂车/可投状态同步可能要几分钟，
                # 给更长的等待预算（2026-12-26 用户规则：先改公开再添加商品）
                budget = (max(ready_wait_sec, UNHID_WAIT_SEC)
                          if p.get("_just_unhid") else ready_wait_sec)
                if waited < budget:
                    chunk = min(60, budget - waited)
                    ready_waited[pid] = waited + chunk
                    ledger.log(account["seq"], "step2_publish_plan", False,
                               f"pid={pid}: {msg[:80]}"
                               f"（商品还不可添加，等 {chunk} 秒后重试）")
                    print(f"    [千川] {pid}: 商品还不可添加（{msg[:60]}），"
                          f"等 {chunk} 秒后刷新重试"
                          f"（已等 {ready_waited[pid]}/{budget} 秒）…")
                    _sleep(chunk)
                    create_url = ""
                    continue        # 不 pop，当前商品重试
            _shot(page, "qc_fail")
            ledger.log(account["seq"], "step2_publish_plan", False,
                       f"{pid}: {msg[:200]}")
            print(f"    [千川失败] {pid}: {msg[:200]}")
            todo.pop(0)
            # 商品不可投（重试过仍失败）/ 素材全部上传失败：商品或素材
            # 本身不行，再试也是白费 → 跳过建计划，直接把该作品设私密
            if is_skip_failure(msg) and ("商品不可投" not in msg
                                         or pid in retried):
                print(f"    [跳过建计划] {pid}: "
                      + ("商品不可投（重试过仍失败）" if "商品不可投" in msg
                         else "素材视频全部上传失败（没有可用素材）")
                      + " → 直接去抖音把该作品设私密")
                results.append({"pid": pid, "title": p.get("title") or "",
                                "videos": 0, "built": False, "skip": True})
                if after_fn and real:
                    try:
                        after_fn(pid)
                    except Exception as e2:
                        print(f"    [后续处理失败] {pid}: {str(e2)[:120]}")
                continue
            # 其余失败先判断「要不要排到队尾再试一次」，再决定这条是否彻底失败
            requeued = False
            # 「商品不可投」多半是刚发布的视频还没在千川侧同步出授权：
            # 排到队尾等其他商品都建完（时间也拉开了），再重试一次；
            # 重试仍失败就按上面的规则跳过并隐藏作品
            if ("商品不可投" in msg) and (pid not in retried):
                retried.add(pid)
                p["_wait_sync"] = True
                # 逐条模式（预算大）等得更久一点：刚发完/刚改公开的作品同步慢
                p["_wait_sync_sec"] = (180 if (ready_wait_sec > 60
                                               or p.get("_just_unhid")) else 60)
                todo.append(p)
                requeued = True
                print(f"    [千川] {pid} 授权可能还没同步，"
                      f"等其他商品建完后重试一次（再失败就跳过并隐藏作品）")
            # 表单重置/终检没过/发布被校验拦下：重建一遍通常就好，
            # 排到队尾等其他商品建完后再试一次
            elif ("表单被重置" in msg or "发布前检查未通过" in msg
                  or "发布被页面校验拦下" in msg) \
                    and (pid not in form_retried):
                form_retried.add(pid)
                todo.append(p)
                requeued = True
                print(f"    [千川] {pid} 页面表单被重置，"
                      f"等其他商品建完后自动重建一次")
            # 超时刷新重试 2 次后仍超时：排到队尾试最后一次
            # （等其他商品建完，时间拉长后多半能过）；再失败才真放弃
            elif ("Timeout" in msg and "exceeded" in msg) \
                    and (pid not in timeout_tail):
                timeout_tail.add(pid)
                todo.append(p)
                requeued = True
                print(f"    [千川] {pid} 刷新重试后仍超时，"
                      f"等其他商品建完后最后重建一次")
            # 下一个商品重新走一遍导航（页面状态可能已经乱了）
            create_url = ""
            # 彻底失败（不再重试）：2026-11-24 用户规则 ——
            # 无论如何建不成计划，最后也要隐藏作品（避免公开受到违规处罚）。
            # 代价：隐藏后补建会判「商品不可投」，需先改回公开再补建。
            if requeued:
                pass
            elif hide_on_fail_fn and real:
                print(f"    [千川失败] {pid}: 计划没建成 → 已隐藏该作品"
                      f"（避免公开违规；补建前需先在抖音改回公开）")
                ledger.log(account["seq"], "step2_publish_plan", False,
                           f"pid={pid}: 计划未建成（已隐藏作品避免公开违规）")
                results.append({"pid": pid, "title": p.get("title") or "",
                                "videos": 0, "built": False, "hidden": True})
                try:
                    hide_on_fail_fn(pid)
                except Exception as e2:
                    print(f"    [后续处理失败] {pid}: {str(e2)[:120]}")
            elif pid in early_hidden:
                print(f"    [千川] {pid} 计划没建成，但该作品已提前设私密 → "
                      f"若补建提示「商品不可投」，先在抖音把它改回公开再补建")
                ledger.log(account["seq"], "step2_publish_plan", False,
                           f"pid={pid}: 计划未建成（作品已提前设私密）")
            else:
                print(f"    [千川] {pid} 计划没建成 → 该作品保持公开"
                      f"（不设私密，等补建成功后再说）")
        # 计划之间冷却一下，避免连续导航触发风控。
        # 这段在 try 外面：页面恰好在这时被关掉，异常会漏出整个循环
        # （上次就是在这里漏的 → 只建了 1 条计划就中断），必须自愈
        try:
            page.wait_for_timeout(20000)
        except Exception as e:
            if "Target" not in str(e) and "closed" not in str(e):
                raise
            if pool is not None and restarts < 3:
                restarts += 1
                ledger.log(account["seq"], "step2_publish_plan", False,
                           f"{pid}: 计划间隙页面被关闭，重启后重试")
                print("    [千川] 页面已关闭，重启浏览器后继续建计划…")
                try:
                    page = pool.restart(account)
                    create_url = ""
                    page.wait_for_timeout(12000)
                    continue        # 不 pop，当前商品重试
                except Exception as e2:
                    print(f"    [千川] 浏览器重启失败: {str(e2)[:140]}")
            raise
        # 每建成 6 条主动换一个新标签页：同一个页面被反复导航几十次后，
        # 渲染进程内存暴涨会崩（之后所有 goto 都变 chrome-error）
        if pool is not None and results and len(results) % 6 == 0:
            try:
                p2 = pool.fresh_page(account, page)
            except Exception:
                p2 = None
            if p2 is not None:
                page = p2
                print("    [千川] 定期换新标签页（避免渲染进程累积崩溃）")
    return results


# ================================================================ 页面动作
def _shot(page, name):
    try:
        page.bring_to_front()
        page.screenshot(path=os.path.join(_base_dir(), f"{name}.png"),
                        full_page=True, timeout=15000)
    except Exception:
        pass


def _base_dir():
    try:
        import app_settings
        return app_settings.app_dir()
    except ImportError:
        return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def hide_drawer(page):
    """隐藏右侧广告抽屉，避免遮挡点击"""
    page.evaluate("""() => {
        document.querySelectorAll('[class*=drawer]').forEach(e => {
            e.style.visibility = 'hidden';
        });
    }""")


def _soft_dismiss(page):
    """发布前清场：只用 CSS 隐藏挡路的弹层，**一个按钮都不点**。

    2026-11-08 两次实测：发布前用 dismiss_popup 点「暂不开启/关闭」等
    按钮后，页面立刻把 素材/标题/可见性 整块重挂归零（疑似点掉了
    智能出价推荐层之类挂着的浮层引发的连锁重渲染）。所以这里只隐藏：
    - 右侧广告抽屉（老问题）
    - 全屏尺寸、高 z-index 的 fixed/absolute 浮层（弹窗/遮罩）
    隐藏足够让「发布计划」可点，又不触发页面任何状态变化。"""
    hide_drawer(page)
    page.evaluate(r"""() => {
        const vw = innerWidth, vh = innerHeight;
        for (const e of document.querySelectorAll('div,section')) {
            const r = e.getBoundingClientRect();
            if (r.width < vw * 0.9 || r.height < vh * 0.55) continue;
            const s = getComputedStyle(e);
            if (s.position !== 'fixed' && s.position !== 'absolute')
                continue;
            if (s.display === 'none' || s.visibility === 'hidden') continue;
            const z = parseInt(s.zIndex) || 0;
            if (z < 50) continue;
            e.style.visibility = 'hidden';
        }
    }""")


def dismiss_popup(page, rounds=4):
    """关掉千川的各类弹窗（授权失效/充值引导/平台公告/活动通知…）。
    弹窗经常叠好几层（点掉一个又冒一个），所以循环扫到扫不出为止；
    页面没有弹窗时扫一遍很快跳过，不拖慢流程。"""
    texts = ("我知道了", "知道了", "下次再说", "以后再说", "暂不开启",
             "稍后再开启", "暂不充值", "不再提醒", "关闭")
    for _ in range(rounds):
        hit = False
        for text in texts:
            try:
                btn = page.get_by_text(text, exact=True) \
                    .locator("visible=true").first
                if btn.count():
                    btn.click(timeout=2500)
                    page.wait_for_timeout(1000)
                    hit = True
                    break        # 点掉一层后重新扫（弹窗可能叠加）
            except Exception:
                continue
        if not hit:
            try:  # 兜底：通用关闭圆钮（×图标）
                page.locator("[class*=close]:visible").first.click(timeout=1500)
                page.wait_for_timeout(800)
                hit = True
            except Exception:
                pass
        if not hit:
            return


def _ensure_qc_list(page):
    """全域投放列表页状态确认（进列表后、找创建按钮前调用）：
    - 切到「推商品」标签：默认可能落在「推直播间」，创建入口完全不同
    - 创建模式选中「放量投放」：默认可能是「按成本投放」，走错流程后面
      添加商品/预算全对不上号，会卡死
    页面里计划状态列也有「放量投放」字样，绝不能乱点——点击范围锁定在
    同时含「投放商品/新建计划」按钮的工具条里。找不到就跳过不报错。"""
    page.wait_for_timeout(2000)   # 列表页是重 SPA，等骨架先渲染
    # ---- 1) 推商品 标签 ----
    try:
        tab = page.get_by_text("推商品", exact=True) \
            .locator("visible=true").first
        if tab.count():
            tab.click(timeout=8000)
            page.wait_for_timeout(1500)
            print("    [千川] 列表已切到「推商品」")
    except Exception:
        pass
    # ---- 2) 创建模式：放量投放 ----
    try:
        st = page.evaluate(r"""() => {
          const vis = e => e.getBoundingClientRect().width > 0;
          // 工具条 = 同时含创建按钮和「放量投放」的小容器
          const bars = [...document.querySelectorAll('div')]
            .filter(b => vis(b) && b.textContent.includes('放量投放')
                && (b.textContent.includes('投放商品')
                    || b.textContent.includes('新建计划'))
                && b.textContent.length < 150);
          const bar = bars[bars.length - 1];   // 取最内层的
          if (!bar) return 'none';
          const leaf = [...bar.querySelectorAll('div,span')]
            .filter(e => e.childElementCount === 0
                && e.textContent.trim().startsWith('放量投放') && vis(e))[0];
          if (!leaf) return 'none';
          leaf.click();          // 已是选中态时重复点无副作用
          return 'clicked';
        }""")
        if st == "clicked":
            page.wait_for_timeout(1500)
            print("    [千川] 创建模式已确认为「放量投放」")
    except Exception:
        pass


def _goto_create(page, url):
    """回到创建页（第二个计划起直接 goto，不再走导航）"""
    _goto(page, url, wait_sec=3000)
    page.wait_for_selector("text=添加商品", timeout=60000)
    hide_drawer(page)
    dismiss_popup(page)   # 创建页加载中也会弹公告/授权提醒，会挡住表单


def _chrome_err(page):
    """从 Chrome 错误页里抠出真实错误码（ERR_XXX），用于定位到底
    是网络断了、证书问题、还是渲染进程崩了。"""
    try:
        body = page.inner_text("body")[:600]
    except Exception:
        return ""
    m = re.search(r"(ERR_[A-Z0-9_]+)", body)
    return m.group(1) if m else ""


def _goto(page, url, wait_sec=8000, tries=5):
    """带重试的页面跳转（偶发 chrome-error:// 加载失败时重开）。
    真实错误码会打到日志里——同一个号反复失败时能直接看出原因。"""
    last = ""
    for i in range(tries):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=90000)
        except Exception as e:
            # SPA 冷启动/网络慢可能报超时，但导航通常已完成，不当失败
            first = str(e).split("\n")[0]
            if "ERR_" in first:
                last = re.search(r"(ERR_[A-Z0-9_]+)", first).group(1)
        page.wait_for_timeout(wait_sec)
        if "chrome-error" not in page.url:
            return
        code = _chrome_err(page) or last or "未知错误"
        print(f"    [千川] 页面加载失败({i + 1}/{tries}) {code}，"
              f"等 {8 + i * 6}s 重试…")
        page.wait_for_timeout(8000 + i * 6000)  # 越等越久，避开风控限流
        if i == 2:
            # 换空白页重置文档状态：渲染进程崩掉后原地重试往往无效
            try:
                page.goto("about:blank", timeout=20000)
                page.wait_for_timeout(1500)
            except Exception:
                pass
    raise QcNavError(f"千川页面反复加载失败"
                     f"（最后一次错误 {last or '见上一行日志'}）：{url[:70]}")


def _wait_home_ready(page, timeout=30000):
    """等千川工作台左侧菜单真正渲染出来（页面重时可能 30s+）"""
    try:
        page.get_by_text("竞价投放", exact=True).first.wait_for(timeout=timeout)
        return True
    except Exception:
        return False


def _open_create_page(page):
    """千川首页导航到创建页，返回创建页 URL（内含该账号的 aavid）。
    不同抖音号对应不同千川广告主，所以每次会话都要重新导航一次。

    2026-11-11：列表页按钮 40s 没出现这类瞬时失败（页面卡/弹窗挡），
    不再直接判商品失败——导航段包 2 轮重试，每轮失败先清障再重来。
    登录判断在重试循环外（未登录重试没有意义）。"""
    print("    [千川] 打开千川 -> 全域投放 -> 新建计划")
    _goto(page, HOME_URL)
    # 只认真正的登录页：passport 域名或 /login 路径。
    # 千川 SSO 自动登录成功后 URL 带 from_qc_login=1，不能再拿 "login" 子串判断
    low = page.url.lower()
    if "passport" in low or "/login" in low:
        raise QcNotLoggedIn(
            "千川未登录：请先用「账号管理→打开浏览器」登录千川一次")
    # 未登录有时停在空白壳页（URL 不带 login）。但页面重/网络慢时
    # 30s 也可能渲染不完——整页重载一次再试，都失败才判未登录，
    # 避免把「页面慢」误判成「未登录」导致整批中止
    if not _wait_home_ready(page):
        print("    [千川] 工作台 30s 没渲染出来，整页重载再试…")
        _goto(page, HOME_URL, wait_sec=12000)
        if not _wait_home_ready(page):
            raise QcNotLoggedIn(
                f"千川工作台没加载出来（多半是未登录，或页面被风控/弹窗挡住）："
                f"先用「账号管理→打开浏览器」进一次千川。当前页面: {page.url[:80]}")

    last_err = None
    for attempt in (1, 2):
        try:
            _goto(page, HOME_URL)
            dismiss_popup(page)  # 充值引导等弹窗会挡住后面的点击
            _clear_blockers(page)
            # 竞价投放 -> 全域投放（点击后等目标出现再点，固定 sleep 在页面慢时不够）
            page.get_by_text("竞价投放", exact=True).first.click(timeout=45000)
            page.get_by_text("全域投放", exact=True).first.wait_for(timeout=30000)
            page.get_by_text("全域投放", exact=True).first.click(timeout=30000)
            _ensure_qc_list(page)   # 推商品 + 放量投放 状态确认（走错入口会卡死）
            # 列表页点「新建计划」进创建页（界面改版后按钮改叫「投放商品」）。
            # 轮询等按钮出现，最长 40s（之前固定等 6s，页面慢时按钮还没渲染就超时）
            btn = None
            deadline = time.time() + 40
            while time.time() < deadline and btn is None:
                for text in ("新建计划", "投放商品", "新建"):
                    loc = page.locator("button", has_text=text) \
                        .locator("visible=true").first
                    if loc.count():
                        btn = loc
                        break
                if btn is None:
                    _close_create_success(page)   # 弹窗挡住时按钮看着像不在
                    guide_killer.kill(page)       # 新手引导遮罩同理
                    page.wait_for_timeout(2000)
            if btn is None:
                raise RuntimeError("列表页 40s 内没出现「新建计划/投放商品」按钮")
            btn.click(timeout=45000)
            page.wait_for_selector("text=添加商品", timeout=90000)
            hide_drawer(page)
            if "uni-creation" not in page.url:
                raise RuntimeError(f"未进入创建页: {page.url[:90]}")
            print(f"    [千川] 创建页就绪 aavid={_aavid(page.url)}")
            return page.url
        except Exception as e:
            last_err = e
            if attempt == 2:
                break
            print(f"    [千川] 进创建页失败（{str(e)[:90]}）→ 清障后重试新建")
            try:
                _clear_blockers(page)
                page.wait_for_timeout(2000)
            except Exception:
                pass
    raise RuntimeError(f"进创建页失败（清障重试后仍不行）：{str(last_err)[:160]}")


def _open_chengfang_page(page):
    """千川首页 -> 顶部「乘方」-> 左侧「商品乘方」创建页（乘方专用入口）。

    乘方与全域只有入口不同：进到「商品乘方」后，添加商品、素材上传、
    标题/主页可见、发布等逻辑全部与全域共用同一套函数。每个商品都从
    首页重新进入，避免上一条计划表单残留导致串商品/串素材。
    """
    print("    [千川] 打开千川 -> 乘方 -> 商品乘方")
    _goto(page, HOME_URL)
    low = page.url.lower()
    if "passport" in low or "/login" in low:
        raise QcNotLoggedIn(
            "千川未登录：请先用「账号管理→打开浏览器」登录千川一次")
    ready_js = "() => /竞价投放|^乘方/m.test(document.body?.innerText || '')"
    try:
        page.wait_for_function(ready_js, timeout=45000)
    except Exception:
        _goto(page, HOME_URL, wait_sec=12000)
        try:
            page.wait_for_function(ready_js, timeout=30000)
        except Exception:
            raise QcNotLoggedIn(
                f"千川工作台没加载出来（多半未登录或被风控）：{page.url[:80]}")
    last_err = None
    for attempt in (1, 2):
        try:
            dismiss_popup(page)
            _clear_blockers(page)
            clicked = page.evaluate(r"""() => {
                const vis = e => { const r = e.getBoundingClientRect();
                                   return r.width > 1 && r.height > 1; };
                const cands = [...document.querySelectorAll('a,button,div,span')]
                    .filter(e => vis(e) && (e.textContent || '').trim().startsWith('乘方')
                        && (e.textContent || '').trim().length < 20);
                if (!cands.length) return false;
                cands.sort((a, b) => {
                    const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
                    return ra.width * ra.height - rb.width * rb.height;
                })[0].click();
                return true;
            }""")
            if not clicked:
                raise RuntimeError("千川首页找不到顶部「乘方」入口")
            cf_entry = page.get_by_text("商品乘方", exact=True) \
                .locator("visible=true").first
            cf_entry.wait_for(timeout=45000)
            cf_entry.click(timeout=30000)
            page.get_by_text("添加商品", exact=True) \
                .locator("visible=true").first.wait_for(timeout=60000)
            hide_drawer(page)
            dismiss_popup(page)
            print(f"    [千川] 乘方创建页就绪 url={page.url[:90]}")
            return page.url
        except Exception as e:
            last_err = e
            if attempt == 2:
                break
            print(f"    [千川] 进乘方创建页失败（{str(e)[:90]}）→ 清障后重试")
            try:
                _clear_blockers(page)
                _goto(page, HOME_URL, wait_sec=4000)
            except Exception:
                pass
    raise RuntimeError(
        f"进乘方创建页失败（清障重试后仍不行）：{str(last_err)[:160]}")


def _aavid(url):
    m = re.search(r"aavid=(\d+)", url or "")
    return m.group(1) if m else "?"


def _uncheck_only_new(page):
    """取消勾选商品弹窗里的「只看未投放商品」。

    该过滤默认勾着：商品只要在这号上投过（哪怕计划已暂停），搜索结果
    就是空的「暂无可投放的商品」，会被误判成「商品不可投」。空态时先
    取消过滤再看。

    2026-11-13 重写：ovui 组件的 input 本身宽高为 0/透明（视觉上是
    自绘的方框），旧版要求「input 可见且 checked」会永远落空。
    改为从文字锚点向上找小容器，容器里找到勾选框 input 就按当前
    状态点；纯自绘（无 input）时找带 checked 特征类名的元素点。
    返回是否点到了。"""
    st = page.evaluate(r"""() => {
        const vis = e => e.getBoundingClientRect().width > 0;
        const texts = [...document.querySelectorAll('label,span,div')]
            .filter(e => (e.textContent || '').replace(/\s+/g, '')
                        .includes('只看未投放商品')
                && e.textContent.length < 40 && vis(e));
        // 路线一：容器内有真 input[type=checkbox]（哪怕本身不可见）
        for (const txt of texts) {
            let node = txt;
            for (let i = 0; i < 6 && node; i++) {
                node = node.parentElement;
                if (!node) break;
                if ((node.textContent || '').length > 80) break;
                const cb = node.querySelector('input[type=checkbox]');
                if (cb) {
                    if (!cb.checked) return 'already';
                    cb.click();
                    return 'unchecked';
                }
            }
        }
        // 路线二：纯自绘勾选框——容器里找带选中特征类名的元素
        for (const txt of texts) {
            let node = txt;
            for (let i = 0; i < 6 && node; i++) {
                node = node.parentElement;
                if (!node) break;
                if ((node.textContent || '').length > 80) break;
                const styled = node.querySelector(
                    '[class*=checked],[class*=is-check],[class*=selected]');
                if (styled) { styled.click(); return 'unchecked'; }
            }
        }
        // 兜底：直接点文字（点击文字区域一般也能切换勾选框）
        if (texts.length) {
            texts[texts.length - 1].click();
            return 'blind';
        }
        return 'none';
    }""")
    if st in ("unchecked", "blind"):
        print(f"    [千川] 已取消勾选「只看未投放商品」"
              + ("（自绘勾选框盲点）" if st == "blind" else ""))
        return True
    if st == "already":
        print("    [千川] 「只看未投放商品」本来就是未勾选状态")
    return False


def _plan_exists_in_body(body):
    """商品卡上出现「当前商品在该抖音号下已存在全域推商品-放量投放计划」
    （或旧文案「…投放商品计划」）→ 计划已存在，不用再建。"""
    if "已存在" not in body:
        return False
    return any(k in body for k in
               ("全域推商品", "放量投放计划", "投放商品计划", "乘方计划",
                "乘方推商品", "已存在乘方"))


def _perm_pending(body):
    """商品卡上出现「暂无使用所选抖音号投放商品所属店铺的全域投放权限，
    请耐心等待权限配置生效」→ 商家授权还在生效中，搜得到但暂时投不了。"""
    return "全域投放权限" in body and "权限配置生效" in body


def _cannot_add(body):
    """商品搜到了，但千川明确不让添加（「已存在」之外的硬拦截）。
    命中就不再上传素材、不建计划，直接按规则把该作品设私密
    （2026-11-17 用户规则：已存在等无法添加的情况，跳过传素材、隐藏作品）。"""
    if _plan_exists_in_body(body):
        return False        # 「已存在」走 QcPlanExists 专门分支（记为成功）
    return any(k in body for k in
               ("无法添加", "不可添加", "不支持添加"))


def _empty_state(body):
    """商品搜索空态判定。文案随千川改版变过三种：
    「暂无可选择的商品」「暂无可选…」「暂无可投放的商品，可点击
    查看全部可投商品」（2026-11-13 实测，旧判定漏了第三种）。"""
    return ("暂无可选" in body or "暂无可选择的商品" in body
            or "暂无可投放" in body)


def _release_auth_conflict(page, pid):
    """处理「暂无权限，所选抖音号已授权给其他账户…点此解除」：
    点「点此解除」→ 确认弹窗里点「确定解除」→ 回搜索框重新搜索该商品。
    返回 True = 解除并重搜完成，调用方继续轮询等结果。"""
    import re as _re
    body = page.inner_text("body")
    m = _re.search(r"商品所属店铺[:：]\s*([^\s)（]+)", body)
    shop = m.group(1) if m else "?"
    print(f"    [千川] 无权限，需解除其他账户授权（商品所属店铺：{shop}）"
          f"→ 自动点「点此解除」")
    try:
        el = page.locator("text=点此解除").first
        el.click(timeout=8000)
    except Exception:
        # 兜底：文本可能被拆在多个节点里，按可见文本 JS 点
        if not page.evaluate("""() => {
            const el = [...document.querySelectorAll('a,span,div,button')]
                .filter(e => e.getBoundingClientRect().width > 0
                    && (e.textContent || '').includes('点此解除')
                    && e.textContent.length < 60).pop();
            if (!el) return false;
            el.click(); return true; }"""):
            _shot(page, "qc_auth_release_fail")
            raise RuntimeError(
                "出现「已授权给其他账户」提示但找不到「点此解除」入口"
                "（截图 qc_auth_release_fail）")
    # 等确认弹窗「确定解除授权吗?」出现后点「确定解除」
    page.wait_for_timeout(1500)
    deadline = time.time() + 10
    ok = False
    while time.time() < deadline and not ok:
        try:
            page.get_by_text("确定解除", exact=True).first.click(timeout=3000)
            ok = True
        except Exception:
            if page.evaluate("""() => {
                const el = [...document.querySelectorAll('button,span,div')]
                    .filter(e => e.getBoundingClientRect().width > 0
                        && (e.textContent || '').trim() === '确定解除').pop();
                if (!el) return false;
                el.click(); return true; }"""):
                ok = True
                break
            page.wait_for_timeout(1000)
    if not ok:
        _shot(page, "qc_auth_confirm_fail")
        raise RuntimeError("点了「点此解除」但没等到「确定解除授权吗?」"
                           "确认弹窗（截图 qc_auth_confirm_fail）")
    print("    [千川] 已确认解除授权，等待生效后重新搜索商品")
    page.wait_for_timeout(3000)
    # 回商品搜索框重新搜索该商品编号
    box = page.locator("input[placeholder='请输入商品名称/ID搜索']").first
    box.click(timeout=T)
    box.fill("")
    box.press_sequentially(str(pid), delay=50, timeout=30000)
    box.press("Enter")
    page.wait_for_timeout(3000)
    return True


def _add_product(page, pid, _skip_open=False, _auth_depth=0):
    ids_before = []
    if not _skip_open:
        # 创建页刚渲染完最容易弹「这里可以添加商品」之类的引导，
        # 先清一遍再点，否则 click 会被透明遮罩吞掉、白等 20s 超时
        guide_killer.kill(page)
        page.get_by_text("添加商品", exact=True).first.click(timeout=T)
        page.wait_for_timeout(2500)
        # 注意：不要点「查看全部可投商品」——全部列表里 JS 勾选不生效，
        # 点确定后商品不会真正加上（实测已添加 0/30）。默认推荐列表勾选有效。
        box = page.locator("input[placeholder='请输入商品名称/ID搜索']").first
        box.click(timeout=T)
        box.fill("")
        # 先记下搜索前列表里的商品ID（判断搜索是否真的生效了）
        ids_before = page.evaluate(
            """() => [...document.querySelectorAll('.product-id')]
                    .filter(e => e.getBoundingClientRect().width > 0)
                    .map(e => e.textContent.trim())""")
        box.press_sequentially(str(pid), delay=50, timeout=30000)
        box.press("Enter")   # 确保触发搜索（不能只靠输入自动搜索）
    page.wait_for_timeout(3000)
    # 注意：默认推荐列表里也有 .product-id 元素，不能等「出现 .product-id」
    # 就认为搜到了（2026-11-10 实测：推荐列表秒过 → 目标商品还没渲染
    # → 误报「搜索结果无商品」）。要轮询等「包含目标 pid 的那张卡」出现。
    body = page.inner_text("body")
    if _plan_exists_in_body(body):
        raise QcPlanExists("该商品在此抖音号下已存在投放计划（无需重复创建）")
    deadline = time.time() + 25
    found = False
    display_id = ""     # 千川页面上该商品的显示ID（可能与搜索ID不同体系）
    retried_all = False  # 是否已取消「只看未投放商品」过滤重查过（只做一次）
    auth_retried = False  # 是否已处理过「已授权给其他账户」并重搜（只做一次）
    while time.time() < deadline:
        found = page.evaluate(
            """(pid) => [...document.querySelectorAll('.product-id')]
                    .filter(e => e.getBoundingClientRect().width > 0)
                    .some(e => e.textContent.includes(String(pid)))""",
            str(pid))
        if found:
            break
        body = page.inner_text("body")
        # 取消过滤后可能露出「已存在全域推商品-放量投放计划」→ 已有计划
        if _plan_exists_in_body(body):
            raise QcPlanExists(
                "该商品在该抖音号下已存在全域推商品-放量投放计划（无需重复创建）")
        # 千川明确不让加（无法添加/不可添加）→ 不传素材、不建计划，隐藏作品
        if _cannot_add(body):
            raise QcCannotAdd("千川提示该商品无法添加（已存在/不可添加）")
        # 「暂无权限，所选抖音号已授权给其他账户…点此解除」→
        # 自动解除授权后重新搜索，重置等待窗口
        if "已授权给其他账户" in body and not auth_retried:
            auth_retried = True
            _release_auth_conflict(page, pid)
            deadline = time.time() + 25
            retried_all = False   # 重搜后过滤勾选可能被弹窗重置，允许再取消一次
            continue
        if _empty_state(body) and not retried_all:
            # 先别急着判「商品不可投」：「只看未投放商品」过滤会把投过的
            # 商品藏起来。取消勾选重查一次，露出「已存在…计划」或商品卡
            if _uncheck_only_new(page):
                retried_all = True
                print("    [千川] 空态疑因「只看未投放商品」过滤 → 取消勾选重查")
                try:   # 重触发一次搜索（取消勾选一般会自动刷新，保险起见）
                    page.locator(
                        "input[placeholder='请输入商品名称/ID搜索']"
                    ).first.press("Enter", timeout=8000)
                except Exception:
                    pass
                page.wait_for_timeout(2500)
                continue
        if _empty_state(body):
            raise RuntimeError(
                "商品不可投（千川要求：商品已上架审核通过 + 已在该抖音号"
                "主页视频下挂车且作品公开 + 店铺体验分≥60）。"
                "若刚设公开，等几分钟同步后再试")
        page.wait_for_timeout(1500)
    if not found:
        # 用户实测（2026-11-10）：搜索 19 位主品ID后，结果里显示的是
        # 「渠道品」卡（渠道ID 是另一套编号），主品被折叠在「展开主品」栏里。
        # 判据：搜索结果只要有可选项（非空态），就点「展开主品」展开后再找；
        # 只有出现「暂无可选择的商品」空态才是真没有。
        opened = page.evaluate("""() => {
            const el = [...document.querySelectorAll('span,div')]
                .filter(e => e.textContent.trim() === '展开主品'
                    && e.getBoundingClientRect().width > 0).pop();
            if (!el) return false;
            el.click();
            return true;
        }""")
        if opened:
            print("    [千川] 主品被折叠在「展开主品」栏里 → 点击展开")
            page.wait_for_timeout(2500)
            # 展开后改用「文本含 pid」检测：主品卡的 ID 不一定挂在
            # .product-id 类上（实测渠道品才有），不能按类名找
            deadline2 = time.time() + 15
            while time.time() < deadline2 and not found:
                found = page.evaluate(
                    """(pid) => [...document.querySelectorAll('span,div')]
                            .filter(e => e.getBoundingClientRect().width > 0
                                && e.textContent.includes(String(pid))
                                && e.textContent.length < 120).length > 0""",
                    str(pid))
                if not found:
                    page.wait_for_timeout(1500)
            if found:
                display_id = str(pid)
                print(f"    [千川] 展开主品后找到商品 {pid}")

    if not found:
        # 唯一结果卡兜底：按 19 位商品编号搜索不可能命中别的商品。
        # 千川对部分商品（专属渠道/全站推广）显示的是抖店商品ID，
        # 和搜索用的编号不是一个体系——只要结果唯一就认定是它。
        cards = page.evaluate(
            """() => [...document.querySelectorAll('.product-id')]
                    .filter(e => e.getBoundingClientRect().width > 0)
                    .map(e => e.textContent.trim())""")
        if len(cards) == 1 and cards != ids_before:
            display_id = cards[0]
            print(f"    [千川] 商品 {pid} 在千川显示的ID是 {display_id}"
                  f"（两套编号体系，按唯一搜索结果命中）")
        else:
            _shot(page, "qc_search_fail")
            raise RuntimeError(
                f"搜索结果无商品 {pid}（等了 25s，含「展开主品」后重试；"
                f"页面上可见的商品ID：{cards}；截图 qc_search_fail）")
    elif not display_id:
        display_id = page.evaluate(
            """(pid) => { const el = [...document.querySelectorAll('.product-id')]
                    .find(e => e.textContent.includes(String(pid)));
                return el ? el.textContent.trim() : ''; }""", str(pid))
    # 商品搜到了但卡上挂着提示（2026-11-13 用户实测截图，两个场景）：
    # ①「当前商品在该抖音号下已存在全域推商品-放量投放计划」——取消
    #   「只看未投放商品」过滤后商品卡直接带这条红字出现。此时勾选框
    #   点不进去（已添加 0/30），绝不能走勾选 → 按「计划已存在」处理：
    #   记成功 + 跳过建计划 + 去抖音隐藏该作品（run() 里现成分支）
    # ②「暂无…全域投放权限，请耐心等待权限配置生效」——商家授权生效中，
    #   每 60 秒刷新重试（预算内），仍不行留到最后（QcPermPending）
    # 判定放在所有「找到商品」的路径之后，无论从哪条路搜到都覆盖。
    _body_now = page.inner_text("body")
    if _plan_exists_in_body(_body_now):
        raise QcPlanExists(
            "该商品在该抖音号下已存在全域推商品-放量投放计划（无需重复创建）")
    if _cannot_add(_body_now):
        # 「已存在」以外的无法添加（2026-11-17 用户规则）：跳过上传素材、
        # 不建计划，直接去抖音把该作品设私密
        raise QcCannotAdd("千川提示该商品无法添加（已存在/不可添加）")
    if _perm_pending(_body_now):
        raise QcPermPending(
            "暂无使用所选抖音号投放商品所属店铺的全域投放权限"
            "（商家授权生效中，请耐心等待权限配置生效）")
    # ③「暂无权限，所选抖音号已授权给其他账户…点此解除」——同样会直接
    #   挂在商品卡上出现（2026-11-13 实测：取消「只看未投放商品」过滤后
    #   商品卡一出来就带这条），此时勾选必失效（已添加 0/30）。
    #   必须在勾选前检查：点「点此解除」→「确定解除」→ 重搜后从头再走。
    #   只重走一次（_auth_depth 防止提示一直挂着导致无限循环）。
    if "已授权给其他账户" in _body_now and _auth_depth < 1:
        print("    [千川] 商品卡带「已授权给其他账户」提示（勾选前拦截）"
              "→ 走解除授权流程")
        _release_auth_conflict(page, pid)
        return _add_product(page, pid, _skip_open=True,
                            _auth_depth=_auth_depth + 1)
    # 勾选：先按 .product-id 几何匹配（渠道品等常规卡，实测可靠）；
    # 找不到时按「文本含目标ID」向上找同一张卡片行里的勾选框
    # （主品卡不挂 .product-id 类；容器高度限制防止越级勾到全选框）。
    page.evaluate("""([pid, alt]) => {
        const vis = e => e.getBoundingClientRect().width > 0;
        const cbs = () => [...document.querySelectorAll('input.ovui-checkbox__input')]
            .filter(e => vis(e));
        let hit = null;
        const pidEl = [...document.querySelectorAll('.product-id')]
            .find(e => e.textContent.includes(String(pid)));
        if (pidEl) {
            const cy = pidEl.getBoundingClientRect().top
                     + pidEl.getBoundingClientRect().height / 2;
            hit = cbs().find(e => !e.checked
                && Math.abs(e.getBoundingClientRect().top
                    + e.getBoundingClientRect().height / 2 - cy) < 40);
        }
        if (!hit) {
            const byRow = txt => {
                const els = [...document.querySelectorAll('span,div')]
                    .filter(e => vis(e) && e.textContent.includes(txt)
                        && e.textContent.length < 120);
                for (let i = els.length - 1; i >= 0; i--) {
                    let node = els[i];
                    for (let k = 0; k < 10 && node; k++) {
                        if (node.getBoundingClientRect().height > 220) break;
                        const cb = cbs().find(b => node.contains(b));
                        if (cb) return cb;
                        node = node.parentElement;
                    }
                }
                return null;
            };
            hit = byRow(String(pid)) || (alt ? byRow(String(alt)) : null);
        }
        if (!hit) {
            // 最后兜底（用户指定）：定位到含目标ID的最内层文本元素，
            // 直接点它垂直 ±150px 内最近的未勾选勾选框——
            // 主品卡不高，目标框一定在附近；相邻卡片的框更远
            const els2 = [...document.querySelectorAll('span,div')]
                .filter(e => vis(e) && e.textContent.includes(String(pid))
                    && e.textContent.length < 120);
            if (els2.length) {
                const core = els2.reduce((a, b) =>
                    a.textContent.length <= b.textContent.length ? a : b);
                const cy0 = core.getBoundingClientRect().top
                          + core.getBoundingClientRect().height / 2;
                let best = null, bd = 1e9;
                for (const b of cbs()) {
                    if (b.checked) continue;
                    const d = Math.abs(b.getBoundingClientRect().top
                        + b.getBoundingClientRect().height / 2 - cy0);
                    if (d < bd) { bd = d; best = b; }
                }
                if (best && bd < 150) hit = best;
            }
        }
        if (!hit) throw new Error('未找到商品 ' + pid + ' 的勾选框');
        if (!hit.checked) hit.click();
    }""", [str(pid), str(display_id or "")])
    page.wait_for_timeout(1200)
    guide_killer.kill(page)   # 「确定」点不到多半是引导遮罩还盖着
    page.get_by_text("确定", exact=True).first.click(timeout=T)
    page.wait_for_timeout(2500)
    body = page.inner_text("body")
    if "已添加: 0/" in body or "已添加：0/" in body:
        raise RuntimeError("商品没有真正加上（勾选未生效，已添加 0/30）")
    if not ("已添加" in body and str(pid)[:10] in body):
        raise RuntimeError("商品挂载失败（创建页未见商品卡片）")
    return display_id


def _set_budget(page, budget="300"):
    hide_drawer(page)
    n = page.evaluate("""() => {
        const lab = [...document.querySelectorAll('div,span')]
            .find(e => e.childElementCount === 0
                && e.textContent.trim() === '投放日预算'
                && e.getBoundingClientRect().width > 0);
        if (!lab) return 'no-label';
        let sec = lab.parentElement;
        for (let i = 0; i < 4 && sec; i++) {
            const inp = sec.querySelector('input');
            if (inp) { inp.setAttribute('data-qc-budget', '1');
                       inp.scrollIntoView({block: 'center'});
                       return 'ok'; }
            sec = sec.parentElement;
        }
        return 'no-input';
    }""")
    if n != "ok":
        raise RuntimeError(f"定位预算输入框失败: {n}")
    page.wait_for_timeout(600)
    page.evaluate("""() => {
        const e = document.querySelector('input[data-qc-budget]');
        e.focus(); e.select();
    }""")
    page.keyboard.press("Control+a")
    page.keyboard.type(str(budget), delay=40)
    page.wait_for_timeout(800)
    v = page.evaluate(
        "() => document.querySelector('input[data-qc-budget]').value")
    if v != str(budget):
        raise RuntimeError(f"预算未写入: {v}")


def _material_mode(page):
    st = page.evaluate("""() => {
        const t = [...document.querySelectorAll('div,span')]
            .find(e => e.childElementCount === 0
                && e.textContent.trim() === '自选投放素材'
                && e.getBoundingClientRect().width > 0);
        if (!t) return 'no-text';
        const card = t.closest('.oc-switch-card-item')
            || t.closest('[class*=switch-card]')
            || t.parentElement.parentElement.parentElement;
        return card.className.includes('active') ? 'already' : 'need';
    }""")
    if st == "no-text":
        raise RuntimeError("未找到自选投放素材卡片")
    if st == "need":
        page.evaluate("""() => {
            const t = [...document.querySelectorAll('div,span')]
                .find(e => e.childElementCount === 0
                    && e.textContent.trim() === '自选投放素材');
            const card = t.closest('.oc-switch-card-item')
                || t.closest('[class*=switch-card]');
            const cb = card.querySelector('input[type=checkbox]')
                || card.querySelector('.oc-checkbox');
            (cb || card).click();
        }""")
        page.wait_for_timeout(1500)


def _open_chengfang_materials(page):
    """乘方素材入口（比全域多出的一步）：
    添加商品后 -> 添加自选素材（弹窗）-> 添加视频（上传弹窗）。
    后续上传/等待/确定直接复用全域逻辑。"""
    guide_killer.kill(page)
    btn = page.get_by_text("添加自选素材", exact=True) \
        .locator("visible=true").first
    try:
        btn.wait_for(state="visible", timeout=T)
    except Exception:
        raise RuntimeError("乘方创建页找不到「添加自选素材」按钮")
    btn.click(timeout=T)
    page.wait_for_timeout(1800)
    av = page.get_by_text("添加视频", exact=True) \
        .locator("visible=true").first
    try:
        av.wait_for(state="visible", timeout=30000)
    except Exception:
        raise RuntimeError("乘方「添加自选素材」弹窗里找不到「添加视频」入口")
    av.click(timeout=T)
    page.wait_for_timeout(1200)
    # _upload_videos 会继续点「上传视频」并注入文件，保持与全域一致的上传/等待逻辑


def _pick_product_dropdown(page, pid, product, alt_id=""):
    """选择商品下拉：按商品编号（pid）或千川显示的抖店商品ID（alt_id，
    _add_product 返回——部分商品两套编号不是同一个）勾选。"""
    info = page.evaluate("""() => {
        const vis = e => e.getBoundingClientRect().width > 0;
        let lab = [...document.querySelectorAll('div,span')]
            .find(e => e.childElementCount === 0 && vis(e)
                && e.getBoundingClientRect().top > 300
                && e.textContent.trim().startsWith('选择商品'));
        if (!lab) lab = [...document.querySelectorAll('div,span,input')]
            .find(e => vis(e) && e.getBoundingClientRect().top > 300
                && ((e.tagName === 'INPUT' && e.placeholder === '请选择')
                    || (e.childElementCount === 0
                        && e.textContent.trim() === '请选择')));
        if (!lab) return 'no-label';
        let el = lab.closest('[class*=select],[class*=picker]') || lab;
        el.scrollIntoView({block: 'center'});
        return 'ok';
    }""")
    if info != "ok":
        raise RuntimeError(f"未找到选择商品下拉: {info}")
    page.evaluate("""() => {
        const vis = e => e.getBoundingClientRect().width > 0;
        let lab = [...document.querySelectorAll('div,span')]
            .find(e => e.childElementCount === 0 && vis(e)
                && e.getBoundingClientRect().top > 300
                && e.textContent.trim().startsWith('选择商品'));
        if (!lab) lab = [...document.querySelectorAll('div,span,input')]
            .find(e => vis(e) && e.getBoundingClientRect().top > 300
                && ((e.tagName === 'INPUT' && e.placeholder === '请选择')
                    || (e.childElementCount === 0
                        && e.textContent.trim() === '请选择')));
        let el = lab.closest('[class*=select],[class*=picker]') || lab;
        el.click();
    }""")
    page.wait_for_timeout(1500)
    r = page.evaluate("""([pid, alt]) => {
        const panel = document.querySelector('.creative-multi-products-select');
        if (!panel) return 'no-panel';
        const match = e => e.textContent.includes(String(pid))
            || (alt && e.textContent.includes(String(alt)));
        const rows = [...panel.querySelectorAll('div,span,li')]
            .filter(e => match(e)
                && e.getBoundingClientRect().width < 600
                && e.getBoundingClientRect().height < 200);
        if (!rows.length) return 'no-option-in-panel';
        const inner = rows.filter(e => !rows.includes(e.parentElement))[0]
            || rows[0];
        let scope = inner, cb = null;
        for (let i = 0; i < 3 && scope && scope !== panel && !cb; i++) {
            cb = scope.querySelector('input.ovui-checkbox__input');
            if (!cb) scope = scope.parentElement;
        }
        if (!cb) return 'no-checkbox';
        const was = cb.checked;
        if (!was) cb.click();
        return was ? 'already' : 'checkbox-clicked';
    }""", [str(pid), str(alt_id or "")])
    page.wait_for_timeout(1500)
    if r not in ("checkbox-clicked", "already"):
        # 勾选本身没成功才失败；回显验证只作参考（下拉显示的是商品名，
        # 而台账里存的是作品标题，本来就可能匹配不上）
        raise RuntimeError(f"商品未在下拉中选中: {r}")
    # 回显确认（仅供参考，不作为失败依据）
    key = (product.get("name") or product.get("title") or str(pid))[:8]
    shown = page.evaluate("""(key) => {
        const vis = e => e.getBoundingClientRect().width > 0;
        const lab = [...document.querySelectorAll('div,span')]
            .find(e => e.childElementCount === 0 && vis(e)
                && e.getBoundingClientRect().top > 300
                && e.textContent.trim().startsWith('选择商品'));
        if (!lab) return 'no-label';
        const row = lab.closest('[class*=item],[class*=row],[class*=field]')
            || lab.parentElement;
        return row.textContent.includes(key) ? 'selected' : 'no';
    }""", key)
    if shown != "selected":
        print(f"    [千川] 提示：下拉回显未确认({shown})，已按商品ID勾选，继续")
    page.mouse.click(200, 300)   # Escape 对该组件无效，点空白处关闭
    page.wait_for_timeout(800)


def _pick_fx_video(page, ledger, pid, title):
    """「我的视频」里选中本商品刚发的特效视频。
    选卡优先级：标题匹配（卡片 title 属性）> 作品ID(itemid) > 第一张。
    刚发布的作品要等审核完才同步进来，轮询最多 10 分钟。"""
    page.get_by_text("添加视频", exact=True).first.click(timeout=T)
    page.wait_for_timeout(2500)
    page.wait_for_selector("text=我的视频", timeout=15000)
    if not page.locator(".oc-create-material-card-wrapper").count():
        print(f"    [千川] 主页素材未同步（审核中），轮询等待 标题={title[:16]}…")
        deadline = time.time() + SYNC_WAIT_SEC
        while time.time() < deadline:
            page.wait_for_timeout(20000)
            try:
                page.locator("button:has-text('取消'), [class*='close']") \
                    .first.click(timeout=3000)
            except Exception:
                pass
            page.wait_for_timeout(800)
            page.get_by_text("添加视频", exact=True).first.click(timeout=T)
            page.wait_for_timeout(2500)
            if page.locator(".oc-create-material-card-wrapper").count():
                print("    [千川] 主页素材已同步")
                break
            print(f"    {time.strftime('%H:%M:%S')} 还没同步，继续等…")
    cards = page.locator(".oc-create-material-card-wrapper")
    cards.first.wait_for(state="visible", timeout=15000)

    key = re.sub(r"[\s'\"\[\]]", "", (title or ""))[:14]
    loc = None
    if key:
        try:
            exact_t = page.locator(
                f".oc-create-material-card-wrapper[title*='{key}']")
            if exact_t.count():
                loc = exact_t.first
                print(f"    [千川] 按标题选卡: {key}")
        except Exception:
            loc = None
    if loc is None:
        # 台账里该商品最近发布的作品ID兜底
        vid = _published_vid(ledger, pid)
        if vid:
            exact = page.locator(
                f".oc-create-material-card-wrapper[itemid='{vid}']")
            if exact.count():
                loc = exact.first
                print(f"    [千川] 按作品ID选卡: {vid}")
    if loc is None:
        loc = cards.first
        print("    [千川] 未精确匹配，选第一张卡（列表最新）")
    loc.first.click(timeout=T)
    page.wait_for_timeout(1200)
    # 确认真的选中了：弹窗底部「已选择 N/50」必须 >= 1
    # （点卡片没点中时已选择仍是 0，计划就会缺主页视频这条素材）
    for _ in range(3):
        m = re.search(r"已选择\s*(\d+)\s*/", page.inner_text("body"))
        if m and int(m.group(1)) >= 1:
            return True
        loc.first.click(timeout=T)
        page.wait_for_timeout(1500)
    m = re.search(r"已选择\s*(\d+)\s*/", page.inner_text("body"))
    if not m:
        print("    [千川] 提示：没读到「已选择」计数，主页视频是否选中"
              "无法确认（后面靠素材数量核对兜底）")
        return True
    raise RuntimeError(f"主页视频未选中（弹窗显示 已选择 {m.group(1)}）")


_CLICK_UPLOAD_JS = """() => {
    const spans = [...document.querySelectorAll('span')]
        .filter(e => e.getBoundingClientRect().width > 0
            && e.textContent.trim() === '点击上传');
    if (!spans.length) throw new Error('找不到「点击上传」链接');
    spans[spans.length - 1].click();
}"""

_UPLOAD_HOOK_JS = """() => {
    if (window.__pwUploadClickHooked) return;
    window.__pwUploadClickHooked = true;
    const orig = HTMLInputElement.prototype.click;
    window.__pwOrigInputClick = orig;
    HTMLInputElement.prototype.click = function() {
        if (this.type === 'file') {
            try {
                this.setAttribute('data-pw-upload-target', '1');
                this.style.display = 'none';
                try { this.remove = function() {}; } catch (e) {}
                if (!this.isConnected && document.body) document.body.appendChild(this);
                window.__pwUploadInput = this;
            } catch (e) {}
            return;   // 不弹系统文件框，随后用原生 CDP 注入本地路径
        }
        return orig.apply(this, arguments);
    };
    window.__pwUploadWatcher = setInterval(() => {
        const el = window.__pwUploadInput;
        if (el && !el.isConnected && document.body) {
            try { document.body.appendChild(el); } catch (e) {}
        }
    }, 200);
}"""

_UPLOAD_HOOK_CLEANUP_JS = """() => {
    try {
        if (window.__pwUploadWatcher) {
            clearInterval(window.__pwUploadWatcher);
            window.__pwUploadWatcher = null;
        }
        if (window.__pwOrigInputClick) {
            HTMLInputElement.prototype.click = window.__pwOrigInputClick;
        }
        window.__pwUploadClickHooked = false;
        const el = window.__pwUploadInput;
        if (el) el.style.display = 'none';
    } catch (e) {}
}"""


def _inject_files_via_hook(page, paths):
    """大文件绕过 Playwright 50MB 远程上限（2026-12-26 实测可行）。

    千川点「点击上传」时会临时创建一个 input[type=file]、click() 后从 DOM
    移除（Playwright 拿到的 FileChooser.element 已 isConnected=False），
    且 connect_over_cdp 下 fc.set_files 对 >50MB 文件直接报
    「Cannot transfer files larger than 50Mb to a browser not co-located」。
    做法：先钩住 HTMLInputElement.prototype.click，捕获文件 input 并保持
    挂在 DOM（不弹系统文件框）；再用原生 CDP Runtime.evaluate 拿 objectId，
    DOM.setFileInputFiles 按本地路径注入（Chrome 与文件同机，无大小限制，
    正常触发 change → 页面开始上传）。注入完立即还原 click/停掉观察器，
    避免留下可见的 input 干扰后续页面操作。"""
    page.evaluate(_UPLOAD_HOOK_JS)
    page.evaluate(_CLICK_UPLOAD_JS)
    info = None
    for _ in range(20):
        page.wait_for_timeout(300)
        info = page.evaluate("""() => {
            const el = window.__pwUploadInput;
            if (!el) return null;
            if (!el.isConnected && document.body) document.body.appendChild(el);
            return {tag: el.tagName, connected: el.isConnected,
                    multiple: !!el.multiple, files: el.files.length};
        }""")
        if info:
            break
    if not info:
        page.evaluate(_UPLOAD_HOOK_CLEANUP_JS)
        raise RuntimeError("上传钩子未捕获到 input[type=file]")
    cdp = page.context.new_cdp_session(page)
    try:
        r = cdp.send("Runtime.evaluate",
                     {"expression": "window.__pwUploadInput"})
        oid = (r.get("result") or {}).get("objectId")
        if not oid:
            raise RuntimeError("CDP 拿不到上传 input 的 objectId")
        cdp.send("DOM.setFileInputFiles",
                 {"objectId": oid, "files": [str(p) for p in paths]})
    finally:
        try:
            cdp.detach()
        except Exception:
            pass
        page.evaluate(_UPLOAD_HOOK_CLEANUP_JS)
    print(f"    [千川] 素材含大视频 → 已用原生 CDP 注入 {len(paths)} 个文件"
          "（绕过 Playwright 远程 50MB 上限）")


def _upload_videos(page, vids, fx_ok=False):
    """上传素材视频并等到「每行都有结论」。返回成功条数。"""
    page.get_by_text("上传视频", exact=True).first.click(timeout=T)
    page.wait_for_timeout(1500)
    big = False
    for p in vids:
        try:
            if os.path.getsize(p) > 45 * 1024 * 1024:
                big = True
                break
        except OSError:
            pass
    if big:
        _inject_files_via_hook(page, vids)
    else:
        with page.expect_file_chooser(timeout=15000) as fc_info:
            page.evaluate(_CLICK_UPLOAD_JS)
        fc_info.value.set_files(vids)
    print(f"    [千川] 已注入 {len(vids)} 个素材视频，等待上传…")
    # 等待每个素材「上传成功 或 失败(尺寸不符等)」，才有结论可点确定
    n_ok = _wait_upload_done(page, vids)
    # 上传成功的文件不一定自动勾选（实测成功 8 个只选了 3 个），
    # 把「已成功」的文件行补勾上；弹窗「已选择 N」= 主页视频 + 成功素材
    want_sel = n_ok + (1 if fx_ok else 0)
    for _ in range(4):
        picked = page.evaluate("""() => {
            const vis = e => e.getBoundingClientRect().width > 1;
            const names = [...document.querySelectorAll('*')].filter(e =>
                e.childElementCount === 0 && vis(e)
                && /^视频-\\d+\\.mp4$/.test(e.textContent.trim()));
            let n = 0;
            for (const ne of names) {
                let el = ne;
                for (let i = 0; i < 8 && el; i++) {
                    el = el.parentElement;
                    if (!el) break;
                    const t = el.textContent || '';
                    const cb = el.querySelector(
                        'input[type=checkbox],.ovui-checkbox__input');
                    if (cb) {
                        // 只勾真成功的行（操作列=删除 且无 取消上传）
                        if (!cb.checked && t.includes('删除')
                            && !t.includes('取消上传')
                            && !/不符合|重新上传|上传失败/.test(t)) {
                            cb.click(); n++;
                        }
                        break;
                    }
                    if (el.querySelector("[class*='progress']")) break;
                }
            }
            return n;
        }""")
        m = re.search(r"已选择\s*(\d+)\s*/", page.inner_text("body"))
        sel = int(m.group(1)) if m else -1
        if sel >= want_sel or picked == 0:
            break
        print(f"    [千川] 补勾选 {picked} 个上传成功的素材"
              f"（当前已选择 {sel}，目标 {want_sel}）")
        page.wait_for_timeout(2000)
    # 弹窗底部「已选择 N/500」核对
    m = re.search(r"已选择\s*(\d+)\s*/", page.inner_text("body"))
    if m and int(m.group(1)) < want_sel:
        print(f"    [千川] 提示：弹窗已选择 {m.group(1)} 个，少于目标 "
              f"{want_sel} 个（成功{n_ok}+主页{1 if fx_ok else 0}），"
              f"确定后以「已添加」计数为准")
    return n_ok


_UPLOAD_COUNT_JS = """() => {
    // 按文件行分类统计（每行恰好归一类，成功+失败+进行中 = 行数）。
    // 旧版数全局信号的教训（2026-11-08 实测）：
    //   ① 一行失败文案同时含「不符合规范」和「重新上传」→ 失败数翻倍
    //   ② 失败行的操作列也是「删除」→ 被误算成上传成功
    const vis = e => { const r = e.getBoundingClientRect();
                       return r.width > 1 && r.height > 1; };
    const txt = e => (e.textContent || '').trim();
    const RX_NAME = /^视频-\\d+\\.mp4$/;
    const RX_ERR = /不符合规范|重新上传|上传失败|转码失败/;
    const nameLeaves = [...document.querySelectorAll('*')].filter(e =>
        e.childElementCount === 0 && vis(e) && RX_NAME.test(txt(e)));
    const seen = {};
    const res = {ok: 0, fail: 0, run: 0, rows: 0, names: []};
    for (const ne of nameLeaves) {
        const name = txt(ne);
        if (seen[name]) continue;      // 同一行里文件名可能出现多次
        // 向上找「同时装着文件名和一个状态信号」的最小行容器
        let cls = 'unknown', el = ne;
        for (let i = 0; i < 10 && el; i++) {
            el = el.parentElement;
            if (!el) break;
            const t = el.textContent || '';
            if (!t.includes(name)) break;
            if (t.includes('取消上传')) { cls = 'run'; break; }
            if (RX_ERR.test(t))        { cls = 'fail'; break; }
            if (t.includes('删除'))    { cls = 'ok'; break; }
        }
        seen[name] = cls;
        res.rows++;
        if (cls === 'ok') res.ok++;
        else if (cls === 'fail') res.fail++;
        else if (cls === 'run') res.run++;
        if (res.names.length < 15) res.names.push(name + ':' + cls);
    }
    return res;
}"""


def _wait_upload_done(page, vids):
    """等全部素材行「上传完成」。返回成功条数。

    判定基于上传弹窗的逐行分类（每行恰归一类：成功/失败/进行中），
    不依赖「行→文件名」对应（行容器大小一变，行级判定就会串行）：
      - 行里有「取消上传」→ 还在传
      - 行文案含 不符合规范/重新上传/上传失败/转码失败 → 素材本身不合格
      - 其余有「删除」按钮的 → 上传成功
    没有行在传且连续 2 轮稳定 = 上传结束。
    """
    n = len(vids)
    deadline = time.time() + UPLOAD_WAIT_SEC
    t0, last_log, stable = time.time(), 0.0, 0
    last_key, n_ok = None, 0
    while time.time() < deadline:
        st = page.evaluate(_UPLOAD_COUNT_JS) or {}
        n_ok = st.get("ok", 0)
        n_err, n_run = st.get("fail", 0), st.get("run", 0)
        key = (n_ok, n_err, n_run, st.get("rows", 0))
        stable = stable + 1 if key == last_key else 0
        last_key = key
        now = time.time()
        if now - last_log >= 30:
            last_log = now
            print(f"    [千川] 上传中 成功{n_ok}/失败{n_err}"
                  f"/进行中{n_run}/共{n}，已等 {round(now - t0)} 秒"
                  f"（弹窗文件行 {st.get('rows', 0)}）")
        # 没有行在传 + 连续 2 轮稳定 = 全部有结论
        if n_run == 0 and stable >= 2 and st.get("rows", 0) > 0:
            if n_err:
                print(f"    [千川] {n_err} 个素材本身不合格（尺寸不符等），"
                      f"已忽略，用其余 {n_ok} 个继续建计划")
            print(f"    [千川] 上传结束：成功 {n_ok}/{n}"
                  f"，失败 {n_err}（等了 {round(now - t0)} 秒）")
            if n_ok + n_err < n:
                print(f"    [千川] 提示：弹窗只识别出结论 {n_ok + n_err}/{n} 行"
                      f"（{st.get('names', [])[:3]}…），"
                      f"以确定后的「已添加」计数为准")
            return n_ok
        # 兜底：行分类全部 unknown（页面结构变了），文件行齐且稳定 3 分钟
        if (n_run == 0 and n_ok == 0 and n_err == 0
                and st.get("rows", 0) >= n
                and stable >= 36 and now - t0 >= 180):
            print("    [千川] 提示：读不到上传状态（页面结构可能变了），"
                  "文件行已稳定 3 分钟，继续后续步骤")
            _shot(page, "qc_upload_unverified")
            return n
        page.wait_for_timeout(5000)
    _shot(page, "qc_upload_timeout")
    raise RuntimeError(f"上传超时：成功 {n_ok}，失败 {n_err}，"
                       f"进行中 {n_run}（共 {n}）")


def _visible_leaf(page, text):
    """页面上是否存在文本恰好等于 text 的可见叶子元素。"""
    try:
        return bool(page.evaluate(r"""(t) => {
            const vis = e => { const r = e.getBoundingClientRect();
                               return r.width > 1 && r.height > 1; };
            return [...document.querySelectorAll('*')].some(e =>
                e.childElementCount === 0 && vis(e)
                && (e.textContent || '').trim() === t);
        }""", text))
    except Exception:
        return False


def _click_confirm_near(page, anchors):
    """点与 anchors 文本同一弹窗内的「确定」按钮。

    乘方存在父子两层弹窗（添加自选素材 > 添加视频），两层都可能有
    「确定」。按弹窗内的特征文字向上找到所在弹窗容器，再点容器里
    最后一个可见的确定，避免点错层。找不到时退回页面最后一个可见确定。"""
    try:
        return bool(page.evaluate(r"""(anchors) => {
            const vis = e => { const r = e.getBoundingClientRect();
                               return r.width > 1 && r.height > 1; };
            const txt = e => (e.textContent || '').trim();
            for (const a of anchors) {
                const anchor = [...document.querySelectorAll('*')].find(e =>
                    e.childElementCount === 0 && vis(e) && txt(e) === a);
                if (!anchor) continue;
                let scope = anchor;
                for (let i = 0; scope && i < 14; i++) {
                    scope = scope.parentElement;
                    if (!scope || scope === document.body) break;
                    const btns = [...scope.querySelectorAll('button')].filter(b =>
                        vis(b) && /^确\s*定$/.test(txt(b)));
                    if (btns.length) {
                        btns[btns.length - 1].click();
                        return true;
                    }
                }
            }
            const all = [...document.querySelectorAll('button')].filter(b =>
                vis(b) && /^确\s*定$/.test(txt(b)));
            if (all.length) {
                all[all.length - 1].click();
                return true;
            }
            return false;
        }""", list(anchors)))
    except Exception:
        return False


def _upload_dialog_open(page):
    """上传视频弹窗是否仍然开着。
    只看上传弹窗特有的「点击上传」或「已选择 N/500」，不把乘方父弹窗
    「添加自选素材」里的其它已选择计数误判成上传弹窗没关。"""
    if _visible_leaf(page, "点击上传"):
        return True
    try:
        return bool(re.search(r"已选择\s*\d+\s*/\s*500", page.inner_text("body")))
    except Exception:
        return False


def _confirm_dialog(page):
    """上传视频弹窗：点本弹窗内的确定关闭（全域/乘方共用）。

    乘方外面还套着「添加自选素材」弹窗，它也有一个确定；必须按
    「点击上传」定位上传弹窗自己的确定。上传弹窗关了就算完成，
    不能继续点父弹窗的确定——乘方的标题/主页可见还要在父弹窗里填。"""
    m = re.search(r"已选择\s*(\d+)\s*/", page.inner_text("body"))
    if m:
        print(f"    [千川] 点击确定（当前已选择 {m.group(1)} 个）")
    if not _click_confirm_near(page, ("点击上传",)):
        btn = page.locator("button", has_text="确定") \
            .locator("visible=true").last
        btn.click(timeout=T)
    page.wait_for_timeout(3000)
    # 可能弹出二次确认弹窗（如「素材转码中」提示）：上传弹窗还在就再点。
    # 二次确认层比上传弹窗更靠后（DOM 最后），点最后一个可见确定；
    # 乘方父弹窗排在上传弹窗之前，不会误点到父弹窗的确定。
    for _ in range(3):
        if not _upload_dialog_open(page):
            break
        if not _click_last_visible_confirm(page):
            break
        print("    [千川] 处理二次确认弹窗")
        page.wait_for_timeout(2500)
    if _upload_dialog_open(page):
        _shot(page, "qc_upload_dialog_stuck")
        raise RuntimeError("视频弹窗未关闭（确定可能没点中）")


def _click_last_visible_confirm(page):
    """点 DOM 中最后一个可见的「确定」按钮（最上层弹窗的确定）。"""
    try:
        return bool(page.evaluate(r"""() => {
            const vis = e => { const r = e.getBoundingClientRect();
                               return r.width > 1 && r.height > 1; };
            const all = [...document.querySelectorAll('button')].filter(b =>
                vis(b) && /^确\s*定$/.test((b.textContent || '').trim()));
            if (!all.length) return false;
            all[all.length - 1].click();
            return true;
        }"""))
    except Exception:
        return False


def _chengfang_dialog_open(page):
    """乘方「添加自选素材」弹窗是否还在。
    弹窗特征是同时存在「添加标题/主页始终可见」和可见的「确定」按钮；
    弹窗关闭后即使页面仍展示同名文字，没有弹窗的确定按钮也不算开着。"""
    try:
        return bool(page.evaluate(r"""() => {
            const vis = e => { const r = e.getBoundingClientRect();
                               return r.width > 1 && r.height > 1; };
            const leaves = [...document.querySelectorAll('*')].filter(e =>
                e.childElementCount === 0 && vis(e));
            const hasMarker = leaves.some(e => {
                const t = (e.textContent || '').trim();
                return t === '添加标题' || t === '主页始终可见';
            });
            if (!hasMarker) return false;
            return [...document.querySelectorAll('button')].some(b => vis(b)
                && /^确\s*定$/.test((b.textContent || '').trim()));
        }"""))
    except Exception:
        return False


def _confirm_material_dialog(page):
    """乘方：在「添加自选素材」弹窗里填完标题/主页可见后点确定关闭。
    必须确认弹窗真的关了才继续，否则发布计划会被弹窗挡住。"""
    guide_killer.kill(page)
    for i in range(3):
        if not _click_confirm_near(page, ("添加标题", "主页始终可见")):
            break
        page.wait_for_timeout(3000)
        if not _chengfang_dialog_open(page):
            print("    [千川] 乘方自选素材弹窗已确定关闭")
            return
        print(f"    [千川] 乘方自选素材弹窗还在，再点一次确定（{i + 1}/3）…")
    if _chengfang_dialog_open(page):
        _shot(page, "qc_chengfang_dialog_stuck")
        raise RuntimeError("乘方「添加自选素材」弹窗点确定后没关闭"
                           "（标题/主页可见可能未提交），不发布")
    print("    [千川] 乘方自选素材弹窗已确定关闭")


def _verify_materials(page, expect_n, is_chengfang=False):
    """确定后核对创建页「素材」区计数（全域有「已添加 x/50」）。

    全域投放页面上有三个长得一样的计数（2026-11 改版实测截图）：
      - 推销商品区「已添加 1/30」（商品数）
      - 素材区    「已添加 4/50」（素材数 ← 要的就是这个）
      - 标题区    「已添加: 0/30」（标题条数）
    不能在整个 body 里抓第一个「已添加 N/」——抓到商品或标题的
    计数就会误判（实测把好好的 4/50 判成了失败）。
    策略：
      1) 优先取分母为 50 的计数（素材上限 50，另两个是 30）
      2) 交叉验证：数视频素材卡片（00:13 这类时长角标）

    乘方（is_chengfang=True，2026-12-22 实测）：「添加自选素材」弹窗点
    确定关闭后，主页面商品行的素材列不再显示「已添加 x/50」，而是显示
    「共 10 条自选素材 1 条标题」；此时页面唯一剩余「已添加 x/30」是
    商品数（1/30），旧逻辑会误判成只加了 1 条。乘方改用「共 N 条自选素材」
    的 N 作为素材数，找不到该文案时才回退旧逻辑。
    素材没齐就点发布 = 建出一个没有素材的计划，必须在这里拦下来。
    """
    deadline = time.time() + 120
    last, cands, cards, cf_last = -1, [], -1, -1
    cf_re = re.compile(r"共\s*(\d+)\s*条\s*自选素材")
    while time.time() < deadline:
        body = page.inner_text("body")
        cands = [(int(n), int(d))
                 for n, d in re.findall(r"已添加[:：]?\s*(\d+)\s*/\s*(\d+)",
                                        body)]
        cf_nums = [int(n) for n in cf_re.findall(body)]
        cf_last = max(cf_nums) if cf_nums else -1
        # 分母 50 的是素材计数；没有就退回全部候选里最大的
        mat = [n for n, d in cands if d == 50]
        last = max(mat) if mat else (max((n for n, _ in cands), default=-1))
        if is_chengfang and cf_last >= 0:
            if cf_last >= expect_n:
                print(f"    [千川] 乘方素材核对通过：共 {cf_last} 条自选素材"
                      f"（期望 {expect_n}）")
                return
            # 乘方主页面剩下的「已添加 1/30」是商品数，不能拿它当素材数兜底
            page.wait_for_timeout(4000)
            continue
        if cf_last >= expect_n:
            print(f"    [千川] 素材核对通过（自选素材计数）：共 {cf_last} 条"
                  f"（期望 {expect_n}）")
            return
        if last >= expect_n:
            print(f"    [千川] 素材核对通过：已添加 {last}（期望 {expect_n}）")
            return
        # 只有页面完全找不到「已添加 x/50」计数时，才用视频卡片数兜底
        # （手机预览窗也有时长角标，计数存在时以计数为准，防止假通过）
        if not any(d == 50 for _, d in cands):
            cards = page.evaluate(
                "() => [...document.querySelectorAll('*')].filter("
                "e => e.childElementCount === 0"
                " && e.getBoundingClientRect().width > 1"
                " && /^\\d{1,2}:\\d{2}$/.test(e.textContent.trim())).length")
            if cards >= expect_n:
                print(f"    [千川] 素材核对通过（页面无计数，按视频卡片数 "
                      f"{cards}，期望 {expect_n}）")
                return
        page.wait_for_timeout(4000)
    _shot(page, "qc_material_missing")
    got = (f"乘方自选素材 共 {cf_last} 条"
           if is_chengfang and cf_last >= 0
           else f"素材计数 已添加 {last}")
    raise RuntimeError(
        f"素材没有全部加入计划：{got}，期望 {expect_n}，"
        f"页面所有计数 {cands or '无'}。"
        "请对照程序目录的 qc_material_missing.png 确认素材区实际数量；"
        "确认少了就用「补建千川」重建")


# 标题区块状态：取「离添加标题按钮最近」的 x/30 计数。
# 不能用全页面搜——页面顶部「推销商品 已添加 1/30」也是 /30，
# 抓到它就会把没填上的标题判成成功（实测踩过，发布出无标题计划）。
_TITLE_STATE_JS = r"""() => {
    const vis = e => { const r = e.getBoundingClientRect();
                       return r.width > 1 && r.height > 1; };
    const area = e => { const r = e.getBoundingClientRect();
                        return r.width * r.height; };
    const hasInput = () => [...document.querySelectorAll(
        "input[placeholder*='标题'],textarea[placeholder*='标题']")].some(vis);
    // 锚点：「添加标题」按钮（取面积最小的可见元素，避免抓到整块容器）
    const anchors = [...document.querySelectorAll('*')].filter(e =>
        e.childElementCount <= 1 && vis(e)
        && /添加标题/.test((e.textContent || '').trim())
        && (e.textContent || '').trim().length <= 12);
    if (!anchors.length) return {n: -1, red: false, hasInput: hasInput()};
    const a = anchors.sort((x, y) => area(x) - area(y))[0];
    const ar = a.getBoundingClientRect();
    // 候选计数叶子：可能是「已添加： 0/30」也可能是拆开的「0/30」
    const leaves = [...document.querySelectorAll('*')].filter(e =>
        e.childElementCount === 0 && vis(e)
        && /^(已添加[:：]?\s*)?\d+\s*\/\s*30$/.test(e.textContent.trim()));
    const near = leaves.map(e => ({
            e: e,
            d: Math.abs(e.getBoundingClientRect().top - ar.top)}))
        .filter(x => x.d <= 80)      // 必须和按钮同一行，否则不是标题计数
        .sort((x, y) => x.d - y.d);
    if (!near.length) return {n: -1, red: false, hasInput: hasInput()};
    const el = near[0].e;
    const mm = el.textContent.match(/(\d+)\s*\/\s*30/);
    const n = mm ? +mm[1] : -1;
    let root = el;
    for (let i = 0; i < 4 && root.parentElement; i++) root = root.parentElement;
    const t = root.textContent || '';
    return {n: n,
            red: /至少需要包含一个标题|必须填写标题|标题类型未勾选/.test(t),
            hasInput: hasInput()};
}"""

# 「抖音主页可见性」选中态读取。页面改版过三回：
#   老版：一行 radio，文案「主页始终可见」→ 向上找 input[type=radio/checkbox]
#   新版A：读值展示成「已选中 主页可见」徽标 + 值标签（没有 radio 了）
#   新版B：两个并排按钮「仅个人主页可见」「主页始终可见」，选中的变蓝
# 主判定用「同排选项互相比样式」：单选组里选中的那个按钮样式必然和其它
# 选项不同——不管它用什么颜色、类名、渐变都成立。实测踩坑：
# 2026-11-08 页面明明已选中（蓝按钮），但选中类名不含 checked/selected、
# 背景可能是渐变取不到纯色，三条老路径全部 unknown，白白拒绝发布。
_VIS_JS = r"""() => {
    const vis = e => { const r = e.getBoundingClientRect();
                       return r.width > 1 && r.height > 1; };
    const txt = e => (e.textContent || '').trim();
    const RX = /主页(始终)?可见/;          // 不匹配「主页不可见」
    const cx = e => { const r = e.getBoundingClientRect();
                      return [r.x + r.width / 2, r.y + r.height / 2]; };
    const dist = (a, b) => { const p = cx(a), q = cx(b);
        return Math.hypot(p[0] - q[0], p[1] - q[1]); };
    // 选项样式信息：向上找 4 层第一个非透明/非白背景；文字颜色。
    // 选中项的三种常见样子：实心彩底 / 白字 / 彩色文字（描边幽灵按钮）
    const info = e => {
        let el = e, bg = null;
        for (let i = 0; i < 4 && el; i++) {
            const m = (getComputedStyle(el).backgroundColor || '')
                .match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?/);
            if (m) {
                const a = m[4] === undefined ? 1 : +m[4];
                if (a > 0.05 && !(+m[1] > 245 && +m[2] > 245 && +m[3] > 245)) {
                    bg = [+m[1], +m[2], +m[3]]; break;
                }
            }
            el = el.parentElement;
        }
        const f = (getComputedStyle(e).color || '')
            .match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/);
        const white = !!f && +f[1] > 220 && +f[2] > 220 && +f[3] > 220;
        const accent = !!f && (Math.max(+f[1], +f[2], +f[3])
                             - Math.min(+f[1], +f[2], +f[3]) > 40);
        const colored = !!bg && (Math.max(...bg) - Math.min(...bg) > 15);
        return {sel: colored || white || accent,
                key: (bg ? bg.join(',') : '')
                     + '|' + (f ? f.slice(1).join(',') : '')};
    };
    const SIB = e => /可见/.test(txt(e)) && txt(e).length <= 12
        && !/可见性/.test(txt(e));
    const OPTS_RX = /主页(始终)?可见/;
    const opts = [...document.querySelectorAll('*')].filter(e =>
        e.childElementCount === 0 && vis(e) && OPTS_RX.test(txt(e)));
    // 目标必须是「主页始终可见/主页可见」整词；「仅个人主页可见」里也含
    // 「主页可见」三个字，不能拿它当目标
    const target = opts.filter(e => /^主页(始终)?可见$/.test(txt(e)))[0];
    // ---- 路0：ovui 单选组（2026-11-08 实测 DOM）：选中态直接写在类名里
    // 「ovui-radio-item--checked」，未选中是 --disabled 或无标记
    if (target) {
        let el = target;
        for (let i = 0; i < 4 && el; i++) {
            const c = (el.className || '').toString();
            if (/unchecked/.test(c)) break;
            if (/checked/.test(c)) {
                return {state: 'checked', value: txt(target),
                        via: 'ovui-class'};
            }
            el = el.parentElement;
        }
        // ---- 路1：同组选项互比对样式（类名没有标记时的通用兜底）。
        // 找「最近的、装着 ≥2 个可见性选项」的祖先作为同组；
        // 另一选项的文字不固定（仅个人主页可见/仅单次展示可见/…），
        // 所以不能白名单，只能按文字特征圈选项
        el = target;
        for (let i = 0; i < 8 && el; i++) {
            el = el.parentElement;
            if (!el) break;
            const sibs = [...el.querySelectorAll('*')].filter(e =>
                e.childElementCount === 0 && vis(e) && SIB(e));
            if (sibs.length < 2) continue;
            const others = sibs.filter(e => e !== target);
            if (!others.length) continue;
            const ti = info(target);
            const sel = [ti].concat(others.map(info))
                .filter(x => x.sel);
            if (sel.length === 1) {
                return {state: sel[0] === ti ? 'checked' : 'unchecked',
                        value: txt(target), via: 'twin-style'};
            }
            break;      // 样式也分不出来：交给后面的路径
        }
        // ---- 路2：老版单选框 / 类名关键字
        el = target;
        for (let i = 0; i < 6 && el; i++) {
            el = el.parentElement;
            if (!el) break;
            const cb = el.querySelector(
                'input[type=radio],input[type=checkbox]');
            if (cb) {
                const aria = cb.getAttribute('aria-checked');
                const ok = aria !== null ? aria === 'true'
                    : (cb.checked || /checked|active|selected|primary/
                       .test(cb.className || ''));
                return {state: ok ? 'checked' : 'unchecked',
                        value: txt(target), via: 'radio'};
            }
        }
    }
    // ---- 路1：新版A「已选中 + 值标签」徽标；值取离徽标最近的可见字样
    const badges = [...document.querySelectorAll('*')].filter(e =>
        e.childElementCount === 0 && vis(e) && txt(e) === '已选中');
    for (const b of badges) {
        let el = b;
        for (let i = 0; i < 8 && el; i++) {
            el = el.parentElement;
            if (!el) break;
            const row = txt(el);
            if (!/主页/.test(row) || row.length > 120) continue;
            // 值标签候选：排除区块标题「xx可见性」（值里不会有「性」字）；
            // 放宽到「可见」才能抓到「仅自己可见」这类非目标值 → 判 unchecked
            const cands = [...el.querySelectorAll('*')].filter(e =>
                e.childElementCount === 0 && vis(e) && /可见/.test(txt(e))
                && txt(e).length <= 12 && !/可见性/.test(txt(e)));
            if (cands.length) {
                cands.sort((x, y) => dist(x, b) - dist(y, b));
                const v = txt(cands[0]);
                return {state: /^主页(始终)?可见$/.test(v) ? 'checked'
                              : 'unchecked',
                        value: v, via: 'badge'};
            }
        }
    }
    // ---- 路2：蓝色选中 chip（新版把选中值染成主题蓝）
    const chips = [...document.querySelectorAll('*')].filter(e =>
        e.childElementCount === 0 && vis(e) && /可见/.test(txt(e))
        && txt(e).length <= 12 && !/可见性/.test(txt(e)));
    for (const c of chips) {
        const m = (getComputedStyle(c).backgroundColor || '')
            .match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/);
        if (m && +m[3] - +m[1] > 40 && +m[3] > 120) {
            const v = txt(c);
            return {state: /^主页(始终)?可见$/.test(v) ? 'checked'
                          : 'unchecked', value: v, via: 'blue-chip'};
        }
    }
    return {state: (opts.length || chips.length) ? 'unknown' : 'no-text',
            value: '', via: '',
            seen: [...new Set([...opts, ...chips].map(txt))].slice(0, 6)};
}"""

# 点行内 radio（老版页面用）
_VIS_CLICK_JS = r"""() => {
    const vis = e => { const r = e.getBoundingClientRect();
                       return r.width > 1 && r.height > 1; };
    const leaves = [...document.querySelectorAll('*')].filter(e =>
        e.childElementCount === 0 && vis(e)
        && e.textContent.trim() === '主页始终可见');
    if (!leaves.length) return 'no-text';
    const leaf = leaves[0];
    let el = leaf;
    for (let i = 0; i < 6 && el; i++) {
        el = el.parentElement;
        if (!el) break;
        const cb = el.querySelector('input[type=radio],input[type=checkbox]');
        if (cb) { (el.querySelector('label') || cb).click();
                  return 'clicked-row'; }
    }
    leaf.click();
    return 'clicked-text';
}"""

# 新版 chip：点「已选中」徽标旁边的值标签展开选项
_VIS_CHIP_CLICK_JS = r"""() => {
    const vis = e => { const r = e.getBoundingClientRect();
                       return r.width > 1 && r.height > 1; };
    const txt = e => (e.textContent || '').trim();
    const badges = [...document.querySelectorAll('*')].filter(e =>
        e.childElementCount === 0 && vis(e) && txt(e) === '已选中');
    for (const b of badges) {
        let el = b;
        for (let i = 0; i < 8 && el; i++) {
            el = el.parentElement;
            if (!el) break;
            const row = txt(el);
            if (!/主页/.test(row) || row.length > 120) continue;
            // 优先点值标签（主页可见/仅自己可见…），排除标题「xx可见性」
            const cands = [...el.querySelectorAll('*')].filter(e =>
                e.childElementCount === 0 && vis(e)
                && txt(e) && txt(e) !== '已选中' && !/可见性/.test(txt(e)));
            const val = cands.filter(e => /可见|主页/.test(txt(e)));
            const pick = (val.length ? val : cands);
            if (pick.length) {
                pick[pick.length - 1].click();
                return 'clicked-chip';
            }
        }
    }
    return 'no-chip';
}"""


def _title_state(page):
    try:
        st = page.evaluate(_TITLE_STATE_JS) or {}
    except Exception:
        return {"n": -1, "red": False, "hasInput": False}
    return {"n": st.get("n", -1), "red": bool(st.get("red")),
            "hasInput": bool(st.get("hasInput"))}


def _set_title(page, title):
    """点「添加标题」→ 填标题 → 提交 → 验证标题条目真的加上了。

    2026-11 改版后：0/30 是「标题条数」上限，单条标题限 55 字。
    验证必须只看标题区块自己的计数——全页面搜 /30 会撞上顶部的
    「推销商品 已添加 1/30」，导致标题没填上也被判成功（实测踩过：
    日志报「主页始终可见：已选中」后直接发布，计划里没有标题）。
    """
    title = (title or "").strip()[:55]
    st = _title_state(page)
    if st["n"] >= 1:
        print(f"    [千川] 标题已在（已添加 {st['n']}/30），跳过")
        return
    inp = page.locator(
        "input[placeholder*='标题'], textarea[placeholder*='标题']") \
        .locator("visible=true").first
    # 输入框没展开就先点「添加标题」
    if not st["hasInput"]:
        for attempt in range(3):
            try:
                page.get_by_text("添加标题", exact=True) \
                    .locator("visible=true").first.click(timeout=6000)
            except Exception:
                page.get_by_text("添加标题").first.click(timeout=T)
            page.wait_for_timeout(1200)
            if _title_state(page)["hasInput"]:
                break
            if attempt == 2:
                _shot(page, "qc_title_no_input")
                raise RuntimeError("点「添加标题」后输入框没出现，无法填标题")
            print("    [千川] 标题输入框没出现，重试点「添加标题」…")
    inp.wait_for(state="visible", timeout=15000)
    inp.click(timeout=T)
    inp.fill("")            # 清掉残留
    inp.press_sequentially(title, delay=25, timeout=30000)
    page.wait_for_timeout(600)
    v = inp.input_value()
    if v.replace(" ", "") != title.replace(" ", ""):
        raise RuntimeError(f"标题回显不一致: {v}（期望 {title}）")
    # 提交：输入框里只是草稿，要按回车（或点确定）才真正加进标题列表
    for how in ("enter", "blur", "button"):
        if how == "enter":
            inp.press("Enter")
        elif how == "blur":
            page.keyboard.press("Tab")
        else:
            # 只点离标题输入框最近的提交按钮；乘方弹窗底部还有个主「确定」，
            # 距离很远，绝不能误点它把整个弹窗关了（主页可见还没选）
            page.evaluate(r"""() => {
                const vis = e => { const r = e.getBoundingClientRect();
                                   return r.width > 1 && r.height > 1; };
                const inp = [...document.querySelectorAll(
                    "input[placeholder*='标题'],textarea[placeholder*='标题']")]
                    .filter(vis)[0];
                if (!inp) return;
                const r = inp.getBoundingClientRect();
                const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
                const b = [...document.querySelectorAll('button')].filter(e =>
                    vis(e) && /^(确定|添加|保存|完成)$/
                        .test((e.textContent || '').trim()));
                if (!b.length) return;
                b.sort((x, y) => {
                    const a = x.getBoundingClientRect(), c = y.getBoundingClientRect();
                    const da = Math.abs(a.left + a.width / 2 - cx)
                             + Math.abs(a.top + a.height / 2 - cy);
                    const dc = Math.abs(c.left + c.width / 2 - cx)
                             + Math.abs(c.top + c.height / 2 - cy);
                    return da - dc;
                });
                const bb = b[0].getBoundingClientRect();
                const dist = Math.abs(bb.left + bb.width / 2 - cx)
                           + Math.abs(bb.top + bb.height / 2 - cy);
                if (dist > 500) return;
                b[0].click();
            }""")
        page.wait_for_timeout(1200)
        st = _title_state(page)
        if st["n"] >= 1:
            break
    if st["n"] < 1:
        _shot(page, "qc_title_not_committed")
        raise RuntimeError("标题填了但没加进列表（标题区块 已添加 0/30），"
                           "不发布")
    print(f"    [千川] 标题已添加（已添加 {st['n']}/30）")
    # 仍提示「标题类型未勾选」时点选「自定义创意」类型卡片
    if st["red"]:
        page.evaluate(r"""() => {
            const vis = e => e.getBoundingClientRect().width > 0;
            const card = [...document.querySelectorAll('div,span,li,label')]
                .filter(e => vis(e) && /自定义创意/.test(e.textContent)
                    && e.textContent.length < 30);
            (card[card.length - 1] || null)?.click();
        }""")
        page.wait_for_timeout(800)


def _vis_read(page):
    """读主页可见性状态，任何异常都折算成可打印的 dict"""
    try:
        st = page.evaluate(_VIS_JS) or {}
    except Exception:
        return {"state": "error", "value": "", "via": "", "seen": []}
    return {"state": str(st.get("state", "unknown")),
            "value": str(st.get("value", "")),
            "via": str(st.get("via", "")),
            "seen": list(st.get("seen") or [])}


def _visibility(page):
    """勾选「主页可见性（主页始终可见）」，必须确认真的选中。"""
    st = _vis_read(page)
    if st["state"] == "checked":
        print(f"    [千川] 主页可见性：已选中 {st['value']}"
              f"（本来就是选中态，via={st['via']}）")
        return
    for attempt in range(5):
        if attempt == 0:
            try:
                page.get_by_text("主页始终可见", exact=True) \
                    .locator("visible=true").first.click(timeout=T)
            except Exception:
                pass
        elif attempt == 1:
            page.evaluate(_VIS_CLICK_JS)
        elif attempt == 2:
            # 新版 chip：点值标签展开选项，再点「主页可见」
            page.evaluate(_VIS_CHIP_CLICK_JS)
            page.wait_for_timeout(1000)
            for name in ("主页可见", "主页始终可见"):
                try:
                    page.get_by_text(name, exact=True) \
                        .locator("visible=true").first.click(timeout=4000)
                    break
                except Exception:
                    continue
        else:
            # 最后兜底：把「已选中」徽标附近所有能点的叶子点一遍
            page.evaluate(_VIS_CHIP_CLICK_JS)
        page.wait_for_timeout(1200)
        st = _vis_read(page)
        if st["state"] == "checked":
            print(f"    [千川] 主页可见性：已选中 {st['value']}（via={st['via']}）")
            return
        print(f"    [千川] 主页可见性还是不选中"
              f"（{st['state']} 值={st['value'] or '空'}），换方式重试…")
    _shot(page, "qc_visibility_fail")
    raise RuntimeError(f"「主页可见性」未能选中（{st['state']} "
                       f"值={st['value'] or '空'} 页面可见字样={st['seen']}），"
                       "不发布")


def _preflight(page):
    """发布前最后一道闸：标题必须在、主页可见性必须选中。
    这两步以前是“假成功”（标题计数撞上商品 1/30、可见性 unknown 当通过），
    结果发布出没有标题/没设主页可见的计划。
    读数会隔 2.5 秒复核一次：页面偶发显示层重挂时计数会瞬时归零，
    立刻判死会冤枉好的表单。"""
    n = _title_state(page)["n"]
    if n < 1:
        page.wait_for_timeout(2500)
        n = _title_state(page)["n"]
    if n < 1:
        _shot(page, "qc_preflight_fail")
        raise RuntimeError("发布前检查未通过：标题未加入列表"
                           "（标题区块 已添加 0/30），不发布")
    vis = _vis_read(page)
    if vis["state"] != "checked":
        page.wait_for_timeout(2500)
        vis = _vis_read(page)
    if vis["state"] != "checked":
        _shot(page, "qc_preflight_fail")
        raise RuntimeError(
            f"发布前检查未通过：主页可见性未选中"
            f"（{vis['state']} 值={vis['value'] or '空'}），不发布")
    print("    [千川] 发布前检查通过：标题已添加、主页可见性已选中"
          f"（{vis['value']}）")


def _confirm_publish_popup(page):
    """点「发布计划」后可能弹「为保证全域投放的唯一性，温馨提示您」
    确认框（勾选框「不再提示」+ 取消/确认发布）。不处理它发布判定会
    30s 超时报失败（计划其实没建成）。处理：勾「不再提示」（该号以后
    不再弹）→ 点「确认发布」。弹窗没出现时快速跳过，无副作用。"""
    try:
        loc = page.get_by_text("确认发布", exact=True) \
            .locator("visible=true").first
        if not loc.count():
            return False
        # 勾「不再提示」（找不到勾选框也不阻塞——直接确认一样能过，
        # 下次发布再弹再勾）
        page.evaluate(r"""() => {
            const vis = e => e.getBoundingClientRect().width > 0;
            for (const b of document.querySelectorAll(
                    'input.ovui-checkbox__input, input[type=checkbox]')) {
                if (!vis(b)) continue;
                let row = b.closest('label') || b.parentElement;
                for (let i = 0; i < 3 && row; i++) {
                    if ((row.textContent || '').includes('不再提示')) {
                        if (!b.checked) b.click();
                        return;
                    }
                    row = row.parentElement;
                }
            }
        }""")
        page.wait_for_timeout(300)
        loc.click(timeout=8000)
        page.wait_for_timeout(1200)
        print("    [千川] 唯一性温馨提示：已勾「不再提示」并确认发布")
        return True
    except Exception:
        return False


# 「开启免直投，智能充值更省心…验证码将发送至百应管理员」勾选框：
# 用户规则——所有号发布千川计划一律不勾（避免免直投/扣款授权）。
_MZT_JS = r"""() => {
  const norm = s => (s || '').replace(/\s+/g, '');
  const vis = e => {
    if (!e) return false;
    const s = getComputedStyle(e);
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const ANCHORS = ['开启免直投', '智能充值更省心', '免直投服务协议'];
  const nodes = [...document.querySelectorAll('label,span,div,p')]
    .filter(e => vis(e) && e.textContent && norm(e.textContent).length <= 300
      && ANCHORS.some(k => norm(e.textContent).includes(k)));
  if (!nodes.length) return 'absent';
  nodes.sort((a, b) => (a.textContent || '').length - (b.textContent || '').length);
  const read = cb => (cb ? (cb.checked ? 'checked' : 'unchecked') : '');
  for (const txt of nodes) {
    let node = txt;
    for (let i = 0; i < 8 && node; i++) {
      node = node.parentElement;
      if (!node) break;
      if (norm(node.textContent).length > 400) break;
      const cb = node.querySelector('input[type=checkbox]');
      if (cb) return read(cb);
      const role = node.querySelector('[role=checkbox],[aria-checked]');
      if (role) return role.getAttribute('aria-checked') === 'true'
        ? 'checked' : 'unchecked';
      const styled = node.querySelector('[class*=checkbox]');
      if (styled) return /checked|is-check|selected/.test(styled.className || '')
        ? 'checked' : 'unchecked';
    }
  }
  return 'unknown';
}"""

_MZT_UNCHECK_JS = r"""() => {
  const norm = s => (s || '').replace(/\s+/g, '');
  const vis = e => {
    if (!e) return false;
    const s = getComputedStyle(e);
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const ANCHORS = ['开启免直投', '智能充值更省心', '免直投服务协议'];
  const nodes = [...document.querySelectorAll('label,span,div,p')]
    .filter(e => vis(e) && e.textContent && norm(e.textContent).length <= 300
      && ANCHORS.some(k => norm(e.textContent).includes(k)));
  if (!nodes.length) return 'absent';
  nodes.sort((a, b) => (a.textContent || '').length - (b.textContent || '').length);
  for (const txt of nodes) {
    let node = txt;
    for (let i = 0; i < 8 && node; i++) {
      node = node.parentElement;
      if (!node) break;
      if (norm(node.textContent).length > 400) break;
      const cb = node.querySelector('input[type=checkbox]');
      if (cb) {
        if (!cb.checked) return 'already';
        cb.click();
        return 'clicked';
      }
      const role = node.querySelector('[role=checkbox],[aria-checked]');
      if (role) {
        if (role.getAttribute('aria-checked') !== 'true') return 'already';
        role.click();
        return 'clicked';
      }
      const styled = node.querySelector('[class*=checkbox]');
      if (styled) {
        if (!/checked|is-check|selected/.test(styled.className || ''))
          return 'already';
        styled.click();
        return 'clicked';
      }
    }
  }
  return 'unknown';
}"""


def _uncheck_mianzhitou(page):
    """发布计划前确保「开启免直投」不勾选（若被勾选则取消，仍勾着就拦住不发布）。"""
    try:
        st = page.evaluate(_MZT_UNCHECK_JS)
    except Exception as e:
        print(f"    [千川] 免直投勾选框检查失败（不阻塞发布）: {str(e)[:80]}")
        return False
    if st == "absent":
        return False
    if st == "already":
        print("    [千川] 「开启免直投」未勾选（保持不勾）")
        return True
    if st == "unknown":
        print("    [千川] 提示：页面有「开启免直投」文案但没定位到勾选框，"
              "照常发布前请人工留意是否未勾选")
        return False
    if st == "clicked":
        page.wait_for_timeout(350)
        state = ""
        try:
            state = page.evaluate(_MZT_JS)
        except Exception:
            pass
        if state == "checked":
            # 再点一次兜底（自绘控件首击可能只触发 hover/动画）
            try:
                page.evaluate(_MZT_UNCHECK_JS)
                page.wait_for_timeout(350)
                state = page.evaluate(_MZT_JS)
            except Exception:
                pass
        if state == "checked":
            raise RuntimeError("发布前检查未通过：「开启免直投」仍为勾选状态，"
                               "不发布（请检查千川页面勾选框）")
        print("    [千川] 已取消勾选「开启免直投」（用户规则：所有号一律不勾）")
        return True
    return False


def _publish_plan(page, title="", title_recheck=True):
    """点发布，30 秒内判定结果——被校验拦下立刻报错，绝不无限卡等。

    页面校验错误形如「至少需要包含一个标题」「必须填写标题」
    「标题类型未勾选」；发布成功时「发布计划」按钮会消失（页面跳转）。
    title_recheck=False：乘方标题/主页可见在「添加自选素材」弹窗内已经
    preflight 校验过，弹窗关闭后页面不再展示标题计数，跳过这次读数警告。"""
    # 发布前再读一次标题（preflight 刚通过，正常必然 >=1）。
    # 2026-11-08 两次实测：显示层偶发重挂，素材/标题/可见性读数瞬间归零
    # （商品和计划名还在，页面没刷新）。用户人工验证过：这时候直接点
    # 「发布计划」照样能正常建计划——重置只是显示层，数据还在；就算真空了，
    # 页面自身校验（至少需要包含一个标题等）也会拦下，下面的 30 秒
    # 监控能读到并报错。所以这里不再中止，照点，交给页面校验兜底。
    if title_recheck and title and _title_state(page)["n"] < 1:
        page.wait_for_timeout(2000)
        if _title_state(page)["n"] < 1:
            _shot(page, "qc_publish_form_reset")
            print("    [千川] 警告：点发布前标题读数归零（疑似显示层重挂）"
                  "——按实测经验直接点发布，由页面校验兜底")
    # 发布是不可逆动作，点之前把引导兜干净（新手引导常在「发布计划」
    # 旁边弹一个「点这里提交」的气泡，正好盖住按钮）
    guide_killer.watch(page, seconds=3)
    # 用户规则：所有号发布千川计划都不勾「开启免直投」（智能充值/扣款授权）
    _uncheck_mianzhitou(page)
    page.get_by_text("发布计划", exact=True).first.click(timeout=T)
    deadline = time.time() + 30
    while time.time() < deadline:
        page.wait_for_timeout(2500)
        # 温馨提示确认框（勾不再提示+确认发布）没处理会卡满 30s 误报失败
        _confirm_publish_popup(page)
        t = page.inner_text("body")
        bad = re.findall(
            r"[^，。\n]*(?:至少需要|必须填写|标题类型未|未勾选|请输入)[^，。\n]*",
            t)
        if bad:
            _shot(page, "qc_publish_rejected")
            uniq = list(dict.fromkeys(x.strip() for x in bad))[:3]
            raise RuntimeError("发布被页面校验拦下：" + "；".join(uniq)
                               + "。这条计划没建成，请用「补建千川」重试")
        if "发布计划" not in t:
            return   # 按钮消失 = 已提交跳转
    _shot(page, "qc_publish_stuck")
    raise RuntimeError("点「发布计划」后 30 秒页面无反应"
                       "（可能被校验提示挡住），已截图")


# ================================================================ 暂停计划
_CREATE_SUCCESS_JS = r"""() => {
    const vis = e => { const r = e.getBoundingClientRect();
        return r.width > 80 && r.height > 40; };
    let best = null, bestLen = 1e9;
    for (const e of document.querySelectorAll('div,section')) {
        if (!vis(e)) continue;
        const t = e.innerText || '';
        if (!t.includes('计划创建成功')) continue;
        if (t.length < bestLen) { best = e; bestLen = t.length; }
    }
    return best ? (best.innerText || '').slice(0, 80) : '';
}"""

_CLOSE_ONE_JS = r"""() => {
    const vis = e => { const r = e.getBoundingClientRect();
        return r.width > 80 && r.height > 40; };
    let best = null, bestLen = 1e9;
    for (const e of document.querySelectorAll('div,section')) {
        if (!vis(e)) continue;
        const t = e.innerText || '';
        if (!t.includes('计划创建成功')) continue;
        if (t.length < bestLen) { best = e; bestLen = t.length; }
    }
    if (!best) return 'none';
    // 1) 优先点右上角 ×
    for (let n = best; n && n.tagName !== 'BODY'; n = n.parentElement) {
        const c = [...n.querySelectorAll(
            '[class*="close" i], [aria-label*="close" i]')]
            .find(x => x.getBoundingClientRect().width > 0);
        if (c) { c.click(); return 'closed'; }
    }
    // 2) 点不到 × 就把弹窗和它身上所有 fixed/absolute 高 z-index 祖先
    //    （弹窗容器 + 全屏遮罩通常就是这几层）一起 CSS 隐藏。
    //    此时已离开创建页，列表上没有表单，隐藏无副作用。
    best.style.setProperty('display', 'none', 'important');
    for (let n = best.parentElement; n && n.tagName !== 'BODY';
         n = n.parentElement) {
        const s = getComputedStyle(n);
        if ((s.position === 'fixed' || s.position === 'absolute')
            && (parseInt(s.zIndex) || 0) >= 50)
            n.style.setProperty('display', 'none', 'important');
    }
    const vw = innerWidth, vh = innerHeight;
    for (const o of document.querySelectorAll('div,section')) {
        const s = getComputedStyle(o);
        if (s.display === 'none' || s.visibility === 'hidden') continue;
        if (s.position !== 'fixed' && s.position !== 'absolute') continue;
        if ((parseInt(s.zIndex) || 0) < 50) continue;
        const r = o.getBoundingClientRect();
        if (r.width >= vw * 0.9 && r.height >= vh * 0.5)
            o.style.setProperty('display', 'none', 'important');
    }
    return 'hidden';
}"""


def _create_success_present(page):
    """「计划创建成功」弹窗当前是否还在页面上。"""
    try:
        return bool(page.evaluate(_CREATE_SUCCESS_JS))
    except Exception:
        return False


def _close_create_success(page):
    """关掉「恭喜你，计划创建成功！」弹窗，关完必须验证，最多 3 轮。

    它会盖在计划列表上把批量暂停挡住（2026-11-09 实测：弹窗在时暂停没生效，
    程序却报了成功）。2026-11-10 再实测：CSS 隐藏后 React 一次重渲染弹窗
    又回来了，所以关一轮歇一下再检测，还在就再关，3 轮后仍在就整页刷新
    ——弹窗是建计划后的一次性弹层，刷新必消失。
    只点 × 或隐藏，**绝不点「放弃计划/立即充值」**——放弃计划会把刚建好
    的计划删掉。
    """
    try:
        for _ in range(3):
            if not page.evaluate(_CREATE_SUCCESS_JS):
                return True          # 弹窗不在（或已关掉）
            page.evaluate(_CLOSE_ONE_JS)
            page.wait_for_timeout(800)
        if page.evaluate(_CREATE_SUCCESS_JS):
            # 3 轮都没关掉：整页刷新兜底（调用方需自行回到列表页）
            print("    [千川] 创建成功弹窗关不掉，刷新页面兜底")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_timeout(6000)
            return not page.evaluate(_CREATE_SUCCESS_JS)
        return True
    except Exception:
        return False


def _reload_plan_list(page, plan_type=accounts_mgr.QC_PLAN_QUANYU):
    """强刷计划列表页：弹窗、遮罩、陈旧 DOM 全部清零。
    误报的根治手段：最终确认只在全新加载的列表页上做。"""
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(6000)
    if plan_type == accounts_mgr.QC_PLAN_QUANYU:
        _ensure_qc_list(page)
    dismiss_popup(page)
    _close_create_success(page)
    if plan_type == accounts_mgr.QC_PLAN_QUANYU:
        for _ in range(2):        # 刷新后会回默认标签，重新确认「放量投放」
            if _ensure_fangliang_tab(page):
                break
            page.wait_for_timeout(1500)


def _clear_blockers(page):
    """暂停/导航前的通用清障：Esc → 关各类弹窗 → 关「计划创建成功」
    → 新手引导（点跳过 + 遮罩穿透）→ 仍挡路的高 z-index 全屏浮层 CSS 隐藏
    （一个危险按钮都不点，绝不碰「放弃计划/立即充值」）。
    弹窗可能叠层+React 回弹，做完再验一遍。"""
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(500)
    except Exception:
        pass
    dismiss_popup(page)
    _close_create_success(page)
    # 新手引导：这里已经是「卡住了」的场景，开激进模式——连没有引导
    # 特征类名的全屏透明遮罩也一起穿透，否则换电脑后第一次跑必卡。
    guide_killer.kill(page, aggressive=True)
    # 还在的全屏遮罩/浮层：直接 CSS 隐藏（关不掉的兜底）
    try:
        page.evaluate(r"""() => {
            const vw = innerWidth, vh = innerHeight;
            for (const e of document.querySelectorAll('div,section')) {
                const r = e.getBoundingClientRect();
                if (r.width < vw * 0.9 || r.height < vh * 0.55) continue;
                const s = getComputedStyle(e);
                if (s.position !== 'fixed' && s.position !== 'absolute')
                    continue;
                if (s.display === 'none' || s.visibility === 'hidden') continue;
                const z = parseInt(s.zIndex) || 0;
                if (z < 50) continue;
                e.style.visibility = 'hidden';
            }
        }""")
    except Exception:
        pass
    _close_create_success(page)


def _ensure_fangliang_tab(page):
    """确认列表页已切到「放量投放」标签（暂停/复查前必查）。

    2026-11-13 实测：进「推商品」后默认可能停在「控成本投放」标签——
    计划都挂在「放量投放」标签下，控成本下是空列表，暂停就误报
    「列表没有计划」。
    标签特征：同一小容器里同时有「放量投放」（常带「起量快」小尾巴）
    和「控成本投放」。点击范围锁定在这个容器里，绝不碰列表列里
    同名的「放量投放」文字。已选中时不重复点，无副作用。
    返回 True = 确认选中（本来就在或点过去了）；False = 没找到标签条。"""
    try:
        st = page.evaluate(r"""() => {
          const vis = e => e.getBoundingClientRect().width > 0;
          // 借「控成本投放」叶子定位标签条容器
          const ctrl = [...document.querySelectorAll('div,span')]
            .filter(e => vis(e) && (e.textContent || '').trim()
                        === '控成本投放').pop();
          if (!ctrl) return 'no-tab';
          let bar = ctrl;
          for (let i = 0; i < 5 && bar; i++) {
            bar = bar.parentElement;
            if (bar && (bar.textContent || '').includes('放量投放')
                && bar.textContent.length < 60) break;
          }
          if (!bar) return 'no-tab';
          const leaf = [...bar.querySelectorAll('div,span')]
            .filter(e => vis(e)
                && (e.textContent || '').trim().startsWith('放量投放')
                && e.textContent.length < 15)
            .sort((a, b) => a.textContent.length - b.textContent.length)[0];
          if (!leaf) return 'no-tab';
          const isAct = e => {
            for (let k = 0; k < 4 && e; k++, e = e.parentElement)
              if (/active|selected|checked|current/i.test(e.className || ''))
                return true;
            return false;
          };
          if (isAct(leaf)) return 'active';
          leaf.click();
          return 'clicked';
        }""")
        if st == "clicked":
            page.wait_for_timeout(2500)
            print("    [千川] 列表停在「控成本投放」→ 已切回「放量投放」")
            return True
        if st == "active":
            return True
        return False
    except Exception:
        return False


def _goto_plan_list(page, plan_type=accounts_mgr.QC_PLAN_QUANYU):
    """导航到对应千川计划列表并切「放量投放」标签（pause 用）。

    2026-11-11 实测：导航途中弹窗随时可能冒出来（创建成功弹窗 React
    回弹、授权/充值引导），任何一步被挡就超时报错。所以整段导航包在
    重试里：失败 → 通用清障（关弹窗+隐藏遮罩）→ 重来，共 2 轮。"""
    last_err = None
    for attempt in (1, 2):
        try:
            _goto(page, HOME_URL)
            if not _wait_home_ready(page):
                _goto(page, HOME_URL, wait_sec=12000)
                if not _wait_home_ready(page):
                    raise RuntimeError("千川工作台没加载出来，无法暂停计划")
            dismiss_popup(page)   # 授权失效等弹窗会挡住列表的勾选和暂停按钮
            _close_create_success(page)   # 刚建完计划的「创建成功」弹窗会盖住列表
            if plan_type == accounts_mgr.QC_PLAN_CHENGFANG:
                if not page.evaluate(r"""() => {
                    const vis = e => { const r = e.getBoundingClientRect();
                                       return r.width > 1 && r.height > 1; };
                    const el = [...document.querySelectorAll('a,button,div,span')]
                        .filter(e => vis(e) && (e.textContent || '').trim().startsWith('乘方')
                            && (e.textContent || '').trim().length < 20)
                        .sort((a, b) => a.getBoundingClientRect().width
                            * a.getBoundingClientRect().height
                            - b.getBoundingClientRect().width
                            * b.getBoundingClientRect().height)[0];
                    if (!el) return false;
                    el.click(); return true;
                }"""):
                    raise RuntimeError("千川首页找不到顶部「乘方」入口")
                page.get_by_text("商品乘方", exact=True).first.wait_for(timeout=30000)
                page.get_by_text("商品乘方", exact=True).first.click(timeout=30000)
                page.wait_for_timeout(2500)
                _close_create_success(page)
                return
            page.get_by_text("竞价投放", exact=True).first.click(timeout=45000)
            page.get_by_text("全域投放", exact=True).first.wait_for(timeout=30000)
            page.get_by_text("全域投放", exact=True).first.click(timeout=30000)
            _ensure_qc_list(page)   # 默认可能落在「推直播间」，商品计划不在列表里
            # 确认切到「放量投放」标签（2026-11-13 实测：默认可能停在
            # 「控成本投放」，那里计划列表是空的，暂停会误报没有计划）。
            # 带选中态校验 + 重试；标签条一直没渲染才走旧的裸点击兜底。
            tab_ok = False
            for _ in range(3):
                page.wait_for_timeout(1500)
                if _ensure_fangliang_tab(page):
                    tab_ok = True
                    break
            if not tab_ok:
                try:
                    page.get_by_text("放量投放", exact=True).first \
                        .click(timeout=15000)
                    page.wait_for_timeout(2000)
                except Exception:
                    pass
            _close_create_success(page)   # SPA 跳转后弹窗可能又冒出来
            if _create_success_present(page):
                # 弹窗反复回弹：整页刷新兜底，别带着弹窗去点暂停（会误报成功）
                print("    [千川] 创建成功弹窗仍在，刷新列表页")
                _reload_plan_list(page, plan_type)
            return
        except Exception as e:
            last_err = e
            if attempt == 2:
                break
            print(f"    [千川] 进计划列表被挡（{str(e)[:90]}）→ 清障后重试")
            try:
                _clear_blockers(page)
                page.wait_for_timeout(2000)
            except Exception:
                pass
    raise RuntimeError(f"进计划列表失败（清障重试后仍不行）：{str(last_err)[:160]}")


_RUNNING_JS = """() => {
    const vis = b => b.getBoundingClientRect().width > 0;
    const boxes = [...document.querySelectorAll(
        'input.ovui-checkbox__input')].filter(vis);
    let n = 0;
    for (const b of boxes) {
        let row = b.closest('tr') || b.closest('[class*="row"]');
        for (let i = 0; i < 3 && !row && b.parentElement; i++)
            row = b.parentElement.parentElement;
        if (!row) continue;
        const txt = row.innerText || '';
        if ((txt.includes('投放中') || txt.includes('启用中')
            || txt.includes('有效中')) && !txt.includes('已暂停')) n++;
    }
    return n;
}"""


def _count_running(page):
    """列表里还处于「投放中/启用中/有效中」的计划行数。"""
    return page.evaluate(_RUNNING_JS)


_ROW_COUNT_JS = """() => [...document.querySelectorAll(
    'input.ovui-checkbox__input')]
    .filter(b => b.getBoundingClientRect().width > 0).length"""


def _list_row_count(page):
    """列表当前可见的计划行数（0 行不代表没计划，可能被弹窗挡住/没加载完）。"""
    return page.evaluate(_ROW_COUNT_JS)


def _wait_list_rows(page, timeout_sec=20):
    """等列表渲染出计划行；超时前会顺手关弹窗（弹窗挡着时行数不可信）。"""
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if _list_row_count(page):
            return True
        _close_create_success(page)
        page.wait_for_timeout(1500)
    return bool(_list_row_count(page))


def _pick_running_rows(page):
    """勾选列表里所有「投放中」状态的计划行，返回勾选数。0 个则不动。"""
    return page.evaluate("""() => {
        const vis = b => b.getBoundingClientRect().width > 0;
        const boxes = [...document.querySelectorAll(
            'input.ovui-checkbox__input')].filter(vis);
        let picked = 0;
        for (const b of boxes) {
            let row = b.closest('tr') || b.closest('[class*="row"]');
            for (let i = 0; i < 3 && !row && b.parentElement; i++)
                row = b.parentElement.parentElement;
            if (!row) continue;
            const txt = row.innerText || '';
            const running = (txt.includes('投放中') || txt.includes('启用中')
                || txt.includes('有效中')) && !txt.includes('已暂停');
            if (running && !b.checked) { b.click(); picked++; }
        }
        return picked;
    }""")


def _click_pause(page):
    """点批量暂停并确认（若弹确认框）。被弹窗挡住时用 JS 直点。"""
    _close_create_success(page)
    try:
        page.get_by_text("暂停", exact=True).locator(
            "visible=true").first.click(timeout=8000)
    except Exception:
        hit = page.evaluate("""() => {
            const els = [...document.querySelectorAll('button,div,span,a')]
                .filter(e => (e.innerText || '').trim() === '暂停'
                    && e.getBoundingClientRect().width > 0);
            if (!els.length) return false;
            els[0].click();
            return true;
        }""")
        if not hit:
            raise RuntimeError("列表上找不到「暂停」按钮")
    page.wait_for_timeout(2500)
    _close_create_success(page)
    body = page.inner_text("body")
    if "确定" in body and "暂停" in body:
        ok = page.locator("button", has_text="确定").locator("visible=true").first
        if ok.count():
            ok.click(timeout=20000)
            page.wait_for_timeout(2500)
    page.wait_for_timeout(4000)


def _pause_round(page):
    """勾选列表里投放中的计划并点批量暂停，返回本轮勾选数。"""
    picked = _pick_running_rows(page)
    if not picked:
        return 0
    _click_pause(page)
    return picked


_PAGE_BTN_JS = """(label) => {
    const btns = [...document.querySelectorAll('button,li,a,span,div')]
        .filter(e => e.getBoundingClientRect().width > 0
            && (e.innerText || '').trim() === label);
    for (const b of btns) {
        const cls = (b.className || '') + ' ' + (b.parentElement
            ? (b.parentElement.className || '') : '');
        if (/disabled/i.test(cls)) continue;
        b.click();
        return true;
    }
    return false;
}"""


def _flip_page(page, label):
    """点「下一页/上一页」分页按钮。不存在或已禁用返回 False。"""
    try:
        hit = page.evaluate(_PAGE_BTN_JS, label)
    except Exception:
        return False
    if hit:
        page.wait_for_timeout(2500)
        _close_create_success(page)
    return hit


def _pause_pages_and_count(page, max_pages=10):
    """逐页把「投放中」的计划补暂停，返回 (暂停数, 全部页剩余投放中数)。
    之前只检查当前页：列表分页时第 2 页以后的投放中计划
    勾不到也检测不到，造成「复查 3 轮仍有 N 个投放中」的假失败。"""
    paused = 0
    remain = 0
    for _ in range(max_pages):
        if _count_running(page):
            paused += _pause_round(page)
            page.wait_for_timeout(3000)
        remain += _count_running(page)
        if not _flip_page(page, "下一页"):
            break
    # 翻回第一页，后续复查/截图基于第一页
    for _ in range(max_pages):
        if not _flip_page(page, "上一页"):
            break
    return paused, remain


def _count_running_all_pages(page, max_pages=10):
    """所有分页里「投放中」的计划总数（先翻完整列表再翻回第一页）。"""
    n = 0
    for _ in range(max_pages):
        n += _count_running(page)
        if not _flip_page(page, "下一页"):
            break
    for _ in range(max_pages):
        if not _flip_page(page, "上一页"):
            break
    return n


def _running_row_texts(page):
    """剩余「投放中」行的状态文字摘要（诊断用：看这些行到底是什么）。"""
    return page.evaluate("""() => {
        const vis = b => b.getBoundingClientRect().width > 0;
        const boxes = [...document.querySelectorAll(
            'input.ovui-checkbox__input')].filter(vis);
        const out = [];
        for (const b of boxes) {
            let row = b.closest('tr') || b.closest('[class*="row"]');
            for (let i = 0; i < 3 && !row && b.parentElement; i++)
                row = b.parentElement.parentElement;
            if (!row) continue;
            const txt = (row.innerText || '').replace(/\\s+/g, ' ').trim();
            const running = (txt.includes('投放中') || txt.includes('启用中')
                || txt.includes('有效中')) && !txt.includes('已暂停');
            if (running && out.length < 5) out.push(txt.slice(0, 90));
        }
        return out;
    }""")


def _verify_paused(page, plan_type=accounts_mgr.QC_PLAN_QUANYU):
    """暂停后复查：还有投放中的行就再补一刀，最多 3 轮；仍不行报失败。

    2026-11-09 实测：点完暂停不复查会误报成功（创建成功弹窗挡住时，
    实际没暂停成）。这里确认「列表里不再有投放中」才算数。
    2026-11-10 改进：逐页检查+暂停（分页时的漏网计划是之前误报主因），
    失败时把剩余行的状态文字打进报错，能直接看出这些行到底是什么。
    2026-11-10 晚：创建成功弹窗在时数出来是 0 行也会误报成功——
    现在「数到 0」不算数，必须整页刷新后在全新列表上再数一遍仍为 0
    才认成功（弹窗是一次性弹层，刷新必消失，骗不过新页面）。
    """
    left = 0
    for i in range(3):
        page.wait_for_timeout(4000)
        _close_create_success(page)
        _, left = _pause_pages_and_count(page)
        if not left:
            break
        print(f"    [千川] 复查({i + 1}/3)：仍有 {left} 个计划投放中，补点暂停…")
        if not _pause_round(page):
            # 勾不到行但状态没变：可能是列表没刷新，整页刷一次再看
            _reload_plan_list(page, plan_type)
    if left:
        _shot(page, "qc_pause_fail")
        msg = (f"暂停未生效：复查 3 轮后仍有 {left} 个计划处于投放中"
               f"（截图 qc_pause_fail）")
        try:
            texts = _running_row_texts(page)
            if texts:
                msg += "；未暂停成功的行：" + " ｜ ".join(texts[:3])
        except Exception:
            pass
        msg += "。请手动到千川暂停这些计划，避免空耗预算"
        raise RuntimeError(msg)
    # ---- 终审：强刷列表后再数一遍，仍为 0 才报成功 ----
    _reload_plan_list(page, plan_type)
    _, left = _pause_pages_and_count(page)
    if left:
        _shot(page, "qc_pause_fail")
        raise RuntimeError(
            f"暂停未生效：刷新列表后仍有 {left} 个计划处于投放中"
            f"（截图 qc_pause_fail）。请手动到千川暂停这些计划，避免空耗预算")
    print("    [千川] 复查终审：刷新后确认全部计划已暂停")


def pause_running(page, ledger, seq, plan_type=accounts_mgr.QC_PLAN_QUANYU):
    """每条计划建完立即执行（2026-11-10 用户指定操作）：
    表头全选框勾上 → 点批量栏「暂停」→ 复查确认。
    全选会把已暂停的计划一起选上，平台自动跳过（弹部分失败点确定即可），
    比按状态文字勾行更稳——不依赖「投放中」文字判断，每个计划都确保暂停。"""
    pause_all(page, ledger, seq, plan_type)


def pause_all(page, ledger, seq, plan_type=accounts_mgr.QC_PLAN_QUANYU):
    """全域/乘方列表：表头全选 -> 点批量「暂停」-> 逐页复查确认。
    旧计划若已是「已暂停状态」会弹部分失败，点确定即可（属预期）。
    日志写「勾选 N 个投放中的计划」（N=暂停前全部页投放中的行数），
    今日统计的「计划暂停数」就靠解析这个数字。"""
    _goto_plan_list(page, plan_type)
    # 双保险：全域导航完成后再验一次标签——默认落在「控成本投放」时那里
    # 是空列表，下面的「没有计划」就是误报（2026-11-13 实测）
    if plan_type == accounts_mgr.QC_PLAN_QUANYU:
        if not _ensure_fangliang_tab(page):
            page.wait_for_timeout(1500)
            _ensure_fangliang_tab(page)
    if not _wait_list_rows(page):
        # 2026-11-10 实测：创建成功弹窗挡住列表时行数是 0，
        # 直接当"没有计划"记成功就是误报来源之一。刷新后再判一次。
        _reload_plan_list(page, plan_type)
    if not _wait_list_rows(page, timeout_sec=10):
        ledger.log(seq, "step2_pause_plan", True, "批量暂停：列表没有计划")
        print("    [千川] 暂停：列表里没有计划")
        return
    n_run = _count_running_all_pages(page)
    page.evaluate("""() => {
        const boxes = [...document.querySelectorAll('input.ovui-checkbox__input')]
            .filter(b => b.getBoundingClientRect().width > 0);
        if (boxes.length && !boxes[0].checked) boxes[0].click();
    }""")
    page.wait_for_timeout(1500)
    sel = re.search(r"已选\s*\d+\s*个", page.inner_text("body"))
    if not sel:
        raise RuntimeError("全选后未出现批量操作栏")
    _click_pause(page)
    _verify_paused(page, plan_type)
    ledger.log(seq, "step2_pause_plan", True,
               f"批量暂停：勾选 {n_run} 个投放中的计划（已复查确认暂停）")
    print(f"    [千川] 批量暂停完成（暂停前投放中 {n_run} 个，复查确认）")


# ================================================================ 文案/数据
def _clean_tag(t):
    t = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9#]", "", t or "")
    return t if len(t) > 1 else ""


def pack_title(desc, tags, budget=55):
    """desc + 最多5个话题，总长压到 budget 字以内（放不下就少放话题）。

    千川创意标题单条限 55 字（输入框 0/55）；「已添加 x/30」是条数上限。
    """
    tags = [x for x in (_clean_tag(t) for t in (tags or [])) if x]
    out = (desc or "")[:30]
    for tag in tags[:5]:
        cand = out + tag
        if len(cand) > budget:
            break
        out = cand
    return out[:budget]


def _published_vid(ledger, pid):
    """台账里该商品最近一次 step1 发布成功的作品ID"""
    try:
        row = ledger.query(
            "SELECT detail FROM run_log WHERE "
            "step IN ('step1_publish','step1_image_publish') AND ok=1 "
            "AND detail LIKE ? ORDER BY id DESC LIMIT 1", (f"%{pid}%",))
        if row:
            m = re.search(r"vid=(\d+)", row[0])
            return m.group(1) if m else ""
    except Exception:
        pass
    return ""


def _qc_title(ledger, cfg, pid, product):
    """千川标题 = 抖音发布时的 标题+话题（≤55字）。
    顺序：台账该商品最近一次 step1 成功记录 > last_publish.json > 现场生成。"""
    # 1) 台账：detail 形如 "pid 已发布 vid=.. 标题=xxx|话题=#a #b"
    #    （图文作品记录在 step1_image_publish，格式相同，标题后缀"(图文)"）
    try:
        row = ledger.query(
            "SELECT detail FROM run_log WHERE "
            "step IN ('step1_publish','step1_image_publish') AND ok=1 "
            "AND detail LIKE ? ORDER BY id DESC LIMIT 1", (f"%{pid}%",))
        if row and "标题=" in row[0]:
            seg = row[0].split("标题=", 1)[1]
            desc = seg.split("|")[0].strip()
            # 取"话题="到行尾的全部内容，再逐个抓 #词（话题间有空格，
            # 旧正则 [#^\n]* 只能吃到一个 # 就停，导致话题全丢）
            mtags = re.search(r"话题=(.*)", seg)
            tags = re.findall(r"#\S+", mtags.group(1)) if mtags else []
            if desc:
                return pack_title(desc, tags)
    except Exception:
        pass
    # 2) last_publish.json（step1 存档）
    try:
        p = os.path.join(_base_dir(), "last_publish.json")
        data = json.load(open(p, encoding="utf-8"))
        rec = next((x for x in reversed(data) if x.get("pid") == pid), None)
        if rec and rec.get("desc"):
            return pack_title(rec["desc"], rec.get("tags") or [])
    except Exception:
        pass
    # 3) 现场生成
    try:
        import title_gen
        meta_title = product.get("title") or pid
        t = title_gen.generate(cfg, meta_title)
        if isinstance(t, tuple):
            return pack_title(t[0], t[1])
        return str(t)[:55]
    except Exception:
        return (product.get("title") or pid)[:55]


def _upload_materials(cfg, product):
    """该商品目录下全部 视频-x.mp4（千川素材）。
    目录可能在 assets_root 下，也可能被移到上一级。"""
    root = cfg.get("assets_root") or ""
    pid = product["pid"]
    cands = [product.get("dir"),
             os.path.join(root, pid),
             os.path.join(os.path.dirname(root.rstrip("\\/")) if root else "",
                          pid)]
    prod_dir = next((d for d in cands if d and os.path.isdir(d)), None)
    if not prod_dir:
        raise RuntimeError(f"商品目录不存在（试过 {len(cands)} 个位置）")
    vids = sorted(
        (os.path.join(prod_dir, f) for f in os.listdir(prod_dir)
         if f.startswith("视频-") and f.lower().endswith(".mp4")),
        key=lambda p: int("".join(filter(str.isdigit, os.path.basename(p)))))
    if not vids:
        raise RuntimeError("商品目录里没有 视频-x.mp4")
    return vids
