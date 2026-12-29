# -*- coding: utf-8 -*-
"""Step1-知识卡：养号知识卡图文（4 张程序排版图）→ 抖音图文作品发布。

用于「补健康分 / 养号」：无商品、无购物车、不建千川、不设私密，作品保持公开。
流程：
  选主题（health_assets.pick_topic，全库唯一）
  → 生成 4 张知识卡（多版式变体 + sha256 去重，知识卡/已生成/…）
  → 图文发布页上传（复用 step1_image_post 的草稿清理 + 上传）
  → 标题（≤20 字）+ 2 个内容相关话题（不兜底营销大词）
  → 自主声明（默认「无需标注」，不选 AI 声明）
  → 点发布 → 抓作品 ID → 记台账 step1_card_publish + 养号素材台账
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import health_assets  # noqa: E402
# 与 run.py 保持一致用 steps 包路径导入，避免 step1_publish 被加载成两份
from steps import step1_image_post as ip  # noqa: E402
from steps import step1_publish as sp  # noqa: E402
from tag_picker import pick_tag  # noqa: E402

LOG_STEP = "step1_card_publish"
S_TIMEOUT = sp.S_TIMEOUT
TITLE_MAX = 20


def _clear_editor(page):
    """清空描述编辑器残留（草稿恢复可能带上次话题）。"""
    page.wait_for_selector(".editor-kit-container", timeout=S_TIMEOUT)
    page.click(".editor-kit-container", timeout=15000)
    page.wait_for_timeout(400)
    for _ in range(3):
        left = page.evaluate("""() => {
          const ed = document.querySelector('.editor-kit-container');
          return ed ? ed.innerText.replace(/\\s+/g, '').length : 0;
        }""")
        if not left:
            break
        page.keyboard.press("Control+a")
        page.wait_for_timeout(150)
        page.keyboard.press("Delete")
        page.wait_for_timeout(400)
        print(f"    [清空草稿] 编辑器残留 {left} 字，已清")
    page.evaluate("""() => {
      const ed = document.querySelector('.editor-kit-container');
      ed.focus();
      const r = document.createRange();
      r.selectNodeContents(ed); r.collapse(false);
      const s = window.getSelection(); s.removeAllRanges(); s.addRange(r);
    }""")
    page.wait_for_timeout(300)


def _fill_card_tags(page, seeds, need=2):
    """按主题种子词选内容相关话题（只从种子词的联想里挑，不用营销通用词兜底）。

    没有选到任何话题时不报错（图文作品允许不带话题），记录后继续。
    """
    _clear_editor(page)
    chosen, got = [], []
    for seed in (seeds or []):
        if len(got) >= need:
            break
        seed = (seed or "").strip()
        if not seed:
            continue
        try:
            name = pick_tag(page, seed, exclude=set(chosen))
        except Exception as e:
            print(f"    [话题] 种子「{seed}」联想失败：{str(e)[:80]}")
            name = None
        if name and name not in chosen:
            chosen.append(name)
            got.append("#" + name)
            print(f"    [话题] {seed} -> #{name}")
    chips = page.evaluate(
        """() => [...document.querySelectorAll('div[data-mention]')]
             .map(e => e.textContent.trim())""")
    ok = sum(1 for t in got if t in chips)
    if got:
        print(f"    [话题] 选中 {len(got)} 个，蓝条确认 {ok} 个: {' '.join(got)}")
        if ok < len(got):
            raise RuntimeError(f"话题蓝条缺失: 选中{got} 页面{chips}")
    else:
        print("    [话题] 未选到相关话题，本次不带话题发布")
    return got


def _click_decl_label(page, label):
    """在已打开的自主声明弹层里点目标项并确认，返回页面是否出现该声明名。"""
    picked = page.evaluate("""(label) => {
      const els = [...document.querySelectorAll('div,span,li,label')]
        .filter(e => !e.children.length &&
                (e.textContent||'').trim() === label &&
                e.getBoundingClientRect().width > 0);
      if (!els.length) return false;
      const leaf = els[els.length - 1];
      const lab = leaf.closest('label') || leaf.parentElement || leaf;
      lab.click();
      const inp = lab.querySelector ? lab.querySelector('input[type=radio]') : null;
      if (inp && !inp.checked) inp.click();
      return true;
    }""", label)
    if not picked:
        return False
    page.wait_for_timeout(700)
    page.evaluate("""() => {
      const btns = [...document.querySelectorAll('button')]
        .filter(b => ['确定', '保存'].includes((b.textContent || '').trim())
                 && b.offsetParent !== null);
      if (btns.length) btns[btns.length - 1].click();
    }""")
    page.wait_for_timeout(1000)
    try:
        body = page.inner_text("body")
    except Exception:
        body = ""
    return label in body


def _add_card_declaration(page, cfg, pref=None):
    """知识卡/实拍作品自主声明：默认「无需标注」（非 AI 生成、非营销、非转载）。
    pref 可显式指定首选声明（实拍走 cfg.real.declaration）。
    首选声明项不存在时依次回退到「个人观点」等；页面不再强制选择则放行。
    返回实际选中的声明名（或 ""）。"""
    if pref is None:
        pref = (cfg.get("card") or {}).get("declaration") or "无需标注"
    pref = str(pref).strip() or "无需标注"
    try:
        body = page.inner_text("body")
    except Exception:
        body = ""
    if "请选择自主声明" not in body:
        for lab in (pref, "无需标注", "个人观点", "内容为个人观点", "内容由AI生成"):
            if lab in body:
                print(f"    [自主声明] 页面已有「{lab}」，跳过")
                return lab
        return ""
    # 1) 直接沿用视频/图文页的自动声明逻辑
    try:
        sp._add_declaration(page, pref, tries=1)
        return pref
    except Exception as e:
        print(f"    [自主声明] 「{pref}」未选中：{str(e)[:100]}")
    # 2) 回退：读取弹层里实际存在的候选声明文本，逐个尝试
    try:
        present = page.evaluate("""() => {
          const want = ['无需标注', '个人观点', '内容为个人观点', '内容由AI生成', '内容为AI生成'];
          return want.filter(t => [...document.querySelectorAll('div,span,li,label')]
            .some(e => !e.children.length && (e.textContent || '').trim() === t
                    && e.getBoundingClientRect().width > 0));
        }""") or []
    except Exception:
        present = []
    for lab in present:
        if lab == pref:
            continue
        try:
            if _click_decl_label(page, lab):
                print(f"    [自主声明] 已改用「{lab}」")
                return lab
        except Exception:
            continue
    try:
        body = page.inner_text("body")
    except Exception:
        body = ""
    if "请选择自主声明" in body:
        raise RuntimeError("自主声明添加失败：未找到可选的声明项")
    print("    [自主声明] 页面无需强制声明，跳过")
    return ""


def publish_card(page, account, ledger, cfg, topic, root_dir=None, date_str=None,
                 dry=None):
    """发布一条知识卡图文。dry=None 时跟随 cfg.publish.confirm；dry=True 只准备不点发布。"""
    seq = account["seq"]
    root_dir = root_dir or health_assets.root(cfg)
    date_str = date_str or time.strftime("%Y-%m-%d")
    confirm_publish = bool((cfg.get("publish") or {}).get("confirm", False)) if dry is None else (not dry)

    # 1) 生成 4 张知识卡（含版式选择 + sha256 去重；真实发布会立刻把主题标为已用）
    gen = health_assets.generate_cards(root_dir, topic, seq, date_str, dry=not confirm_publish)
    images = gen["files"]
    print(f"    [知识卡] 主题={topic.get('id')} 《{topic.get('title')}》 "
          f"版式={gen['variant']['key']} -> {len(images)} 张 {os.path.basename(gen['out_dir'])}")

    title = (topic.get("title") or topic.get("tag") or "生活小常识")[:TITLE_MAX]
    seeds = [s for s in (topic.get("seeds") or []) if str(s).strip()][:3]
    need = int((cfg.get("card") or {}).get("tags_need") or 2)

    # 2) 打开发布页 + 上传 4 张图（复用图文上传：清旧草稿、等「已添加N张图片」）
    ip._upload_images(page, images)
    try:
        ip._clear_leftover_cart(page)
    except Exception:
        pass

    # 3) 标题 + 话题
    actual_title = ip._fill_title(page, title)
    tags = _fill_card_tags(page, seeds, need=need)

    # 4) 自主声明（无需标注）
    decl = _add_card_declaration(page, cfg)

    # 5) 演练 or 发布
    if not confirm_publish:
        try:
            shot = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))), "rehearse_ready_card.png")
            page.screenshot(path=shot, full_page=False)
            print(f"    [截图] {shot}")
        except Exception:
            pass
        ledger.update(seq, status="待确认发布", current_step="step1就绪", error="")
        ledger.log(seq, LOG_STEP, True,
                   f"[演练] 知识卡 topic={topic.get('id')} 标题={actual_title}|"
                   f"话题={' '.join(tags)} 已上传{len(images)}张+声明={decl or '无'}，未点发布")
        print("    [演练模式] 知识卡内容已就绪但未点发布（config.publish.confirm=false）")
        return {"topic": topic.get("id"), "vid": "", "dry_run": True,
                "files": images, "title": actual_title, "tags": tags}

    btn = page.locator("button[class*='primary'][class*='fixed']").last
    btn.wait_for(state="visible", timeout=S_TIMEOUT)
    before_url = page.url
    _note = f"知识卡主题 {topic.get('id')}"
    sp.check_publish_verify(page, account, "知识卡图文", note=_note)
    watcher = sp.watch_publish_response(page)
    try:
        btn.click(timeout=S_TIMEOUT)
        for _ in range(40):
            page.wait_for_timeout(1000)
            sp.check_publish_verify(page, account, "知识卡图文", note=_note)
            sp.raise_if_publish_failed(watcher, account)
            if "/content/post/" not in page.url:
                break
        else:
            sp.check_publish_verify(page, account, "知识卡图文", note=_note)
            sp.raise_if_publish_failed(watcher, account)
            hint = sp.publish_fail_hint(page, cfg, seq, "card")
            extra = f"（页面提示：{hint}）" if hint else ""
            raise RuntimeError(
                f"点击发布后未离开发布页，可能发布失败{extra}: {page.url}")
    finally:
        watcher.close()

    vid = ""
    try:
        vid = sp._grab_latest_vid(page, actual_title) or ""
    except Exception as e:
        print(f"    [作品ID] 抓取失败（不影响发布结果）：{str(e)[:100]}")
    try:
        health_assets.record_published(root_dir, topic.get("id"), seq,
                                       actual_title, vid, tags)
    except Exception as e:
        print(f"    [养号台账] 回写失败: {str(e)[:100]}")
    try:
        ledger.update(seq, status="已发布", current_step="step1完成", error="")
    except Exception:
        pass
    try:
        rel_dir = os.path.relpath(gen["out_dir"], root_dir).replace("\\", "/")
    except Exception:
        rel_dir = gen["out_dir"]
    ledger.log(seq, LOG_STEP, True,
               f"知识卡 topic={topic.get('id')} 标题={actual_title}|话题={' '.join(tags)} "
               f"vid={vid} 声明={decl or '无'} 版式={gen['variant']['key']} dir={rel_dir}")
    return {"topic": topic.get("id"), "vid": vid, "dry_run": False,
            "files": images, "title": actual_title, "tags": tags,
            "declaration": decl, "variant": gen["variant"]["key"]}
