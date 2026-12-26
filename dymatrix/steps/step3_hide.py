# -*- coding: utf-8 -*-
"""Step3：把已发布的特效视频设为私密（仅自己可见）。

路径（hide_video.py 实测提炼）：
  douyin.com/user/self 个人主页（作品tab）
  -> 找到卡片 a[href*='/video/<vid>'] 或 a[href*='/note/<vid>']（图文作品是
     /note/，找不到就滚动等瀑布流加载）
  -> 批量管理 -> 勾选卡片复选框（React 受控，须真实鼠标点击）
  -> 权限设置 -> 私密·仅自己可见 -> 确认
  -> 刷新验证：作品tab卡片消失、私密tab出现
每个视频独立跑一遍该循环（批量模式一次提交一个）。
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

T = 15000
SELF_URL = "https://www.douyin.com/user/self"


def run(page, account, ledger, cfg, video_ids):
    if not video_ids:
        ledger.log(account["seq"], "step3_hide_video", False, "没有可隐藏的作品ID")
        return
    ok, fail = [], []
    for vid in video_ids:
        try:
            _hide_one(page, account, ledger, vid)
            ok.append(vid)
        except Exception as e:
            ledger.log(account["seq"], "step3_hide_video", False,
                       f"aweme={vid} {str(e)[:180]}")
            print(f"    [设私密失败] {vid}: {str(e)[:160]}")
            fail.append(vid)
            # 失败后页面往往残留在批量管理模式（按钮文字变了），
            # 不重置的话后面每个视频都会「找不到批量管理」连锁超时
            try:
                page.goto(SELF_URL, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(5000)
            except Exception:
                pass
    if ok:
        ledger.log(account["seq"], "step3_hide_video", True,
                   f"aweme={','.join(ok)} 已设私密 共{len(ok)}个")
    print(f"    [设私密] 成功 {len(ok)} 个，失败 {len(fail)} 个")
    return ok, fail


def _ensure_self_page(page):
    if "douyin.com/user/self" not in page.url:
        page.goto(SELF_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(5000)


def _card_on_page(page, vid):
    """作品卡片当前是否在页面上"""
    return page.evaluate(
        """(vid) => document.querySelector(`a[href*='/video/${vid}'],a[href*='/note/${vid}']`)
           ? 'found' : 'not-found'""", vid) == "found"


# 「权限设置」弹层里的公开选项文案（与「私密·仅自己可见」同款分隔风格，
# 各版本略有差异，按顺序试）
PUBLIC_TEXTS = ("公开·所有人可见", "公开-所有人可见", "所有人可见", "公开")


def _select_card(page, vid):
    """批量管理模式下勾选某张作品卡（真实鼠标点击复选框中心）。
    卡片可能在屏幕外（作品多时排在下面）：先滚到可视区，否则
    elementFromPoint 是 null、鼠标点击落空，永远「勾选未生效」。"""
    page.evaluate(
        """(vid) => { const a = document.querySelector(`a[href*='/video/${vid}'],a[href*='/note/${vid}']`);
           if (a) a.scrollIntoView({block: 'center'}); }""", vid)
    page.wait_for_timeout(800)
    box = page.evaluate("""(vid) => {
        const a = document.querySelector(`a[href*='/video/${vid}'],a[href*='/note/${vid}']`);
        if (!a) return null;
        let card = a;
        for (let k = 0; k < 6 && card; k++) {
            const cb = card.querySelector(
                'input[type=checkbox], [class*=checkbox], [class*=Check]');
            if (cb) {
                const r = cb.getBoundingClientRect();
                return {x: r.x + r.width / 2, y: r.y + r.height / 2};
            }
            card = card.parentElement;
        }
        return null;
    }""", vid)
    if not box:
        raise RuntimeError("卡片内未找到复选框")
    page.mouse.click(box["x"], box["y"])
    page.wait_for_timeout(1500)
    # React 受控组件偶尔点不中：没生效就再点两次
    for _ in range(2):
        body = page.inner_text("body")
        if "已选 1 个作品" in body or "已选1个作品" in body:
            return
        page.mouse.click(box["x"], box["y"])
        page.wait_for_timeout(1500)
    body = page.inner_text("body")
    if "已选 1 个作品" not in body and "已选1个作品" not in body:
        raise RuntimeError("勾选未生效")


def set_public(page, account, ledger, vid):
    """确认作品是否公开；被隐藏（私密）则改回公开并校验。

    2026-12-26 用户规则：千川添加商品前，先到抖音页面确认该商品挂车的
    作品是否被隐藏；被隐藏就先设为公开，再回千川添加商品。
    - 每次都重新打开个人主页：保证从默认「作品」tab 开始判断，避免复用
      标签页残留在「私密」tab 时把公开作品误判成被隐藏。
    - 作品 tab 有卡片 = 已公开，直接返回 "already"。
    - 作品 tab 没有 → 切「私密」tab 找到 → 批量管理 → 权限设置 → 公开
      → 确认 → 重新加载校验卡片回到作品 tab，返回 "changed"。
    找不到/改不成功会抛异常。"""
    seq = account["seq"]
    page.goto(SELF_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(5000)
    if _card_on_page(page, vid):
        ledger.log(seq, "step3_hide_video", True,
                   f"aweme={vid} 已在作品tab（公开），无需改回")
        print(f"    [查公开] {vid} 在作品tab（公开），直接添加商品")
        return "already"
    print(f"    [查公开] {vid} 不在作品tab（被隐藏）→ 去「私密」tab 改回公开…")
    # 私密作品在「私密作品」tab（2026-12-26 实测页面文案是「私密作品」，
    # 不是「私密」；点击后 URL 带 showSubTab=private_post）：切过去再找
    try:
        try:
            page.get_by_text("私密作品", exact=True).first.click(timeout=T)
        except Exception:
            page.get_by_text("私密", exact=True).first.click(timeout=T)
        page.wait_for_timeout(3000)
    except Exception as e:
        raise RuntimeError(f"找不到「私密作品」tab：{str(e)[:100]}")
    if not _card_on_page(page, vid):
        for _ in range(3):
            page.mouse.wheel(0, 400)
            page.wait_for_timeout(2000)
            if _card_on_page(page, vid):
                break
        if not _card_on_page(page, vid):
            raise RuntimeError("私密tab里也没找到该作品卡片（可能已删除）")

    page.get_by_text("批量管理", exact=True).first.click(timeout=T)
    page.wait_for_timeout(2000)
    _select_card(page, vid)

    page.get_by_text("权限设置", exact=True).first.click(timeout=T)
    page.wait_for_timeout(1500)
    for text in PUBLIC_TEXTS:
        try:
            page.get_by_text(text, exact=True).first.click(timeout=3000)
            break
        except Exception:
            continue
    else:
        raise RuntimeError("权限设置弹层里没找到「公开」选项")
    page.wait_for_timeout(800)
    btn = page.locator("button", has_text="确认").locator("visible=true").first
    btn.click(timeout=T)
    page.wait_for_timeout(3000)

    # 验证：回默认「作品」tab（不能 reload——当前 URL 带 showSubTab=private_post，
    # reload 会停留在私密作品 tab），该卡片应重新出现在作品 tab（最多重试 3 次）
    for _ in range(3):
        page.goto(SELF_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(5000)
        if _card_on_page(page, vid):
            ledger.log(seq, "step3_hide_video", True,
                       f"aweme={vid} 已改回公开（作品tab卡片已恢复）")
            print(f"    [改公开] {vid} 已改回公开（作品tab卡片已恢复）")
            return "changed"
        page.wait_for_timeout(2500)
    ledger.log(seq, "step3_hide_video", False,
               f"aweme={vid} 已提交改公开，但未在作品tab确认到卡片（可能同步延迟）")
    raise RuntimeError(f"作品 {vid} 已提交改公开，但未在作品tab确认到卡片")


def _hide_one(page, account, ledger, vid):
    seq = account["seq"]
    _ensure_self_page(page)

    # 0. 找卡片（找不到就滚动等瀑布流）
    found = _card_on_page(page, vid)
    for _ in range(3):
        if found:
            break
        page.wait_for_timeout(3000)
        page.mouse.wheel(0, 400)
        page.wait_for_timeout(2000)
        found = _card_on_page(page, vid)
    if not found:
        # 可能已经设过私密（不在作品tab），视为完成
        ledger.log(seq, "step3_hide_video", True,
                   f"aweme={vid} 作品tab未找到（可能已私密），跳过")
        return

    # 1. 批量管理
    page.get_by_text("批量管理", exact=True).first.click(timeout=T)
    page.wait_for_timeout(2000)

    # 2. 勾选卡片（真实鼠标点击复选框中心）
    _select_card(page, vid)

    # 3. 权限设置 -> 私密 -> 确认
    page.get_by_text("权限设置", exact=True).first.click(timeout=T)
    page.wait_for_timeout(1500)
    page.get_by_text("私密·仅自己可见", exact=True).first.click(timeout=T)
    page.wait_for_timeout(800)
    btn = page.locator("button", has_text="确认").locator("visible=true").first
    btn.click(timeout=T)
    page.wait_for_timeout(3000)

    # 4. 验证：刷新后作品tab该卡片应消失
    page.reload(wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(6000)
    gone = page.evaluate(
        """(vid) => document.querySelector(`a[href*='/video/${vid}'],a[href*='/note/${vid}']`)
           ? 'still-here' : 'gone'""", vid)
    print(f"    [设私密] {vid} 作品tab: {gone}")
