# -*- coding: utf-8 -*-
"""公用工具: 专用 Chrome 启动、页面定位、选品清单(last_selected.json)读写"""
import json, os, time, urllib.request

# 本会话存在 HTTP_PROXY, 必须让 localhost/127.0.0.1 绕过代理, 否则 CDP(9222) 会 502
_no = os.environ.get("NO_PROXY", "")
for _h in ("127.0.0.1", "localhost", "::1"):
    if _h not in _no:
        _no = (_no + "," + _h) if _no else _h
os.environ["NO_PROXY"] = _no
os.environ["no_proxy"] = _no

CDP = "http://127.0.0.1:9222"
from paths import APP_DIR
HERE = APP_DIR
PROFILE = os.environ.get("XP_PROFILE") or os.path.join(HERE, "chrome-profile")
LAST_SELECTED = os.path.join(HERE, "last_selected.json")

# 百应选品广场 / 罗盘商品榜单
SELECT_URL = "https://buyin.jinritemai.com/dashboard/merch-picking-library"
COMPASS_URL = "https://compass.jinritemai.com/shop/chance/product-rank"

# ---- 罗盘插件(兄弟千川助手)自动加载 ----
# Chrome 137+ 品牌版彻底忽略 --load-extension，且 unpacked 扩展不随 profile 持久化，
# 唯一可靠的自动化途径是浏览器起来后用 CDP 的 Extensions.loadUnpacked 动态加载。
# 插件放 /data/xuanpin/extensions/罗盘插件（data 卷持久化，重建容器不丢）。
EXT_DIR = os.environ.get("COMPASS_EXT_DIR") or "/data/xuanpin/extensions/罗盘插件"


def ensure_extension(port, browser=None):
    """向指定 CDP 端口的浏览器加载罗盘插件（幂等，重复调用返回同一 id）。
    必须在浏览器就绪后、导航到罗盘页之前调用，content script 才会注入。
    失败只记录日志，绝不影响采集/发布主流程。返回扩展 id 或 None。

    browser: 已经连上的 Playwright Browser 对象。切号时调用方正处在
    sync_playwright() 上下文里，不能再嵌套一个 sync_playwright()（会报
    "It looks like you are using Playwright Sync API inside the asyncio loop"），
    所以直接复用外层连接开 CDP 会话；不传时才按旧方式自建。
    """
    if not os.path.isdir(EXT_DIR):
        return None
    try:
        if browser is not None:
            sess = browser.new_browser_cdp_session()
            r = sess.send("Extensions.loadUnpacked", {"path": EXT_DIR})
            ext_id = r.get("id") if isinstance(r, dict) else None
            log(f"[插件] 端口 {port} 已加载罗盘插件 id={ext_id}")
            return ext_id
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            b = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            try:
                sess = b.new_browser_cdp_session()
                r = sess.send("Extensions.loadUnpacked", {"path": EXT_DIR})
                ext_id = r.get("id") if isinstance(r, dict) else None
                log(f"[插件] 端口 {port} 已加载罗盘插件 id={ext_id}")
                return ext_id
            finally:
                b.close()   # 仅断开 CDP 连接，不关闭浏览器
    except Exception as e:
        log(f"[插件] 端口 {port} 加载罗盘插件失败: {type(e).__name__}: {str(e)[:150]}")
        return None

# 2026-11-25 选品广场改版：卡片锚点改为「加选品车」按钮
# （旧 data-react-components="SummaryCommodityCard" 已全部消失，
# index_module__card 类被大量非商品模块复用不可靠）
CARD_SEL = 'button.add-cart'

CHROME_CANDIDATES = [
    os.environ.get("XP_CHROME", ""),
    "/usr/bin/google-chrome-stable",
    "/usr/bin/google-chrome",
    "/opt/google/chrome/chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
]


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def cdp_alive(timeout=1.0):
    try:
        urllib.request.urlopen(f"{CDP}/json/version", timeout=timeout)
        return True
    except Exception:
        return False


def _chrome_exe():
    for p in CHROME_CANDIDATES:
        if p and os.path.exists(p):
            return p
    raise FileNotFoundError("未找到 chrome.exe, 可用环境变量 XP_CHROME 指定路径")


def clean_singletons(profile):
    """清理 Chrome profile 的残留锁文件(容器重建/异常退出后会导致 Chrome 静默退出)"""
    for f in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        p = os.path.join(profile, f)
        try:
            if os.path.lexists(p):
                os.remove(p)
        except OSError:
            pass


def ensure_chrome(start_url=SELECT_URL):
    """CDP 不通时用专用 profile 启动 Chrome(登录态已持久化)"""
    if cdp_alive():
        ensure_extension(9222)   # 浏览器已在跑也补一次(扩展不持久, 幂等)
        return True
    import subprocess
    exe = _chrome_exe()
    os.makedirs(PROFILE, exist_ok=True)
    clean_singletons(PROFILE)
    args = [exe, "--remote-debugging-port=9222", f"--user-data-dir={PROFILE}",
            "--no-first-run", "--no-default-browser-check",
            "--no-sandbox", "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled", "--window-size=1440,900",
            start_url]
    if os.name == "nt":
        DETACHED = 0x00000008 | 0x00000200   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        popen_kw = {"creationflags": DETACHED, "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL, "stdin": subprocess.DEVNULL}
    else:
        # Linux 容器: 输出写入 /data/logs/chrome.log, 失败原因可查
        logf = open(os.path.join(os.environ.get("PIPE_DATA_DIR", "/data"),
                                 "logs", "chrome.log"), "ab", buffering=0)
        popen_kw = {"start_new_session": True, "stdout": logf,
                    "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL}
    log(f"启动 Chrome: {exe} | profile={PROFILE} | DISPLAY={os.environ.get('DISPLAY')}")
    proc = subprocess.Popen(args, **popen_kw)
    for _ in range(120):          # 最长等 60 秒(NAS 冷启动较慢)
        time.sleep(0.5)
        if cdp_alive():
            log("Chrome 已自动启动(专用 profile)")
            ensure_extension(9222)   # CDP 就绪后加载罗盘插件(在业务导航前)
            return True
        if proc.poll() is not None:
            break
    # 失败诊断: 把 Chrome 的真实报错写进任务日志
    alive = proc.poll() is None
    log(f"x Chrome 启动失败 (调试端口 9222 未就绪, 进程{'仍在运行' if alive else '已退出'})")
    if os.name != "nt":
        try:
            clog = os.path.join(os.environ.get("PIPE_DATA_DIR", "/data"),
                                "logs", "chrome.log")
            with open(clog, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 1500))
                tail = f.read().decode("utf-8", "replace").strip()
            if tail:
                log("chrome.log 尾部 >>>\n" + tail)
            else:
                log("chrome.log 为空(Chrome 没有输出, 可能是启动即崩溃)")
        except Exception as e:
            log(f"读取 chrome.log 失败: {e}")
    return False


def count_sel(page, selector):
    try:
        return page.evaluate("(s) => document.querySelectorAll(s).length", selector)
    except Exception:
        return 0


def _auto_login_if_needed(ctx, pg):
    """百应页面若跳到登录页/抖音电商官网(掉线)，尝试手机号+短信验证码自动登录。
    返回 True=已登录且在百应后台页面。"""
    try:
        import buyin_login
        if buyin_login.is_buyin_page(pg.url):
            return buyin_login.wait_settled(pg, timeout=6) == "ok"
        if not buyin_login.is_buyin_gate(pg.url):
            return False
        log("检测到百应掉线（跳到登录页/官网），尝试手机号+验证码自动登录…")
        ok = buyin_login.ensure_buyin_login(ctx, pg)
        if ok:
            log("百应自动登录成功")
        else:
            log("百应自动登录未成功（可在界面点「一键自动登录百应」或扫码登录）")
        return ok
    except Exception as e:
        log(f"! 百应自动登录异常: {type(e).__name__} {str(e)[:120]}")
        return False


def find_page(ctx, key, url=None, wait_selector=None, timeout=30):
    """复用已开标签页(优先, 保留筛选状态); 没有则新开并等待渲染。
    百应页面若遇到登录页/官网跳转，会先尝试自动登录（手机号+短信验证码）。"""
    want_buyin = bool("buyin.jinritemai.com" in (url or ""))
    for pg in list(ctx.pages):
        if key in pg.url:
            try:
                pg.bring_to_front()
            except Exception:
                pass
            if want_buyin or "buyin.jinritemai.com" in (pg.url or ""):
                _auto_login_if_needed(ctx, pg)
            return pg
    if not url:
        return None
    pg = ctx.new_page()
    try:
        pg.goto(url, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        log(f"! 打开页面超时/异常: {e}")
    try:
        pg.bring_to_front()
    except Exception:
        pass
    if (want_buyin or "buyin.jinritemai.com" in (pg.url or "")) \
            and _auto_login_if_needed(ctx, pg):
        # 登录成功（模块已把页面带回选品广场）；若不是目标 url 再跳一次
        if url and url not in (pg.url or ""):
            try:
                pg.goto(url, wait_until="domcontentloaded", timeout=60000)
            except Exception:
                pass
    if wait_selector:
        end = time.time() + timeout
        while time.time() < end:
            if count_sel(pg, wait_selector) > 0:
                log(f"页面已就绪: {key} ({count_sel(pg, wait_selector)} 张卡片)")
                return pg
            if "login" in pg.url or "douyinec.com" in (pg.url or ""):
                if (want_buyin or "buyin.jinritemai.com" in (pg.url or "")) \
                        and _auto_login_if_needed(ctx, pg):
                    # 自动登录成功：回选品广场继续等卡片
                    if url:
                        try:
                            pg.goto(url, wait_until="domcontentloaded", timeout=60000)
                        except Exception:
                            pass
                    continue
                log("! 页面跳到了登录页, 请扫码登录后重跑")
                return pg
            time.sleep(1)
        log(f"! 等待页面渲染超时({timeout}s): {pg.url[:80]}")
    else:
        pg.wait_for_timeout(4000)
    return pg


# ---------- 选品清单(第1步 -> 第2步 的交接文件) ----------
def save_last_selected(ids, extra=None):
    data = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "ids": list(ids or [])}
    if extra:
        data.update(extra)
    with open(LAST_SELECTED, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return LAST_SELECTED


def read_last_selected():
    if not os.path.exists(LAST_SELECTED):
        return []
    try:
        with open(LAST_SELECTED, encoding="utf-8") as f:
            d = json.load(f)
        return [str(x) for x in (d.get("ids") or [])]
    except Exception:
        return []
