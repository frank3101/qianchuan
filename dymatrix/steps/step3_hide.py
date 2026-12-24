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
    """把作品改回公开（逐条模式自救：素材传完提前设了私密、
    但计划没提交成 → 千川重建要求「作品公开」才能添加商品，
    必须先改回公开，建成后再重新设私密）。
    作品本来就在作品tab（已公开）→ 直接返回。"""
    seq = account["seq"]
    _ensure_self_page(page)
    if _card_on_page(page, vid):
        ledger.log(seq, "step3_hide_video", True,
                   f"aweme={vid} 已在作品tab（公开），无需改回")
        return
    # 私密作品在「私密」tab：切过去再找
    try:
        page.get_by_text("私密", exact=True).first.click(timeout=T)
        page.wait_for_timeout(3000)
    except Exception as e:
        raise RuntimeError(f"找不到「私密」tab：{str(e)[:100]}")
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

    # 验证：回到作品tab，该卡片应重新出现
    page.reload(wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(6000)
    if _card_on_page(page, vid):
        ledger.log(seq, "step3_hide_video", True,
                   f"aweme={vid} 已改回公开（作品tab卡片已恢复）")
        print(f"    [改公开] {vid} 已改回公开")
    else:
        print(f"    [改公开] {vid} 提交后未在作品tab确认到卡片，"
              "继续流程（稍后统一检查）")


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
