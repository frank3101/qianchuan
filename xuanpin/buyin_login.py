# -*- coding: utf-8 -*-
"""巨量百应（达人工作台）掉线自动登录：手机号 + 短信验证码（PhoneHub 取短信）

触发：
  - xuanpin 采集/下载/选品车 打开百应页面发现跳到登录页时自动调用
    （wcommon.find_page / buyin_login.ensure_buyin_login）
  - Web 界面「源素材获取 → 环境检测」点「一键自动登录百应」
  - 命令行: python buyin_login.py [--force] [--status]

配置保存于 /data/xuanpin/buyin_login.json（与 chrome-profile 同目录，重建容器不丢）:
  {"enabled": true, "phone": "17359972827", "device": "B01",
   "hub_url": "https://192.168.31.200:16666", "hub_password": "..."}

登录流程（2027-01 实测页面）:
  1. 打开 https://buyin.jinritemai.com/mpa/account/login?log_out=1&type=24
  2. 扫码模式 → 点右上角切手机登录 (div.login-switcher--qrPhone) 出现手机号/验证码表单
  3. 填 input[name=mobile] → 勾选协议 input.auxo-checkbox-input
  4. 点 div.account-center-code-captcha「发送验证码」
  5. 轮询 PhoneHub /api/sms/<serial> 取最新一条抖音/百应验证码短信
  6. 填 input[name=mobilecaptcha] → 点 button.account-center-action-button 登录
  7. 回选品广场确认已登录（出现加购按钮 .add-cart）
"""
import os
import sys
import json
import time
import re
import ssl
import math
import random
import contextlib
import urllib.request
import urllib.parse

# 容器内默认数据目录（与采集浏览器 chrome-profile 同目录）
if os.path.isdir("/data/xuanpin"):
    os.environ.setdefault("XP_PROFILE", "/data/xuanpin/chrome-profile")
    os.environ.setdefault("XP_DATA_DIR", "/data/xuanpin")

HERE = os.path.dirname(os.path.abspath(__file__))
LOGIN_URL = "https://buyin.jinritemai.com/mpa/account/login?log_out=1&type=24"
SELECT_URL = "https://buyin.jinritemai.com/dashboard/merch-picking-library"
DEFAULT_HUB = "https://192.168.31.200:16666"

DEFAULTS = {
    "enabled": True,
    "phone": "",
    "device": "",
    "hub_url": DEFAULT_HUB,
    "hub_password": "",
    "code_timeout": 120,   # 等短信超时（秒）
    "poll": 2.5,           # 轮询短信间隔（秒）
}


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] [百应自动登录] {msg}", flush=True)


_ALERTED = {"ts": 0.0}


def notify(msg):
    """企业微信告警（失败不影响主流程；10 分钟内只发一次，避免并发子进程刷屏）"""
    now = time.time()
    if now - _ALERTED["ts"] < 600:
        return
    _ALERTED["ts"] = now
    try:
        webui_dir = os.path.join(os.path.dirname(HERE), "webui")
        if webui_dir not in sys.path:
            sys.path.insert(0, webui_dir)
        import wecom
        r = wecom.send_text(msg)
        log(f"[企微] 告警已推送: {str(r)[:60]}")
    except Exception as e:
        log(f"[企微] 告警推送失败: {type(e).__name__} {str(e)[:60]}")


# ---------------- 配置 ----------------
def data_dir():
    """配置/锁文件目录 = chrome-profile 的上级（/data/xuanpin）"""
    env = os.environ.get("XP_DATA_DIR", "").strip()
    if env:
        return env
    prof = os.environ.get("XP_PROFILE", "").strip()
    if prof:
        return os.path.dirname(os.path.abspath(prof))
    try:
        import paths
        return paths.APP_DIR
    except Exception:
        return HERE


def cfg_path():
    return os.path.join(data_dir(), "buyin_login.json")


def load_cfg():
    c = dict(DEFAULTS)
    p = cfg_path()
    try:
        if os.path.isfile(p):
            d = json.load(open(p, encoding="utf-8"))
            if isinstance(d, dict):
                for k in DEFAULTS:
                    if k in d:
                        c[k] = d[k]
    except Exception:
        pass
    if not c.get("hub_password"):
        c["hub_password"] = os.environ.get("HUB_PASSWORD", "")
    return c


def save_cfg(c):
    p = cfg_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    out = {k: c.get(k, DEFAULTS[k]) for k in DEFAULTS}
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)
    return p


# ---------------- PhoneHub 短信 ----------------
def _hub_get(cfg, path, timeout=40):
    url = str(cfg.get("hub_url") or DEFAULT_HUB).rstrip("/") + path
    sep = "&" if "?" in url else "?"
    url += sep + "token=" + urllib.parse.quote(str(cfg.get("hub_password") or ""))
    ctx = ssl._create_unverified_context()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx))
    with opener.open(urllib.request.Request(url), timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def list_devices(cfg=None, timeout=15):
    """PhoneHub 设备列表 [{label, serial, online, state}]，按编号排序"""
    cfg = cfg or load_cfg()
    st = _hub_get(cfg, "/api/state", timeout=timeout)
    out = []
    for d in st.get("devices") or []:
        out.append({
            "label": str(d.get("label") or ""),
            "serial": str(d.get("serial") or ""),
            "state": str(d.get("state") or ""),
            "online": d.get("state") == "device",
        })
    out.sort(key=lambda x: x["label"])
    return out


def read_sms(cfg, serial, timeout=30):
    r = _hub_get(cfg, "/api/sms/" + urllib.parse.quote(serial, safe=""),
                 timeout=timeout)
    return r.get("sms") or []


def _hub_shell(cfg, serial, cmd, timeout=30):
    """通过 PhoneHub /api/shell 在手机上执行 adb shell 命令，返回输出文本"""
    url = str(cfg.get("hub_url") or DEFAULT_HUB).rstrip("/") + "/api/shell"
    sep = "&" if "?" in url else "?"
    url += sep + "token=" + urllib.parse.quote(str(cfg.get("hub_password") or ""))
    body = json.dumps({"serials": [serial], "command": cmd}).encode("utf-8")
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": "application/json"})
    ctx = ssl._create_unverified_context()
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx))
    with opener.open(req, timeout=timeout) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
    res = d.get("results") or {}
    if isinstance(res, dict):
        return str(res.get(serial) or "")
    return ""


_NOTIF_CMD = ('dumpsys notification --noredact 2>/dev/null | grep -E '
              '"NotificationRecord\\(|pkg=com\\.android\\.mms|when=|tickerText=|android\\.text=String"')


def read_sms_notif(cfg, serial, timeout=30):
    """读手机通知栏里的短信通知（返回结构与 read_sms 相同：id/date/address/body）。
    OPPO/ColorOS 的「验证码安全保护」会把抖音等验证码短信从短信库隔离（content://sms 读不到），
    只在通知栏出现，必须从 dumpsys notification 里取。"""
    out = _hub_shell(cfg, serial, _NOTIF_CMD, timeout=timeout)
    rows = []
    cur = None

    def flush():
        if not cur or not cur.get("mms"):
            return
        txt = cur.get("ticker") or ""
        if not txt:
            txt = ((cur.get("title") or "") + " " + (cur.get("text") or "")).strip()
        txt = txt.replace("\\n", " ").strip()
        if not any(k in txt for k in ("验证码", "校验码", "动态码")):
            return
        when = int(cur.get("when") or 0)
        rows.append({"id": "notif:%d:%s" % (when, txt[:24]),
                     "date": when, "address": "通知栏", "body": txt})

    for line in out.splitlines():
        s = line.strip()
        if s.startswith("NotificationRecord("):
            flush()
            cur = {"mms": "pkg=com.android.mms" in s}
            continue
        if cur is None or not cur.get("mms"):
            continue
        if s.startswith("when="):
            try:
                cur["when"] = int(s.split("=", 1)[1].strip())
            except Exception:
                pass
        elif s.startswith("tickerText="):
            cur["ticker"] = s.split("=", 1)[1].strip()
        elif s.startswith("android.text=String ("):
            v = s[len("android.text=String ("):]
            if v.endswith(")"):
                v = v[:-1]
            cur["text"] = v.strip()
        elif s.startswith("android.title=String ("):
            v = s[len("android.title=String ("):]
            if v.endswith(")"):
                v = v[:-1]
            cur["title"] = v.strip()
    flush()
    rows.sort(key=lambda r: int(r.get("date") or 0), reverse=True)
    return rows


def read_sms_all(cfg, serial, timeout=30):
    """短信库 + 通知栏 合并（去重，按时间倒序）。ColorOS 验证码保护会用得上通知栏。"""
    out, seen = [], set()
    for fn in (read_sms, read_sms_notif):
        try:
            got = fn(cfg, serial)
        except Exception:
            continue
        for x in got or []:
            k = str(x.get("id") or "")
            if k in seen:
                continue
            seen.add(k)
            out.append(x)
    out.sort(key=lambda r: int(r.get("date") or 0), reverse=True)
    return out


def pick_device(devices, want):
    want = str(want or "").strip()
    if not want:
        return None
    wl = want.lower()
    for d in devices:
        if (d["label"] or "").lower() == wl or (d["serial"] or "").lower() == wl:
            return d
    return None


_RE_CODE1 = re.compile(r"(?:验证码|校验码|动态码|登录码)[^0-9]{0,12}(\d{4,6})")
_RE_CODE2 = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def extract_code(rows, since_ms, seen):
    """从短信列表中找新到的登录验证码（只认本次发送之后的短信）"""
    for x in sorted(rows, key=lambda r: int(r.get("date") or 0), reverse=True):
        rid = str(x.get("id") or "")
        if rid and rid in seen:
            continue
        dt = int(x.get("date") or 0)
        if dt < since_ms - 8000:
            continue
        body = str(x.get("body") or "")
        if not any(k in body for k in ("验证码", "校验码", "动态码")):
            continue
        if not any(k in body for k in ("抖音", "百应", "巨量", "登录", "电商")):
            continue
        m = _RE_CODE1.search(body) or _RE_CODE2.search(body)
        if m:
            return m.group(1), x
    return None, None


# ---------------- 浏览器登录流程 ----------------
def is_login_url(u):
    u = u or ""
    if "buyin.jinritemai.com" in u:
        return "/login" in u or "account/login" in u or "/mpa/account" in u
    # 百应掉线会被踢到抖音电商官网(douyinec.com)或抖音授权页
    if "douyinec.com" in u or "open.douyin.com/platform/oauth" in u:
        return True
    return "/login" in u or "oauth" in u


def is_buyin_page(u):
    """当前是否在百应后台页面（非登录页/官网/授权页）"""
    u = u or ""
    return "buyin.jinritemai.com" in u and not is_login_url(u)


def is_buyin_gate(u):
    """百应掉线态：登录页 / 抖音电商官网 douyinec.com / 抖音授权页"""
    u = u or ""
    return is_login_url(u) or "douyinec.com" in u or "douyin.com" in u


def wait_settled(page, timeout=8.0):
    """等页面安定下来再判断百应登录态（掉线时先加载百应壳，约 4s 后才跳回官网）。
    返回 "ok"（百应后台，商品卡片已出现或稳定停留）/ "gate"（登录页/官网/授权页）。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        u = page.url or ""
        if is_buyin_gate(u):
            # 短确认，避免跳转中的瞬时状态
            page.wait_for_timeout(350)
            if is_buyin_gate(page.url):
                return "gate"
            continue
        if is_buyin_page(u):
            try:
                if page.locator("button.add-cart").count() > 0:
                    return "ok"
            except Exception:
                pass
            if time.time() - t0 >= 5.0 and is_buyin_page(page.url):
                return "ok"
        page.wait_for_timeout(400)
    return "ok" if is_buyin_page(page.url) else "gate"


def _visible(page, sel):
    try:
        loc = page.locator(sel).first
        return loc.count() > 0 and loc.is_visible()
    except Exception:
        return False


def _wait_visible(page, sel, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        if _visible(page, sel):
            return True
        page.wait_for_timeout(300)
    return False


def _page_text(page):
    try:
        return page.evaluate("document.body ? document.body.innerText : ''") or ""
    except Exception:
        return ""


def _captcha_hint(page):
    """页面上是否出现滑块/安全验证类提示（需人工处理的信号）"""
    txt = _page_text(page)
    for kw in ("拖动滑块", "请完成安全验证", "请完成下列验证", "点击完成验证",
               "滑块验证", "请完成验证", "安全验证"):
        if kw in txt:
            return kw
    # verifycenter 验证码 iframe 可见时也算
    try:
        for fr in page.frames:
            if "verifycenter" in (fr.url or "") or "nocaptcha" in (fr.url or ""):
                el = fr.frame_element()
                bb = el.bounding_box()
                if bb and bb.get("width", 0) > 80 and bb.get("height", 0) > 60:
                    return "verify_frame"
    except Exception:
        pass
    return ""


# ---------------- 滑块安全验证（拖动拼图盾牌） ----------------
def _captcha_frame(page):
    """返回可见的滑块验证 iframe（含 #vc_captcha_box）；没有返回 None"""
    for fr in page.frames:
        if fr == page.main_frame:
            continue
        try:
            ok = fr.evaluate(
                "() => { const e=document.querySelector('#vc_captcha_box');"
                " if(!e) return false; const r=e.getBoundingClientRect();"
                " return r.width>0 && r.height>0; }")
        except Exception:
            continue
        if ok:
            return fr
    return None


def _fetch_img(url, timeout=15):
    import cv2
    import numpy as np
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Referer": "https://buyin.jinritemai.com/"})
    with opener.open(req, timeout=timeout) as r:
        data = r.read()
    arr = np.frombuffer(data, dtype=np.uint8)
    return cv2.imdecode(arr, cv2.IMREAD_UNCHANGED)


def _find_piece_offset(bg, pc, y_hint=None):
    """模板匹配：拼图块(透明 PNG) 在背景图中的位置，返回 (x0,y0,score)"""
    import cv2
    import numpy as np
    a = pc[:, :, 3]
    rgb = pc[:, :, :3].astype(np.float32)
    m = (a > 200).astype(np.uint8)
    core = cv2.erode(m, np.ones((3, 3), np.uint8), iterations=2)   # 去掉白描边，取内部图像
    mask = core[:, :, None].repeat(3, axis=2).astype(np.float32)
    bgf = bg[:, :, :3].astype(np.float32)
    R = cv2.matchTemplate(bgf, rgb, cv2.TM_CCOEFF_NORMED, mask=mask)
    R = np.nan_to_num(R, nan=-1.0, posinf=-1.0, neginf=-1.0)
    if y_hint is not None:
        ya = max(0, int(round(y_hint)) - 4)
        yb = min(R.shape[0], int(round(y_hint)) + 5)
        if yb > ya:
            sub = R[ya:yb]
            _, mx, _, loc = cv2.minMaxLoc(sub)
            return loc[0], ya + loc[1], float(mx)
    _, mx, _, loc = cv2.minMaxLoc(R)
    return loc[0], loc[1], float(mx)


def _tx_of(transform):
    """解析 matrix(a,b,c,d,tx,ty) 的 tx"""
    s = str(transform or "")
    if s.startswith("matrix"):
        try:
            parts = s[s.find("(") + 1:s.find(")")].split(",")
            return float(parts[4])
        except Exception:
            pass
    return 0.0


def _x_test_drag(page, fr, btn, dx, log=log):
    """用 XTEST 注入真实 X11 鼠标事件拖动滑块（与真人鼠标在浏览器看来一致）。
    实测 CDP(page.mouse.*) 合成的拖动会被抖音风控判「操作过快[5014][502]」，XTEST 能通过。
    返回 True/False；环境不支持 XTEST 时返回 None（调用方退回 CDP 拖动）。"""
    try:
        from Xlib import X, display as _xd
        from Xlib.ext import xtest
    except Exception:
        return None
    try:
        os.environ.setdefault("DISPLAY", ":99")
        d = _xd.Display()
        root = d.screen().root
    except Exception as e:
        log("XTEST 连接 X 显示失败（退回普通拖动）: " + str(e)[:60])
        return None

    def xmove(x, y):
        xtest.fake_input(d, X.MotionNotify, detail=0, root=root,
                         x=int(round(x)), y=int(round(y)))
        d.sync()

    def xbtn(press):
        xtest.fake_input(d, X.ButtonPress if press else X.ButtonRelease, 1, root=root)
        d.sync()

    try:
        fbb = fr.frame_element().bounding_box()
        win = page.evaluate("() => ({sx: window.screenX, sy: window.screenY,"
                            " ow: outerWidth, oh: outerHeight, iw: innerWidth, ih: innerHeight})")
    except Exception as e:
        log("XTEST 取坐标失败: " + str(e)[:80])
        return None
    if not fbb:
        return None
    # 页面坐标 → 窗口客户区 → 屏幕坐标（Xvfb 根窗口）
    tx = win["sx"] + (win["ow"] - win["iw"]) / 2.0 + fbb["x"] + btn["x"] + btn["w"] / 2.0
    ty = win["sy"] + (win["oh"] - win["ih"]) + fbb["y"] + btn["y"] + btn["h"] / 2.0
    t0 = time.time()
    try:
        # 先把指针分两段挪到滑块按钮上
        xmove(tx - random.randint(24, 40), ty - random.randint(4, 10))
        time.sleep(random.uniform(0.06, 0.12))
        xmove(tx, ty)
        time.sleep(random.uniform(0.12, 0.26))
        xbtn(True)
        time.sleep(random.uniform(0.06, 0.14))
        # 真人拖 100~200px 约 0.8~1.4s
        total = random.uniform(0.85, 1.40)
        steps = random.randint(28, 42)
        for i in range(1, steps + 1):
            u = i / float(steps)
            # 起步略缓、中段平稳、末段减速到 100%
            if u < 0.15:
                p = 0.06 * (u / 0.15) ** 1.5
            elif u < 0.86:
                p = 0.06 + 0.92 * ((u - 0.15) / 0.71) ** 0.95
            else:
                p = 0.98 + 0.02 * (1.0 - math.cos((u - 0.86) / 0.14 * math.pi / 2))
            xmove(tx + dx * min(p, 1.0), ty + random.uniform(-1.1, 1.1))
            time.sleep(max(0.006, total / steps * random.uniform(0.70, 1.35)))
        time.sleep(random.uniform(0.04, 0.10))
        xbtn(False)
        log(f"滑块拖动完成(XTEST): dx={dx:.1f}px 用时{time.time() - t0:.1f}s")
        return True
    except Exception as e:
        log("XTEST 拖动异常: " + str(e)[:100])
        try:
            xbtn(False)
        except Exception:
            pass
        return False


def _slider_drag(page, fr, btn, dx, log=log):
    """拖动滑块：优先 XTEST 真实 X11 输入（能过风控），不可用时退回 CDP 合成鼠标事件"""
    r = _x_test_drag(page, fr, btn, dx, log=log)
    if r is not None:
        return r
    return _cdp_slider_drag(page, fr, btn, dx, log=log)


def _cdp_slider_drag(page, fr, btn, dx, log=log):
    """在页面上模拟人手拖动滑块按钮，水平移动 dx 像素（CDP 合成事件；可能被风控判机器）"""
    try:
        fbb = fr.frame_element().bounding_box()
    except Exception:
        fbb = None
    if not fbb:
        log("取验证框位置失败")
        return False
    sx = fbb["x"] + btn["x"] + btn["w"] / 2.0
    sy = fbb["y"] + btn["y"] + btn["h"] / 2.0
    t0 = time.time()
    try:
        # 先把鼠标分几段移到滑块上（不瞬移）
        page.mouse.move(sx - random.randint(40, 90), sy + random.randint(-8, 8))
        page.wait_for_timeout(random.randint(100, 200))
        page.mouse.move(sx, sy, steps=random.randint(4, 8))
        page.wait_for_timeout(random.randint(150, 300))
        page.mouse.down()
        page.wait_for_timeout(random.randint(120, 240))   # 按下后短暂停顿
        # 真人拖 150~200px 一般 0.7~1.4s；太慢/太快都可能被风控
        total_ms = random.randint(850, 1500)
        steps = random.randint(28, 44)
        pause_steps = {random.randint(int(steps * 0.58), int(steps * 0.78))}
        base_ms = total_ms / float(steps)
        for i in range(1, steps + 1):
            u = i / float(steps)
            # 速度曲线：起步略迟缓（前 15% 走约 6%），中段平稳，末段减速收尾到 100%
            if u < 0.15:
                p = 0.06 * (u / 0.15) ** 1.5
            elif u < 0.86:
                p = 0.06 + 0.92 * ((u - 0.15) / 0.71) ** 0.95
            else:
                p = 0.98 + 0.02 * (1.0 - math.cos((u - 0.86) / 0.14 * math.pi / 2))
            x = sx + dx * min(p, 1.0)
            y = sy + random.uniform(-1.4, 1.4) + 0.8 * math.sin(u * 6.0)
            page.mouse.move(x, y, steps=1)
            page.wait_for_timeout(max(6, int(base_ms * random.uniform(0.70, 1.35))))
            if i in pause_steps:
                page.wait_for_timeout(random.randint(40, 110))
        page.wait_for_timeout(random.randint(60, 140))
        page.mouse.up()
        log(f"滑块拖动完成: dx={dx:.1f}px 用时{time.time() - t0:.1f}s")
        return True
    except Exception as e:
        log("拖动滑块异常: " + str(e)[:100])
        try:
            page.mouse.up()
        except Exception:
            pass
        return False


def _solve_slider_captcha(page, fr, log=log):
    """识别并拖动滑块，返回 True/False（是否已通过）"""
    try:
        import cv2  # noqa: F401
        import numpy as np  # noqa: F401
    except Exception as e:
        log("缺少图像处理库 cv2/numpy，无法自动过滑块: " + str(e)[:80])
        return False
    # 等验证图片加载完整
    for _ in range(20):
        try:
            ready = fr.evaluate(
                "() => { const b=document.querySelector('#captcha_verify_image');"
                " const p=document.querySelector('#captcha-verify_img_slide');"
                " return !!(b && p && b.complete && b.naturalWidth>0 && p.complete && p.naturalWidth>0); }")
        except Exception:
            ready = False
        if ready:
            break
        page.wait_for_timeout(250)
    try:
        info = fr.evaluate("""() => {
          const r = el => { if(!el) return null; const b=el.getBoundingClientRect(); return {x:b.x,y:b.y,w:b.width,h:b.height}; };
          const bg = document.querySelector('#captcha_verify_image');
          const pc = document.querySelector('#captcha-verify_img_slide');
          const wrap = document.querySelector('.captcha-verify-image-slide-wrapper');
          const drag = document.querySelector('.dragger-item');
          const btn = document.querySelector('.captcha-slider-btn');
          return {bg: r(bg), pc: r(pc), btn: r(btn),
                  wrapTop: wrap ? parseFloat(getComputedStyle(wrap).top) : 0,
                  wrapTf: wrap ? getComputedStyle(wrap).transform : '',
                  dragTf: drag ? getComputedStyle(drag).transform : '',
                  bgSrc: bg ? bg.src : '', pcSrc: pc ? pc.src : '',
                  bgNat: bg ? [bg.naturalWidth, bg.naturalHeight] : [0,0],
                  pcNat: pc ? [pc.naturalWidth, pc.naturalHeight] : [0,0]};
        }""")
    except Exception as e:
        log("读取滑块元素失败: " + str(e)[:100])
        return False
    if not info or not info.get("bgSrc") or not info.get("pcSrc") or not info.get("btn"):
        log("滑块元素不完整（可能是其他验证类型）")
        return False
    try:
        bg = _fetch_img(info["bgSrc"])
        pimg = _fetch_img(info["pcSrc"])
    except Exception as e:
        log("下载验证图片失败: " + str(e)[:100])
        return False
    if bg is None or pimg is None or pimg.ndim < 3 or pimg.shape[2] < 4:
        log("验证图片解析失败")
        return False
    bg_w_disp = float(info["bg"]["w"] or 340)
    bg_nat = info.get("bgNat") or [552, 344]
    scale = bg_w_disp / float(bg_nat[0] or 552)
    y_hint = (float(info.get("wrapTop") or 0)) / scale
    try:
        x0, y0, score = _find_piece_offset(bg, pimg, y_hint=y_hint)
    except Exception as e:
        log("模板匹配失败: " + str(e)[:100])
        return False
    dx_target = x0 * scale
    cur = _tx_of(info.get("wrapTf")) or _tx_of(info.get("dragTf"))
    delta = dx_target - cur
    log(f"滑块识别: 目标x0={x0}px(匹配分{score:.2f}) 需拖动 {dx_target:.1f}px "
        f"当前{cur:.1f}px → 拖 {delta:.1f}px")
    if delta < 3:
        log("滑块已停在末端，需刷新验证图后再试")
        return False
    ok = _slider_drag(page, fr, info["btn"], delta, log=log)
    if not ok:
        return False
    # 等验证结果：通过则验证框消失；失败会出现「操作过快 / 验证失败」等提示
    end = time.time() + 6
    while time.time() < end:
        page.wait_for_timeout(400)
        if _captcha_frame(page) is None:
            return True
        try:
            txt = fr.evaluate("document.body ? document.body.innerText : ''") or ""
        except Exception:
            txt = ""
        if any(k in txt for k in ("操作过快", "验证失败", "验证未通过", "拼图未对齐",
                                  "请重试", "再试一次", "错误")):
            log("滑块验证未通过: " + " ".join(txt.split())[:80])
            return False
    return _captcha_frame(page) is None


def _refresh_captcha(page, fr, log=log):
    """点验证框左下角「刷新」换一张新图并复位滑块；返回（可能重建后的）iframe 或 None"""
    def _src():
        try:
            return fr.evaluate(
                "() => { const e=document.querySelector('#captcha_verify_image');"
                " return e ? e.src : ''; }")
        except Exception:
            return ""
    old = _src()
    ok = False
    try:
        ok = bool(fr.evaluate("""() => {
          const r = document.querySelector('.vc-captcha-refresh');
          if (!r) return false;
          const b = r.getBoundingClientRect();
          if (b.width <= 0) return false;
          r.click();
          return true; }"""))
    except Exception:
        ok = False
    if not ok:
        # 退而用真实鼠标点击「刷新」
        try:
            fbb = fr.frame_element().bounding_box()
            bb = fr.evaluate("""() => { const r=document.querySelector('.vc-captcha-refresh');
              if(!r) return null; const b=r.getBoundingClientRect();
              return {x:b.x,y:b.y,w:b.width,h:b.height}; }""")
            if fbb and bb:
                cx = fbb["x"] + bb["x"] + bb["w"] / 2.0
                cy = fbb["y"] + bb["y"] + bb["h"] / 2.0
                page.mouse.move(cx, cy)
                page.wait_for_timeout(random.randint(100, 220))
                page.mouse.click(cx, cy)
        except Exception as e:
            log("点击刷新异常: " + str(e)[:80])
    end = time.time() + 6
    while time.time() < end:
        page.wait_for_timeout(300)
        now = _src()
        if now and now != old:
            break
    page.wait_for_timeout(600)
    return _captcha_frame(page)


def _pass_captcha_if_any(page, max_attempts=3, log=log):
    """如果弹出滑块验证就尝试自动过；没有验证或通过返回 True"""
    fr = _captcha_frame(page)
    if fr is None:
        return True
    try:
        # 后台标签页里 Chrome 会把输入事件节流到约 1s/次，拖动会被拉长几十秒，必须先置前
        page.bring_to_front()
    except Exception:
        pass
    # 人看到验证框后不会立刻拖：先停顿一会儿
    page.wait_for_timeout(random.randint(1500, 2800))
    for i in range(1, max_attempts + 1):
        fr = _captcha_frame(page)
        if fr is None:
            return True
        if i > 1:
            # 失败后：点「刷新」换新图、滑块复位，稍等再试
            nf = _refresh_captcha(page, fr, log=log)
            if nf is None:
                return True
            fr = nf
            page.wait_for_timeout(random.randint(1800, 3200))
        try:
            txt = (fr.evaluate("document.body ? document.body.innerText : ''") or "")
            txt = " ".join(txt.split())[:60]
        except Exception:
            txt = ""
        log(f"检测到滑块安全验证（第 {i} 次尝试）: {txt}")
        if _solve_slider_captcha(page, fr, log=log):
            log("滑块安全验证通过 ✅")
            return True
        page.wait_for_timeout(random.randint(900, 1600))
    return _captcha_frame(page) is None


def _set_agree(page, log=log):
    """勾选「登录即代表同意」协议（已勾则跳过）"""
    js = """() => {
      const els = [...document.querySelectorAll('input.auxo-checkbox-input')].filter(e => {
        const r = e.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      });
      return els.length ? !!els[0].checked : null;
    }"""
    checked = page.evaluate(js)
    if checked:
        return True
    for sel in ("label.auxo-checkbox-wrapper", "span.auxo-checkbox",
                "input.auxo-checkbox-input"):
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                loc.click()
                page.wait_for_timeout(400)
                if page.evaluate(js):
                    return True
        except Exception:
            continue
    # 再尝试点协议文字所在行
    try:
        page.locator("text=登录即代表同意").first.click()
        page.wait_for_timeout(400)
    except Exception:
        pass
    return bool(page.evaluate(js))


def _open_login_page(ctx, page, log=log):
    """打开百应登录页：直接访问 LOGIN_URL；若被重定向到抖音电商官网，
    按官网「登录 → 达人工作台」点击进入（会新开标签页）。
    返回登录页 Page（或已是百应后台的 Page）；失败返回 None。"""
    try:
        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        log("打开百应登录页超时: " + str(e)[:80])
    st = wait_settled(page, timeout=9)
    if st == "ok":
        return page
    if "buyin.jinritemai.com" in (page.url or "") and is_login_url(page.url):
        return page
    # 被重定向到抖音电商官网(douyinec.com) → 官网 登录 → 达人工作台
    if "douyinec.com" not in (page.url or ""):
        try:
            page.goto("https://www.douyinec.com/", wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2500)
        except Exception:
            pass
    if "douyinec.com" not in (page.url or ""):
        log("无法进入抖音电商官网: " + (page.url or "")[:100])
        return None
    before = list(ctx.pages)
    try:
        page.evaluate("""() => {
            const els=[...document.querySelectorAll('a,button,span,div')].filter(e => (e.innerText||'').trim()==='登录');
            for (const e of els){ const r=e.getBoundingClientRect(); if(r.width>0&&r.height>0){ e.click(); return true; } }
            return false; }""")
        page.wait_for_timeout(1200)
        page.evaluate("""() => {
            const els=[...document.querySelectorAll('*')].filter(e => e.children.length===0 && (e.innerText||'').trim()==='达人工作台');
            for (const e of els){ const r=e.getBoundingClientRect(); if(r.width>0&&r.height>0){ (e.closest('a')||e).click(); return true; } }
            return false; }""")
    except Exception as e:
        log("点击 登录→达人工作台 失败: " + str(e)[:80])
    # 等新开的百应登录标签页（或当前页跳转）
    end = time.time() + 14
    while time.time() < end:
        page.wait_for_timeout(700)
        cands = [np for np in ctx.pages
                 if "buyin.jinritemai.com" in (np.url or "") and is_login_url(np.url)]
        if cands:
            np = cands[0]
            try:
                np.bring_to_front()
            except Exception:
                pass
            np.wait_for_timeout(1200)
            if is_login_url(np.url):
                return np
        if "buyin.jinritemai.com" in (page.url or "") and is_login_url(page.url):
            return page
    log("官网 登录→达人工作台 后未出现百应登录页: " + (page.url or "")[:100])
    return None


def _login_in_page(ctx, page, cfg, log=log):
    """在 page 上完成 手机号+验证码 登录；返回 True/False"""
    phone = re.sub(r"\D", "", str(cfg.get("phone") or ""))
    if len(phone) != 11 or not phone.startswith("1"):
        log("手机号未配置或不合法（需 11 位手机号），请先在界面「百应自动登录」里填写并保存")
        return False
    try:
        devs = list_devices(cfg)
    except Exception as e:
        log(f"连接 PhoneHub 短信服务失败: {type(e).__name__} {str(e)[:120]}")
        return False
    dev = pick_device(devs, cfg.get("device"))
    if not dev:
        log(f"未找到短信手机 {cfg.get('device')!r}（PhoneHub 现有: "
            f"{','.join(d['label'] for d in devs[:20])}）")
        return False
    log(f"短信手机: {dev['label']} ({'在线' if dev['online'] else '离线'})")
    if not dev["online"]:
        log("警告：短信手机当前离线，仍尝试读取…")

    # 1. 打开百应登录页（直接访问被重定向到官网时，走 登录→达人工作台）
    page = _open_login_page(ctx, page, log=log)
    if page is None:
        return False
    if wait_settled(page, timeout=6) == "ok":
        log("页面已是百应后台（登录态有效）: " + page.url[:90])
        return True
    if not ("buyin.jinritemai.com" in (page.url or "") and is_login_url(page.url)):
        log("未进入百应手机号登录页: " + (page.url or "")[:100])
        return False

    # 2. 切到手机号登录
    if not _wait_visible(page, "input[name=mobile]", 3):
        sw = page.locator(".login-switcher--qrPhone")
        if sw.count():
            try:
                sw.first.click()
            except Exception as e:
                log("点击切换手机登录失败: " + str(e)[:80])
        page.wait_for_timeout(1500)
    if not _wait_visible(page, "input[name=mobile]", 8):
        log("没找到手机号输入框（登录页结构可能变化）: " + page.url[:90])
        return False

    # 3. 填手机号
    mob = page.locator("input[name=mobile]").first
    mob.click()
    try:
        mob.fill("")
    except Exception:
        pass
    mob.type(phone, delay=40)
    page.wait_for_timeout(600)
    val = page.evaluate(
        "() => { const e=document.querySelector('input[name=mobile]');"
        " return e ? e.value : ''; }")
    if str(val) != phone:
        log(f"手机号填写不完整: {val!r}")
        return False

    # 4. 勾协议
    if _set_agree(page, log):
        log("已勾选协议")
    else:
        log("协议勾选状态未知（继续尝试）")

    # 5. 等发送验证码按钮可点
    enabled = False
    for _ in range(25):
        cls = page.evaluate(
            "() => { const e=document.querySelector('.account-center-code-captcha');"
            " return e ? e.className : ''; }")
        if "account-center-code-captcha" in cls and "disable" not in cls:
            enabled = True
            break
        page.wait_for_timeout(300)
    if not enabled:
        log("「发送验证码」按钮未启用（手机号可能不合法或页面异常）")
        return False

    # 记录发送前短信
    since_ms = int(time.time() * 1000)
    try:
        before = read_sms_all(cfg, dev["serial"])
    except Exception as e:
        log(f"读取短信失败: {type(e).__name__} {str(e)[:120]}")
        return False
    seen = {str(x.get("id") or "") for x in before}

    # 6. 点击发送验证码
    page.locator(".account-center-code-captcha").first.click()
    log("已点击「发送验证码」，等待短信…")
    page.wait_for_timeout(2500)

    # 可能弹出滑块安全验证（拖动拼图盾牌）：自动识别缺口并拖动通过
    if _captcha_frame(page) is not None:
        if not _pass_captcha_if_any(page, log=log):
            log("滑块安全验证未通过（可能被判定为机器或出现其他验证类型），需人工在「浏览器画面」处理")
            notify("⚠️ 巨量百应自动登录被滑块安全验证拦住，请在「浏览器画面」里手动拖动滑块完成登录（或稍后重试）")
            return False
        page.wait_for_timeout(800)

    # 7. 轮询短信
    timeout = int(cfg.get("code_timeout") or 120)
    poll = float(cfg.get("poll") or 2.5)
    deadline = time.time() + timeout
    code, row = None, None
    last_err = ""
    while time.time() < deadline:
        txt = _page_text(page)
        for kw in ("发送过于频繁", "操作过于频繁", "请求过于频繁", "今日发送次数已达上限"):
            if kw in txt:
                log(f"平台提示: {kw}")
                return False
        try:
            rows = read_sms_all(cfg, dev["serial"])
            code, row = extract_code(rows, since_ms, seen)
            if code:
                break
        except Exception as e:
            err = f"{type(e).__name__} {str(e)[:80]}"
            if err != last_err:
                log("读取短信重试: " + err)
                last_err = err
        page.wait_for_timeout(int(poll * 1000))
    if not code:
        log(f"等待验证码超时（{timeout}s）")
        return False
    body = str(row.get("body") or "")
    sender = str(row.get("address") or "")
    log(f"收到短信（{sender}）: {body[:36]}… 验证码={code}")
    # 记录最后一条用于后续可能的二次验证/排查（不打印完整）
    # 8. 填验证码并点登录
    try:
        c_in = page.locator("input[name=mobilecaptcha]").first
        c_in.click()
        c_in.fill("")
        c_in.type(code, delay=40)
        page.wait_for_timeout(400)
        btn = page.locator("button.account-center-action-button").first
        try:
            btn.click(timeout=5000)
        except Exception:
            # 按钮 disabled 时尝试回车提交
            c_in.press("Enter")
    except Exception as e:
        log("填写验证码/点击登录失败: " + str(e)[:100])
        return False
    log("已提交登录，等待跳转…")

    # 9. 等离开登录页
    deadline = time.time() + 25
    left = False
    while time.time() < deadline:
        page.wait_for_timeout(1000)
        if is_buyin_page(page.url):
            left = True
            break
        txt = _page_text(page)
        for kw in ("验证码错误", "验证码有误", "验证码已失效", "验证码过期",
                   "验证码格式", "请重新获取"):
            if kw in txt:
                log(f"登录失败: {kw}")
                return False
    if not left:
        log("提交后仍停留在登录页: " + _page_text(page)[:120].replace("\n", " "))
        return False
    log("已离开登录页: " + page.url[:100])

    # 10. 回选品广场确认（等它安定下来，避免加载壳被误判为成功）
    try:
        page.goto(SELECT_URL, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        log("打开选品广场超时: " + str(e)[:80])
    if wait_settled(page, timeout=10) != "ok":
        log("打开选品广场仍被重定向（登录未生效）: " + (page.url or "")[:100])
        return False
    try:
        import wcommon
        card_sel = wcommon.CARD_SEL
    except Exception:
        card_sel = "button.add-cart"
    for _ in range(25):
        try:
            if page.locator(card_sel).count() > 0:
                log("✅ 百应登录成功（选品广场商品卡片已加载）")
                return True
        except Exception:
            pass
        page.wait_for_timeout(1000)
    log("已进入百应页面（未检测到商品卡片，可能加载较慢）: " + page.url[:90])
    return True


@contextlib.contextmanager
def _login_lock(timeout=240):
    """跨进程互斥：同一时间只允许一个进程做短信登录（多个采集子进程并发时）"""
    p = os.path.join(data_dir(), ".buyin_login.lock")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    fh = open(p, "a+")
    locked = False
    try:
        try:
            import fcntl
            end = time.time() + timeout
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.time() >= end:
                        break
                    time.sleep(0.5)
        except ImportError:
            locked = True
        yield locked
    finally:
        try:
            if locked:
                try:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
        finally:
            fh.close()


def ensure_buyin_login(ctx, page=None, cfg=None, force=False, log=log):
    """确保百应页已登录：若 page 在登录页则自动用 手机号+短信验证码 登录。
    返回 True=已登录 / False=未登录或自动登录失败。"""
    cfg = cfg or load_cfg()
    if not force and not cfg.get("enabled", True):
        return False
    fail_fp = os.path.join(data_dir(), ".buyin_login.fail")
    if not force:
        # 失败冷却：10 分钟内刚失败过就不再重试，避免频繁发短信/触发风控
        try:
            if os.path.exists(fail_fp) and time.time() - os.path.getmtime(fail_fp) < 600:
                log("10 分钟内自动登录刚失败过，本次跳过（避免频繁触发风控/发短信）")
                return False
        except Exception:
            pass
    if page is None:
        for pg in ctx.pages:
            if "buyin.jinritemai.com" in (pg.url or ""):
                page = pg
                break
        if page is None:
            try:
                page = ctx.new_page()
                page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                log("打开登录页失败: " + str(e)[:100])
                return False
    if is_buyin_page(page.url) and wait_settled(page, timeout=6) == "ok":
        return True
    with _login_lock() as got:
        if not got:
            log("另一个进程正在登录中，等待超时")
        # 等锁期间可能已被别的进程登录成功：先直接访问选品广场验证登录态，
        # 仍是登录页/官网才真正走短信登录（避免重复发短信）
        try:
            page.goto(SELECT_URL, wait_until="domcontentloaded", timeout=60000)
            if wait_settled(page, timeout=9) == "ok":
                log("百应登录态有效（无需短信登录）")
                return True
        except Exception:
            pass
        try:
            ok = _login_in_page(ctx, page, cfg, log=log)
        except Exception as e:
            log(f"自动登录异常: {type(e).__name__} {str(e)[:150]}")
            ok = False
        try:
            if ok:
                if os.path.exists(fail_fp):
                    os.remove(fail_fp)
            else:
                open(fail_fp, "w").write(str(int(time.time())))
        except Exception:
            pass
        return ok


# ---------------- CLI ----------------
def _status(cfg):
    print("cfg file:", cfg_path())
    print("enabled:", cfg.get("enabled"), "| phone:", cfg.get("phone") or "(未填)",
          "| device:", cfg.get("device") or "(未填)",
          "| hub:", cfg.get("hub_url"),
          "| password:", "已保存" if cfg.get("hub_password") else "未保存")
    try:
        devs = list_devices(cfg)
        d = pick_device(devs, cfg.get("device"))
        print("PhoneHub:", len(devs), "devices;",
              "选择:", (d["label"] + (" 在线" if d["online"] else " 离线")) if d else "未找到")
    except Exception as e:
        print("PhoneHub ERR:", type(e).__name__, str(e)[:120])


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="忽略 enabled 开关，强制尝试登录")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--phone", default="")
    ap.add_argument("--device", default="")
    a = ap.parse_args()
    cfg = load_cfg()
    if a.phone:
        cfg["phone"] = re.sub(r"\D", "", a.phone)
    if a.device:
        cfg["device"] = a.device
    if a.status:
        _status(cfg)
        return 0
    if not cfg.get("enabled") and not a.force:
        log("自动登录开关未打开（配置 enabled=false），跳过")
        return 0
    os.environ.setdefault("XP_PROFILE", "/data/xuanpin/chrome-profile")
    os.environ.setdefault("XP_DATA_DIR", "/data/xuanpin")
    import wcommon
    from playwright.sync_api import sync_playwright
    if not wcommon.ensure_chrome(SELECT_URL):
        log("Chrome 启动失败")
        return 2
    ok = False
    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp(wcommon.CDP)
        ctx = b.contexts[0]
        pg = None
        for x in ctx.pages:           # 1) 优先已开的百应页面（登录页/后台）
            if "buyin.jinritemai.com" in (x.url or ""):
                pg = x
                break
        if pg is None:
            for x in ctx.pages:       # 2) 复用已开的抖音电商官网标签
                if "douyinec.com" in (x.url or ""):
                    pg = x
                    break
        if pg is None:
            pg = ctx.new_page()
            pg.goto("https://www.douyinec.com/", wait_until="domcontentloaded", timeout=60000)
            pg.wait_for_timeout(2000)
        if is_buyin_page(pg.url) and wait_settled(pg, timeout=7) == "ok":
            log("当前已是百应登录态，无需自动登录")
            log("结果: ✅ 登录成功")
            return 0
        ok = ensure_buyin_login(ctx, pg, cfg=cfg, force=a.force)
    log("结果: " + ("✅ 登录成功" if ok else "❌ 登录未完成"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
