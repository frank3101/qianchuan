# -*- coding: utf-8 -*-
"""Step1-图文：用 Agnes AI 重绘商品图，在创作者中心发布「图文作品」。

页面（2026-12-24 容器内实测）：
  图文发布      https://creator.douyin.com/creator-micro/content/post/image?enter_from=publish_page
  上传图片      点「点击上传」→ file chooser（多张一起传）→ 页面出现「已添加N张图片」
  标题          input[placeholder*="作品标题"]（最多 20 字，超出浏览器自动截断）
  描述/话题     div.editor-kit-container（placeholder「添加作品描述...」），
                话题联想交互与视频发布页一致（tag_picker 通用）
  挂购物车      「添加标签」下拉→购物车→粘贴商品链接→添加链接→商品短标题→完成编辑
                → 出现「已添加商品（N）」（与视频页完全一致，直接复用 _attach_cart）
  自主声明      与视频页相同的弹层，直接复用 _add_declaration
  发布按钮      button[class*="primary"][class*="fixed"]（与视频页同 selector）
  发布后跳转    离开发布页（/content/post/ 不再出现）；作品链接可能是 /note/<id> 或 /video/<id>

与视频流程的差别：
  - 标题上限 20 字（不是 30）；描述框另有一个 1000 字正文区（我们只放话题）；
  - 不使用模板视频/素材段，改成 AI 生成的商品图；
  - 发布成功后与视频一样进入千川建计划 / 自动暂停 / 设私密流程；
    记台账 step1_image_publish，待补建千川清单同样包含图文作品
    （千川素材用商品目录里的 视频-x.mp4，不从主页「我的视频」选图文）。
"""
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import agnes_img  # noqa: E402
import product_meta  # noqa: E402
from tag_picker import pick_tags  # noqa: E402
# 统一走 steps 包内同一模块对象（与 run.py 的 steps.step1_publish 一致），
# 否则会出现两份 step1_publish，verify_hit / health_low_hit 状态各写各的互不可见
from steps import step1_publish as sp  # noqa: E402

IMAGE_POST_URL = ("https://creator.douyin.com/creator-micro/content/post/image"
                  "?enter_from=publish_page")
TITLE_MAX = 20
S_TIMEOUT = sp.S_TIMEOUT


def _prepare_ai_images(cfg, product, seq=None, night=False):
    """确保该商品有可用的 AI 重绘商品图（保留原图，ai_images/ 下按账号分批）。
    seq 传入账号序号：不同账号发同一商品各用自己的一套图，不会重复。
    night=True（夜间补健康分）：强制生成全新一套，并与历史图去重校验。"""
    prod_dir = sp._prod_dir(cfg, product)
    if not os.path.isdir(prod_dir):
        raise RuntimeError(f"商品目录不存在: {prod_dir}")
    imgs = agnes_img.ensure_ai_images(cfg, prod_dir, product["pid"],
                                      seq=seq, night=night)
    if not imgs:
        raise RuntimeError("AI 商品图生成结果为空")
    print(f"    [AI图] 本次上传 {len(imgs)} 张："
          f"{', '.join(os.path.basename(p) for p in imgs)}")
    return imgs


def _clear_leftover_cart(page):
    """清掉恢复草稿里残留的购物车（上次未发布的草稿可能带着旧商品链接）。
    正常的全新页面没有购物车卡片，直接跳过；移除需二次确认「确定」。"""
    try:
        body = page.inner_text("body")
    except Exception:
        return
    if "已添加商品" not in body and "已选商品" not in body:
        return
    for _ in range(3):
        try:
            page.locator("text=移除").first.click(timeout=5000)
        except Exception:
            break
        page.wait_for_timeout(1200)
        try:
            btn = page.locator("button", has_text="确定").last
            if btn.count():
                btn.click(timeout=5000)
        except Exception:
            pass
        page.wait_for_timeout(2000)
        try:
            body = page.inner_text("body")
        except Exception:
            return
        if "已添加商品" not in body and "已选商品" not in body:
            print("    [草稿清理] 已移除残留的购物车商品")
            return
    print("    [草稿清理] 警告：残留购物车可能未移除干净")


def _upload_images(page, img_paths):
    """打开发布页并把 AI 图全部上传，等到缩略图就绪。

    抖音创作者中心会保存未发布草稿：中途失败/演练没点发布留下的旧图，
    下次打开同页会直接恢复（页面显示「已添加N张图片」+「清空并重新上传」，
    没有「点击上传」）。有草稿时先清空旧图再重新上传，避免旧图混进新作品。"""
    page.goto(IMAGE_POST_URL, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(3500)
    n = len(img_paths)
    chosen = False
    try:
        body = page.inner_text("body")
    except Exception:
        body = ""
    if "清空并重新上传" in body and "点击上传" not in body:
        print("    [图文上传] 检测到上次未发布的草稿图片，先清空旧图再上传…")
        try:
            page.get_by_text("清空并重新上传", exact=False).first.click(timeout=8000)
            page.wait_for_timeout(1200)
            # 二次确认弹层「重新上传将清空已上传图片，是否重新上传？」
            # 点「重新上传」后会弹 file chooser，直接选中本次的 AI 图
            try:
                with page.expect_file_chooser(timeout=8000) as fc:
                    page.evaluate("""() => {
                      const vis = e => {
                        const r = e.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                      };
                      const els = [...document.querySelectorAll('button')]
                        .filter(e => vis(e)
                          && (e.innerText || '').trim() === '重新上传');
                      if (els.length) els[els.length - 1].click();
                    }""")
                fc.value.set_files(img_paths)
                chosen = True
            except Exception as e:
                print(f"    [图文上传] 草稿清空确认失败，改走常规上传: {str(e)[:100]}")
                page.wait_for_timeout(1500)
        except Exception as e:
            print(f"    [图文上传] 草稿清空失败，改走常规上传: {str(e)[:100]}")
    if not chosen:
        try:
            with page.expect_file_chooser(timeout=15000) as fc:
                page.get_by_text("点击上传", exact=False).first.click(timeout=10000)
            fc.value.set_files(img_paths)
            chosen = True
        except Exception as e:
            print(f"    [图文上传] 文件选择框方式失败，改用 input 兜底: {str(e)[:120]}")
    if not chosen:
        try:
            page.get_by_text("点击上传", exact=False).first.click(timeout=5000)
        except Exception:
            pass
        page.wait_for_timeout(1200)
        inp = page.locator("input[type=file]").first
        inp.wait_for(state="attached", timeout=15000)
        inp.set_input_files(img_paths, timeout=120000)
    # 等张数出现（大图上传/转码需要时间，最多 120s）
    pat = re.compile(r"已添加\s*%d\s*张图片" % n)
    deadline = time.time() + 120
    ok = False
    while time.time() < deadline:
        page.wait_for_timeout(1000)
        try:
            body = page.inner_text("body")
        except Exception:
            continue
        if pat.search(body):
            ok = True
            break
    if not ok:
        raise RuntimeError(f"图文上传后页面未出现「已添加{n}张图片」"
                           f"（上传可能未完成或失败）")
    page.wait_for_timeout(1500)
    print(f"    [图文上传] 已上传 {n} 张图片")


def _fill_title(page, desc):
    """填标题（图文最多 20 字，超出自动截断；返回页面实际接受的标题）。"""
    ti = page.locator("input[placeholder*='作品标题']").first
    ti.wait_for(state="visible", timeout=45000)
    want = (desc or "")[:TITLE_MAX]
    ti.fill(want, timeout=15000)
    page.wait_for_timeout(400)
    actual = (ti.input_value() or "").strip()
    if actual != want:
        print(f"    [标题] 页面实际接收 {len(actual)} 字：「{actual}」")
    return actual or want


def _fill_tags(page, desc, seeds, need, cfg):
    """清空描述编辑器，按种子词插入话题蓝条；返回 (最终标题, 话题列表)。"""
    page.wait_for_selector(".editor-kit-container", timeout=S_TIMEOUT)
    page.click(".editor-kit-container", timeout=15000)
    page.wait_for_timeout(400)

    def _caret_end():
        page.evaluate("""() => {
          const ed = document.querySelector('.editor-kit-container');
          ed.focus();
          const r = document.createRange();
          r.selectNodeContents(ed); r.collapse(false);
          const s = window.getSelection(); s.removeAllRanges(); s.addRange(r);
        }""")

    for _ in range(3):
        left = page.evaluate(
            """() => {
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
    _caret_end()
    page.wait_for_timeout(300)

    if seeds:
        tags = pick_tags(page, seeds, need=need)
        chips = page.evaluate(
            """() => [...document.querySelectorAll('div[data-mention]')]
                 .map(e => e.textContent.trim())""")
        ok = sum(1 for t in tags if t in chips)
        print(f"    [话题] 选中 {len(tags)} 个，蓝条确认 {ok} 个: {' '.join(tags)}")
        if ok < len(tags):
            raise RuntimeError(f"话题蓝条缺失: 选中{tags} 页面{chips}")
    else:
        tags = []
        print("    [话题] 夜间日期作品不带话题，跳过")

    # 标题 + 话题总长预算（与视频一致，防止千川标题超 55 字；图文标题最多 20）
    budget = int((cfg.get("content") or {}).get("qc_budget", 45))
    total = len(desc) + sum(len(t) for t in tags)
    if total > budget:
        room = budget - sum(len(t) for t in tags)
        if room >= 6:
            short = desc[:room]
            for p in ("，", "。", "？", "！", "；", "、"):
                i = short.rfind(p)
                if i >= room - 6:
                    short = short[:i]
                    break
            short = short.rstrip("，。？！；、 　")
            page.fill("input[placeholder*='作品标题']", short, timeout=10000)
            print(f"    [长度] {total}字 超预算{budget}，标题改为「{short}」({len(short)}字)")
            desc = short
        else:
            print(f"    [长度] {total}字 超预算{budget}，但话题已占满，保留原标题")
    return desc, tags


def _publish_one(page, account, ledger, cfg, product, used_vids=None,
                 skip_cart=False, title_override=None,
                 log_step="step1_image_publish", save_last=False,
                 night_ai=False):
    seq = account["seq"]
    used_vids = used_vids if used_vids is not None else set()
    if not skip_cart:
        sp._check_health_quota(account, ledger)

    # ---------- 0. 文案 + 商品元数据 + AI 商品图 ----------
    meta = product_meta.get(cfg, product["pid"])
    desc, seeds, need, lib, engine = sp._prepare_copy(
        cfg, product, meta, title_override, seq=seq)
    images = _prepare_ai_images(cfg, product, seq, night=night_ai)

    # ---------- 1. 打开发布页 + 上传 AI 图片 ----------
    _upload_images(page, images)
    # 清理上次未发布草稿残留的购物车（新页面没有购物车，自动跳过）
    _clear_leftover_cart(page)

    # ---------- 2. 标题 + 话题 ----------
    desc = _fill_title(page, desc)
    desc, tags = _fill_tags(page, desc, seeds, need, cfg)

    # ---------- 3. 挂购物车（夜间补健康分作品跳过） ----------
    if skip_cart:
        print("    [挂车] 夜间补健康分作品：不添加购物车，直接进入发布")
    else:
        sp._attach_cart(page, account, ledger, cfg, product, meta)

    # ---------- 3.4 自主声明（默认「内容由AI生成」） ----------
    decl = ((cfg.get("publish") or {}).get("declaration")
            if isinstance(cfg.get("publish"), dict) else None)
    if decl is None:
        decl = "内容由AI生成"
    if decl:
        sp._add_declaration(page, decl)

    # ---------- 4. 发布（默认不真发） ----------
    confirm_publish = bool((cfg.get("publish") or {}).get("confirm", False))
    if not confirm_publish:
        try:
            shot = os.path.join(os.path.dirname(os.path.dirname(
                os.path.dirname(os.path.abspath(__file__)))),
                "rehearse_ready_image.png")
            page.screenshot(path=shot, full_page=False)
            print(f"    [截图] {shot}")
        except Exception:
            pass
        ledger.update(seq, status="待确认发布", current_step="step1就绪", error="")
        ledger.log(seq, log_step, True,
                   f"[演练] {product['pid']} 图文上传+标题+话题"
                   f"{'' if skip_cart else '+挂车'}+自主声明就绪，未点发布")
        print("    [演练模式] 图文内容已就绪但未点发布（config.publish.confirm=false）")
        return {"pid": product["pid"], "vid": "", "dry_run": True, "type": "image"}

    btn = page.locator("button[class*='primary'][class*='fixed']").last
    btn.wait_for(state="visible", timeout=S_TIMEOUT)
    before_url = page.url
    gate = sp._hold_gate(page, account, ledger, cfg, product, "图文作品", log_step)
    if gate == "done":
        pass      # 主人已在浏览器里自行点发布成功，页面已离开发布页
    elif gate == "go":
        sp._click_publish_wait_verify(page, account, ledger, cfg, product,
                                      "图文作品", log_step, btn)
    else:
        sp.check_publish_verify(page, account, "图文作品", note=f"商品 {product['pid']}")
        watcher = sp.watch_publish_response(page)
        try:
            btn.click(timeout=S_TIMEOUT)
            for _ in range(40):
                page.wait_for_timeout(1000)
                sp.check_publish_verify(page, account, "图文作品", note=f"商品 {product['pid']}")
                sp.raise_if_publish_failed(watcher, account)
                if "/content/post/" not in page.url:
                    break
            else:
                sp.check_publish_verify(page, account, "图文作品", note=f"商品 {product['pid']}")
                sp.raise_if_publish_failed(watcher, account)
                hint = sp.publish_fail_hint(page, cfg, seq, "image")
                extra = f"（页面提示：{hint}）" if hint else ""
                raise RuntimeError(
                    f"点击发布后未离开发布页，可能发布失败{extra}: {page.url}")
        finally:
            watcher.close()

    vid = sp._grab_latest_vid(page, desc, exclude=used_vids)
    if vid:
        used_vids.add(vid)
    old = []
    try:
        import json as _json
        old = _json.loads((ledger.get(seq) or {}).get("published_video_ids") or "[]")
    except Exception:
        old = []
    import json as _json
    ledger.update(seq,
                  published_video_ids=_json.dumps(old + ([vid] if vid else [])),
                  status="已发布", current_step="step1完成", error="")
    if save_last:
        try:
            sp._save_last(seq, product["pid"], desc, tags, vid)
        except Exception:
            pass
    if lib:
        try:
            import copy_lib
            copy_lib.mark_used(cfg, lib["id"], seq, vid)
        except Exception as e:
            print(f"    [warn] 标记文案已用失败: {e}")
    ledger.log(seq, log_step, True,
               f"{product['pid']} 已发布(图文) vid={vid} 标题={desc}|"
               f"话题={' '.join(tags)} 引擎={engine} "
               f"url {before_url} -> {page.url}")
    return {"pid": product["pid"], "vid": vid, "dry_run": False, "type": "image"}


def run(page, account, ledger, cfg, products, skip_cart=False):
    """白天图文发布（按商品列表逐个发，异常跳过继续下一个；健康分不足/限额时
    置 step1_publish.health_low_hit 并停止该号后续发布，行为与视频流程一致）。"""
    results = []
    used_vids = set()
    for p in products:
        try:
            if not skip_cart:
                sp._check_health_quota(account, ledger)
            r = _publish_one(page, account, ledger, cfg, p, used_vids,
                             skip_cart=skip_cart, log_step="step1_image_publish")
            results.append(r)
        except sp.HealthQuotaError as e:
            sp.health_low_hit = True
            ledger.log(account["seq"], "step1_image_publish", False,
                       f"{p['pid']}: {e}")
            print(f"    [健康分限额] {p['pid']}: {str(e)[:200]}")
            break
        except sp.HealthLowError as e:
            sp.health_low_hit = True
            ledger.log(account["seq"], "step1_image_publish", False,
                       f"{p['pid']}: {e}")
            print(f"    [健康分不足] {p['pid']}: {str(e)[:200]}")
            break
        except sp.PublishVerifyError as e:
            sp.verify_hit = True
            ledger.log(account["seq"], "step1_image_publish", False,
                       f"{p['pid']}: {e}")
            print(f"    [需要验证码] {p['pid']}: {str(e)[:200]}")
            break
        except sp.HoldTimeoutError as e:
            # 人工确认模式：等待主人验证超时（未点发布/未等到结果），已企微通知
            print(f"    [人工确认超时] {p['pid']}: {str(e)[:200]}")
            break
        except sp.PublishRestrictedError as e:
            # 健康分不足/投稿功能受限（已打今晚受限标记）：停止本号后续发布
            sp.health_low_hit = True
            ledger.log(account["seq"], "step1_image_publish", False,
                       f"{p['pid']}: {e}")
            print(f"    [投稿受限] {p['pid']}: {str(e)[:240]}")
            break
        except Exception as e:
            ledger.log(account["seq"], "step1_image_publish", False,
                       f"{p['pid']}: {e}")
            print(f"    [失败] {p['pid']}（图文）: {str(e)[:300]}")
    return results


def publish_night(page, account, ledger, cfg, product, title=None):
    """【已停用】夜间补健康分旧「AI 商品图图文」发布入口。

    补健康分已改为只用养号素材库的内容（知识卡 / 自拍实拍），
    保留函数只为避免旧代码 import 报错，任何调用都直接拒绝。
    """
    raise RuntimeError("补健康分已停用旧的 AI 商品图方式（publish_night），请使用知识卡或实拍")
