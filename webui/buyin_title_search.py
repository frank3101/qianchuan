# -*- coding: utf-8 -*-
"""选品广场搜索商品ID取标题（独立子进程运行）
用法: python buyin_title_search.py '["pid1","pid2"]'  → stdout JSON {pid: title}
"""
import os, sys, json
os.environ.setdefault("XP_PROFILE", "/data/xuanpin/chrome-profile")
os.environ.setdefault("DISPLAY", ":99")
sys.path.insert(0, "/app/xuanpin")
import wcommon

pids = json.loads(sys.argv[1])
out = {str(p): "" for p in pids}

if not wcommon.ensure_chrome():
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(0)

from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    b = p.chromium.connect_over_cdp(wcommon.CDP)
    ctx = b.contexts[0]
    page = ctx.new_page()
    try:
        page.goto(wcommon.SELECT_URL, timeout=30000, wait_until="domcontentloaded")
        page.wait_for_timeout(4000)
        # 百应掉线跳到登录页/官网时先自动登录（手机号+短信验证码），成功后回选品广场
        if wcommon._auto_login_if_needed(ctx, page):
            if "merch-picking" not in (page.url or ""):
                page.goto(wcommon.SELECT_URL, timeout=30000, wait_until="domcontentloaded")
                page.wait_for_timeout(4000)
        inp = page.locator("input[type='text'], input:not([type])").first
        for pid in pids:
            pid = str(pid)
            try:
                inp.fill(pid)
                page.keyboard.press("Enter")
                title = ""
                for _ in range(20):            # 最多 10s
                    page.wait_for_timeout(500)
                    body = page.evaluate("() => document.body.innerText")
                    # 双重确认：搜索标签已切换到本 pid + 结果区文案出现
                    if ("为你找到以下商品" in body) and ("搜索: " + pid) in body:
                        # 关键：标签先更新、结果列表后更新（竞态），
                        # 命中后再等 2s 让卡片渲染稳定，否则会拿到上一轮的卡片
                        page.wait_for_timeout(2000)
                        # 2026-11-25 页面改版：从卡片 React fiber 里取商品标题
                        # （旧 data-react-components 选择器已失效）
                        title = page.evaluate(r"""
() => {
  const btns = Array.from(document.querySelectorAll('button'))
    .filter(b => /选品车/.test(b.innerText || ''));
  for (const b of btns) {
    const fkey = Object.keys(b).find(k => k.startsWith('__reactFiber$'));
    let f = fkey ? b[fkey] : null;
    for (let hop = 0; hop < 16 && f; hop++) {
      const p = f.memoizedProps;
      if (p && p.item && p.item.product_id)
        return (p.item.base_model?.product_info?.name || '');
      f = f.return;
    }
  }
  return '';
}""") or title
                        break
                out[pid] = title
                print(f"[title-search] {pid} -> {title[:40] or '(没搜到)'}",
                      file=sys.stderr, flush=True)
            except Exception as e:
                print(f"[title-search] {pid} err: {e}", file=sys.stderr, flush=True)
    finally:
        try: page.close()
        except Exception: pass

print(json.dumps(out, ensure_ascii=False))
