# -*- coding: utf-8 -*-
"""Step1-实拍：自拍素材池成片 → 抖音视频作品发布（无购物车、养号）。

用于「补健康分」（health_mode=real）：
  选主题（与知识卡共用主题池，全库唯一）
  → real_pool 自动剪辑成片（多段原片拼接 + 主题文字贴片 + 音频保留 + sha256 去重）
  → 视频发布页上传 → 标题（≤20 字）+ 2 个内容相关话题
  → 自主声明（默认「无需标注」，不选 AI 声明）
  → 点发布 → 抓作品 ID → 记台账 step1_real_publish + 养号/素材池台账

无商品、无购物车、不建千川、不设私密，作品保持公开。
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import health_assets  # noqa: E402
import real_pool  # noqa: E402
# 与 run.py 保持一致用 steps 包路径导入，避免模块重复加载、状态互不可见
from steps import step1_card_post as cp  # noqa: E402
from steps import step1_publish as sp  # noqa: E402

LOG_STEP = "step1_real_publish"
S_TIMEOUT = sp.S_TIMEOUT
TITLE_MAX = 20


def _decl_pref(cfg):
    return str((cfg.get("real") or {}).get("declaration") or "无需标注").strip() or "无需标注"


def publish_real(page, account, ledger, cfg, topic, gen, root_dir=None,
                 date_str=None, dry=None):
    """发布一条实拍成片。dry=None 跟随 cfg.publish.confirm；dry=True 只准备不点发布。"""
    seq = account["seq"]
    root_dir = root_dir or health_assets.root(cfg)
    date_str = date_str or time.strftime("%Y-%m-%d")
    confirm_publish = (bool((cfg.get("publish") or {}).get("confirm", False))
                       if dry is None else (not dry))
    video_path = gen["video"]
    video_sha = (gen.get("hashes") or [""])[0]
    title = (topic.get("title") or topic.get("tag") or "生活记录")[:TITLE_MAX]
    seeds = [s for s in (topic.get("seeds") or []) if str(s).strip()][:3]
    need = int((cfg.get("real") or {}).get("tags_need")
               or (cfg.get("card") or {}).get("tags_need") or 2)

    # 1) 打开发布页 + 上传成片（等标题框出现=转码就绪，再多等 9 秒）
    page.goto(sp.PUBLISH_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_selector("input[type=file][accept*='video']",
                           state="attached", timeout=45000)
    page.set_input_files("input[type=file][accept*='video']",
                         video_path, timeout=120000)
    page.wait_for_selector("input[placeholder*='作品标题']", timeout=180000)
    page.wait_for_timeout(9000)
    page.fill("input[placeholder*='作品标题']", title, timeout=15000)
    try:
        actual_title = (page.locator("input[placeholder*='作品标题']").first
                        .input_value() or "").strip() or title
    except Exception:
        actual_title = title

    # 2) 话题（只从主题种子词联想，不用营销通用词兜底）+ 3) 自主声明
    tags = cp._fill_card_tags(page, seeds, need=need)
    decl = cp._add_card_declaration(page, cfg, pref=_decl_pref(cfg))

    # 4) 演练 or 发布
    if not confirm_publish:
        try:
            shot = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))), "rehearse_ready_real.png")
            page.screenshot(path=shot, full_page=False)
            print(f"    [截图] {shot}")
        except Exception:
            pass
        try:
            ledger.update(seq, status="待确认发布", current_step="step1就绪", error="")
        except Exception:
            pass
        ledger.log(seq, LOG_STEP, True,
                   f"[演练] 实拍 topic={topic.get('id')} 标题={actual_title}|"
                   f"话题={' '.join(tags)} 已上传视频({gen.get('duration')}s)+"
                   f"声明={decl or '无'}，未点发布")
        print("    [演练模式] 实拍视频已就绪但未点发布（config.publish.confirm=false）")
        return {"topic": topic.get("id"), "vid": "", "dry_run": True,
                "files": [video_path], "title": actual_title, "tags": tags}

    btn = page.locator("button[class*='primary'][class*='fixed']").last
    btn.wait_for(state="visible", timeout=S_TIMEOUT)
    _note = f"实拍主题 {topic.get('id')}"
    sp.check_publish_verify(page, account, "实拍视频", note=_note)
    watcher = sp.watch_publish_response(page)
    try:
        btn.click(timeout=S_TIMEOUT)
        for _ in range(40):
            page.wait_for_timeout(1000)
            sp.check_publish_verify(page, account, "实拍视频", note=_note)
            sp.raise_if_publish_failed(watcher, account)
            if "/content/post/" not in page.url:
                break
        else:
            sp.check_publish_verify(page, account, "实拍视频", note=_note)
            sp.raise_if_publish_failed(watcher, account)
            hint = sp.publish_fail_hint(page, cfg, seq, "real")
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
        real_pool.record_published(root_dir, topic.get("id"), seq,
                                   actual_title, vid, tags, video_sha=video_sha)
    except Exception as e:
        print(f"    [实拍台账] 回写失败: {str(e)[:100]}")
    try:
        ledger.update(seq, status="已发布", current_step="step1完成", error="")
    except Exception:
        pass
    try:
        rel_dir = os.path.relpath(gen["out_dir"], root_dir).replace("\\", "/")
    except Exception:
        rel_dir = gen.get("out_dir", "")
    ledger.log(seq, LOG_STEP, True,
               f"实拍 topic={topic.get('id')} 标题={actual_title}|"
               f"话题={' '.join(tags)} vid={vid} 声明={decl or '无'} "
               f"版式={(gen.get('variant') or {}).get('key', '')} "
               f"素材{len(gen.get('plan') or [])}段 dir={rel_dir}")
    return {"topic": topic.get("id"), "vid": vid, "dry_run": False,
            "files": [video_path], "title": actual_title, "tags": tags,
            "declaration": decl, "variant": (gen.get("variant") or {}).get("key", "")}
