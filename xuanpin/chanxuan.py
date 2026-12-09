# -*- coding: utf-8 -*-
"""蝉选(chanxuan.com)下载源: 商品ID搜索 -> 详情页创作灵感 -> 抖音视频列表
返回结构与罗盘视频列表对齐: [{"video_name": 标题, "author_name": 作者, "video_id": 抖音视频ID}]
罗盘配额用尽时作为第二种下载方式(解析/下载仍走 keeey 原画 API, 不消耗罗盘配额)。
"""
import json
import os
import re
import time

import wcommon

LIB_URL = "https://www.chanxuan.com/library/"
DETAIL_TAB = None          # 复用的详情标签页


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def ensure_page(ctx):
    """找到(或新建)蝉选标签页, 停在选品库"""
    global DETAIL_TAB
    for q in ctx.pages:
        if "chanxuan.com" in q.url and "/goods/" not in q.url:
            q.bring_to_front()
            if "/library" not in q.url:
                q.goto(LIB_URL, wait_until="domcontentloaded", timeout=60000)
                q.wait_for_timeout(6000)
            return q
    pg = ctx.new_page()
    pg.goto(LIB_URL, wait_until="domcontentloaded", timeout=60000)
    pg.wait_for_timeout(8000)
    return pg


# 蝉选页面偶发的遮挡弹窗: "无作者数据"提示/引导层/遮罩, 会盖住选品库搜索框
_OVERLAY_JS = """() => {
    const vis = e => {
        const s = getComputedStyle(e);
        if (s.display === 'none' || s.visibility === 'hidden') return false;
        if (parseFloat(s.opacity || '1') === 0) return false;
        const r = e.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    let n = 0;
    // 1) 先点弹窗的关闭按钮(X), 尽量走正常关闭
    const closers = ['.no-author-dialog-container .el-dialog__headerbtn',
                     '.no-author-dialog-container .el-dialog__close',
                     '.no-author-dialog-container .close',
                     '.el-dialog__wrapper .el-dialog__headerbtn'];
    for (const s of closers) {
        for (const el of document.querySelectorAll(s)) {
            if (vis(el)) { try { el.click(); n++; } catch (e) {} }
        }
    }
    // 2) 仍然可见的弹窗/遮罩直接移除(不处理会一直拦截点击)
    for (const s of ['.no-author-dialog-container', '.v-modal',
                     '.el-dialog__wrapper', '.el-message-box__wrapper']) {
        for (const el of [...document.querySelectorAll(s)]) {
            if (vis(el)) { try { el.remove(); n++; } catch (e) {} }
        }
    }
    if (n) { document.body.style.overflow = ''; }
    return n;
}"""


def _dismiss_overlays(page):
    """清掉蝉选页面上的遮挡弹窗, 返回清理个数(失败不影响主流程)"""
    try:
        return int(page.evaluate(_OVERLAY_JS) or 0)
    except Exception:
        return 0


def _search(page, kw):
    # 弹窗会拦截真实点击 -> 每次搜索前先清一遍
    if _dismiss_overlays(page):
        log("  蝉选: 已清理遮挡弹窗")
    # 站点有两个搜索框(顶栏全局 + 选品库页筛选), 只有选品库页内那个(最后一个)能刷新商品卡
    loc = page.locator("div.search-box:has(.search-btn) input[placeholder*='关键字']:visible")
    n = loc.count()
    if n:
        inp = loc.nth(n - 1)
    else:
        inp = page.locator("input[placeholder*='商品']:visible").first
    try:
        inp.click(timeout=8000)
    except Exception as e:
        # 仍被遮挡/不可见: 清弹窗后强制点击; 再不行用 JS 直接赋值(绕过命中检测)
        log(f"  蝉选: 搜索框点击受阻({type(e).__name__}), 清理后重试")
        _dismiss_overlays(page)
        try:
            inp.click(timeout=5000, force=True)
        except Exception:
            page.evaluate("""(kw) => {
                const els = [...document.querySelectorAll("div.search-box input[placeholder*='关键字']")]
                    .filter(e => e.getBoundingClientRect().width > 0);
                const el = els[els.length - 1] ||
                           document.querySelector("input[placeholder*='商品']");
                if (!el) return;
                el.focus(); el.value = kw;
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
            }""", str(kw))
    try:
        inp.fill(str(kw), timeout=5000)
    except Exception:
        pass
    page.wait_for_timeout(1200)
    btn = page.locator("div.search-box:has(.search-btn) .search-btn:visible")
    try:
        btn.nth(max(0, btn.count() - 1)).click(timeout=3000)
    except Exception:
        _dismiss_overlays(page)
        try:
            btn.nth(max(0, btn.count() - 1)).click(timeout=3000, force=True)
        except Exception:
            page.keyboard.press("Enter")
    page.wait_for_timeout(8000)


def _hijack_open(page):
    page.evaluate(
        "window.__cx = []; window.open = function(u){ window.__cx.push(String(u)); return null; }")


def _captured(page):
    try:
        return [u for u in page.evaluate("window.__cx || []") if u and "/goods/" in str(u)]
    except Exception:
        return []


def _click_card(page, idx):
    """点击可见商品卡(按位置排序第 idx 张), 返回是否点了"""
    return page.evaluate("""(idx) => {
        const cards = [...document.querySelectorAll('.inner-box')].filter(e => {
            if (!e.offsetParent) return false;
            const r = e.getBoundingClientRect();
            return r.width > 150 && r.width < 450 && r.height > 180 && r.top > 60 &&
                   e.textContent.includes('￥');
        });
        cards.sort((a, b) => {
            const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
            return (ra.top - rb.top) || (ra.left - rb.left);
        });
        if (idx >= cards.length) return false;
        cards[idx].scrollIntoView({block: 'center'});
        cards[idx].click();
        return true;
    }""", idx)


def _wait_captured(page, secs=6):
    for _ in range(int(secs * 2)):
        page.wait_for_timeout(500)
        urls = _captured(page)
        if urls:
            return urls
    return []


def _reset_tab(ctx):
    """复用/新建一个详情标签页"""
    global DETAIL_TAB
    if DETAIL_TAB is not None:
        try:
            DETAIL_TAB.close()
        except Exception:
            pass
    DETAIL_TAB = ctx.new_page()
    return DETAIL_TAB


def get_aweme_list(ctx, pid, title="", need=10, logfn=None):
    """商品ID -> 蝉选创作灵感视频列表。
    返回 (videos, desc, cover): videos 元素含 video_name/author_name/video_id/aweme_url
    cover 为商品主图URL(来自 getDetail, 可能为空); 失败时 videos=None, desc 为原因。"""
    cover = ""
    out = []
    try:
        page = ensure_page(ctx)
        # 1) 商品ID搜索
        _search(page, str(pid))
        _hijack_open(page)
        if not _click_card(page, 0):
            return None, "蝉选未搜到该商品", cover
        urls = _wait_captured(page, 6)
        if not urls:
            # 兜底: 按标题关键字搜, 逐张卡试(最多3张), 用 getDetail 的 product_id_ori 校验
            kw = re.sub(r"【[^】]*】", "", title or "").strip()[:12] or title[:12]
            if not kw:
                return None, "蝉选未搜到该商品(无标题可回退)", cover
            logfn and log(f"  蝉选ID未打开详情, 改标题搜索: {kw}")
            _search(page, kw)
            for idx in range(3):
                _hijack_open(page)
                if not _click_card(page, idx):
                    break
                urls = _wait_captured(page, 5)
                if urls:
                    break
            if not urls:
                return None, "蝉选未搜到该商品(标题回退也失败)", cover
        def capture_detail(path):
            """打开蝉选详情页并抓 awemes/getDetail 接口, 返回 (product_id_ori, cover, cap)"""
            cap = {"awemes": None, "detail": None, "headers": None}

            def on_resp(r):
                try:
                    u = r.url
                    if "/v2/product/detail/awemes" in u and cap["awemes"] is None:
                        cap["awemes"] = {"url": u, "body": r.text()}
                        try:
                            cap["headers"] = dict(r.request.headers)
                        except Exception:
                            pass
                    elif "/v1/product/detail/getDetail" in u and cap["detail"] is None:
                        cap["detail"] = r.text()
                except Exception:
                    pass

            tab = _reset_tab(ctx)
            tab.on("response", on_resp)
            tab.goto("https://www.chanxuan.com" + path, wait_until="domcontentloaded", timeout=60000)
            for _ in range(30):
                tab.wait_for_timeout(1000)
                if cap["awemes"] is not None and cap["detail"] is not None:
                    break
            ok_pid, _cover = "", ""
            try:
                d = json.loads(cap["detail"] or "{}")
                _dd = d.get("data") or {}
                ok_pid = str(_dd.get("product_id_ori") or "")
                _cover = _dd.get("cover") or ""     # 商品主图(抖音商品图, 与百应/罗盘同源)
            except Exception:
                pass
            return ok_pid, _cover, cap

        ok_pid, cover, cap = capture_detail(urls[0])
        if ok_pid != str(pid):
            # ID 搜到的第一张卡不是目标商品 -> 标题搜索逐卡尝试(最多4张)
            kw = re.sub(r"【[^】]*】", "", title or "").strip()[:12] or title[:12]
            if kw:
                logfn and log(f"  蝉选详情商品不符({ok_pid}), 改标题搜索: {kw}")
                _search(page, kw)
                for idx in range(4):
                    _hijack_open(page)
                    if not _click_card(page, idx):
                        break
                    u2 = _wait_captured(page, 5)
                    if not u2:
                        continue
                    ok_pid, cover, cap = capture_detail(u2[0])
                    if ok_pid == str(pid):
                        break
            if ok_pid != str(pid):
                return None, f"蝉选详情商品不符(打开的是 {ok_pid})", cover

        if cap["awemes"] is None:
            return None, "蝉选详情页没有创作灵感视频接口响应", cover

        def parse_list(body_text):
            try:
                j = json.loads(body_text)
                return ((j.get("data") or {}).get("list") or [])
            except Exception:
                return []

        items = parse_list(cap["awemes"]["body"])
        total = 0
        try:
            total = int(((json.loads(cap["awemes"]["body"]).get("data") or {})
                         .get("page_info") or {}).get("total_count") or 0)
        except Exception:
            pass

        # 翻页请求要在详情页里发(复用其登录态)。tab 必须取 DETAIL_TAB:
        # 旧版误用了 capture_detail 的局部变量 tab -> NameError 被静默吞掉,
        # 导致永远只拿到首页 5 条(接口 total_count 其实有几十条)
        tab = DETAIL_TAB
        need_total = max(20, need + 10)
        if total:
            need_total = min(need_total, total)
        logfn and log(f"  蝉选创作灵感: 首页 {len(items)} 条, 共 {total or '?'} 条")

        def fetch_page(page_no, size=None):
            from urllib.parse import urlparse, parse_qs, urlencode
            pr = urlparse(cap["awemes"]["url"])
            qs = parse_qs(pr.query)
            qs["page"] = [str(page_no)]
            if size:
                qs["size"] = [str(size)]
            u2 = f"{pr.scheme}://{pr.netloc}{pr.path}?{urlencode({k: v[0] for k, v in qs.items()})}"
            hdrs = {k: v for k, v in (cap["headers"] or {}).items()
                    if k.lower() not in ("host", "content-length")}
            res = tab.evaluate(
                """async (args) => { const r = await fetch(args[0],
                    {headers: args[1], credentials: 'include'});
                    return {s: r.status, t: await r.text()}; }""",
                [u2, hdrs])
            return parse_list(res.get("t") or "")

        if tab is None:
            logfn and log("  蝉选翻页跳过: 详情页已关闭")
        elif len(items) < need_total:
            # 服务端 size 最大只返回 10(传 50 也是 10), 用 50 一次拿满一组
            sz = None
            try:
                big = fetch_page(1, size=50)
                if len(big) > len(items):
                    items, sz = big, 50
            except Exception as e:
                logfn and log(f"  蝉选加大size失败: {type(e).__name__} {str(e)[:50]}")
            # 继续逐页翻, 直到凑够 need_total 或接口没有更多
            page_no = 2
            while len(items) < need_total and page_no <= 12:
                try:
                    more = fetch_page(page_no, size=sz)
                except Exception as e:
                    logfn and log(f"  蝉选翻页异常(page={page_no}): {type(e).__name__}")
                    break
                if not more:
                    break
                items.extend(more)
                logfn and log(f"  蝉选翻页 page={page_no} +{len(more)} (累计 {len(items)}/{total or '?'})")
                page_no += 1

        # 5) 归一化成罗盘视频列表结构
        seen = set()
        for it in items:
            aw = it.get("aweme_info") or {}
            au = (aw.get("aweme_id") or "")
            if not au or au in seen:
                continue
            seen.add(au)
            out.append({
                "video_name": (aw.get("aweme_title") or "").strip(),
                "author_name": ((it.get("author_info") or {}).get("nickname") or "").strip(),
                "video_id": au,
                "aweme_url": aw.get("aweme_url") or "",
                "digg_count": aw.get("digg_count"),
            })
        if not out:
            return None, "蝉选创作灵感无视频", cover
        return out, "蝉选创作灵感", cover
    except Exception as e:
        # 任何页面异常(弹窗遮挡/超时/结构变化)都不向外抛, 由调用方按"本商品失败"处理,
        # 不能因为一个商品把整轮下载打断
        msg = f"蝉选异常({type(e).__name__}): {str(e)[:80]}"
        logfn and log(f"  {msg}")
        return None, msg, cover
    finally:
        try:
            DETAIL_TAB.close()
        except Exception:
            pass
        globals()["DETAIL_TAB"] = None


def detail_cover(ctx):
    """(预留) 从蝉选详情页拿商品主图, 返回第一张图 URL 或空"""
    global DETAIL_TAB
    if DETAIL_TAB is None:
        return ""
    try:
        return DETAIL_TAB.evaluate("""() => {
            const imgs = [...document.querySelectorAll('img')]
                .map(e => e.src).filter(s => s && /chanmama|douyinpic/.test(s) && !/avatar|static-file/.test(s));
            return imgs[0] || '';
        }""")
    except Exception:
        return ""
