# -*- coding: utf-8 -*-
"""抖音选品-发布流水线 Web 控制台（替代原 Windows 的两个 PySide6 GUI）

- xuanpin（选品+下载+特效视频）: 调 run_all.py / process_cards.py / batch_download.py / cart_to_excel.py
- dymatrix（发布+千川+隐藏）  : 调 run.py 各子命令
- 扫码登录：拉起 Chrome 到容器内 Xvfb 桌面，用 noVNC(http://NAS_IP:6080) 远程扫码
"""
import glob
import os
import re
import json
import signal
import subprocess
import shutil
import sys
import threading
import time

# 让 noVNC 桌面上所有 Chrome（含 Playwright 启动的账号浏览器）都能用 fcitx5 拼音
# 子进程从这里继承环境；已运行的窗口需重开才生效
os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", "unix:path=/tmp/dbus-session")
os.environ.setdefault("GTK_IM_MODULE", "fcitx5")
os.environ.setdefault("GTK4_IM_MODULE", "fcitx5")
os.environ.setdefault("QT_IM_MODULE", "fcitx5")
os.environ.setdefault("XMODIFIERS", "@im=fcitx5")

from datetime import datetime

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, JSONResponse
from pydantic import BaseModel
from typing import Optional

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# app.py 位于 <项目根>/webui/ 下, 项目根是其上一级 (容器内 = /app)
XP_DIR = os.path.join(APP_ROOT, "xuanpin")
DM_DIR = os.path.join(APP_ROOT, "dymatrix")
DATA = os.environ.get("PIPE_DATA_DIR", "/data")
LOGS = os.path.join(DATA, "logs")
CHROME = os.environ.get("XP_CHROME") or "/usr/bin/google-chrome-stable"
DISPLAY = os.environ.get("DISPLAY", ":99")

os.makedirs(LOGS, exist_ok=True)

# ---------------------------------------------------------------- 路径设置
# 用户可在控制台改: 选品表 / 素材输出 / 音乐库 / 模板目录; 持久化到 /data(重启不丢)
SETTINGS_FILE = os.path.join(DATA, "pipeline_settings.json")
_DEFAULT_PATHS = {
    "xp_xlsx": os.environ.get("XP_XLSX") or "/data/选品结果.xlsx",
    "xp_out_root": os.environ.get("XP_OUT_ROOT") or "/data/素材",
    "xp_music": os.environ.get("XP_MUSIC") or "/抖音/商家投流/音乐素材",
    "xp_templates": os.environ.get("XP_TEMPLATES") or "/app/fx_templates",
    # 第三方原画解析卡密(keeey): 设置页可改, 留空则沿用 batch_download.py 内置兜底值
    "xp_api_key": "NA-6UNJ-JRHB-QYFC",
    # 采集完成后是否自动清理「空壳」商品目录(没采到素材的): 1=开 0=关
    "xp_autoclean": "1",
    # 自动清理阈值: 原始视频数<=此值的商品也清理(默认3)
    "xp_shell_max_videos": "3",
    # 网页版 AI 自动批量生成文案: deepseek / doubao
    "ai_web_provider": "deepseek",
    # 采集完成后是否自动跑网页 AI 生成文案: 1=开 0=关(默认关)
    "ai_web_auto": "0",
    # 空闲自动关闭所有浏览器(省 NAS 内存): 1=开 0=关
    "idle_close_browser": "1",
    # 空闲多久(分钟,无任何真实操作且无任务在跑)才关浏览器: 1~120
    "idle_close_minutes": "10",
}


def _load_settings():
    s = dict(_DEFAULT_PATHS)
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            s.update({k: v for k, v in json.load(f).items()
                      if k in _DEFAULT_PATHS and isinstance(v, str) and v.strip()})
    except Exception:
        pass
    return s


def _path_env():
    """把用户设置的路径 + 解析卡密注入子任务环境变量(优先级高于 entrypoint 默认值)"""
    s = _load_settings()
    return {"XP_XLSX": s["xp_xlsx"], "XP_OUT_ROOT": s["xp_out_root"],
            "XP_API_KEY": (s.get("xp_api_key") or "").strip(),
            "XP_AUTOCLEAN": (s.get("xp_autoclean") or "1").strip(),
            "XP_SHELL_MAX_VIDEOS": (s.get("xp_shell_max_videos") or "3").strip(),
            "AI_WEB_PROVIDER": (s.get("ai_web_provider") or "deepseek").strip(),
            "AI_WEB_AUTO": (s.get("ai_web_auto") or "0").strip()}


app = FastAPI(title="抖音选品-发布流水线控制台")

# name -> {"proc": Popen, "cmd": str, "started": ts, "log": path}
TASKS = {}
_LOCK = threading.Lock()


# ---------------------------------------------------------------- 日志
def _log_path(name):
    return os.path.join(LOGS, f"{name}.log")


def _tail(path, lines=200):
    if not os.path.exists(path):
        return "(暂无日志)"
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size > 2_000_000:
            f.seek(-2_000_000, 2)
        raw = f.read().decode("utf-8", "replace")
    return "\n".join(raw.splitlines()[-lines:])


# ---------------------------------------------------------------- 进程管理
def _spawn(name, cmd, cwd, env_extra=None):
    with _LOCK:
        t = TASKS.get(name)
        if t and t["proc"].poll() is None:
            raise HTTPException(409, f"任务「{name}」正在运行，请先停止")
        logp = _log_path(f"{name}_{datetime.now():%Y%m%d_%H%M%S}")
        env = dict(os.environ)
        if env_extra:
            env.update(env_extra)
        # 每个任务独立进程组，便于整组停止
        proc = subprocess.Popen(cmd, cwd=cwd, env=env,
                                stdout=open(logp, "ab", buffering=0),
                                stderr=subprocess.STDOUT,
                                start_new_session=True)
        TASKS[name] = {"proc": proc, "cmd": " ".join(map(str, cmd)),
                       "started": time.time(), "log": logp}
    return {"ok": True, "pid": proc.pid, "log": logp}


def _stop(name):
    with _LOCK:
        t = TASKS.get(name)
        if not t or t["proc"].poll() is not None:
            return {"ok": False, "msg": f"任务「{name}」未在运行"}
        try:
            pgid = os.getpgid(t["proc"].pid)
        except (AttributeError, ProcessLookupError):
            t["proc"].terminate()
            return {"ok": True, "msg": f"任务「{name}」已发送停止命令"}
    try:
        os.killpg(pgid, signal.SIGTERM)
    except Exception:
        pass
    for _ in range(50):
        if t["proc"].poll() is not None:
            break
        time.sleep(0.2)
    if t["proc"].poll() is None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except Exception:
            pass
    return {"ok": True, "msg": f"任务「{name}」已停止"}


# ---------------------------------------------------------------- 模型
class XuanpinReq(BaseModel):
    mode: str = "all"          # all / select / download / cart-sync / fix-cover / fx-only
    source: str = "auto"       # auto / compass / chanxuan
    limit: int = 0
    only: str = ""             # 商品ID，逗号分隔
    all_excel: bool = False
    from_cart: bool = False
    no_fx: bool = False
    no_cart_del: bool = False
    ignore_filters: bool = False
    min_sale: int = 10000
    min_commission: int = 30


class DymatrixReq(BaseModel):
    cmd: str = "publish"       # publish / qc / pause / hide / fans / rehearse / init / ...
    account: str = ""          # 如 "1,3,5" 或 all
    pid: str = ""
    count: int = 0
    real: bool = True
    force: bool = False        # gen-copy 用：已有文案也重新生成
    workers: int = 0           # 多账号并行数（0=默认3；1=串行；最多10）


class LoginReq(BaseModel):
    kind: str = "main"         # main(xuanpin 三站点) / compass(罗盘备用号) / douyin(抖音账号)
    name: str = ""             # compass 账号名 或 抖音账号 seq
    url: str = ""


# ---------------------------------------------------------------- API
@app.get("/api/xuanpin/login_status")
def xp_login_status():
    """检测三站点登录态：读采集侧 Chrome profile 的 Cookies 数据库域名"""
    udd = os.environ.get("XP_PROFILE") or os.path.join(DATA, "xuanpin", "chrome-profile")
    cands = [os.path.join(udd, "Default", "Cookies"),
             os.path.join(udd, "Default", "Network", "Cookies")]
    src = next((p for p in cands if os.path.isfile(p)), "")
    hosts = []
    if src:
        import shutil, tempfile, sqlite3
        tmp = ""
        try:
            fd, tmp = tempfile.mkstemp(suffix=".db")
            os.close(fd)
            shutil.copy2(src, tmp)   # Chrome 运行中 DB 被锁，拷副本再查
            con = sqlite3.connect(tmp)
            hosts = [r[0] for r in con.execute("SELECT host_key FROM cookies")]
            con.close()
        except Exception:
            hosts = []
        finally:
            if tmp and os.path.isfile(tmp):
                try: os.remove(tmp)
                except OSError: pass
    def hit(*doms):
        return any(any(d in (h or "") for d in doms) for h in hosts)
    sites = {"buyin": hit("buyin.jinritemai.com", "open.jinritemai.com"),
             "compass": hit("compass.jinritemai.com"),
             "chanxuan": hit("chanxuan.com")}
    # cookie 在 ≠ 登录有效（百应/罗盘 cookie 过期后会跳登录页）。
    # 若 CDP(9222) 里某站点只开着登录页，则判定为未登录。
    try:
        import urllib.request as _ur
        _tabs = json.loads(_ur.urlopen("http://127.0.0.1:9222/json", timeout=1.5).read())
        _urls = [str(t.get("url") or "") for t in _tabs if t.get("type") == "page"]
        _ss = [u for u in _urls if "buyin.jinritemai.com" in u or "douyinec.com" in u]
        if _ss and all(("/login" in u or "account/login" in u or "douyinec.com" in u) for u in _ss):
            sites["buyin"] = False
        _ss = [u for u in _urls if "compass.jinritemai.com" in u]
        if _ss and all(("/login" in u or "account/login" in u) for u in _ss):
            sites["compass"] = False
    except Exception:
        pass
    ok = sum(1 for v in sites.values() if v)
    return {"ok": True, "sites": sites, "done": ok, "total": 3}


@app.get("/api/tasks")
def tasks():
    out = {}
    for name, t in TASKS.items():
        out[name] = {"cmd": t["cmd"], "started": t["started"],
                     "running": t["proc"].poll() is None,
                     "rc": t["proc"].poll(), "log": t["log"]}
    return out


@app.get("/api/logs/latest")
def logs_latest(task: str = "", lines: int = 200):
    """返回某任务前缀下最新的日志尾部（如 xuanpin / pipeline / dymatrix_publish）
    注意: 必须注册在 /api/logs/{name} 之前, 否则 latest 会被 {name} 匹配走"""
    try:
        cands = [f for f in os.listdir(LOGS)
                 if f.startswith(task) and f.endswith(".log")]
    except FileNotFoundError:
        cands = []
    if not cands:
        return JSONResponse({"text": "(暂无日志)"})
    latest = max(cands, key=lambda f: os.path.getmtime(os.path.join(LOGS, f)))
    return JSONResponse({"text": _tail(os.path.join(LOGS, latest), lines),
                         "file": latest})


@app.get("/api/logs/{name}")
def logs(name: str, lines: int = 200):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "bad name")
    return PlainTextResponse(_tail(name if os.path.sep in name else _log_path(name), lines))


@app.api_route("/api/stop/{name}", methods=["GET", "POST"])
def stop(name: str):
    return _stop(name)


# ---- 路径设置(选品表/素材库/音乐库/模板目录) ----
class SettingsReq(BaseModel):
    xp_xlsx: str = ""
    xp_out_root: str = ""
    xp_music: str = ""
    xp_templates: str = ""
    xp_api_key: str = ""
    xp_autoclean: str = "1"
    xp_shell_max_videos: str = "3"
    ai_web_provider: str = ""
    ai_web_auto: str = ""
    idle_close_browser: str = ""
    idle_close_minutes: str = ""
    # 发布后是否暂停千川计划: None=本次不改动(兼容旧前端/未重启场景)
    flow_auto_pause: Optional[bool] = None


@app.get("/api/settings")
def get_settings():
    s = _load_settings()
    out = dict(s)
    for k, v in s.items():
        out[k + "_exists"] = os.path.exists(v)
    out["settings_file"] = SETTINGS_FILE
    out["dym_settings_file"] = os.path.join(DATA, "dymatrix", "settings.json")
    # 浏览器画面(noVNC)外网访问地址：由 compose 环境变量 VNC_PUBLIC_URL 提供。
    # 留空则前端按内网端口探测；配置后前端在「域名访问」时自动改用它。
    out["vnc_public_url"] = os.environ.get("VNC_PUBLIC_URL", "").strip()
    # 脱敏: 只回传掩码提示, 不回传完整卡密。输入框留空 = 沿用已存卡密
    key = (s.get("xp_api_key") or "").strip()
    out.pop("xp_api_key", None)
    out["xp_api_key_set"] = bool(key)
    out["xp_api_key_masked"] = (key[:8] + "…" + key[-4:]) if len(key) > 12 else ("已设置" if key else "")
    # 发布后是否暂停千川计划: 直接读 dymatrix/config.json 的 flow.auto_pause
    try:
        with open(os.path.join(DM_DIR, "config.json"), encoding="utf-8") as f:
            out["flow_auto_pause"] = bool(json.load(f).get("flow", {}).get("auto_pause", False))
    except Exception:
        out["flow_auto_pause"] = False
    return JSONResponse(out)


@app.post("/api/settings")
def save_settings(r: SettingsReq):
    s = _load_settings()
    # xp_api_key 是卡密不是路径: 留空=沿用旧值, 不当目录创建
    key = getattr(r, "xp_api_key", "").strip()
    if key:
        s["xp_api_key"] = key
    ac = getattr(r, "xp_autoclean", "1").strip()
    s["xp_autoclean"] = "0" if ac == "0" else "1"
    # 自动清理阈值: 限制为 0~99 的整数, 非法则沿用旧值
    smv = getattr(r, "xp_shell_max_videos", "3").strip()
    if smv.isdigit() and 0 <= int(smv) <= 99:
        s["xp_shell_max_videos"] = smv
    # 网页 AI 文案：平台白名单 + 自动开关
    awp = getattr(r, "ai_web_provider", "").strip()
    if awp in ("deepseek", "doubao"):
        s["ai_web_provider"] = awp
    awa = getattr(r, "ai_web_auto", "").strip()
    if awa in ("0", "1"):
        s["ai_web_auto"] = awa
    # 空闲自动关闭浏览器: 开关 + 分钟数(1~120, 非法沿用旧值)
    icb = getattr(r, "idle_close_browser", "").strip()
    if icb in ("0", "1"):
        s["idle_close_browser"] = icb
    icm = getattr(r, "idle_close_minutes", "").strip()
    if icm.isdigit() and 1 <= int(icm) <= 120:
        s["idle_close_minutes"] = icm
    for k in ("xp_xlsx", "xp_out_root", "xp_music", "xp_templates"):
        v = getattr(r, k, "").strip()
        if v:
            s[k] = v
    # 确保目录存在(选品表只建父目录; 卡密/开关/阈值跳过)
    for k, v in s.items():
        if k in ("xp_api_key", "xp_autoclean", "xp_shell_max_videos",
                 "ai_web_provider", "ai_web_auto",
                 "idle_close_browser", "idle_close_minutes"):
            continue
        try:
            if k == "xp_xlsx":
                os.makedirs(os.path.dirname(v) or "/", exist_ok=True)
            else:
                os.makedirs(v, exist_ok=True)
        except OSError:
            pass
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    # 发布后是否暂停千川计划 -> 写回 dymatrix/config.json 的 flow.auto_pause
    fap = getattr(r, "flow_auto_pause", None)
    if fap is not None:
        try:
            cfp = os.path.join(DM_DIR, "config.json")
            with open(cfp, encoding="utf-8") as f:
                dmcfg = json.load(f)
            dmcfg.setdefault("flow", {})["auto_pause"] = bool(fap)
            with open(cfp, "w", encoding="utf-8") as f:
                json.dump(dmcfg, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    # 同步发布模块 settings.json 的路径(选品表/素材/音乐/模板)
    warn = ""
    dmp = os.path.join(DATA, "dymatrix", "settings.json")
    try:
        with open(dmp, encoding="utf-8") as f:
            dm = json.load(f)
        dm.setdefault("paths", {})
        dm["paths"]["selection_sheet"] = s["xp_xlsx"]
        dm["paths"]["assets_root"] = s["xp_out_root"]
        dm["paths"].pop("scenery_root", None)
        dm["paths"]["music_root"] = s.get("xp_music", "")
        dm["paths"]["templates_root"] = s.get("xp_templates", "")
        with open(dmp, "w", encoding="utf-8") as f:
            json.dump(dm, f, ensure_ascii=False, indent=2)
    except Exception as e:
        warn = f"发布模块 settings.json 同步失败: {e}"
    return {"ok": True, "warn": warn, "settings": s}


# ---- 违规词管理(可视化: 一行一个词) ----
# 容器内唯一权威来源是 /data/xuanpin（持久化卷）；源码目录仅作首次种子/本地开发兜底。
# 采集进程由 entrypoint 的 XP_BANNED_JSON / XP_VIOLATION_JSON 指向同一份文件。
WORD_FILES = {
    "download": ("下载违规词.json", "视频文案/作者名违规词（采集下载阶段）", "XP_BANNED_JSON"),
    "selection": ("选品违规词.json", "商品标题违规词（选品阶段）", "XP_VIOLATION_JSON"),
}


def _word_path(kind):
    fname, _label, env_key = WORD_FILES.get(kind, WORD_FILES["download"])
    return os.environ.get(env_key) or os.path.join(DATA, "xuanpin", fname)


def _read_words(kind):
    fname = WORD_FILES.get(kind, WORD_FILES["download"])[0]
    # 先读持久化文件；旧部署尚未生成时回退到镜像/源码里的种子。
    candidates = list(dict.fromkeys([
        _word_path(kind), os.path.join(DATA, "xuanpin", fname), os.path.join(XP_DIR, fname)]))
    for p in candidates:
        if os.path.exists(p):
            try:
                data = json.load(open(p, encoding="utf-8"))
                return [str(w).strip() for w in data if str(w).strip()]
            except Exception:
                pass
    return []


@app.get("/api/words")
def get_words():
    return JSONResponse({
        "ok": True,
        "words": {k: _read_words(k) for k in WORD_FILES},
        "labels": {k: v[1] for k, v in WORD_FILES.items()},
        "live_dir": os.path.dirname(_word_path("download")),
    })


class WordsReq(BaseModel):
    download: str = ""
    selection: str = ""


@app.post("/api/words")
def save_words(r: WordsReq):
    def parse(text):
        seen, out = set(), []
        for line in (text or "").splitlines():
            w = line.strip()
            if w and w not in seen:
                seen.add(w)
                out.append(w)
        return out

    payload = {"download": parse(r.download), "selection": parse(r.selection)}
    written = []
    # 先原子写持久化文件；这是采集进程实际读取的权威文件。
    for kind, words in payload.items():
        path = _word_path(kind)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(words, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
            written.append(path)
        except Exception as e:
            return {"ok": False, "error": f"写入 {path} 失败: {e}"}
    # 本地开发/旧命令兼容：源码目录可写时同步一份，失败不影响持久化结果。
    for kind, words in payload.items():
        path = os.path.join(XP_DIR, WORD_FILES[kind][0])
        if os.path.abspath(path) in {os.path.abspath(p) for p in written}:
            continue
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(words, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except OSError:
            pass
    return {"ok": True, "counts": {k: len(v) for k, v in payload.items()},
            "written": written}


@app.get("/api/products")
def products_pool():
    """商品池: 素材库目录(下载状态) + 选品表(标题) 合并, 供控制台表格展示"""
    s = _load_settings()
    root, sheet = s["xp_out_root"], s["xp_xlsx"]
    titles = {}
    try:
        if os.path.exists(sheet):
            sys.path.insert(0, DM_DIR)
            import product_meta  # noqa
            titles = product_meta.load_all({"selection_sheet": sheet}) or {}
    except Exception:
        pass
    items = {}
    try:
        if os.path.isdir(root):
            for d in sorted(os.listdir(root)):
                p = os.path.join(root, d)
                if not d.isdigit() or not os.path.isdir(p):
                    continue
                n_vid = len(glob.glob(os.path.join(p, "视频*.mp4")))
                # 2026-12-05 起素材段替代特效视频：徽章显示素材段数量
                n_seg = len(glob.glob(os.path.join(p, "素材段", "seg_*.mp4")))
                items[d] = {
                    "pid": d,
                    "title": (titles.get(d) or {}).get("title", ""),
                    "downloaded": True,
                    "has_fx": n_seg > 0,
                    "n_seg": n_seg,
                    "has_video": n_vid > 0,
                    "n_videos": n_vid,
                }
    except Exception:
        pass
    for pid, meta in titles.items():
        if str(pid) not in items:
            items[str(pid)] = {"pid": str(pid),
                               "title": (meta or {}).get("title", ""),
                               "downloaded": False, "has_fx": False,
                               "n_seg": 0,
                               "has_video": False, "n_videos": 0}
    # 已发布账号：从发布台账(step1_publish/step1_image_publish 成功记录，
    # 排除[演练])按商品ID归集
    pub = {}
    try:
        import sqlite3
        sys.path.insert(0, DM_DIR)
        import app_settings as _dset
        cfg = _dset.load_config()
        dbf = cfg.get("db_file") or "ledger.db"
        if not os.path.isabs(dbf):
            dbf = os.path.join(DM_DIR, dbf)
        names = {int(a.get("seq", 0)): (a.get("name") or f"账号{a.get('seq')}")
                 for a in _dm_acc_mgr().load_accounts()}
        con = sqlite3.connect(dbf)
        accs = {}
        for seq, det in con.execute(
                "SELECT seq,detail FROM run_log WHERE "
                "step IN ('step1_publish','step1_image_publish') AND ok=1"):
            det = det or ""
            if det.startswith("[演练]"):
                continue
            m = re.match(r"(\d{8,25})\s", det)
            if not m:
                continue
            s = int(seq or 0)
            entry = {"seq": s, "name": names.get(s, f"账号{s}")}
            lst = accs.setdefault(m.group(1), [])
            if entry not in lst:
                lst.append(entry)
        con.close()
        pub = accs
    except Exception:
        pub = {}
    for it in items.values():
        it["published"] = sorted(pub.get(it["pid"], []),
                                 key=lambda x: x["seq"])
    # 文案库存：供批量粘贴导入筛选「仅缺文案商品」并显示清单状态
    copy_stat = {}
    try:
        import copy_lib as _copy_lib
        import app_settings as _copy_cfg_mod
        copy_stat = _copy_lib.stats(_copy_cfg_mod.load_config())
    except Exception:
        pass
    for it in items.values():
        av, tot = copy_stat.get(it["pid"], (0, 0))
        it["copy_avail"] = av
        it["copy_total"] = tot
    return {"ok": True, "root": root, "sheet": sheet,
            "root_exists": os.path.isdir(root),
            "sheet_exists": os.path.exists(sheet),
            "products": sorted(items.values(), key=lambda x: x["pid"])}


class PoolCleanupReq(BaseModel):
    confirm: bool = False
    max_videos: int = 2


def _dir_size(p):
    total = 0
    for dp, _dn, fn in os.walk(p):
        for f in fn:
            try:
                total += os.path.getsize(os.path.join(dp, f))
            except Exception:
                pass
    return total


_ID_RE = re.compile(r"[?&]id=(\d{15,25})")


def _missing_title_pids(root, sheet):
    """素材库目录里缺标题的商品ID列表（标题来源=选品表+overrides）"""
    sys.path.insert(0, DM_DIR)
    import product_meta as _pm
    titles = _pm.load_all({"selection_sheet": sheet}) or {}
    out = []
    for name in sorted(os.listdir(root)):
        p = os.path.join(root, name)
        if name.isdigit() and os.path.isdir(p):
            if not (titles.get(name) or {}).get("title", "").strip():
                out.append(name)
    return out


def _buyin_fetch_titles(pids):
    """用采集浏览器(9222, 已登录百应)在选品广场逐个搜索商品ID取标题。
    放在独立子进程里跑（uvicorn 线程内跑 playwright 状态不可靠），
    脚本内每 pid 等「搜索: <pid>」标签 + 「为你找到以下商品」双确认才取卡片，
    防止把上一轮残留结果/平台热门 fallback 当成搜索结果。"""
    script = os.path.join(APP_ROOT, "webui", "buyin_title_search.py")
    if not os.path.exists(script):
        raise HTTPException(500, f"搜索脚本缺失: {script}")
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":99")
    env.setdefault("XP_PROFILE", os.path.join(DATA, "xuanpin", "chrome-profile"))
    try:
        r = subprocess.run(
            [sys.executable, script, json.dumps(list(pids))],
            capture_output=True, text=True, timeout=600, env=env)
    except subprocess.TimeoutExpired:
        raise HTTPException(500, "选品广场搜索超时（浏览器可能卡住，重试一次）")
    line = next((l for l in reversed((r.stdout or "").splitlines())
                 if l.strip().startswith("{")), "")
    if not line:
        tail = (r.stderr or "")[-300:]
        raise HTTPException(500, f"搜索脚本无输出: {tail}")
    try:
        out = json.loads(line)
    except Exception:
        raise HTTPException(500, f"搜索脚本输出解析失败: {line[:200]}")
    return {str(k): (v or "").strip() for k, v in out.items()}


def _sheet_fill_titles(sheet, titles):
    """把拿到的标题写回选品表 Excel：
    链接列 id 匹配到行且标题列空 → 填标题；表里没有的商品 → 表尾追加一行。
    保存前做一次 .bak 备份。返回 (补到行数, 新增行数)"""
    from openpyxl import load_workbook
    bak = sheet + ".bak-补充标题"
    if not os.path.exists(bak):
        import shutil
        shutil.copy2(sheet, bak)
    wb = load_workbook(sheet)
    filled = appended = 0
    for ws in wb.worksheets:
        head = [c.value for c in ws[1]] if ws.max_row >= 1 else []
        tcol = lcol = None
        for i, c in enumerate(head):
            s2 = str(c or "").strip()
            if not s2:
                continue
            if tcol is None and ("标题" in s2 or "商品名" in s2):
                tcol = i
            if lcol is None and ("链接" in s2 or "url" in s2.lower()):
                lcol = i
        if lcol is None:
            lcol = next((i for i, c in enumerate(head)
                         if c and str(c).startswith("http")), None)
        if tcol is None or lcol is None:
            continue
        seen = set()
        for row in ws.iter_rows(min_row=2):
            link = str(row[lcol].value or "") if len(row) > lcol else ""
            m = _ID_RE.search(link)
            if not m or m.group(1) not in titles:
                continue
            pid = m.group(1)
            seen.add(pid)
            if len(row) > tcol and not str(row[tcol].value or "").strip():
                row[tcol].value = titles[pid]
                filled += 1
        for pid, t in titles.items():
            if pid not in seen:
                nr = ws.max_row + 1
                ws.cell(nr, tcol + 1, t)
                ws.cell(nr, lcol + 1,
                        f"https://haohuo.jinritemai.com/ecommerce/trade/detail/"
                        f"index.html?id={pid}")
                appended += 1
        break     # 只写第一个能识别表头的工作表
    wb.save(sheet)
    return filled, appended


@app.post("/api/pool/fill-titles")
def pool_fill_titles(limit: int = 8, probe: int = 0):
    """商品池「补充标题」：素材库里没标题的商品 →
    百应选品广场搜索商品ID在线取标题 → 写回选品表 Excel（自动备份）。
    probe=1 只统计缺标题数量；否则每批处理 limit 个，前端循环调用直到 done。"""
    s = _load_settings()
    root = s["xp_out_root"]
    sheet = s.get("xp_xlsx") or ""
    if not os.path.isdir(root):
        raise HTTPException(400, f"素材目录不存在: {root}")
    if not sheet or not os.path.exists(sheet):
        raise HTTPException(400, f"选品表不存在: {sheet}（先在设置页配好并上传）")
    missing = _missing_title_pids(root, sheet)
    if probe:
        return {"ok": True, "missing_total": len(missing), "done": not missing}
    if not missing:
        return {"ok": True, "done": True, "missing_total": 0,
                "processed": 0, "got": 0, "remaining": 0,
                "msg": "没有缺标题的商品"}
    batch = missing[:max(1, limit)]
    got_map = _buyin_fetch_titles(batch)
    ok_titles = {k: v for k, v in got_map.items() if v}
    written = appended = 0
    if ok_titles:
        written, appended = _sheet_fill_titles(sheet, ok_titles)
    return {"ok": True, "missing_total": len(missing),
            "processed": len(batch), "got": len(ok_titles),
            "remaining": len(missing) - len(batch),
            "done": len(missing) <= len(batch),
            "excel_written": written, "excel_appended": appended,
            "titles": ok_titles,
            "failed": [k for k in batch if not got_map.get(k)]}


@app.post("/api/pool/cleanup")
def pool_cleanup(r: PoolCleanupReq):
    """商品池「清理空壳文件夹」：
    空壳 = 无视频无特效 / 只有特效没视频 / 视频数 <= max_videos(默认2)。
    confirm=False 只扫描返回清单；confirm=True 把这些文件夹**移动**到
    /data/素材清理回收/<时间戳>/（不直接删除，可随时恢复）"""
    s = _load_settings()
    root = s["xp_out_root"]
    if not os.path.isdir(root):
        raise HTTPException(400, f"素材目录不存在: {root}")
    found = []
    for d in sorted(os.listdir(root)):
        p = os.path.join(root, d)
        if not d.isdigit() or not os.path.isdir(p):
            continue
        vids = glob.glob(os.path.join(p, "视频*.mp4"))
        segs = glob.glob(os.path.join(p, "素材段", "seg_*.mp4"))
        fxs = glob.glob(os.path.join(p, "特效视频", "*.mp4"))
        nv, ns, nf = len(vids), len(segs), len(fxs)
        if nv == 0 and ns == 0 and nf == 0:
            reason = "空壳(无视频无素材段)"
        elif nv == 0 and (ns > 0 or nf > 0):
            reason = f"只有成品没视频(素材段{ns}/特效{nf})"
        elif 0 < nv <= r.max_videos:
            reason = f"视频只有{nv}个"
        else:
            continue
        found.append({"pid": d, "reason": reason, "videos": nv, "fx": nf,
                      "size_mb": round(_dir_size(p) / 1048576, 1)})
    if not r.confirm:
        return {"ok": True, "dry": True, "items": found,
                "total_mb": round(sum(i["size_mb"] for i in found), 1)}
    if not found:
        return {"ok": True, "moved": [], "msg": "没有需要清理的文件夹 ✅"}
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    trash_root = os.path.join(os.path.dirname(root.rstrip("/")) or "/data",
                              "素材清理回收", ts)
    os.makedirs(trash_root, exist_ok=True)
    moved, errs = [], []
    for it in found:
        src = os.path.join(root, it["pid"])
        try:
            shutil.move(src, os.path.join(trash_root, it["pid"]))
            moved.append(it)
        except Exception as e:
            errs.append({"pid": it["pid"], "error": str(e)})
    msg = f"已移走 {len(moved)} 个文件夹到 {trash_root}"
    # 同步删选品表对应行，避免残留行在商品池里永远显示「待下载」
    excel_removed = 0
    sheet = s.get("xp_xlsx") or ""
    if moved and sheet and os.path.exists(sheet):
        try:
            excel_removed = _sheet_delete_pids(sheet, [it["pid"] for it in moved])
            if excel_removed:
                msg += f"，选品表删 {excel_removed} 行"
        except Exception as e:
            errs.append({"pid": "-", "error": f"选品表删行失败: {e}"})
    if errs:
        msg += f"；{len(errs)} 个失败: " + "; ".join(e["pid"] for e in errs)
    return {"ok": True, "moved": moved, "errors": errs, "trash": trash_root,
            "excel_removed": excel_removed, "msg": msg}


class PoolDeleteReq(BaseModel):
    pids: list


def _sheet_delete_pids(sheet, pids):
    """从选品表 Excel 删除链接列命中给定商品ID的行。
    保存前做一次 .bak-删除商品 备份。返回删除的行数"""
    from openpyxl import load_workbook
    bak = sheet + ".bak-删除商品"
    if not os.path.exists(bak):
        shutil.copy2(sheet, bak)
    wb = load_workbook(sheet)
    removed = 0
    pidset = set(pids)
    for ws in wb.worksheets:
        head = [c.value for c in ws[1]] if ws.max_row >= 1 else []
        lcol = None
        for i, c in enumerate(head):
            s2 = str(c or "").strip()
            if lcol is None and ("链接" in s2 or "url" in s2.lower()):
                lcol = i
        if lcol is None:
            lcol = next((i for i, c in enumerate(head)
                         if c and str(c).startswith("http")), None)
        if lcol is None:
            continue
        drop = []
        for row in ws.iter_rows(min_row=2):
            link = str(row[lcol].value or "") if len(row) > lcol else ""
            m = _ID_RE.search(link)
            if m and m.group(1) in pidset:
                drop.append(row[0].row)
        for ridx in reversed(drop):
            ws.delete_rows(ridx)
        removed += len(drop)
        break     # 只处理第一个能识别表头的工作表
    wb.save(sheet)
    return removed


@app.post("/api/pool/delete")
def pool_delete(r: PoolDeleteReq):
    """商品池右键/多选删除商品：
    ① 素材文件夹移到 /data/素材清理回收/<时间戳>-手动删除/（可恢复）
    ② 选品表 Excel 删对应行（自动备份）
    ③ 发布台账 products 表删该商品记录（发布历史 run_log 保留）"""
    s = _load_settings()
    root, sheet = s["xp_out_root"], s["xp_xlsx"]
    if not os.path.isdir(root):
        raise HTTPException(400, f"素材目录不存在: {root}")
    good = [str(p).strip() for p in (r.pids or []) if str(p).strip().isdigit()]
    if not good:
        raise HTTPException(400, "没有有效的商品ID")
    # ① 文件夹移入回收站
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    trash_root = os.path.join(os.path.dirname(root.rstrip("/")) or "/data",
                              "素材清理回收", f"{ts}-手动删除")
    os.makedirs(trash_root, exist_ok=True)
    moved, errs = [], []
    for pid in good:
        src = os.path.join(root, pid)
        if os.path.isdir(src):
            try:
                shutil.move(src, os.path.join(trash_root, pid))
                moved.append(pid)
            except Exception as e:
                errs.append({"pid": pid, "error": str(e)})
    # ② 选品表删行
    excel_removed = 0
    if sheet and os.path.exists(sheet):
        try:
            excel_removed = _sheet_delete_pids(sheet, good)
        except Exception as e:
            errs.append({"pid": "-", "error": f"选品表删行失败: {e}"})
    # ③ 台账删记录
    ledger_removed = 0
    try:
        import sqlite3
        sys.path.insert(0, DM_DIR)
        import app_settings as _dset
        cfg = _dset.load_config()
        dbf = cfg.get("db_file") or "ledger.db"
        if not os.path.isabs(dbf):
            dbf = os.path.join(DM_DIR, dbf)
        con = sqlite3.connect(dbf)
        for pid in good:
            cur = con.execute("DELETE FROM products WHERE pid=?", (pid,))
            ledger_removed += cur.rowcount if cur.rowcount > 0 else 0
        con.commit()
        con.close()
    except Exception as e:
        errs.append({"pid": "-", "error": f"台账删除失败: {e}"})
    msg = f"已删除 {len(moved)} 个商品（文件夹已移入素材清理回收）"
    if excel_removed:
        msg += f"，选品表删 {excel_removed} 行"
    if errs:
        msg += f"；{len(errs)} 项失败"
    return {"ok": True, "deleted": moved, "excel_removed": excel_removed,
            "ledger_removed": ledger_removed, "errors": errs,
            "trash": trash_root, "msg": msg}


@app.post("/api/upload/sheet")
async def upload_sheet(request: Request, name: str = "选品结果.xlsx"):
    """网页直接上传选品表(xlsx 原始字节流), 保存到当前设置的选品表路径
    注: 故意不用 multipart/UploadFile, 避免依赖容器里没有的 python-multipart"""
    s = _load_settings()
    dest = s["xp_xlsx"]
    os.makedirs(os.path.dirname(dest) or "/", exist_ok=True)
    data = await request.body()
    if not data:
        raise HTTPException(400, "空文件")
    if not (name.lower().endswith(".xlsx") or name.lower().endswith(".xls")):
        raise HTTPException(400, "请上传 .xlsx 文件")
    with open(dest, "wb") as f:
        f.write(data)
    return {"ok": True, "saved_to": dest, "size": len(data), "filename": name}


@app.get("/api/browse")
def browse(path: str = "/"):
    """目录浏览(路径设置里点选文件夹用), 只返回子目录列表"""
    p = os.path.realpath(path)
    dirs, files = [], []
    try:
        for e in os.scandir(p):
            try:
                if e.is_dir(follow_symlinks=True):
                    if not e.name.startswith("."):
                        dirs.append(e.name)
                elif e.is_file():
                    files.append(e.name)
            except OSError:
                pass
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e), "path": p, "dirs": []})
    return JSONResponse({"ok": True, "path": p,
                         "dirs": sorted(dirs), "files": sorted(files)[:20]})


# ---- 百应掉线自动登录（手机号 + 短信验证码；短信来自 PhoneHub）----
class BuyinLoginReq(BaseModel):
    enabled: bool = True
    phone: str = ""
    device: str = ""
    hub_url: str = ""
    hub_password: str = ""


def _buyin_login_mod():
    if XP_DIR not in sys.path:
        sys.path.insert(0, XP_DIR)
    env = os.environ
    env.setdefault("XP_PROFILE", os.path.join(DATA, "xuanpin", "chrome-profile"))
    env.setdefault("XP_DATA_DIR", os.path.join(DATA, "xuanpin"))
    import buyin_login
    return buyin_login


@app.get("/api/xuanpin/buyin_login")
def buyin_login_get():
    mod = _buyin_login_mod()
    cfg = mod.load_cfg()
    out = {"ok": True, "enabled": bool(cfg.get("enabled", True)),
           "phone": cfg.get("phone") or "", "device": cfg.get("device") or "",
           "hub_url": cfg.get("hub_url") or mod.DEFAULT_HUB,
           "has_password": bool(cfg.get("hub_password")),
           "devices": [], "error": ""}
    try:
        devs = mod.list_devices(cfg, timeout=6)
        out["devices"] = [{"label": d["label"], "online": d["online"]} for d in devs]
    except Exception as e:
        out["error"] = f"连接 PhoneHub 失败: {type(e).__name__} {str(e)[:100]}"
    return out


@app.post("/api/xuanpin/buyin_login")
def buyin_login_save(r: BuyinLoginReq):
    mod = _buyin_login_mod()
    cfg = mod.load_cfg()
    phone = re.sub(r"\D", "", r.phone or "")
    if phone and (len(phone) != 11 or not phone.startswith("1")):
        raise HTTPException(400, "手机号需为 11 位数字")
    cfg["enabled"] = bool(r.enabled)
    cfg["phone"] = phone
    if (r.device or "").strip():
        cfg["device"] = r.device.strip()
    if (r.hub_url or "").strip():
        cfg["hub_url"] = r.hub_url.strip().rstrip("/")
    if (r.hub_password or "").strip():
        cfg["hub_password"] = r.hub_password.strip()
    path = mod.save_cfg(cfg)
    return {"ok": True, "path": path}


@app.post("/api/xuanpin/buyin_login/run")
def buyin_login_run():
    mod = _buyin_login_mod()
    cfg = mod.load_cfg()
    if not cfg.get("phone"):
        raise HTTPException(400, "请先填写百应登录手机号并保存")
    if not cfg.get("device"):
        raise HTTPException(400, "请先选择收短信的手机（PhoneHub 编号）并保存")
    if not cfg.get("hub_password"):
        raise HTTPException(400, "请先填写 PhoneHub 访问密码并保存")
    env = dict(os.environ)
    env["XP_PROFILE"] = os.path.join(DATA, "xuanpin", "chrome-profile")
    env["XP_DATA_DIR"] = os.path.join(DATA, "xuanpin")
    env.setdefault("DISPLAY", ":99")
    cmd = [sys.executable, os.path.join(XP_DIR, "buyin_login.py"), "--force"]
    return _spawn("buyin_login", cmd, XP_DIR, env_extra=env)


@app.get("/api/xuanpin/buyin_login/log")
def buyin_login_log(lines: int = 60):
    t = TASKS.get("buyin_login")
    p = (t or {}).get("log") or ""
    if not p or not os.path.exists(p):
        return {"ok": True, "running": False, "log": "", "rc": None}
    running = bool(t and t["proc"].poll() is None)
    return {"ok": True, "running": running, "rc": None if running else t["proc"].poll(),
            "log": _tail(p, lines)}


# ---- xuanpin ----
@app.post("/api/xuanpin/run")
def xuanpin_run(r: XuanpinReq):
    py = sys.executable
    if r.mode == "cart-sync":
        cmd = [py, "cart_to_excel.py"]
    elif r.mode == "cart-process":
        # 2026-11-25: 自动处理选品车 —— 表+池里都有的移出车,
        # 没入库/没素材的下载素材并写入选品表
        cmd = [py, "cart_process.py"]
    elif r.mode == "select":
        cmd = [py, "process_cards.py", "-n", str(r.limit),
               "--min-sale", str(r.min_sale), "--min-commission", str(r.min_commission)]
        if r.ignore_filters:
            cmd.append("--ignore-filters")
    elif r.mode == "download":
        cmd = [py, "batch_download.py", "--source", r.source]
        if r.only:
            cmd += ["--only", r.only]
        elif r.all_excel:
            pass
        else:
            # 默认: 有选品先下载本次新增, 然后循环把选品车商品全部下载, 直至选品车没商品
            cmd += ["--from-last", "--from-cart"]
        if r.no_fx:
            cmd.append("--no-fx")
        if r.no_cart_del:
            cmd.append("--no-cart-del")
    elif r.mode == "fix-cover":
        cmd = [py, "batch_download.py", "--fix-cover"]
    elif r.mode == "fx-only":
        cmd = [py, "batch_download.py", "--fx-only"]
    elif r.mode == "all":
        cmd = [py, "run_all.py", "--source", r.source,
               "--min-sale", str(r.min_sale), "--min-commission", str(r.min_commission)]
        if r.limit:
            cmd += ["-n", str(r.limit)]
        if r.only:
            cmd += ["--only", r.only]
        if r.all_excel:
            cmd.append("--all-excel")
        if r.no_fx:
            cmd.append("--no-fx")
        if r.no_cart_del:
            cmd.append("--no-cart-del")
        if r.ignore_filters:
            cmd.append("--ignore-filters")
    else:
        raise HTTPException(400, f"未知 mode: {r.mode}")
    # 罗盘多账号自动切换：配置了备用罗盘号且当前号 200 条/日配额用尽时，
    # 自动拉起下一个已登录账号的专用浏览器继续（未配置备用号时切换器自动不生效）
    env = dict(_path_env())
    if r.mode in ("download", "all", "cart-process"):
        env["XP_SWITCH_ACC"] = "1"
    return _spawn("xuanpin", cmd, XP_DIR, env_extra=env)


# ---- 文案 AI 配置（读写 dymatrix settings.json 的 ai 段）----
DYM_SETTINGS = os.path.join(DATA, "dymatrix", "settings.json")
_AI_PROVIDERS = {
    "zhipu": {"label": "智谱 GLM（有免费模型，推荐）",
              "api_base": "https://open.bigmodel.cn/api/paas/v4",
              "model": "glm-4.5-flash"},
    "siliconflow": {"label": "硅基流动（部分模型免费）",
                    "api_base": "https://api.siliconflow.cn/v1",
                    "model": "Qwen/Qwen2.5-7B-Instruct"},
    "deepseek": {"label": "DeepSeek（便宜、效果好）",
                 "api_base": "https://api.deepseek.com/v1",
                 "model": "deepseek-chat"},
}


def _read_dym_settings():
    try:
        with open(DYM_SETTINGS, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


@app.get("/api/dymatrix/ai")
def dym_ai_get():
    ai = _read_dym_settings().get("ai", {})
    key = (ai.get("api_key") or "").strip()
    return {"enabled": bool(ai.get("enabled")), "provider": ai.get("provider") or "zhipu",
            "api_base": ai.get("api_base") or "", "model": ai.get("model") or "",
            "has_key": bool(key),
            "key_hint": (key[:4] + "****" + key[-4:]) if len(key) > 8 else ("已填" if key else ""),
            "providers": {k: {"label": v["label"], "api_base": v["api_base"],
                              "model": v["model"]} for k, v in _AI_PROVIDERS.items()}}


class AiReq(BaseModel):
    provider: str = "zhipu"
    api_key: str = ""
    model: str = ""
    enabled: bool = True


@app.post("/api/dymatrix/ai")
def dym_ai_save(r: AiReq):
    dm = _read_dym_settings()
    prov = _AI_PROVIDERS.get(r.provider)
    if not prov:
        raise HTTPException(400, f"未知服务商: {r.provider}")
    ai = dict(dm.get("ai", {}))
    ai.update({"enabled": bool(r.enabled), "provider": r.provider,
               "api_base": prov["api_base"], "model": r.model.strip() or prov["model"]})
    if r.api_key.strip():                 # 留空 = 沿用已存的 key
        ai["api_key"] = r.api_key.strip()
    dm["ai"] = ai
    os.makedirs(os.path.dirname(DYM_SETTINGS), exist_ok=True)
    with open(DYM_SETTINGS, "w", encoding="utf-8") as f:
        json.dump(dm, f, ensure_ascii=False, indent=1)
    return {"ok": True, "model": ai["model"], "has_key": bool(ai.get("api_key"))}


@app.post("/api/dymatrix/ai-test")
def dym_ai_test():
    """用当前配置真实调一次 AI，返回生成结果或报错"""
    ai = _read_dym_settings().get("ai", {})
    if not (ai.get("api_key") or "").strip():
        return {"ok": False, "error": "API Key 为空：请先填入 Key 并保存"}
    sys.path.insert(0, DM_DIR)
    try:
        import title_gen  # noqa
        r = title_gen._ai_call(ai, '连通性测试：请输出 {"title":"测试","tag_seeds":["测试"]}', 30)
        return {"ok": True, "result": r}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# ---- 商品图 AI（Agnes 图生图）：图文发布用 AI 重绘商品图 ----
_IMAGE_AI_DEFAULT = {
    "enabled": True,
    "api_base": "https://api.agnes-ai.cn/v1",
    "api_keys": "",
    "model": "agnes-image-2.5-flash",
    "size": "1080x1920",
    "gen_count": 4,
    "prompt": "",
    "auto_prompt": True,
    "person_mode": "person",
    "max_retries": 4,
    "concurrency": 2,
    "timeout": 180,
}


def _norm_person_mode(v):
    s = str(v or "").strip().lower()
    if s in ("hand", "手部", "手", "手部试用", "手部出镜", "手模"):
        return "hand"
    if s in ("person", "people", "human", "model", "real", "真人", "人物",
             "真人试用", "人物出镜", "真人出镜", "半身"):
        return "person"
    return "off"


def _image_ai_out(ia):
    keys = [k.strip() for k in re.split(r"[\s,，;；]+", ia.get("api_keys") or "")
            if k.strip()]
    hints = [(k[:6] + "…" + k[-4:]) if len(k) > 12 else "已填" for k in keys]
    out = {k: ia.get(k, v) for k, v in _IMAGE_AI_DEFAULT.items()
           if k != "api_keys"}
    out["person_mode"] = _norm_person_mode(ia.get("person_mode"))
    # 用户要求：已存的 Key 明文回显（有几个显示几个），前端直接填进输入框
    out.update({"has_keys": bool(keys), "keys_count": len(keys),
                "keys": keys,
                "keys_hint": hints, "settings_file": DYM_SETTINGS})
    return out


@app.get("/api/dymatrix/image-ai")
def dym_image_ai_get():
    ia = dict(_IMAGE_AI_DEFAULT)
    ia.update(_read_dym_settings().get("image_ai") or {})
    return _image_ai_out(ia)


class ImageAiReq(BaseModel):
    enabled: Optional[bool] = None
    api_base: Optional[str] = None
    api_keys: Optional[str] = None      # 留空=沿用已存；clear_keys=true 才清空
    clear_keys: Optional[bool] = None
    model: Optional[str] = None
    size: Optional[str] = None
    gen_count: Optional[int] = None
    prompt: Optional[str] = None
    auto_prompt: Optional[bool] = None
    person_mode: Optional[str] = None
    max_retries: Optional[int] = None
    concurrency: Optional[int] = None
    timeout: Optional[int] = None


@app.post("/api/dymatrix/image-ai")
def dym_image_ai_save(r: ImageAiReq):
    dm = _read_dym_settings()
    ia = dict(_IMAGE_AI_DEFAULT)
    ia.update(dm.get("image_ai") or {})
    if r.enabled is not None:
        ia["enabled"] = bool(r.enabled)
    if r.api_base is not None:
        v = r.api_base.strip()
        if not re.match(r"^https?://", v):
            raise HTTPException(400, "api_base 需以 http:// 或 https:// 开头")
        ia["api_base"] = v.rstrip("/")
    if r.clear_keys:
        ia["api_keys"] = ""
    elif r.api_keys is not None and r.api_keys.strip():
        ia["api_keys"] = r.api_keys.strip()
    if r.model is not None:
        v = r.model.strip()
        if not v:
            raise HTTPException(400, "model 不能为空")
        ia["model"] = v
    if r.size is not None:
        v = r.size.strip().lower().replace("×", "x").replace("*", "x")
        if not re.match(r"^\d{3,4}x\d{3,4}$", v):
            raise HTTPException(400, "size 格式应为 宽x高，如 1080x1920")
        ia["size"] = v
    if r.gen_count is not None:
        if not (1 <= int(r.gen_count) <= 9):
            raise HTTPException(400, "gen_count 需在 1~9 之间")
        ia["gen_count"] = int(r.gen_count)
    if r.prompt is not None:
        ia["prompt"] = r.prompt.strip()
    if r.auto_prompt is not None:
        ia["auto_prompt"] = bool(r.auto_prompt)
    if r.person_mode is not None:
        ia["person_mode"] = _norm_person_mode(r.person_mode)
    if r.max_retries is not None:
        if not (0 <= int(r.max_retries) <= 10):
            raise HTTPException(400, "max_retries 需在 0~10 之间")
        ia["max_retries"] = int(r.max_retries)
    if r.concurrency is not None:
        if not (1 <= int(r.concurrency) <= 8):
            raise HTTPException(400, "concurrency 需在 1~8 之间")
        ia["concurrency"] = int(r.concurrency)
    if r.timeout is not None:
        if not (10 <= int(r.timeout) <= 600):
            raise HTTPException(400, "timeout 需在 10~600 秒之间")
        ia["timeout"] = int(r.timeout)
    dm["image_ai"] = ia
    os.makedirs(os.path.dirname(DYM_SETTINGS), exist_ok=True)
    tmp = DYM_SETTINGS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dm, f, ensure_ascii=False, indent=1)
    os.replace(tmp, DYM_SETTINGS)
    return {"ok": True, "image_ai": _image_ai_out(ia)}


# ---- xuanpin 罗盘多账号登录 ----
@app.api_route("/api/xuanpin/login-compass", methods=["GET", "POST"])
def xuanpin_login_compass(name: str):
    """给指定罗盘备用账号打开浏览器（供 noVNC 扫码）；主浏览器账号走 /api/login main 流程"""
    sys.path.insert(0, XP_DIR)
    import multi_account  # noqa
    if name == multi_account.MAIN_NAME:
        # 账号1 = 主浏览器(chrome-profile, 9222)：复用三站点扫码的启动逻辑, 只开罗盘页
        res = login(LoginReq(kind="main", url=multi_account.COMPASS_URL))
        res.setdefault("port", 9222)
        return res
    accs = multi_account.list_accounts()
    acc = next((a for a in accs if a["name"] == name), None)
    if not acc:
        raise HTTPException(404, f"罗盘账号不存在: {name}（先在 /data/xuanpin/compass_accounts.json 里添加）")
    ok = multi_account.launch_chrome(acc)
    if not ok:
        raise HTTPException(500,
            "罗盘浏览器启动失败，请把 data/logs/webui.log 或 chrome.log 发给助手排查")
    return {"ok": ok, "port": acc.get("port")}


@app.api_route("/api/xuanpin/add-compass", methods=["GET", "POST"])
def xuanpin_add_compass(name: str):
    sys.path.insert(0, XP_DIR)
    import multi_account  # noqa
    acc = multi_account.add_account(name)
    return {"ok": True, "account": acc}


@app.api_route("/api/xuanpin/del-compass", methods=["GET", "POST"])
def xuanpin_del_compass(name: str):
    """删除罗盘备用账号（登录目录保留在 compass-accounts/<名称>，可手动删）"""
    sys.path.insert(0, XP_DIR)
    import multi_account  # noqa
    if name == multi_account.MAIN_NAME:
        raise HTTPException(400, "主浏览器账号是固定账号，不能删除")
    if not any(a["name"] == name for a in multi_account.list_accounts()):
        raise HTTPException(404, f"罗盘账号不存在: {name}")
    multi_account.remove_account(name)
    return {"ok": True, "accounts": multi_account.list_accounts()}


@app.get("/api/xuanpin/compass-status")
def xuanpin_compass_status():
    sys.path.insert(0, XP_DIR)
    import multi_account  # noqa
    out = []
    # 账号1(主浏览器) 也在配额池里, 一起展示
    mains = [multi_account.main_account()]
    for a in mains + multi_account.list_accounts():
        running, logged = multi_account.probe_status(a)
        q = multi_account.quota_of(a.get("name", ""))
        out.append({"name": a["name"], "port": a.get("port"), "main": a.get("main", False),
                    "running": running, "logged": logged, "quota_left": q})
    return out


# ---- dymatrix ----
@app.post("/api/dymatrix/run")
def dymatrix_run(r: DymatrixReq):
    py = sys.executable
    valid = {"publish", "qc", "qc-fix", "pause", "hide", "fans", "rehearse",
             "init", "setcount", "status", "export", "gen-copy", "copies",
             "gen-fx", "stats", "night-health"}
    if r.cmd not in valid:
        raise HTTPException(400, f"未知命令: {r.cmd}")
    cmd = [py, "run.py", r.cmd]
    if r.account and r.account.lower() != "all":
        cmd += ["--account", r.account]
    elif r.account.lower() == "all":
        cmd.append("--all")
    if r.pid:
        cmd += ["--pid", r.pid]
    if r.cmd == "setcount" and r.count > 0:
        cmd += ["--count", str(r.count)]
    if r.cmd == "rehearse":
        cmd.append("--dry")            # 演练永远不点发布按钮
    elif r.cmd == "publish":
        # 不勾「本次真发」= 演练，必须显式传 --dry，
        # 否则会落到 config.json 的 confirm=true 真发布（2026-11-23 事故）
        cmd.append("--real" if r.real else "--dry")
    if r.cmd == "gen-copy":
        if r.count > 0:
            cmd += ["--count", str(r.count)]
        if r.force:
            cmd.append("--force")
    if r.cmd in ("publish", "qc", "qc-fix", "hide", "pause", "fans"):
        # 多账号并行：每个账号一个独立子进程（同「爆款商品发布」），
        # 默认并发 3；传 1 强制串行（最多 10）
        w = int(r.workers) if r.workers and r.workers > 0 else 3
        w = max(1, min(10, w))
        if w > 1:
            cmd += ["--workers", str(w)]
    return _spawn(f"dymatrix_{r.cmd}", cmd, DM_DIR)


# ---- 爆款商品发布（批量商品ID：搜源素材下载 → 补录选品表 → 按账号管理发布类型（图文/视频）挂车发布 → 千川源素材建计划）----
def _hot_lib():
    sys.path.insert(0, DM_DIR)
    import hot_lib
    return hot_lib


class HotAddReq(BaseModel):
    ids: str = ""


@app.post("/api/hot/add")
def hot_add(r: HotAddReq):
    pids = []
    for x in re.findall(r"\d{10,25}", r.ids or ""):
        if x not in pids:
            pids.append(x)
    if not pids:
        raise HTTPException(400, "没有识别到商品ID（应为纯数字，多个用逗号/换行/空格分隔）")
    res = _hot_lib().add_items(pids)
    return {"ok": True, **res}


def _hot_asset_brief(pid, root):
    """商品目录当前素材概况: (视频-N.mp4 条数, 是否有商品图)"""
    d = os.path.join(root, str(pid))
    if not os.path.isdir(d):
        return 0, False
    try:
        names = os.listdir(d)
    except OSError:
        return 0, False
    nv = sum(1 for f in names
             if f.startswith("视频-") and f.lower().endswith(".mp4"))
    cov = any(f.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
              for f in names)
    return nv, cov


@app.get("/api/hot/list")
def hot_list():
    hl = _hot_lib()
    items = hl.list_items()
    root = _load_settings().get("xp_out_root") or ""
    for it in items:
        nv, cov = _hot_asset_brief(it["pid"], root) if root else (0, False)
        it["videos"] = nv
        it["has_cover"] = cov
    t = TASKS.get("hot_publish")
    running = bool(t and t["proc"].poll() is None)
    return {"ok": True, "items": items, "summary": hl.summary(),
            "running": running,
            "rc": (t["proc"].poll() if t else None),
            "started": (t["started"] if t else None),
            "mode": (hl.kv_get("run_mode", "") if running else ""),
            "last_accounts": hl.kv_get("last_accounts", "all"),
            "last_distribute": hl.kv_get("last_distribute", "rotate")}


def _hot_busy():
    for nm in ("xuanpin", "dymatrix_publish"):
        tt = TASKS.get(nm)
        if tt and tt["proc"].poll() is None:
            raise HTTPException(409, f"任务「{nm}」正在运行，请等它结束或先停止，再启动爆款发布")


class HotRunReq(BaseModel):
    accounts: str = "all"
    distribute: str = "rotate"
    mode: str = "publish"    # publish=开始批量发布；both=一键采集+发布（先采集全部待采集商品再发布）
    workers: int = 3         # 账号级并发数（同时最多几个账号在发布）
    acc_batch: int = 3       # 每个账号每批最多连续发几个商品（一批只等一次 240 秒）
    batch_size: int = 5      # 兼容旧前端，已忽略


@app.post("/api/hot/run")
def hot_run(r: HotRunReq):
    hl = _hot_lib()
    # 与采集/发布共用浏览器：别的采集或发布任务在跑时不并发启动
    _hot_busy()
    if hl.count_state("pending") + hl.count_state("collected") <= 0:
        raise HTTPException(400, "商品库没有待处理的商品（先加入商品ID，或对已完成商品点「重试/补发」）")
    dist_raw = (r.distribute or "rotate").strip()
    if dist_raw not in ("rotate", "single", "multi"):
        raise HTTPException(400, f"分配方式无效: {dist_raw}")
    mode_raw = (r.mode or "publish").strip()
    if mode_raw not in ("publish", "both"):
        raise HTTPException(400, f"运行模式无效: {mode_raw}")
    try:
        workers = int(r.workers if r.workers is not None else 3)
        acc_batch = int(r.acc_batch if r.acc_batch is not None else 3)
    except Exception:
        raise HTTPException(400, "并发数/每批数量无效")
    if not (1 <= workers <= 10) or not (1 <= acc_batch <= 10):
        raise HTTPException(400, "并发数/每批数量需在 1~10 之间")
    acc_raw = (r.accounts or "all").strip()
    if not acc_raw or acc_raw.lower() == "all":
        acc = "all"
    else:
        seqs = re.findall(r"\d+", acc_raw)
        if not seqs:
            raise HTTPException(400, f"账号参数无效: {acc_raw}")
        acc = ",".join(seqs)
    cmd = [sys.executable, "hot_publish.py", "--accounts", acc,
           "--mode", mode_raw, "--distribute", dist_raw,
           "--workers", str(workers), "--acc-batch", str(acc_batch)]
    env = dict(_path_env())
    env.update({"XP_SWITCH_ACC": "1", "PYTHONUNBUFFERED": "1"})
    res = _spawn("hot_publish", cmd, DM_DIR, env_extra=env)
    hl.kv_set("last_accounts", acc)
    hl.kv_set("last_distribute", dist_raw)
    return {**res, "ok": True, "accounts": acc, "distribute": dist_raw,
            "mode": mode_raw, "workers": workers, "acc_batch": acc_batch}


@app.post("/api/hot/collect")
def hot_collect():
    """「开始采集」：采集商品库所有待采集商品素材（无素材删除商品库+选品表）。"""
    hl = _hot_lib()
    _hot_busy()
    if hl.count_state("pending") <= 0:
        raise HTTPException(400, "商品库没有「待采集」的商品（先粘贴商品ID并点「加入商品库」）")
    cmd = [sys.executable, "hot_publish.py", "--mode", "collect"]
    env = dict(_path_env())
    env.update({"XP_SWITCH_ACC": "1", "PYTHONUNBUFFERED": "1"})
    res = _spawn("hot_publish", cmd, DM_DIR, env_extra=env)
    return {**res, "ok": True}


class HotPidsReq(BaseModel):
    pids: list[str] = []


@app.post("/api/hot/retry")
def hot_retry(r: HotPidsReq):
    res = _hot_lib().retry_items([str(x) for x in (r.pids or [])])
    return {"ok": True, **res}


@app.post("/api/hot/delete")
def hot_delete(r: HotPidsReq):
    res = _hot_lib().delete_items([str(x) for x in (r.pids or [])])
    return {"ok": True, **res}


class HotClearReq(BaseModel):
    scope: str = "finished"


@app.post("/api/hot/clear")
def hot_clear(r: HotClearReq):
    res = _hot_lib().clear_items("all" if r.scope == "all" else "finished")
    return {"ok": True, **res}


# ---- 文案：网页版 AI 整段粘贴，批量自动绑定商品并入庫 ----
class CopyImportBulkReq(BaseModel):
    pids: list[str] = []
    titles: list[str] = []
    text: str
    dry_run: bool = False


@app.post("/api/dymatrix/copy-import-bulk")
def dymatrix_copy_import_bulk(r: CopyImportBulkReq):
    pids = [str(p).strip() for p in (r.pids or []) if str(p).strip()]
    if not pids:
        raise HTTPException(400, "商品清单为空")
    if not (r.text or "").strip():
        raise HTTPException(400, "粘贴内容为空")
    sys.path.insert(0, DM_DIR)
    import app_settings
    import batch_copy
    cfg = app_settings.load_config()
    return batch_copy.import_pasted_bulk(
        cfg, pids, r.titles, r.text, dry_run=r.dry_run)


# ---- 网页版 AI 自动批量生成文案（DeepSeek / 豆包）----
class AiCopyReq(BaseModel):
    action: str = "run"          # run / login / dry-run
    provider: str = ""           # 留空=用设置里的


@app.post("/api/ai-copy")
def ai_copy(r: AiCopyReq):
    """后台启动网页 AI 文案任务（打开网页→发指令→抓回复→自动入库）。
    action=login 只打开登录页供 noVNC 扫码；dry-run 只返回指令预览。"""
    py = sys.executable
    cmd = [py, "ai_copy_web.py"]
    action = (r.action or "run").strip()
    if action == "login":
        cmd.append("--login")
    elif action == "dry-run":
        cmd.append("--dry-run")
    if (r.provider or "").strip():
        cmd += ["--provider", r.provider.strip()]
    env = dict(_path_env())
    return _spawn("ai_copy_web", cmd, XP_DIR, env_extra=env)


@app.get("/api/ai-copy/status")
def ai_copy_status():
    """配置状态 + 缺文案商品数；登录态需实际开浏览器才能精确判断，这里给 profile 状态。"""
    s = _load_settings()
    provider = (s.get("ai_web_provider") or "deepseek").strip()
    prof = os.path.join(DATA, "xuanpin", "ai-chrome-profile")
    # 数缺文案商品（复用 copy_lib + 商品池，容错）
    missing = 0
    total = 0
    have = 0
    try:
        sys.path.insert(0, DM_DIR)
        import app_settings as _dset
        import copy_lib as _cl
        import product_meta as _pm
        cfg = _dset.load_config()
        stat = _cl.stats(cfg)
        root = cfg.get("assets_root") or ""
        pids = set()
        if root and os.path.isdir(root):
            pids = {d for d in os.listdir(root)
                    if d.isdigit() and os.path.isdir(os.path.join(root, d))}
        pids.update(stat.keys())
        total = len(pids)
        missing = sum(1 for p in pids if stat.get(p, (0, 0))[0] <= 0)
        have = total - missing
    except Exception:
        pass
    return {"ok": True, "provider": provider,
            "provider_name": "DeepSeek" if provider == "deepseek" else "豆包",
            "auto": (s.get("ai_web_auto") or "0") == "1",
            "profile_exists": os.path.isdir(prof),
            "missing_products": missing,
            "total_products": total,
            "have_copy": have}


# ---- 账号固定模板特效：素材段预生成（商品维度）----
@app.post("/api/tpl-fx/segments")
def tpl_fx_segments(r: DymatrixReq):
    """给商品预生成素材段（pid 为空=全部商品）。发布时按账号模板拼接。"""
    py = sys.executable
    cmd = [py, "tpl_fx.py"]
    if r.pid:
        cmd += ["segments", r.pid]
        if r.count > 0:
            cmd += ["--count", str(r.count)]
    else:
        cmd += ["segments-all"]
        if r.count > 0:
            cmd += ["--count", str(r.count)]
    return _spawn("tplfx_segments", cmd, DM_DIR)


# ---- 账号生成（原 GUI「账号管理：按数量生成」）----
@app.api_route("/api/dymatrix/init-accounts", methods=["GET", "POST"])
def dymatrix_init_accounts(count: int = 1):
    sys.path.insert(0, DM_DIR)
    import accounts_mgr  # noqa
    res = accounts_mgr.build(root=None, count=count, launchers=False)
    return {"ok": True, "total": len(res["accounts"]),
            "root": res["root"],
            "accounts": [{"seq": a["seq"], "name": a["name"],
                          "user_data_dir": a["user_data_dir"]}
                         for a in res["accounts"]]}


# ---- 发布账号管理：表格化增删改查（每个账号独立浏览器环境，登录态互不冲突）----
def _dm_acc_mgr():
    sys.path.insert(0, DM_DIR)
    import accounts_mgr
    return accounts_mgr


def _chrome_running_for(udd):
    """该 profile 是否有 Chrome 进程在跑（Linux pgrep；其他平台保守返回 False）"""
    if sys.platform != "linux":
        return False
    try:
        r = subprocess.run(["pgrep", "-f", f"user-data-dir={udd}"],
                           capture_output=True, text=True, timeout=10)
        return bool(r.stdout.strip())
    except Exception:
        return False


def _acc_logged(udd):
    """该 profile 是否登录过（有 Cookies 文件即算；兼容新旧 Chrome 的两种存放路径）"""
    if not udd:
        return False
    for p in (os.path.join(udd, "Default", "Network", "Cookies"),
              os.path.join(udd, "Default", "Cookies")):
        try:
            if os.path.isfile(p) and os.path.getsize(p) > 0:
                return True
        except OSError:
            continue
    return False


def _sites_logged(udd):
    """分站点检测登录态：读该 profile 的 Cookies 数据库（拷副本防锁），
    按域名判断 抖音(creator.douyin.com) 与 千川(qianchuan.jinritemai.com)。
    返回 {"douyin": bool, "qianchuan": bool}"""
    if not udd:
        return {"douyin": False, "qianchuan": False}
    src = next((p for p in (os.path.join(udd, "Default", "Network", "Cookies"),
                            os.path.join(udd, "Default", "Cookies"))
                if os.path.isfile(p) and os.path.getsize(p) > 0), "")
    hosts = []
    if src:
        import shutil, tempfile, sqlite3
        tmp = ""
        try:
            fd, tmp = tempfile.mkstemp(suffix=".db")
            os.close(fd)
            shutil.copy2(src, tmp)
            con = sqlite3.connect(tmp)
            hosts = [r[0] for r in con.execute("SELECT host_key FROM cookies")]
            con.close()
        except Exception as _e:
            hosts = []
            print(f"[sites_logged] Cookies 解析失败 {src}: {_e}")
        finally:
            if tmp and os.path.isfile(tmp):
                try: os.remove(tmp)
                except OSError: pass
    hit = lambda *doms: any(any(d in (h or "") for d in doms) for h in hosts)
    return {"douyin": hit("creator.douyin.com", ".douyin.com"),
            "qianchuan": hit("qianchuan.jinritemai.com")}


def _daily_check_all():
    """全账号分站点检测并把结果写入 accounts.json 的 daily_check 字段。
    返回汇总 dict；写库失败不影响返回（结果照样实时）。"""
    m = _dm_acc_mgr()
    rows = m.load_accounts()
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    results, douyin_ok, qc_ok = [], 0, 0
    for a in rows:
        udd = a.get("user_data_dir", "")
        s = _sites_logged(udd)
        douyin_ok += s["douyin"]; qc_ok += s["qianchuan"]
        results.append({"seq": a.get("seq"), "name": a.get("name", ""),
                        "douyin": s["douyin"], "qianchuan": s["qianchuan"]})
        try:
            a["daily_check"] = {"date": ts[:10], "ts": ts,
                                "douyin": s["douyin"], "qianchuan": s["qianchuan"]}
        except Exception:
            pass
    try:
        m.save_accounts(rows)
    except Exception:
        pass
    return {"ok": True, "ts": ts, "checked": len(rows),
            "douyin_ok": douyin_ok, "qianchuan_ok": qc_ok, "results": results}


def _get_acc(seq):
    m = _dm_acc_mgr()
    try:
        seq = int(seq)
    except (TypeError, ValueError):
        raise HTTPException(400, "账号序号必须是数字")
    acc = next((a for a in m.load_accounts() if int(a.get("seq", 0)) == seq), None)
    if not acc:
        raise HTTPException(404, f"账号 {seq} 不存在")
    return m, acc


@app.get("/api/dymatrix/accounts")
def dm_accounts_list():
    m = _dm_acc_mgr()
    try:
        m.ensure_account_flags()      # 旧数据一次性补齐账号级开关（幂等）
    except Exception:
        pass
    rows = m.load_accounts()
    # 粉丝数来自台账 accounts 表（每天 00:00 采集发布上限时同步更新）
    fans_map = {}
    ledger_obj = None
    try:
        sys.path.insert(0, DM_DIR)
        import app_settings
        from ledger import Ledger
        ledger_obj = Ledger(app_settings.load_config())
        for r in ledger_obj.all():
            fans_map[int(r["seq"])] = {"fans": r.get("fans"),
                                       "ts": r.get("fans_updated") or ""}
    except Exception:
        pass
    out = []
    daily_ts = ""
    daily_douyin = daily_qc = 0
    for a in sorted(rows, key=lambda x: int(x.get("seq", 0))):
        udd = a.get("user_data_dir", "")
        s = _sites_logged(udd)
        dc = a.get("daily_check") or {}
        if dc.get("ts") and dc.get("ts") > daily_ts:
            daily_ts = dc.get("ts")
        daily_douyin += bool(dc.get("douyin")); daily_qc += bool(dc.get("qianchuan"))
        fi = fans_map.get(int(a.get("seq", 0))) or {}
        cart_today = cart_week = 0
        if ledger_obj is not None:
            try:
                cart_today, cart_week = ledger_obj.cart_usage(int(a.get("seq", 0)))
            except Exception:
                pass
        out.append({"seq": a.get("seq"), "name": a.get("name", ""),
                    "remark": a.get("remark", ""),
                    "realname": a.get("realname", ""),
                    "health_low": bool(a.get("health_low")),
                    "night_post": bool(m.night_post_enabled(a)),
                    "night_blocked_today": bool(m.night_blocked_today(a)),
                    "night_block_msg": m.night_block_msg(a),
                    "auto_hide": bool(m.auto_hide(a)),
                    "post_type": m.post_type(a),
                    "post_type_label": m.post_type_label(a),
                    "health_mode": m.health_mode(a),
                    "health_mode_label": m.health_mode_label(a),
                    "cart_today": cart_today,
                    "cart_week": cart_week,
                    "banned": bool(a.get("banned")),
                    "qc_plan_type": m.normalize_qc_plan_type(
                        a.get("qc_plan_type")),
                    "qc_plan_label": m.qc_plan_label(a),
                    "running": _chrome_running_for(udd),
                    "logged": _acc_logged(udd),
                    "douyin_logged": s["douyin"],
                    "qianchuan_logged": s["qianchuan"],
                    "fans": fi.get("fans"),
                    "fans_ts": fi.get("ts"),
                    "profile": udd})
    root = os.path.dirname(rows[0]["user_data_dir"]) if rows else ""
    return {"ok": True, "root": root, "accounts": out,
            "daily": {"ts": daily_ts, "douyin_ok": daily_douyin,
                      "qianchuan_ok": daily_qc, "total": len(rows)}}


@app.api_route("/api/dymatrix/account/add", methods=["GET", "POST"])
def dm_account_add(remark: str = ""):
    """新增一个账号：序号顺延，独立 profile 目录，登录态互不冲突"""
    m = _dm_acc_mgr()
    rows = m.load_accounts()
    seq = max([int(a.get("seq", 0)) for a in rows], default=0) + 1
    root = m.default_profile_root()
    udd = os.path.join(root, f"Chrome{seq}")
    os.makedirs(udd, exist_ok=True)
    rows.append({"seq": seq, "name": f"抖音{seq}",
                 "user_data_dir": udd, "remark": remark or "",
                 "qc_plan_type": m.QC_PLAN_QUANYU,
                 "post_type": m.POST_TYPE_VIDEO,
                 "health_mode": m.HEALTH_MODE_CARD,
                 "night_post": False, "auto_hide": True})
    m.save_accounts(rows)
    try:  # 同步台账
        import app_settings
        from ledger import Ledger
        Ledger(app_settings.load_config()).sync_accounts(rows)
    except Exception:
        pass
    return {"ok": True, "seq": seq, "profile": udd, "total": len(rows)}


@app.api_route("/api/dymatrix/account/delete", methods=["GET", "POST"])
def dm_account_delete(seq: int):
    """删除账号：移除记录并删除其独立 profile 目录（登录态随之清除）"""
    m, acc = _get_acc(seq)
    udd = acc.get("user_data_dir", "")
    rows = [a for a in m.load_accounts() if int(a.get("seq", 0)) != seq]
    m.save_accounts(rows)
    removed_dir = False
    if udd and re.search(r"[\\/]Chrome\d+$", udd) and os.path.isdir(udd):
        # 安全护栏：只删 profiles 根目录下的 ChromeN 目录
        shutil.rmtree(udd, ignore_errors=True)
        removed_dir = not os.path.isdir(udd)
    try:
        import app_settings
        from ledger import Ledger
        Ledger(app_settings.load_config()).sync_accounts(rows)
    except Exception:
        pass
    return {"ok": True, "removed_dir": removed_dir, "total": len(rows)}


@app.api_route("/api/dymatrix/account/edit", methods=["GET", "POST"])
def dm_account_edit(seq: int, remark: str = None, name: str = "", realname: str = None):
    """编辑账号信息。remark/name/realname 都是可选：只更新显式传入的字段，
    避免单独修改实名人时把备注清空。"""
    m, acc = _get_acc(seq)
    if remark is not None:
        acc["remark"] = remark or ""
    if realname is not None:
        acc["realname"] = realname or ""
    if name.strip():
        acc["name"] = name.strip()[:30]   # 账号名称可编辑（最长30字）
    rows = m.load_accounts()
    for i, a in enumerate(rows):
        if int(a.get("seq", 0)) == seq:
            rows[i] = acc
            break
    m.save_accounts(rows)
    try:  # 同步台账里的账号名
        import app_settings
        from ledger import Ledger
        Ledger(app_settings.load_config()).sync_accounts(rows)
    except Exception:
        pass
    return {"ok": True, "name": acc["name"], "remark": acc["remark"],
            "realname": acc.get("realname", "")}


@app.api_route("/api/dymatrix/login-daily", methods=["GET", "POST"])
def dm_login_daily():
    """全账号分站点登录检测（抖音/千川），结果写入 accounts.json 的 daily_check。
    每天 00:00 由 supervisord 的 login-daily 定时任务自动调用一次；
    页面上也可手动触发。"""
    return _daily_check_all()


@app.api_route("/api/dymatrix/account/setflag", methods=["GET", "POST"])
def dm_account_setflag(seq: int, key: str = "", value: int = 0):
    """设置账号级开关：
    - health_low 健康分不足：购物车每天 1 次、每周 3 次
    - banned 封禁：一键发布/补建/演练一律跳过该号，不发布任何作品
    - night_post 夜间补发：每晚 22:00（或企微菜单确认后）补发 1 条无购物车作品
    - auto_hide 发布后设私密：该号抖音作品发布后自动设私密
    - night_block 当晚投稿受限标记：value=0 清除（今晚可重新补发）
    （逐条发布 one_by_one 功能已删除）
    """
    if key not in ("health_low", "banned", "night_post", "auto_hide",
                   "night_block"):
        raise HTTPException(400, f"未知开关: {key}")
    m, acc = _get_acc(seq)
    if key == "night_block":
        if bool(value):
            m.mark_night_block(seq, (acc.get("night_block_msg") or "手动标记"))
        else:
            m.clear_night_block(seq)
        return {"ok": True, "seq": seq, "key": key, "value": bool(value)}
    acc[key] = bool(value)
    rows = m.load_accounts()
    for i, a in enumerate(rows):
        if int(a.get("seq", 0)) == seq:
            rows[i] = acc
            break
    m.save_accounts(rows)
    return {"ok": True, "seq": seq, "key": key, "value": bool(value)}


@app.api_route("/api/dymatrix/account/post-type", methods=["GET", "POST"])
def dm_account_post_type(seq: int, value: str = "video"):
    """设置账号发布类型：
    - video=模板视频（白天挂车/夜间补发都走视频发布）
    - image=AI商品图（白天挂车走图文发布，且与视频同流程：建千川/自动暂停/设私密；夜间补发不建千川）
    视频账号补健康分时只会选「素材段=真实素材视频」的商品。"""
    m, acc = _get_acc(seq)
    ptype = m.normalize_post_type(value)
    if not m.set_post_type(seq, ptype):
        raise HTTPException(500, "保存发布类型失败")
    return {"ok": True, "seq": seq, "post_type": ptype,
            "post_type_label": m.POST_TYPE_LABELS[ptype]}


@app.api_route("/api/dymatrix/account/health-mode", methods=["GET", "POST"])
def dm_account_health_mode(seq: int, value: str = "card"):
    """设置账号夜间补健康分内容形式（只支持养号素材库两种）：
    - card=知识卡（默认，养号素材库自产排版图，无商品/无购物车/不建千川）
    - real=自拍素材池（实拍/视频/ 原片自动剪辑成片，原片默认全库只用一次 + sha256 去重）
    旧的 image（AI 商品图）/ video（素材视频模板拼接）已停用，传入会回退为 card。"""
    m, acc = _get_acc(seq)
    hm = m.normalize_health_mode(value)
    if not m.set_health_mode(seq, hm):
        raise HTTPException(500, "保存补健康分方式失败")
    return {"ok": True, "seq": seq, "health_mode": hm,
            "health_mode_label": m.HEALTH_MODE_LABELS[hm]}


@app.get("/api/dymatrix/health-assets")
def dm_health_assets():
    """养号素材库概况：知识卡主题池（总数/已用/剩余/领域）+ 自拍素材池
    （原片数/可用段数/可生成条数/成片数）。"""
    sys.path.insert(0, DM_DIR)
    import app_settings
    import health_assets
    import real_pool
    cfg = app_settings.load_config()
    out = health_assets.summary(cfg)
    try:
        out["real"] = real_pool.summary(cfg=cfg)
    except Exception as e:
        out["real"] = {"error": str(e)[:200]}
    return out


@app.post("/api/dymatrix/real-pool/ingest")
def dm_real_pool_ingest():
    """重新扫描 养号素材/实拍/视频/ 里的新原片入库，返回素材池概况。"""
    sys.path.insert(0, DM_DIR)
    import app_settings
    import real_pool
    info = real_pool.ingest(cfg=app_settings.load_config())
    return {"ok": True, "real": info}


@app.api_route("/api/dymatrix/account/plan-type", methods=["GET", "POST"])
def dm_account_plan_type(seq: int, value: str):
    """设置账号级千川计划类型：quanyu=全域投放，chengfang=乘方。"""
    m, acc = _get_acc(seq)
    plan_type = m.normalize_qc_plan_type(value)
    if not m.set_qc_plan_type(seq, plan_type):
        raise HTTPException(500, "保存计划类型失败")
    return {"ok": True, "seq": seq, "qc_plan_type": plan_type,
            "qc_plan_label": m.QC_PLAN_LABELS[plan_type]}


@app.api_route("/api/dymatrix/account/check", methods=["GET", "POST"])
def dm_account_check(seq: int):
    m, acc = _get_acc(seq)
    udd = acc.get("user_data_dir", "")
    return {"ok": True, "seq": seq,
            "logged": _acc_logged(udd),
            "sites": _sites_logged(udd),
            "running": _chrome_running_for(udd)}


@app.api_route("/api/dymatrix/account/close", methods=["GET", "POST"])
def dm_account_close(seq: int):
    """关闭该账号正在运行的浏览器（按 profile 匹配进程，不影响其他账号）"""
    m, acc = _get_acc(seq)
    udd = acc.get("user_data_dir", "")
    if sys.platform != "linux":
        return {"ok": False, "msg": "仅容器内支持按 profile 关闭浏览器"}
    try:
        subprocess.run(["pkill", "-f", f"user-data-dir={udd}"],
                       capture_output=True, timeout=15)
        time.sleep(1)
    except Exception as e:
        raise HTTPException(500, f"关闭失败: {e}")
    return {"ok": True, "running": _chrome_running_for(udd)}


@app.api_route("/api/dymatrix/account/open", methods=["GET", "POST"])
def dm_account_open(seq: int):
    """用该账号的独立 profile 打开 Chrome 到容器桌面（noVNC 里扫码抖音+千川）"""
    m, acc = _get_acc(seq)
    udd = acc.get("user_data_dir", "")
    os.makedirs(udd, exist_ok=True)
    _clean_singleton(udd)
    args = [CHROME, f"--user-data-dir={udd}", "--no-first-run",
            "--no-default-browser-check", "--no-sandbox",
            "--disable-dev-shm-usage", "--window-size=1440,900",
            "https://creator.douyin.com/creator-micro/home"]
    _open_chrome(args)
    return {"ok": True, "profile": udd}


# ---- 今日统计 + 每账号配额 + 手动已发登记（对应旧GUI「今日统计」「今日已登记」弹窗）----
@app.get("/api/dymatrix/today")
def dm_today():
    sys.path.insert(0, DM_DIR)
    import app_settings
    import stats
    from ledger import Ledger
    cfg = app_settings.load_config()
    d = stats.today(cfg)
    # 以「账号管理」的当前发布账号为基准（名字/数量与账号管理页保持一致）；
    # stats 内置 accounts.json 里的残留/已删账号不再展示
    cur = {int(a.get("seq", 0)): (a.get("name") or f"账号{a.get('seq')}")
           for a in _dm_acc_mgr().load_accounts()}
    by_seq = {a.get("seq"): a for a in d["accounts"]}
    L = Ledger(cfg)
    # 账号管理是账号列表的事实来源；台账缺号时先幂等同步，
    # 否则手动登记/粉丝数/每日上限都会 UPDATE 0 行。
    L.sync_accounts(_dm_acc_mgr().load_accounts())
    rows = []
    for seq in sorted(cur):
        a = dict(by_seq.get(seq) or {"seq": seq, "name": cur[seq],
                                     "fx_count": 0, "plan_count": 0,
                                     "qc_videos": 0, "hide_count": 0,
                                     "exists_count": 0,
                                     "last_ts": "", "vids": []})
        a["name"] = cur[seq]
        info = L.get(seq) or {}
        if info.get("manual_count"):
            limit, src = info["manual_count"], "手动指定"
        elif info.get("fans_updated") and info.get("publish_count"):
            limit, src = info["publish_count"], f"台账缓存({info['fans_updated']})"
        else:
            limit, src = None, "未采集"
        published = L.published_today(seq)
        extra = L.extra_today(seq)
        rows.append({**a, "limit": limit, "limit_src": src,
                     "published": published, "extra": extra,
                     "left": max(0, limit - published - extra) if limit else None})
    d["accounts"] = rows
    for x in d.get("details", []):   # 明细里的账号名也统一成账号管理的名字
        if x.get("seq") in cur:
            x["name"] = cur[x["seq"]]
    return d


@app.get("/api/dymatrix/qc-pending")
def dm_qc_pending():
    """补建千川明细：哪些账号有待补建商品、各有哪些。
    直接复用 run.py 的 pending_qc()（与补建任务完全同一套判定：
    发布成功但没建计划、扣除已忽略/已删除、含打回待补），
    只读台账数据库，不碰浏览器。"""
    sys.path.insert(0, DM_DIR)
    import app_settings
    from ledger import Ledger
    try:
        import run as dm_run
    except Exception as e:
        raise HTTPException(500, f"加载补建判定逻辑失败: {e}")
    cfg = app_settings.load_config()
    L = Ledger(cfg)
    cur = _dm_acc_mgr().load_accounts()
    out = []
    for a in sorted(cur, key=lambda x: int(x.get("seq", 0))):
        seq = int(a.get("seq", 0))
        try:
            items = dm_run.pending_qc(L, seq)
        except Exception:
            items = []
        if items:
            out.append({
                "seq": seq,
                "name": a.get("name") or f"账号{seq}",
                "count": len(items),
                "items": [{"pid": it.get("pid", ""),
                           "title": (it.get("title") or "")[:40],
                           "vid": it.get("vid") or "",
                           "ts": it.get("ts") or ""} for it in items],
            })
    return {"accounts": out}


@app.post("/api/dymatrix/qc-skip")
def dm_qc_skip(r: dict):
    """把某账号的某个商品移出补建清单：mode=ignore 忽略（可恢复）/
    mode=delete 彻底删除（不可恢复，除非删台账记录）。
    与 run.py qc_redo.py 工具同一套台账表。"""
    seq = int(r.get("seq") or 0)
    pid = str(r.get("pid") or "").strip()
    mode = (r.get("mode") or "ignore").lower()
    if not seq or not pid:
        raise HTTPException(400, "缺 seq 或 pid")
    if mode not in ("ignore", "delete"):
        raise HTTPException(400, f"未知 mode: {mode}")
    sys.path.insert(0, DM_DIR)
    from ledger import Ledger
    import app_settings
    L = Ledger(app_settings.load_config())
    if mode == "ignore":
        L.qc_ignore_add(seq, [pid], note="界面补建明细忽略")
    else:
        L.qc_delete_add(seq, [pid], note="界面补建明细删除")
    return {"ok": True, "seq": seq, "pid": pid, "mode": mode}


class ManualPubReq(BaseModel):
    pid: str
    seqs: list = []
    vid: str = ""
    plan_done: bool = False
    title: str = ""
    date: str = ""          # 发布日期 YYYY-MM-DD，默认今天


@app.post("/api/dymatrix/manual-pub")
def dm_manual_pub(r: ManualPubReq):
    """手动登记「商品X 已发布到 账号Y」（以前人工发的也记进台账）。
    写入 run_log step1_publish 成功记录（detail 格式与自动发布一致，
    带[手动登记]标记），商品池「已发布账号」列、补建判定、重复发布
    避让都会把它当成真发布。勾了「千川计划已建」再写一条
    step2_publish_plan 成功记录，补建清单就不会把它算成待补建。
    date 指定实际发布日期（默认今天），避免旧发布污染今日统计。"""
    pid = (r.pid or "").strip()
    if not pid.isdigit():
        raise HTTPException(400, "商品ID必须是数字")
    if not r.seqs:
        raise HTTPException(400, "请至少勾选一个账号")
    date = (r.date or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        date = time.strftime("%Y-%m-%d")
    title = (r.title or "").strip()[:60]
    vid = (r.vid or "").strip()
    sys.path.insert(0, DM_DIR)
    from ledger import Ledger
    import app_settings
    L = Ledger(app_settings.load_config())
    d1 = f"{pid} 已发布 vid={vid} 标题={title}|[手动登记]"
    d2 = f"pid={pid} 标题={title} [手动登记]"
    with L.conn() as c:
        for seq in r.seqs:
            c.execute("INSERT INTO run_log(ts,seq,step,ok,detail) "
                      "VALUES(?,?,?,?,?)",
                      (f"{date} 12:00:00", int(seq), "step1_publish", 1, d1))
            if r.plan_done:
                c.execute("INSERT INTO run_log(ts,seq,step,ok,detail) "
                          "VALUES(?,?,?,?,?)",
                          (f"{date} 12:00:05", int(seq),
                           "step2_publish_plan", 1, d2))
    return {"ok": True, "pid": pid, "seqs": r.seqs, "date": date,
            "plan_done": r.plan_done}


@app.api_route("/api/dymatrix/extra", methods=["GET", "POST"])
def dm_extra(seq: int, count: int = 0):
    """登记该号今天在软件外手动发布的条数（只对今天有效，隔天自动失效）"""
    sys.path.insert(0, DM_DIR)
    from ledger import Ledger
    import app_settings
    L = Ledger(app_settings.load_config())
    L.set_extra_today(seq, count)
    return {"ok": True, "seq": seq, "extra": L.extra_today(seq)}


@app.api_route("/api/dymatrix/setcount", methods=["GET", "POST"])
def dm_setcount_web(seq: int, count: int = 0):
    """手动指定该号每日发布条数（对应旧GUI「每日上限」输入；0=清除恢复自动）"""
    sys.path.insert(0, DM_DIR)
    import app_settings
    from ledger import Ledger
    L = Ledger(app_settings.load_config())
    if count > 0:
        L.update(seq, manual_count=count, status="待发布")
    else:
        L.update(seq, manual_count=None, fans_updated="",
                 publish_count=None, status="待发布")
    return {"ok": True, "seq": seq, "manual_count": count or None}


# ---- 扫码登录（浏览器拉起到容器桌面, noVNC 里操作）----
def _chrome_log_file():
    """Chrome 的输出写入日志, 启动失败时可在 /api/logs/chrome.log 看到原因"""
    return open(os.path.join(LOGS, "chrome.log"), "ab", buffering=0)


def _open_chrome(args):
    p = subprocess.Popen(args, start_new_session=True,
                     stdout=_chrome_log_file(), stderr=subprocess.STDOUT)
    return p


def _clean_singleton(profile):
    """清理 Chrome profile 残留锁(异常退出后会导致 Chrome 静默退出)"""
    for f in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        p = os.path.join(profile, f)
        try:
            if os.path.lexists(p):
                os.remove(p)
        except OSError:
            pass


@app.get("/api/chrome-test")
def chrome_test():
    """Chrome 自检: 版本 + 真实拉起测试, 失败时返回完整报错"""
    res = {"chrome": CHROME, "exists": os.path.isfile(CHROME),
           "display": os.environ.get("DISPLAY")}
    try:
        v = subprocess.run([CHROME, "--version"], capture_output=True,
                           text=True, timeout=20)
        res["version"] = (v.stdout or v.stderr).strip()
    except Exception as e:
        res["version_error"] = repr(e)
    # 真实拉起 6 秒测试(独立临时 profile)
    try:
        p = subprocess.Popen(
            [CHROME, "--no-sandbox", "--disable-dev-shm-usage",
             "--user-data-dir=/tmp/chrome-selftest", "--no-first-run",
             "--no-default-browser-check", "--window-size=800,600", "about:blank"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True)
        import time
        time.sleep(6)
        alive = p.poll() is None
        res["window_alive_after_6s"] = alive
        if alive:
            p.terminate()
        else:
            out = (p.stdout.read() or b"").decode("utf-8", "ignore")
            res["exit_output"] = out[-2000:]
    except Exception as e:
        res["launch_error"] = repr(e)
    return JSONResponse(res)


@app.post("/api/login")
def login(r: LoginReq):
    urls = {
        "main": ["https://www.chanxuan.com/library/",
                 "https://buyin.jinritemai.com/dashboard/merch-picking-library",
                 "https://compass.jinritemai.com/shop/chance/product-rank"],
        "chanxuan": ["https://www.chanxuan.com/library/"],
        "buyin": ["https://buyin.jinritemai.com/dashboard/merch-picking-library"],
        "compass": ["https://compass.jinritemai.com/shop/chance/product-rank"],
        "douyin": ["https://creator.douyin.com/creator-micro/home"],
        "qianchuan": ["https://qianchuan.jinritemai.com/"],
    }
    if r.kind == "douyin-account":
        # dymatrix 某个抖音账号的独立 profile
        seq = r.name.strip() or "1"
        udd = os.path.join(DATA, "dymatrix", "browser_profiles", f"Chrome{seq}")
        os.makedirs(udd, exist_ok=True)
        _clean_singleton(udd)
        args = [CHROME, f"--user-data-dir={udd}", "--no-first-run",
                "--no-default-browser-check", "--no-sandbox",
                "--disable-dev-shm-usage", r.url or urls["douyin"][0]]
        _open_chrome(args)
        return {"ok": True, "profile": udd}
    if r.kind == "main":
        udd = os.environ.get("XP_PROFILE") or os.path.join(DATA, "xuanpin", "chrome-profile")
        os.makedirs(udd, exist_ok=True)
        target = r.url and [r.url] or urls["main"]
        # 主浏览器(9222)已在运行时直接新开标签页, 避免同 profile 重复拉起被吞
        try:
            sys.path.insert(0, XP_DIR)
            import multi_account as _ma
            if _ma.cdp_alive(9222):
                _ma.wcommon.ensure_extension(9222)   # 已在跑也补一次(扩展不持久, 幂等)
                ok = all(_ma.open_tab(9222, u) for u in target)
                if ok:
                    return {"ok": True, "profile": udd, "note": "已在新标签页打开"}
        except Exception:
            pass
        _clean_singleton(udd)
        args = [CHROME, f"--remote-debugging-port=9222", f"--user-data-dir={udd}",
                "--no-first-run", "--no-default-browser-check",
                "--no-sandbox", "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--window-size=1440,900"] + target
        proc = _open_chrome(args)
        time.sleep(4)
        if proc.poll() is not None:
            tail = _tail(os.path.join(LOGS, "chrome.log"), 30)
            return {"ok": False,
                    "error": "Chrome 启动后立即退出了，报错如下：\n" + tail}
        try:
            import wcommon as _wc  # noqa
        except Exception:
            sys.path.insert(0, XP_DIR)
            import wcommon as _wc  # noqa
        _wc.ensure_extension(9222)   # CDP 就绪后加载罗盘插件
        return {"ok": True, "profile": udd}
    if r.kind in urls:
        args = [CHROME, "--no-first-run", "--no-default-browser-check",
                "--no-sandbox", "--disable-dev-shm-usage"] + urls[r.kind]
        _open_chrome(args)
        return {"ok": True}
    raise HTTPException(400, f"未知 kind: {r.kind}")


# ---- 一键全流程（选品下载 → 发布）----
class PipelineReq(BaseModel):
    xuanpin_mode: str = "all"      # all / download
    source: str = "auto"
    limit: int = 0
    account: str = "all"           # dymatrix --account
    publish_args: str = ""         # 附加 run.py 参数


@app.post("/api/pipeline/run")
def pipeline_run(r: PipelineReq):
    py = sys.executable
    xp = [py, "run_all.py", "--source", r.source]
    if r.limit:
        xp += ["-n", str(r.limit)]
    dm = [py, "run.py", "publish"]
    if r.account and r.account.lower() != "all":
        dm += ["--account", r.account]
    else:
        dm.append("--all")
    if r.publish_args:
        dm += r.publish_args.split()
    script = (f"cd '{XP_DIR}' && {' '.join(map(str, xp))} ; rc=$? ; "
              f"if [ $rc -eq 0 ]; then echo '=== 选品下载完成, 开始发布 ===' ; "
              f"cd '{DM_DIR}' && {' '.join(map(str, dm))} ; else echo '=== 选品下载失败(rc=$rc), 跳过发布 ===' ; fi")
    return _spawn("pipeline", ["bash", "-c", script], APP_ROOT,
                  env_extra=_path_env())


# ---------------------------------------------------------------- 页面
@app.get("/logo.jpg")
def logo_img():
    from fastapi.responses import FileResponse
    p = os.path.join(APP_ROOT, "webui", "logo.jpg")
    if os.path.exists(p):
        return FileResponse(p, media_type="image/jpeg")
    raise HTTPException(404, "logo not found")

@app.get("/icon-monitor.png")
def icon_monitor_img():
    from fastapi.responses import FileResponse
    p = os.path.join(APP_ROOT, "webui", "icon-monitor.png")
    if os.path.exists(p):
        return FileResponse(p, media_type="image/png")
    raise HTTPException(404, "icon not found")


@app.get("/", response_class=HTMLResponse)
def index():
    try:
        path = os.path.join(APP_ROOT, "webui", "index.html")
        with open(path, encoding="utf-8") as f:
            html = f.read()
        return HTMLResponse(html, headers={
            "Cache-Control": "no-cache, no-store, must-revalidate"})
    except Exception:
        # 把真实错误直接显示在页面上, 方便远程排查(否则只有白页 Internal Server Error)
        import traceback
        tb = traceback.format_exc()
        return HTMLResponse(
            "<h3>控制台页面加载失败</h3><pre style='white-space:pre-wrap'>" +
            tb.replace("<", "&lt;") + "</pre>", status_code=500)


@app.get("/api/health")
def health():
    """自检: 返回关键路径与文件是否存在(远程排障用)"""
    idx = os.path.join(APP_ROOT, "webui", "index.html")
    return JSONResponse({
        "version": "2026-11-23-1",
        "ok": os.path.isfile(idx),
        "app_root": APP_ROOT,
        "index_html": idx,
        "index_exists": os.path.isfile(idx),
        "xuanpin_dir": XP_DIR,
        "xuanpin_ok": os.path.isdir(XP_DIR),
        "dymatrix_dir": DM_DIR,
        "dymatrix_ok": os.path.isdir(DM_DIR),
        "data": DATA,
        "logs": LOGS,
        "logs_exists": os.path.isdir(LOGS),
        "python": sys.version,
        "env": {k: os.environ.get(k) for k in
                ("XP_APP_DIR", "XP_XLSX", "XP_OUT_ROOT", "DYM_DATA_DIR",
                 "DISPLAY", "XP_CHROME")},
    })


@app.get("/api/env")
def env_info():
    return JSONResponse({
        "chrome": CHROME, "display": DISPLAY,
        "data": DATA, "logs": LOGS,
        "novnc_hint": "http://<NAS_IP>:6080/vnc.html",
    })


# ---------------------------------------------------------------- 企业微信互通
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # 让 wecom 可独立导入
import wecom as _wecom
from fastapi import Request, Response


class WecomCfgReq(BaseModel):
    enabled: bool = False
    corpid: str = ""
    agentid: int = 0
    secret: str = ""
    token: str = ""
    aes_key: str = ""
    proxy_base: str = ""
    notify: bool = True
    cb_host: str = ""                  # Lucky 反代回调域名（如 lhx.xxx.top）
    cb_port: int = 0                   # Lucky 反代回调端口（如 8443）
    quick: bool = True                 # 启用快速通道（保存后立即生效）


async def _wecom_cb(request: Request):
    """企业微信回调处理（云服务器中转 / Lucky 反代 都转发到这里）"""
    params = dict(request.query_params)
    if request.method == "GET":
        try:
            echo = _wecom.verify_url(params)
            return Response(content=echo, media_type="text/plain")
        except Exception as e:
            print(f"[wecom] URL 验证失败: {e}")
            return Response(content="fail", media_type="text/plain", status_code=400)
    body = (await request.body()).decode("utf-8", "ignore")
    reply, code = _wecom.handle_message(params, body)
    return Response(content=reply or "", media_type="application/xml",
                    status_code=code)


@app.api_route("/api/wecom/callback", methods=["GET", "POST"])
async def wecom_callback(request: Request):
    return await _wecom_cb(request)


@app.api_route("/wecom/callback", methods=["GET", "POST"])
async def wecom_callback_alias(request: Request):
    """Lucky 反代直达入口：反代规则指向本服务即可，无需改写路径"""
    return await _wecom_cb(request)


@app.get("/api/wecom/config")
def wecom_cfg_get():
    cfg = _wecom.load_cfg()
    cfg["secret"] = "*" * 8 if cfg.get("secret") else ""
    cfg["aes_key"] = "*" * 8 if cfg.get("aes_key") else ""
    cfg["monitor"] = bool(_wecom.MON.get("started"))
    return {"ok": True, "cfg": cfg, "push_log": list(_wecom.PUSH_LOG)}


@app.post("/api/wecom/config")
def wecom_cfg_save(r: WecomCfgReq):
    old = _wecom.load_cfg()
    new = r.model_dump()
    # 掩码占位不覆盖真实值
    if new.get("secret", "").startswith("**") or not new.get("secret"):
        new["secret"] = old.get("secret", "")
    if new.get("aes_key", "").startswith("**") or not new.get("aes_key"):
        new["aes_key"] = old.get("aes_key", "")
    _wecom.save_cfg(new)
    if new.get("enabled"):
        _wecom.start_monitor(sys.modules[__name__])
    return {"ok": True, "msg": "已保存" + ("，任务结束推送已开启" if new.get("enabled") and new.get("notify") else "")}


@app.post("/api/wecom/preflight")
def wecom_preflight(payload: dict = None):
    """预检中转：云服务器 /health 是否可达（可选传 {"server": "http://IP"}）"""
    import time as _t
    import urllib.request as _u
    server = ""
    if isinstance(payload, dict):
        server = (payload.get("server") or "").strip()
    if not server:
        base = (_wecom.load_cfg().get("proxy_base") or "").strip().rstrip("/")
        server = base[:-5] if base.endswith("/qyapi") else base
    if not server:
        raise HTTPException(400, "未填服务器地址（API 代理），无法预检")
    url = server.rstrip("/") + "/health"
    t0 = _t.time()
    try:
        with _u.urlopen(url, timeout=6) as resp:
            body = resp.read(64).decode("utf-8", "ignore").strip()
        ms = int((_t.time() - t0) * 1000)
        return {"ok": True, "msg": f"中转可达（{ms}ms，返回 {body or 'ok'}）"}
    except _u.HTTPError as e:
        # 2026-11-25：/health 不存在（如 nginx 版微信代理）→ 改测真实 API 路径
        # /cgi-bin/gettoken，返回企微 JSON 即说明反代已生效、出口 IP 正确
        try:
            with _u.urlopen(server.rstrip("/") +
                            "/cgi-bin/gettoken?corpid=probe&secret=probe",
                            timeout=8) as resp:
                body = resp.read(120).decode("utf-8", "ignore")
            ms = int((_t.time() - t0) * 1000)
            if '"errcode"' in body:
                return {"ok": True,
                        "msg": f"中转可达（{ms}ms，nginx 代理已反代企微 API，出口 IP 正确）"}
        except Exception:
            pass
        raise HTTPException(400, f"中转不可达（HTTP {e.code}）：/health 和企微 API "
                                 "反代都不存在——请确认云服务器已部署微信代理"
                                 "（wecom_relay.py 或 nginx 反代 qyapi.weixin.qq.com）")
    except Exception as e:
        raise HTTPException(400, f"中转不可达（{str(e)[:80]}）：连不上云服务器")


@app.post("/api/wecom/menu-create")
def wecom_menu_create():
    """创建/更新企业微信应用底部菜单（点菜单=发指令）"""
    r = _wecom.create_menu()
    if not r.get("ok"):
        raise HTTPException(400, r.get("msg", "菜单创建失败"))
    return {"ok": True, "msg": "菜单已创建，企微里退出应用重进即可看到（可能有几分钟延迟）"}


@app.post("/api/wecom/test")
def wecom_test():
    try:
        r = _wecom.send_text("✅ 企业微信连通测试成功！以后任务进度会推送到这里。")
        if r.get("ok"):
            return {"ok": True, "msg": "测试消息已发送，请在微信里查看"}
        raise HTTPException(400, r.get("msg", "发送失败"))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"发送失败: {str(e)[:200]}")


@app.post("/api/wecom/status-push")
def wecom_status_push():
    """手动触发：把当前登录状态推送到企业微信"""
    res = _daily_check_all()
    r = _wecom.send_text(_wecom._fmt_status(res))
    if r.get("ok"):
        return {"ok": True, "msg": "状态已推送到企业微信"}
    raise HTTPException(400, r.get("msg", "推送失败"))


# 启动时若已配置启用，拉起任务结束推送线程
try:
    _wc = _wecom.load_cfg()
    if _wc.get("enabled"):
        _wecom.start_monitor(sys.modules[__name__])
except Exception as _e:
    print("[wecom] monitor 启动失败:", _e)


# ================================================================ 空闲自动关闭浏览器
# 目的：容器内所有任务都没在跑、且超过设定时长没有任何"真实操作"、并且没人连着
# noVNC 远程桌面时，关掉所有 Chrome 进程，避免长期占用 NAS 内存。
# 登录态保存在各 profile 的 Cookies 里（持久化到 /data），关浏览器不会丢登录。
_IDLE_LOCK = threading.Lock()
_LAST_ACTIVITY = time.time()          # 最后一次真实操作时间(模块加载时刻起算)
_LAST_BROWSER_CLOSE = 0               # 上次自动关闭的时间戳
_POLL_PREFIXES = (                    # 这些 GET 是前端自动轮询，不算"操作"
    "/api/tasks", "/api/logs", "/api/settings",
    "/api/xuanpin/login_status", "/api/xuanpin/compass-status",
    "/api/ai-copy/status", "/api/dymatrix/accounts", "/api/dymatrix/daily-checks",
    "/api/products", "/api/pool", "/api/idle/status",
)


def _touch_activity():
    global _LAST_ACTIVITY
    with _IDLE_LOCK:
        _LAST_ACTIVITY = time.time()


@app.middleware("http")
async def _activity_middleware(request: Request, call_next):
    """非 GET 请求(启动任务/保存设置/登录/心跳...)都算一次真实操作。
    GET 里的自动轮询白名单不算，避免前端 3 秒轮询让"空闲"永远不成立。"""
    try:
        if request.method != "GET":
            _touch_activity()
        else:
            p = request.url.path
            if not any(p.startswith(x) for x in _POLL_PREFIXES):
                _touch_activity()
    except Exception:
        pass
    return await call_next(request)


def _any_task_running():
    with _LOCK:
        return any(t["proc"].poll() is None for t in TASKS.values())


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _all_chrome_pids():
    """容器内所有 Chrome 主进程/子进程/崩溃处理器的 PID（读 /proc，不依赖 pgrep）。"""
    pids = set()
    me = os.getpid()
    if not os.path.isdir("/proc"):
        return pids
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == me:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read().replace(b"\x00", b" ").decode("utf-8", "ignore")
        except Exception:
            continue
        if not raw:
            continue
        # 命中 Chrome 可执行文件路径即可（含主进程与 --type= 子进程）
        if re.search(r"(^|/|\s)(google-chrome(?:-stable)?|chrome|chrome_crashpad_handler)($|[\s-])",
                     raw, re.I):
            pids.add(pid)
    return pids


def _chrome_profiles(pids):
    """从 Chrome 进程命令行里提取所有 --user-data-dir，供关闭后清锁。"""
    profs = set()
    for pid in pids:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                raw = f.read().replace(b"\x00", b" ").decode("utf-8", "ignore")
        except Exception:
            continue
        m = re.search(r"--user-data-dir=([^\s]+)", raw)
        if m:
            profs.add(m.group(1))
    return profs


def _novnc_active():
    """noVNC 是否有活跃客户端：6080(websockify) 入向 ESTABLISHED 或 5901(x11vnc) 连接。"""
    for fn in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(fn) as f:
                lines = f.read().splitlines()[1:]
        except Exception:
            continue
        for line in lines:
            p = line.split()
            if len(p) < 4 or p[3] != "01":     # 01 = ESTABLISHED
                continue
            try:
                lp = int(p[1].rsplit(":", 1)[1], 16)
                rp = int(p[2].rsplit(":", 1)[1], 16)
            except Exception:
                continue
            if lp == 6080 or rp == 5901:
                return True
    return False


def _close_all_chrome():
    """优雅关闭所有 Chrome：先 SIGTERM 让 Cookies 落盘，再 SIGKILL 残留，最后清 profile 锁。"""
    global _LAST_BROWSER_CLOSE
    pids = _all_chrome_pids()
    if not pids:
        return 0
    profs = _chrome_profiles(pids)
    for pid in pids:                          # 第一轮：优雅退出
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    deadline = time.time() + 4
    while time.time() < deadline:             # 最多等 4 秒
        if not any(_pid_alive(p) for p in pids):
            break
        time.sleep(0.3)
    for pid in pids:                          # 第二轮：强杀残留
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
    time.sleep(0.5)
    for prof in profs:                        # 清 Singleton 锁，保证下次能启动
        _clean_singleton(prof)
    _LAST_BROWSER_CLOSE = time.time()
    return len(pids)


def _kept_marker_dirs():
    """「保留验证窗口」标记目录（与 dymatrix/browser.py 的 _kept_dir 保持一致）"""
    dirs = []
    env = os.environ.get("DYM_DATA_DIR", "").strip()
    if env:
        dirs.append(os.path.join(env, "kept_windows"))
    dirs.append(os.path.join(DATA, "dymatrix", "kept_windows"))
    out = []
    for d in dirs:
        if os.path.realpath(d) not in {os.path.realpath(x) for x in out}:
            out.append(d)
    return out


def _kept_windows(max_age=2 * 3600):
    """仍有效的「保留验证窗口」标记（发布弹手机验证码时浏览器窗口保留不关，
    等主人到远程桌面操作；见 dymatrix/browser.py mark_kept_window）。
    过期标记顺手清理。返回 [{seq, ts, profile, pid}, ...]"""
    out, now = [], time.time()
    for d in _kept_marker_dirs():
        try:
            names = os.listdir(d)
        except Exception:
            continue
        for n in names:
            if not n.endswith(".json"):
                continue
            p = os.path.join(d, n)
            try:
                info = json.load(open(p, encoding="utf-8"))
                ts = float(info.get("ts") or 0)
            except Exception:
                continue
            if now - ts > max_age:
                try:
                    os.remove(p)
                except Exception:
                    pass
                continue
            out.append(info)
    return out


def _clear_kept_windows():
    for d in _kept_marker_dirs():
        try:
            for n in os.listdir(d):
                if n.endswith(".json"):
                    try:
                        os.remove(os.path.join(d, n))
                    except Exception:
                        pass
        except Exception:
            pass


def _idle_watchdog():
    """常驻守护线程：每 30 秒检查一次空闲条件。"""
    while True:
        time.sleep(30)
        try:
            s = _load_settings()
            if (s.get("idle_close_browser") or "1") == "0":
                continue
            try:
                mins = max(1, min(120, int(s.get("idle_close_minutes") or "10")))
            except ValueError:
                mins = 10
            with _IDLE_LOCK:
                idle_sec = time.time() - _LAST_ACTIVITY
            if idle_sec < mins * 60:           # 未到空闲阈值
                continue
            if _any_task_running():            # 有任务在跑（采集/发布/AI/登录等）
                continue
            if _novnc_active():                # 有人连着远程桌面，可能正在扫码/手动操作
                continue
            if _kept_windows():                # 有保留中的验证码窗口，等主人操作，别自动关
                continue
            n = _close_all_chrome()
            if n:
                print(f"[idle-watchdog] 空闲 {int(idle_sec)}s 无任务无远程操作，"
                      f"已关闭 {n} 个 Chrome 进程（登录态已保留）")
        except Exception as e:
            print("[idle-watchdog] 异常:", repr(e))


# 只有 Linux/容器内(/proc 可用)才启动看门狗，避免本地 Windows 误杀桌面 Chrome
if sys.platform == "linux" and os.path.isdir("/proc"):
    threading.Thread(target=_idle_watchdog, daemon=True,
                     name="idle-browser-watchdog").start()


@app.post("/api/activity")
def activity_ping():
    """前端真实交互(鼠标/键盘)心跳：续期空闲计时。"""
    _touch_activity()
    return {"ok": True}


@app.get("/api/idle/status")
def idle_status():
    s = _load_settings()
    try:
        mins = max(1, min(120, int(s.get("idle_close_minutes") or "10")))
    except ValueError:
        mins = 10
    with _IDLE_LOCK:
        idle_sec = max(0, int(time.time() - _LAST_ACTIVITY))
    return {"ok": True,
            "enabled": (s.get("idle_close_browser") or "1") == "1",
            "minutes": mins,
            "idle_seconds": idle_sec,
            "remaining_seconds": max(0, mins * 60 - idle_sec),
            "task_running": _any_task_running(),
            "novnc_active": _novnc_active(),
            "chrome_count": len(_all_chrome_pids()),
            "last_close": _LAST_BROWSER_CLOSE}


@app.post("/api/idle/close-now")
def idle_close_now():
    """手动：立即关闭所有浏览器（登录态保留）。"""
    n = _close_all_chrome()
    _clear_kept_windows()
    return {"ok": True, "closed": n,
            "msg": f"已关闭 {n} 个浏览器进程，登录态已保留"}
