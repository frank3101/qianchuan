# -*- coding: utf-8 -*-
"""罗盘多账号支持
==================
每个罗盘账号一个独立的 Chrome 配置目录(登录态物理隔离, 互不影响):
  账号1 = 主浏览器( chrome-profile, CDP 9222, 同时承载 百应/蝉选 登录态)
  账号2+ = compass-accounts\\<名称>\\ (CDP 9223 起, 只跑罗盘页面)
账号信息保存在 compass_accounts.json: [{"name":..., "profile":..., "port":...}]
罗盘 200 条/日配额按账号计; 配额用完自动切换下一个已登录账号, 数量不限。
"""
import json
import os
import subprocess
import time
import urllib.request

import wcommon

# 持久化目录: 容器里统一放 /data/xuanpin（data 卷, 重建容器不丢）。
# 判定依据: 容器里存在 /data/dymatrix；本机开发没有则回退到源码目录(wcommon.HERE)。
# 用 XP_DATA_DIR 可显式覆盖(与 entrypoint.sh 的 XP_DATA_DIR 一致)。
def _data_dir():
    env = (os.environ.get("XP_DATA_DIR") or "").strip()
    if env and os.path.isdir(env):
        return env
    # 容器(Linux)里固定用 /data/xuanpin；Windows 本机开发不走这里。
    if os.name != "nt" and os.path.isdir("/data/dymatrix"):
        d = "/data/xuanpin"
        os.makedirs(d, exist_ok=True)
        return d
    return wcommon.HERE


DATA_DIR = _data_dir()
ACC_ROOT = os.path.join(DATA_DIR, "compass-accounts")
ACC_JSON = os.path.join(DATA_DIR, "compass_accounts.json")
QUOTA_FILE = os.path.join(DATA_DIR, "compass_quota.json")   # 按账号记录剩余配额
QUOTA_DAILY = 200        # 罗盘每日视频配额
MAIN_NAME = "账号1(主浏览器)"   # 账号1 的统一名称(界面/配额记录/切换器共用)
BASE_PORT = 9223          # 账号2 起的 CDP 端口(9222 留给主浏览器)
COMPASS_URL = wcommon.COMPASS_URL
DETACHED = 0x00000008 | 0x00000200


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def list_accounts():
    """备用账号列表(不含主浏览器): [{"name","profile","port"}]"""
    if not os.path.exists(ACC_JSON):
        return []
    try:
        data = json.load(open(ACC_JSON, encoding="utf-8"))
        return [a for a in data if isinstance(a, dict) and a.get("name")]
    except Exception:
        return []


def save_accounts(accs):
    os.makedirs(os.path.dirname(ACC_JSON), exist_ok=True)
    tmp = ACC_JSON + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(accs, f, ensure_ascii=False, indent=1)
    os.replace(tmp, ACC_JSON)


def add_account(name=None):
    """新增备用账号, 自动分配端口; 返回更新后的列表"""
    accs = list_accounts()
    name = (name or "").strip() or f"账号{len(accs) + 2}"
    # 同名覆盖: 复用原端口/目录
    for a in accs:
        if a["name"] == name:
            return accs
    accs.append({"name": name,
                 "profile": os.path.join(ACC_ROOT, name),
                 "port": BASE_PORT + len(accs)})
    save_accounts(accs)
    return accs


def remove_account(name):
    """删除账号记录(登录目录保留在 compass-accounts\\<名称>, 可手动删)"""
    save_accounts([a for a in list_accounts() if a["name"] != name])


def main_account():
    """账号1 = 主浏览器记录(与「环境部署」共用 chrome-profile 和 9222 端口)"""
    profile = os.environ.get("XP_PROFILE") or os.path.join(DATA_DIR, "chrome-profile")
    return {"name": MAIN_NAME, "profile": profile, "port": 9222, "main": True}


# ---- 按账号的每日剩余配额(断电不丢, 跨天自动恢复 200) ----
def _quota_all():
    try:
        return json.load(open(QUOTA_FILE, encoding="utf-8"))
    except Exception:
        return {}


def quota_of(name):
    """某账号今日剩余配额; 无记录/非今天 = 满额 200"""
    d = _quota_all().get(name) or {}
    if d.get("date") != time.strftime("%Y-%m-%d"):
        return QUOTA_DAILY
    r = d.get("remaining")
    return QUOTA_DAILY if r is None else max(0, int(r))


def record_quota(name, remaining):
    """记录某账号今日剩余配额(下载过程中回写)"""
    if name is None or remaining is None:
        return
    data = _quota_all()
    data[name] = {"date": time.strftime("%Y-%m-%d"), "remaining": max(0, int(remaining))}
    try:
        os.makedirs(os.path.dirname(QUOTA_FILE), exist_ok=True)
        tmp = QUOTA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, QUOTA_FILE)
    except Exception as e:
        log(f"x 记录配额失败: {e}")


def cdp_alive(port, timeout=1.0):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout)
        return True
    except Exception:
        return False


def open_tab(port, url=COMPASS_URL):
    """浏览器已在运行: 通过 CDP HTTP 接口新开一个标签页(窗口会自动弹到前台)。
    Chrome 111+ 只接受 PUT, 旧版本只接受 GET, 两种都试。"""
    for method in ("PUT", "GET"):
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/json/new?{url}", method=method)
            urllib.request.urlopen(req, timeout=3)
            return True
        except Exception:
            continue
    return False


def launch_chrome(acc, exe=None, wait=20, load_ext=True):
    """启动(或复用已运行的)某账号专用 Chrome, 打开罗盘页面; 返回 CDP 是否可用

    load_ext=False: 只启动浏览器, 不在这里加载插件 —— 切号流程本身处在
    sync_playwright() 上下文里, 由调用方连上 CDP 后用 ensure_extension(port, browser=br)
    加载，避免嵌套 sync_playwright 报错。"""
    if cdp_alive(acc.get("port", 0)):
        # 浏览器已在运行: 不能再拉起同 profile 的 Chrome(会被现有进程吞掉, 不弹窗),
        # 改为在现有窗口里新开罗盘标签页
        if load_ext:
            wcommon.ensure_extension(acc["port"])   # 已在跑也补一次(扩展不持久, 幂等)
        opened = open_tab(acc["port"], COMPASS_URL)
        log(f"账号[{acc['name']}] 浏览器已在运行, "
            f"{'已新开罗盘标签页' if opened else '未能新开标签页, 请到任务栏找浏览器窗口'}")
        return True
    try:
        exe = exe or wcommon._chrome_exe()
    except FileNotFoundError as e:
        log(f"x {e}")
        return False
    profile = acc.get("profile") or os.path.join(ACC_ROOT, acc["name"])
    os.makedirs(profile, exist_ok=True)
    wcommon.clean_singletons(profile)
    args = [exe, f"--remote-debugging-port={acc['port']}",
            f"--user-data-dir={profile}",
            "--no-first-run", "--no-default-browser-check",
            "--no-sandbox", "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
            "--window-size=1440,900", COMPASS_URL]
    try:
        if os.name == "nt":
            subprocess.Popen(args, creationflags=DETACHED, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        else:
            # 输出写入 /data/logs/chrome.log, 启动失败可在控制台看到原因
            _logf = open(os.path.join(os.environ.get("PIPE_DATA_DIR", "/data"),
                                      "logs", "chrome.log"), "ab", buffering=0)
            subprocess.Popen(args, start_new_session=True, stdout=_logf,
                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    except Exception as e:
        log(f"x 账号[{acc['name']}] 浏览器启动失败: {e}")
        return False
    for _ in range(wait * 2):
        time.sleep(0.5)
        if cdp_alive(acc["port"]):
            if load_ext:
                wcommon.ensure_extension(acc["port"])   # CDP 就绪后加载罗盘插件
            return True
    return False


def probe_status(acc):
    """轻量状态探测(不经 playwright): 返回 (浏览器运行中, 罗盘已登录)
    通过 CDP /json/list 读罗盘标签页 URL 判断, 登录页 url 含 login 即未登录。"""
    port = acc.get("port", 0)
    try:
        raw = urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list",
                                     timeout=1.5).read().decode("utf-8", "replace")
        targets = json.loads(raw)
    except Exception:
        return False, False
    urls = [t.get("url", "") for t in targets if t.get("type") == "page"]
    compass = [u for u in urls if "compass.jinritemai.com" in u]
    if not compass:
        return True, False
    logged = not any("login" in u.lower() for u in compass)
    return True, logged
