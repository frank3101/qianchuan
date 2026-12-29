# -*- coding: utf-8 -*-
"""账号管理：按「账号数量」自动创建 N 个独立 Chrome 数据目录 + accounts.json。

不依赖任何现成的快捷方式：打开软件 → 账号管理 → 填数量 → 生成，
就有了 Chrome1…ChromeN 各自独立的登录态，每个号登录一次，长期保持。
"""
import json
import os
import subprocess
import sys
import time

import app_settings

DOUYIN_HOME = "https://creator.douyin.com/creator-micro/home"

CHROME_CANDIDATES = [
    os.environ.get("DYM_CHROME", ""),
    "/usr/bin/google-chrome-stable",
    "/usr/bin/google-chrome",
    "/opt/google/chrome/chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    os.path.expandvars(r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe"),
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


def accounts_path():
    """accounts.json 位置：优先取 config.json 的 accounts_file（支持绝对路径）"""
    try:
        cfg = app_settings.load_config()
        p = cfg.get("accounts_file", "")
        if p:
            return app_settings.resolve(p)
    except Exception:
        pass
    return os.path.join(app_settings.app_dir(), "accounts.json")


def chrome_exe():
    """定位本机 Chrome（装在哪都能找到）"""
    for p in CHROME_CANDIDATES:
        if p and os.path.isfile(p):
            return p
    if sys.platform == "win32":
        try:
            import winreg
            sub = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"
            for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    k = winreg.OpenKey(root, sub)
                    v = winreg.QueryValue(k, None)
                    if v and os.path.isfile(v):
                        return v
                except OSError:
                    continue
        except Exception:
            pass
    return ""


def default_profile_root():
    """账号数据目录默认位置：设置里填了就用，否则 D:\\data\\google，再否则程序数据目录"""
    s = app_settings.load_settings()
    p = (s.get("paths") or {}).get("browser_profile") or ""
    if p:
        return app_settings.resolve(p)
    if sys.platform == "win32" and os.path.isdir(r"D:\data\google"):
        return r"D:\data\google"
    return os.path.join(app_settings.data_dir(), "browser_profiles")


def load_accounts():
    p = accounts_path()
    if not os.path.exists(p):
        return []
    try:
        data = json.load(open(p, encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_accounts(rows):
    p = accounts_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)
    return p


# 账号级开关（存在 accounts.json 的账号记录里）
FLAG_HEALTH_LOW = "health_low"      # 健康分不足：购物车每天 1 次、每周 3 次
FLAG_BANNED = "banned"              # 封禁：发布/补建/演练一律跳过该号（不发布任何作品）
FLAG_NIGHT_POST = "night_post"      # 夜间补发：每晚 22:00（或企微确认后）补发 1 条，账号级独立开关
FLAG_NIGHT_BLOCK_DATE = "night_block_date"  # 当晚投稿受限标记（YYYY-MM-DD）：当天不再重试补发
FLAG_NIGHT_BLOCK_MSG = "night_block_msg"    # 受限原因（抖音 create_v2 返回的 status_msg）
FLAG_AUTO_HIDE = "auto_hide"        # 发布后设私密：该号抖音作品发布后自动设私密，账号级开关
FLAG_POST_TYPE = "post_type"        # 发布类型：video=模板视频(视频发布) / image=AI商品图(图文发布)
FLAG_HEALTH_MODE = "health_mode"    # 补健康分（夜间无购物车）：card=知识卡(默认) / real=自拍素材池；旧值 image/video 自动归回 card

POST_TYPE_VIDEO = "video"
POST_TYPE_IMAGE = "image"
POST_TYPE_LABELS = {POST_TYPE_VIDEO: "视频", POST_TYPE_IMAGE: "图文"}

# 补健康分已停用旧的「商品型」方式（素材视频模板拼接 / AI 商品图），
# 只保留养号素材库的两种自产内容：知识卡 / 自拍实拍。
HEALTH_MODE_CARD = "card"
HEALTH_MODE_REAL = "real"
HEALTH_MODE_LABELS = {HEALTH_MODE_CARD: "知识卡", HEALTH_MODE_REAL: "实拍"}

# 千川计划类型（存在 accounts.json 的账号记录里，老账号缺省=全域投放）
QC_PLAN_QUANYU = "quanyu"
QC_PLAN_CHENGFANG = "chengfang"
QC_PLAN_LABELS = {QC_PLAN_QUANYU: "全域投放", QC_PLAN_CHENGFANG: "乘方"}


def normalize_qc_plan_type(value):
    """把界面/历史值统一成内部计划类型；未知值安全回退全域投放。"""
    v = str(value or "").strip().lower()
    if v in (QC_PLAN_CHENGFANG, "乘方", "chengfang toufang"):
        return QC_PLAN_CHENGFANG
    return QC_PLAN_QUANYU


def qc_plan_type(acc):
    """该账号发布千川计划时使用的入口类型。"""
    return normalize_qc_plan_type((acc or {}).get("qc_plan_type"))


def qc_plan_label(acc):
    return QC_PLAN_LABELS[qc_plan_type(acc)]


def set_qc_plan_type(seq, value):
    """设置账号的千川计划类型并落盘，返回是否成功。"""
    plan_type = normalize_qc_plan_type(value)
    rows = load_accounts()
    for a in rows:
        try:
            if int(a.get("seq", 0)) != int(seq):
                continue
        except (TypeError, ValueError):
            continue
        a["qc_plan_type"] = plan_type
        save_accounts(rows)
        return True
    return False


def health_low(acc):
    """该账号是否被标记为「健康分不足」。
    购物车每天最多添加 1 次、每周最多 3 次；完全跳过请用「封禁」。"""
    return bool((acc or {}).get(FLAG_HEALTH_LOW))


def banned(acc):
    """该账号是否被标记为「封禁」——每天发布直接跳过，不发布任何作品。
    只拦发布/补建/演练这类会公开或发布作品的动作；
    隐藏作品/暂停计划/粉丝采集照常执行（安全操作，反而更该做）。"""
    return bool((acc or {}).get(FLAG_BANNED))


def night_post_enabled(acc):
    """该账号是否开启「夜间补发」（每晚 22:00 自动补发 1 条无购物车作品）。
    2026-12-20 起改为账号管理里的独立开关，不再只限健康分不足账号。"""
    return bool((acc or {}).get(FLAG_NIGHT_POST))


def night_blocked_today(acc, day=None):
    """该账号今晚是否已被标记为「投稿受限」（健康分不足等），当天跳过重试。"""
    day = day or time.strftime("%Y-%m-%d")
    return str((acc or {}).get(FLAG_NIGHT_BLOCK_DATE) or "") == day


def night_block_msg(acc):
    """今晚投稿受限的原因（没有则空串）。"""
    if not night_blocked_today(acc):
        return ""
    return str((acc or {}).get(FLAG_NIGHT_BLOCK_MSG) or "")


def mark_night_block(seq, msg="", day=None):
    """把账号标记为「当晚投稿受限」并落盘；当晚夜间补发自动跳过该号。"""
    day = day or time.strftime("%Y-%m-%d")
    rows = load_accounts()
    hit = False
    for a in rows:
        try:
            if int(a.get("seq", 0)) != int(seq):
                continue
        except (TypeError, ValueError):
            continue
        a[FLAG_NIGHT_BLOCK_DATE] = day
        a[FLAG_NIGHT_BLOCK_MSG] = str(msg or "")[:300]
        hit = True
        break
    if hit:
        save_accounts(rows)
    return hit


def clear_night_block(seq):
    """手动清除账号的「当晚投稿受限」标记。"""
    rows = load_accounts()
    hit = False
    for a in rows:
        try:
            if int(a.get("seq", 0)) != int(seq):
                continue
        except (TypeError, ValueError):
            continue
        a.pop(FLAG_NIGHT_BLOCK_DATE, None)
        a.pop(FLAG_NIGHT_BLOCK_MSG, None)
        hit = True
        break
    if hit:
        save_accounts(rows)
    return hit


def auto_hide(acc, default=True):
    """该账号是否开启「发布后设私密」（抖音作品发布并建计划后自动设私密）。
    缺省回退全局默认（默认开启，兼容旧数据）。"""
    a = acc or {}
    if FLAG_AUTO_HIDE in a:
        return bool(a.get(FLAG_AUTO_HIDE))
    return bool(default)


def normalize_post_type(value):
    """账号发布类型：video=模板视频(视频发布)，image=AI商品图(图文发布)。
    兼容中文/旧值；未知值安全回退视频."""
    v = str(value or "").strip().lower()
    if v in ("image", "img", "图文", "ai", "ai图", "图文发布"):
        return POST_TYPE_IMAGE
    return POST_TYPE_VIDEO


def post_type(acc):
    """该账号发布类型：video（视频）/ image（AI商品图图文）。
    白天挂车发布和夜间补发都按这个类型走。"""
    return normalize_post_type((acc or {}).get(FLAG_POST_TYPE))


def post_type_label(acc):
    return POST_TYPE_LABELS[post_type(acc)]


def normalize_health_mode(value):
    """补健康分内容形式：card=知识卡（默认）/ real=自拍素材池自动剪辑。
    旧版的 image（AI商品图）/ video（素材视频模板拼接）已停用，任何其它值一律回退 card。"""
    v = str(value or "").strip().lower()
    if v in ("real", "shipai", "实拍", "实拍视频", "自拍", "自拍视频",
             "自拍素材", "实拍素材", "素材池"):
        return HEALTH_MODE_REAL
    return HEALTH_MODE_CARD


def health_mode(acc):
    """该账号夜间补健康分发什么内容：默认知识卡（养号素材库）。"""
    return normalize_health_mode((acc or {}).get(FLAG_HEALTH_MODE) or HEALTH_MODE_CARD)


def health_mode_label(acc):
    return HEALTH_MODE_LABELS[health_mode(acc)]


def set_health_mode(seq, value):
    hm = normalize_health_mode(value)
    rows = load_accounts()
    for a in rows:
        try:
            if int(a.get("seq", 0)) != int(seq):
                continue
        except (TypeError, ValueError):
            continue
        a[FLAG_HEALTH_MODE] = hm
        save_accounts(rows)
        return True
    return False


def set_post_type(seq, value):
    """设置账号发布类型并落盘，返回是否成功。"""
    ptype = normalize_post_type(value)
    rows = load_accounts()
    for a in rows:
        try:
            if int(a.get("seq", 0)) != int(seq):
                continue
        except (TypeError, ValueError):
            continue
        a[FLAG_POST_TYPE] = ptype
        save_accounts(rows)
        return True
    return False


def ensure_account_flags():
    """把新账号级开关一次性写入 accounts.json（兼容旧数据，幂等）：
    - 旧版「健康分不足」账号原本每晚自动补发 → night_post=True；其余 False；
    - 旧版全局默认发布后设私密 → auto_hide=True。
    补过之后都以显式字段为准，健康分标记变化不会再偷偷开关夜间补发。"""
    rows = load_accounts()
    if not rows:
        return False
    changed = False
    for a in rows:
        if FLAG_NIGHT_POST not in a:
            a[FLAG_NIGHT_POST] = health_low(a)
            changed = True
        if FLAG_AUTO_HIDE not in a:
            a[FLAG_AUTO_HIDE] = True
            changed = True
        if FLAG_POST_TYPE not in a:
            a[FLAG_POST_TYPE] = POST_TYPE_VIDEO
            changed = True
        # 补健康分只允许 card / real；旧版 image / video 及非法值一次性迁回 card
        if a.get(FLAG_HEALTH_MODE) not in (HEALTH_MODE_CARD, HEALTH_MODE_REAL):
            a[FLAG_HEALTH_MODE] = HEALTH_MODE_CARD
            changed = True
        # 逐条发布功能已删除：清掉账号记录里的遗留字段
        if "one_by_one" in a:
            a.pop("one_by_one", None)
            changed = True
    if changed:
        save_accounts(rows)
    return changed


def set_flag(seq, key, value):
    """设置/清除某个账号的开关并落盘，返回是否成功。"""
    rows = load_accounts()
    hit = False
    for a in rows:
        try:
            if int(a.get("seq", 0)) != int(seq):
                continue
        except (TypeError, ValueError):
            continue
        if key in (FLAG_NIGHT_POST, FLAG_AUTO_HIDE):
            # 新账号级开关必须显式存 True/False（缺字段会让旧数据回退逻辑误判）
            a[key] = bool(value)
        elif value:
            a[key] = value
        else:
            a.pop(key, None)
        hit = True
        break
    if hit:
        save_accounts(rows)
    return hit


def _write_launcher(path, chrome, udd):
    """生成双击即用该号登录态的启动脚本（.cmd / .command）"""
    if sys.platform == "win32":
        body = (
            "@echo off\r\n"
            "rem 双击用这个号的独立浏览器（登录态保存在下面这个目录里）\r\n"
            f'start "" "{chrome}" --user-data-dir="{udd}" '
            f"--no-first-run --no-default-browser-check \"{DOUYIN_HOME}\"\r\n"
        )
        with open(path, "w", encoding="gbk", errors="replace") as f:
            f.write(body)
    else:
        body = (
            "#!/bin/bash\n"
            f'"{chrome}" --user-data-dir="{udd}" '
            f"--no-first-run --no-default-browser-check \"{DOUYIN_HOME}\" &\n"
        )
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        os.chmod(path, 0o755)


def build(root, count, prefix="抖音", launchers=True):
    """创建/补齐 count 个账号（保留已有目录与登录态，不删除任何东西）。

    返回 dict(accounts, created, launcher_dir, root)
    """
    root = app_settings.resolve(root) if root else default_profile_root()
    os.makedirs(root, exist_ok=True)
    old = {a["seq"]: a for a in load_accounts()}
    accounts, created = [], []
    for seq in range(1, int(count) + 1):
        udd = os.path.join(root, f"Chrome{seq}")
        if not os.path.isdir(udd):
            os.makedirs(udd, exist_ok=True)
            created.append(udd)
        old_rec = old.get(seq) or {}
        name = old_rec.get("name") or f"{prefix}{seq}"
        if not name.startswith(prefix) and prefix:
            name = f"{prefix}{seq}" if name.startswith("抖音") else name
        rec = {"seq": seq, "name": name, "user_data_dir": udd,
               "qc_plan_type": normalize_qc_plan_type(
                   old_rec.get("qc_plan_type")),
               "night_post": bool(old_rec.get(
                   FLAG_NIGHT_POST, health_low(old_rec))),
               "auto_hide": bool(old_rec.get(FLAG_AUTO_HIDE, True)),
               "post_type": normalize_post_type(
                   old_rec.get(FLAG_POST_TYPE))}
        # 保留账号级自定义设置（如备注等字段），
        # 否则每次「生成/更新账号」都会把开关冲掉
        for k, v in old_rec.items():
            if k not in rec:
                rec[k] = v
        accounts.append(rec)

    launcher_dir = ""
    chrome = chrome_exe()
    if launchers and chrome:
        launcher_dir = os.path.join(root, "启动脚本")
        os.makedirs(launcher_dir, exist_ok=True)
        ext = ".cmd" if sys.platform == "win32" else (".command" if sys.platform == "darwin" else ".sh")
        for a in accounts:
            _write_launcher(
                os.path.join(launcher_dir, f"{a['name']}{ext}"),
                chrome, a["user_data_dir"])

    save_accounts(accounts)

    # 同步台账（有 ledger 就同步，失败不影响账号生成）
    try:
        from ledger import Ledger
        Ledger(app_settings.load_config()).sync_accounts(accounts)
    except Exception:
        pass

    # 记到设置里，下次默认用同一个目录
    try:
        s = app_settings.load_settings()
        s.setdefault("paths", {})["browser_profile"] = root
        app_settings.save_settings(s)
    except Exception:
        pass
    return {"accounts": accounts, "created": created,
            "launcher_dir": launcher_dir, "root": root, "chrome": chrome}


def open_browser(account, url=DOUYIN_HOME):
    """用该号的数据目录打开 Chrome，供手动扫码登录"""
    chrome = chrome_exe()
    if not chrome:
        raise RuntimeError("没找到本机 Chrome，请先安装 Google Chrome")
    udd = account["user_data_dir"]
    os.makedirs(udd, exist_ok=True)
    args = [chrome, f"--user-data-dir={udd}", "--no-first-run",
            "--no-default-browser-check", url]
    subprocess.Popen(args, close_fds=True)


def summary():
    """一行状态：N 个账号，多少个已建目录/已登录（有 Cookies 文件就算登录过）"""
    rows = load_accounts()
    ready = 0
    for a in rows:
        ck = os.path.join(a.get("user_data_dir", ""), "Default", "Network", "Cookies")
        if os.path.isfile(ck):
            ready += 1
    return {"total": len(rows), "logged": ready,
            "root": (rows[0]["user_data_dir"].rsplit(os.sep, 1)[0]
                     if rows else "")}


if __name__ == "__main__":
    print("Chrome:", chrome_exe() or "未找到")
    print("默认账号目录:", default_profile_root())
    print("现有账号:", summary())
