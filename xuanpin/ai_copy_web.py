# -*- coding: utf-8 -*-
"""网页版 AI 自动批量生成文案（DeepSeek / 豆包）。

设计目标：全程自动——采集完素材后，打开网页 AI，把「所有缺文案商品」
一次性问出去，抓回回复，按序号/商品ID自动入文案库。

平台靠选择器适配，任何一步失败都不会丢数据：抓到的原文会存到
<output_dir>/ai_copy_reply_<ts>.txt，可在面板「批量粘贴文案」里手动粘回。

用法：
    python ai_copy_web.py                      # 按设置(AI_WEB_PROVIDER)自动跑
    python ai_copy_web.py --provider deepseek  # 指定平台
    python ai_copy_web.py --login              # 只打开登录页，供 noVNC 扫码
    python ai_copy_web.py --status             # 打印登录态/配置状态
    python ai_copy_web.py --dry-run            # 只生成指令并打印，不打开浏览器

环境变量：
    AI_WEB_PROVIDER   deepseek / doubao（默认 deepseek）
    AI_WEB_AUTO      采集完成后是否自动跑：1=开 0=关（默认 0，避免误触发）
    AI_WEB_TIMEOUT   等待 AI 回复完成的秒数（默认 300）
"""
import argparse
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
APP_ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(APP_ROOT, "dymatrix"))

DATA = os.environ.get("XP_APP_DIR") or os.path.join("/data", "xuanpin")
PROFILE = os.environ.get("AI_WEB_PROFILE") or os.path.join(DATA, "ai-chrome-profile")

# 平台配置：URL + 多套选择器（按优先级尝试，抗改版）
PROVIDERS = {
    "deepseek": {
        "name": "DeepSeek",
        "url": "https://chat.deepseek.com/",
        "input": [
            "textarea#chat-input", "textarea[data-testid='chat-input']",
            "div[contenteditable='true']", "textarea[placeholder*='输入']",
            "textarea", "[contenteditable='true']",
        ],
        "send": [
            # 2026-12 DeepSeek 新版：发送按钮是 div[role=button]，无 button 标签/data-testid
            "div.ds-button--primary.ds-button--filled[role='button']",
            "[role='button'].ds-button--primary",
            "button[data-testid='send-button']", "a[data-testid='send-button']",
            "button:has-text('发送')", "div[aria-label*='发送']",
            "button[class*='send']", "[class*='send-btn']",
        ],
        "busy": [  # 出现这些=AI 正在生成，要等
            "button:has-text('停止生成')", "div:has-text('停止生成')",
            "[class*='stop']", "button[aria-label*='停止']",
            # 新版：生成中发送位变成"停止"按钮（ds-button 出现停止文案/图标）
            "[role='button'][class*='ds-button']:has-text('停止')",
        ],
        "reply": [
            "div[data-testid='message-text']", "div[class*='markdown']",
            "div[class*='assistant-message']", "div[class*='message-content']",
            "[class*='chat-message']",
        ],
        "logged_in": ["textarea", "div[contenteditable='true']", "[class*='chat-input']"],
    },
    "doubao": {
        "name": "豆包",
        "url": "https://www.doubao.com/chat/",
        "input": [
            "textarea#chat-input", "textarea[placeholder*='输入']",
            "div[contenteditable='true']", "[data-testid='chat_input_input']",
            "textarea", "[contenteditable='true']",
        ],
        "send": [
            "button[data-testid='chat_input_send_button']",
            # 豆包新版：输入区在半透明输入容器内，发送是 dbd-button--primary 图标按钮
            "button.dbd-button--primary", "[role='button'].dbd-button--primary",
            "button[aria-label*='发送']", "button:has-text('发送')",
            "[class*='send']", "[data-testid*='send']",
        ],
        "busy": [
            "button:has-text('停止生成')", "div:has-text('停止生成')",
            "[class*='stop']", "[data-testid*='stop']",
        ],
        "reply": [
            "div[data-testid*='message']", "div[class*='markdown']",
            "div[class*='message-content']", "[class*='assistant']",
        ],
        "logged_in": ["textarea", "div[contenteditable='true']", "[data-testid*='chat_input']"],
    },
}


def log(msg):
    print(f"[ai_copy_web] {msg}", flush=True)


# ---------------------------------------------------------------- 指令生成
def build_prompt(items):
    """items: [(pid, title), ...] -> 一次性批量生成指令。

    要求 AI 每个商品输出一行：`序号. 文案 #话题 #话题`，
    这样回复能被 batch_copy.import_pasted_bulk 直接按序号绑定入库。
    """
    lines = []
    for i, (pid, title) in enumerate(items, 1):
        t = (title or "").strip() or f"商品{pid}"
        lines.append(f"{i}. {t}")
    catalog = "\n".join(lines)
    return f"""你是抖音带货短视频文案策划。下面有 {len(items)} 个商品，请为【每一个】商品各写一条文案。

要求：
1. 严格按商品原来的序号输出，一个商品一行，格式为：`序号. 文案 #话题1 #话题2`，例如：`3. 出门回来第一件事就是找它 #收纳 #家居好物`。
2. 必须输出全部 {len(items)} 条，序号 1 到 {len(items)} 一条不漏，不要合并、不要省略。
3. 文案 12-30 字，口语化、有钩子（场景/人群/痛点/反差），像真人说话。
4. 禁止出现品牌名、店铺名、价格和促销词（官方/旗舰/正品/包邮/秒杀/性价比/划算/便宜/优惠），不要 emoji、引号、书名号。
5. 每条带 2-3 个中文话题，2-4 个字，必须和商品强相关、是抖音上真实存在的大话题。
6. 只输出文案行，不要任何解释、前言、总结，不要用 markdown 代码块。

商品清单：
{catalog}"""


# ---------------------------------------------------------------- 商品清单
def missing_products():
    """返回缺文案的商品 [(pid, title), ...]：来自文案库为 0 的商品池。"""
    import app_settings
    import copy_lib
    cfg = app_settings.load_config()
    stat = copy_lib.stats(cfg)          # {pid: (可用, 总数)}
    # 商品标题从选品表取
    titles = {}
    try:
        import product_meta
        s = cfg.get("selection_sheet") or ""
        if s and os.path.exists(s):
            titles = product_meta.load_all({"selection_sheet": s}) or {}
    except Exception:
        pass
    # 商品池：素材根目录(dymatrix 里叫 assets_root) + 选品表里的商品
    # 同时兼容 pipeline_settings 里的 xp_out_root（webui 选品侧路径）
    root = cfg.get("assets_root") or os.environ.get("XP_OUT_ROOT", "")
    pids = set()
    if root and os.path.isdir(root):
        for d in os.listdir(root):
            if d.isdigit() and os.path.isdir(os.path.join(root, d)):
                pids.add(d)
    pids.update(str(p) for p in titles.keys())
    # 文案库里已有记录的商品也算（避免漏掉已发过但素材被清的商品）
    pids.update(stat.keys())
    missing = []
    for pid in sorted(pids):
        avail = stat.get(pid, (0, 0))[0]
        if avail <= 0:
            title = (titles.get(pid) or {}).get("title", "") if isinstance(titles.get(pid), dict) else ""
            missing.append((pid, title))
    return cfg, missing


# ---------------------------------------------------------------- 浏览器
def _try_selectors(page, selectors, timeout=8000):
    """按优先级尝试选择器，返回第一个可用的 locator。"""
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=800):
                return loc
        except Exception:
            continue
    return None


def _launch_ctx(provider):
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    os.makedirs(PROFILE, exist_ok=True)
    # 上次异常退出/秒退会残留 Singleton 锁，导致 Chrome 静默启动失败(看起来像闪退)
    for f in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        p = os.path.join(PROFILE, f)
        try:
            if os.path.lexists(p):
                os.remove(p)
        except OSError:
            pass
    args = [
        "--no-sandbox", "--disable-dev-shm-usage",
        "--disable-blink-features=AutomationControlled",
        "--no-first-run", "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-notifications", "--disable-popup-blocking",
        "--password-store=basic",
        "--disable-features=TranslateUI,PasswordManagerOnboarding",
    ]
    ctx = pw.chromium.launch_persistent_context(
        user_data_dir=PROFILE, channel="chrome",
        headless=False, args=args,
        viewport={"width": 1440, "height": 900},
    )
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    return pw, ctx, page


def _is_logged_in(page, prov):
    """页面是否有输入框（有=已登录进对话界面；登录页通常没有）。"""
    return _try_selectors(page, prov["logged_in"], timeout=3000) is not None


def _grab_reply_text(page, prov):
    """抓最后一条 AI 回复的纯文本。"""
    for sel in prov["reply"]:
        try:
            locs = page.locator(sel)
            n = locs.count()
            if n <= 0:
                continue
            txt = (locs.nth(n - 1).inner_text() or "").strip()
            if txt and len(txt) >= 8:
                # 去掉常见的"复制/重新生成"按钮文字尾巴
                txt = re.sub(r"\n(复制|重新生成|点赞|点踩|分享|朗读)$", "", txt).strip()
                return txt
        except Exception:
            continue
    return ""


def _wait_done(page, prov, timeout):
    """等 AI 生成完成：busy 元素消失 + 回复文本稳定。"""
    deadline = time.time() + timeout
    last, stable = "", 0
    saw_busy = False
    while time.time() < deadline:
        busy = _try_selectors(page, prov["busy"], timeout=500)
        if busy is not None:
            saw_busy = True
            time.sleep(1.0)
            continue
        txt = _grab_reply_text(page, prov)
        if txt == last and txt:
            stable += 1
        else:
            stable = 0
        last = txt
        # 见过 busy 且现在不 busy，文本连续 3 次稳定 -> 认为完成
        if (saw_busy or stable >= 6) and stable >= 3 and txt:
            return txt
        time.sleep(1.0)
    return last


def run(provider=None, login_only=False, dry_run=False, timeout=None):
    provider = provider or os.environ.get("AI_WEB_PROVIDER", "deepseek").strip().lower()
    if provider not in PROVIDERS:
        raise SystemExit(f"未知平台 {provider}，可选：{', '.join(PROVIDERS)}")
    prov = PROVIDERS[provider]
    timeout = int(timeout or os.environ.get("AI_WEB_TIMEOUT", "300"))

    import app_settings
    cfg = app_settings.load_config()
    out_dir = cfg.get("output_dir") or app_settings.data_dir()
    os.makedirs(out_dir, exist_ok=True)

    cfg2, missing = missing_products()
    if not missing and not login_only:
        log("没有缺文案的商品，无需生成")
        return {"ok": True, "n": 0, "msg": "没有缺文案商品"}

    prompt = build_prompt(missing)
    log(f"平台={prov['name']}  缺文案商品={len(missing)}  指令长度={len(prompt)}")
    if dry_run:
        print("\n===== 生成指令（预览）=====\n")
        print(prompt)
        print("\n===== 指令结束 =====\n")
        return {"ok": True, "n": len(missing), "prompt": prompt}

    pw, ctx, page = _launch_ctx(provider)
    try:
        log(f"打开 {prov['url']}")
        page.goto(prov["url"], timeout=60000, wait_until="domcontentloaded")
        time.sleep(3)

        # 扫码登录模式：保持浏览器打开，轮询等待用户在 noVNC 里扫码，
        # 检测到登录成功(输入框出现)再退出并保存登录态。绝不能秒退——
        # 否则用户根本来不及扫码，看起来就是"网页一闪就没了"。
        if login_only:
            if _is_logged_in(page, prov):
                log("✅ 已登录（复用了上次的登录态），无需扫码")
                return {"ok": True, "msg": "logged_in", "provider": provider}
            login_wait = int(os.environ.get("AI_WEB_LOGIN_WAIT", "300"))
            log(f"⏳ 请在 noVNC 远程桌面扫码登录 {prov['name']}；"
                f"浏览器会保持打开，最多等 {login_wait} 秒")
            deadline = time.time() + login_wait
            while time.time() < deadline:
                time.sleep(2)
                try:
                    if page.is_closed():
                        log("浏览器窗口被关闭，登录结束")
                        return {"ok": False, "msg": "browser_closed", "provider": provider}
                except Exception:
                    return {"ok": False, "msg": "browser_closed", "provider": provider}
                if _is_logged_in(page, prov):
                    time.sleep(2)  # 让登录态(cookie)写入 profile
                    log("✅ 检测到登录成功，登录态已保存，下次自动复用")
                    return {"ok": True, "msg": "logged_in", "provider": provider}
            log("⏰ 等待扫码超时，浏览器即将关闭；请重新点「扫码登录 AI」")
            return {"ok": False, "msg": "login_timeout", "provider": provider}

        if not _is_logged_in(page, prov):
            log("⚠️ 未检测到登录态：请在 noVNC 里扫码登录 " + prov["name"])
            # 非 login_only：停在登录页，提示后再跑
            return {"ok": False, "msg": "need_login", "provider": provider}

        box = _try_selectors(page, prov["input"])
        if box is None:
            raise RuntimeError("找不到输入框（页面可能改版），已保存指令供手动复制")
        # 填入指令
        try:
            box.fill(prompt, timeout=8000)
        except Exception:
            box.click()
            page.keyboard.insert_text(prompt)
        time.sleep(0.5)
        # 发送按钮：新版是"填入内容后才出现"，给 3 秒轮询窗口
        send = None
        for _ in range(6):
            send = _try_selectors(page, prov["send"], timeout=500)
            if send is not None:
                break
            time.sleep(0.5)
        if send is not None:
            try:
                send.click(timeout=5000)
            except Exception:
                box.click()
                page.keyboard.press("Enter")   # 按钮点了没反应 → 回车兜底
        else:
            # 找不到按钮也别直接失败：DeepSeek/豆包都支持回车发送
            log("  ⚠️ 未找到发送按钮，改用回车发送（Enter）")
            box.click()
            page.keyboard.press("Enter")
        log("指令已发送，等待回复…")

        reply = _wait_done(page, prov, timeout)
        ts = time.strftime("%Y%m%d_%H%M%S")
        reply_file = os.path.join(out_dir, f"ai_copy_reply_{provider}_{ts}.txt")
        with open(reply_file, "w", encoding="utf-8") as f:
            f.write("===== 指令 =====\n" + prompt + "\n\n===== 回复 =====\n" + (reply or ""))
        log(f"回复已存原文: {reply_file} ({len(reply)} 字)")
        if not reply:
            return {"ok": False, "msg": "empty_reply", "reply_file": reply_file}

        # 自动入库：复用批量解析，按商品清单顺序/序号绑定
        import batch_copy
        pids = [p for p, _ in missing]
        titles = [t for _, t in missing]
        result = batch_copy.import_pasted_bulk(
            cfg, pids, titles, reply, dry_run=False)
        log(f"入库完成: {result['ok']} 条文案 / {result['matched']} 个商品")
        if result["unmatched"]:
            log(f"  {len(result['unmatched'])} 行未匹配（原文已存，可手动补）")
        return {"ok": result["ok"] > 0, "imported": result,
                "reply_file": reply_file, "provider": provider}
    except Exception as e:
        log(f"❌ 失败: {type(e).__name__}: {e}")
        # 失败也把指令存下来，至少能手动复制去网页问
        fallback = os.path.join(out_dir, f"ai_copy_prompt_{provider}_{time.strftime('%Y%m%d_%H%M%S')}.txt")
        with open(fallback, "w", encoding="utf-8") as f:
            f.write(prompt)
        log(f"指令已存: {fallback}（可在面板批量粘贴文案里手动粘回）")
        return {"ok": False, "msg": str(e), "prompt_file": fallback}
    finally:
        try:
            ctx.close()
        except Exception:
            pass
        try:
            pw.stop()
        except Exception:
            pass


def status():
    import app_settings
    cfg = app_settings.load_config()
    out_dir = cfg.get("output_dir") or app_settings.data_dir()
    provider = os.environ.get("AI_WEB_PROVIDER", "deepseek").strip().lower()
    _, missing = missing_products()
    info = {
        "provider": provider,
        "auto": os.environ.get("AI_WEB_AUTO", "0") == "1",
        "profile": PROFILE,
        "profile_exists": os.path.isdir(PROFILE),
        "output_dir": out_dir,
        "missing_products": len(missing),
    }
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return info


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", choices=list(PROVIDERS), default=None)
    ap.add_argument("--login", action="store_true", help="只打开登录页供扫码")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="只打印指令")
    ap.add_argument("--timeout", type=int, default=None)
    a = ap.parse_args()
    if a.status:
        status()
    else:
        run(provider=a.provider, login_only=a.login,
            dry_run=a.dry_run, timeout=a.timeout)
