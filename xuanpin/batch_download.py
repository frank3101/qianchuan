# -*- coding: utf-8 -*-
"""
罗盘/蝉选选品视频批量下载(1080p原画)
================================
链路: 选品结果.xlsx -> 视频列表 -> 第三方解析API(原画) -> 下载到 发布素材/{商品ID}/视频-N.mp4
      -> 从百应选品车移除该商品(选品车=待下载的待办列表)

两种下载方式(--source):
  compass  罗盘短视频榜: video_ref -> entity_by_ref 拿视频ID(每天约200条配额)
           搜索词=商品ID优先(榜单支持 ID+类目 精确搜索), 标题变体兜底;
           时间窗自动兜底: T-1 7日榜 -> T-2 7日榜 -> 实时榜
           (凌晨 T-1 日级聚合数据未生成时接口报 st=621000704, 自动切后一档)
  chanxuan 蝉选选品库: 商品ID搜索 -> 详情页创作灵感 -> 直接拿抖音视频ID(不耗罗盘配额)
  auto     默认: 优先罗盘, 罗盘配额用尽/未命中自动切换蝉选继续
解析/下载统一走 keeey 原画 API(1080p无水印), 违规词过滤(宽松匹配: 去空格/符号+繁转简)/
比例过滤(ffprobe 探宽高, 只留 9:16 竖屏与 16:9 横屏, XP_ASPECT_FILTER=0 关闭)/
主图/选品车/特效视频两种方式共用。
用法: python batch_download.py [--limit N] [--only 商品ID,商品ID] [--source chanxuan] [--cart-sync]
"""
import argparse, csv, datetime, json, os, re, shutil, subprocess, sys, time
import urllib.parse
import requests, urllib3
from openpyxl import load_workbook
from playwright.sync_api import sync_playwright
import wcommon
import cart
import chanxuan
import multi_account
from wordfilter import prepare_words, hit_banned, STRICT as WF_STRICT   # 宽松匹配: 去空格/符号 + 繁转简

from paths import APP_DIR
HERE = APP_DIR          # exe 同目录(源码运行时=脚本目录), 状态文件/缓存都放这里

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ============ 配置 ============
XLSX = os.environ.get("XP_XLSX") or os.path.join(HERE, "选品结果.xlsx")
OUT_ROOT = os.environ.get("XP_OUT_ROOT") or os.path.join(HERE, "素材")
QUOTA_DAILY = 200                  # 罗盘每日"查看视频"配额(条)
QUOTA_FILE = os.path.join(HERE, "quota_block.json")   # 当日配额用尽的标记, 下次执行直接暂停
CAT_IDS = os.path.join(HERE, "cat_ids.json")
BANNED_XLS = os.environ.get("XP_BANNED_XLS") or r"Z:\抖音\下载违规词.xls"   # 视频文案违规词
MAX_VIDEOS = 10                    # 每个商品最多下载条数
DL_RETRIES = 2                     # 单条视频下载失败重试轮数(断点续传)
# 第三方解析卡密(每次成功解析扣1积分)。优先读 webui 设置页注入的 XP_API_KEY;
# 未配置(空)时沿用内置兜底值, 保证老流程/命令行直跑不受影响。
API_KEY = (os.environ.get("XP_API_KEY") or "").strip() or "NA-6UNJ-JRHB-QYFC"
CDP = "http://127.0.0.1:9222"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
MAX_SEARCH_FALLBACK = 2            # 标题截断重试次数

# 比例过滤: 只保留 9:16(竖屏)/16:9(横屏), 其他(1:1/4:3/3:4等)在解析后直接排除不下载
# 环境变量 XP_ASPECT_FILTER=0 可关闭
ASPECT_FILTER = os.environ.get("XP_ASPECT_FILTER", "1") != "0"
ASPECT_TOL = 0.06                  # 比例容差(绝对值), 1080x1920/1920x1080 等都算命中


def probe_aspect(url):
    """ffprobe 只读视频头部拿宽高(不下载整个文件); 失败返回 None(放行不阻塞采集)"""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams",
             "-probesize", "5M", "-analyzeduration", "10M",
             "-user_agent", UA,
             "-headers", "Referer: https://www.douyin.com/\r\n",
             url],
            capture_output=True, text=True, timeout=90)
        d = json.loads(r.stdout or "{}")
        for s in d.get("streams") or []:
            if s.get("width") and s.get("height"):
                return int(s["width"]), int(s["height"])
    except Exception as e:
        log(f"    [比例] ffprobe 探测失败: {e}")
    return None


def aspect_ok(w, h):
    """True = 9:16 竖屏 或 16:9 横屏(容差内)"""
    r = w / h
    return abs(r - 16 / 9) <= ASPECT_TOL or abs(r - 9 / 16) <= ASPECT_TOL


def log(msg):
    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# ============ 采集后处理：生成商品素材段（替代旧的特效视频生成器）============
# 2026-12-05 起改为「账号固定模板 + 商品素材段」方案：
#   采集下载完素材后不再生成特效视频，只生成商品维度的素材段（<pid>/素材段/seg_*.mp4）。
#   发布时再按各账号的固定模板拼接（商品图替换进绿幕 + 随机一个素材段）。
# 素材段跟账号无关，一段可给所有号复用；每个商品预生成 SEG_TARGET 个版本。
SEG_TARGET = max(1, int(os.environ.get("XP_SEG_COUNT", "3") or 3))


def _tpl_fx():
    """跨目录 import 发布侧 tpl_fx（复用 app_settings 读到的路径配置）。"""
    import importlib
    _dym = os.path.normpath(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "dymatrix"))
    if _dym not in sys.path:
        sys.path.insert(0, _dym)
    return importlib.import_module("tpl_fx")


def seg_count(out_dir):
    """该商品已预生成的素材段数量。"""
    try:
        return _tpl_fx()._seg_count(out_dir)
    except Exception:
        return 0


def render_segments(pid, out_dir, count=None, force=False):
    """给商品生成素材段（补齐到 count 个）。返回本次新生成的条数。
    失败返回 0。source 与账号无关，不含商品图替换（那步在发布时做）。
    """
    count = count or SEG_TARGET
    try:
        tf = _tpl_fx()
        made = tf.prepare_segments(out_dir, pid, count=count, force=force, verbose=False)
        return len(made or [])
    except Exception as e:
        log(f"  ! 素材段生成失败 {pid}: {type(e).__name__}: {e}")
        return 0


# ============ 采集收尾: 自动清理空壳商品目录 ============
# 用户在设置里开了自动清理后, 每轮采集结束把「没采到素材」的商品目录移入回收站,
# 避免发布分配时选到只有商品图/空文件夹的商品。移动而非直接删除, 可随时恢复。
def clean_empty_product_dirs(out_root=None):
    """清理素材根目录下的空壳/素材过少商品文件夹(采集完成后调用)。

    清理定义(纯数字目录名):
      1) 完全空壳: 无 视频-*.mp4 / 无 素材段/seg_*.mp4 / 无 特效视频/*.mp4;
      2) 素材过少: 原始视频 视频-*.mp4 数量 <= 阈值(XP_SHELL_MAX_VIDEOS, 默认3)。
         这类商品即使有素材段也一并清理——发布时素材太少, 用户要求一并清掉。
    注意: 素材段固定生成3段, 不能拿它判断多少, 只看原始视频数。
    处理: 移动到 <OUT_ROOT同级>/素材清理回收/<时间戳>/  (不直接删, 可恢复)。
    返回 (moved_list, trash_dir)。
    """
    root = out_root or OUT_ROOT
    moved, trash_dir = [], ""
    if not root or not os.path.isdir(root):
        return moved, trash_dir
    try:
        max_v = int(os.environ.get("XP_SHELL_MAX_VIDEOS", "3"))
    except ValueError:
        max_v = 3
    shells = []
    for name in sorted(os.listdir(root)):
        p = os.path.join(root, name)
        if not name.isdigit() or not os.path.isdir(p):
            continue
        try:
            vids = [f for f in os.listdir(p)
                    if f.startswith("视频-") and f.lower().endswith(".mp4")]
            sd = os.path.join(p, "素材段")
            segs = [f for f in os.listdir(sd) if f.lower().endswith(".mp4")] \
                if os.path.isdir(sd) else []
            fd = os.path.join(p, "特效视频")
            fxs = [f for f in os.listdir(fd) if f.lower().endswith(".mp4")] \
                if os.path.isdir(fd) else []
        except OSError:
            continue
        empty_shell = not vids and not segs and not fxs
        few_videos = 0 < len(vids) <= max_v   # 有视频但太少(<=阈值)也算
        if empty_shell or few_videos:
            shells.append(name)
    if not shells:
        return moved, trash_dir
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    parent = os.path.dirname(root.rstrip("/")) or "/data"
    trash_dir = os.path.join(parent, "素材清理回收", ts)
    os.makedirs(trash_dir, exist_ok=True)
    for name in shells:
        try:
            shutil.move(os.path.join(root, name), os.path.join(trash_dir, name))
            moved.append(name)
        except Exception as e:
            log(f"  ! 空壳清理失败 {name}: {e}")
    return moved, trash_dir


def _sheet_delete_pids(pids, sheet=None):
    """清理空壳/素材过少的商品移入回收站后, 同步从选品表删掉对应行。
    首次改表前备份 .bak-清理删除; 表被占用/保存失败只记日志(不影响采集)。
    返回删除的行数。"""
    path = sheet or XLSX
    want = set(str(p) for p in (pids or []) if str(p).strip())
    if not path or not want or not os.path.exists(path):
        return 0
    try:
        bak = path + ".bak-清理删除"
        if not os.path.exists(bak):
            try:
                shutil.copy2(path, bak)
            except Exception:
                pass
        wb = load_workbook(path)
        try:
            ws = wb.active
            head = [c.value for c in ws[1]] if ws.max_row >= 1 else []
            lcol = next((i for i, h in enumerate(head)
                         if h and ("链接" in str(h) or "url" in str(h).lower())), None)
            if lcol is None:
                lcol = next((i for i, c in enumerate(head)
                             if c and str(c).startswith("http")), None)
            if lcol is None:
                return 0
            drop = []
            for row in ws.iter_rows(min_row=2):
                link = str(row[lcol].value or "") if len(row) > lcol else ""
                m = re.search(r"[?&]id=(\d{15,25})", link)
                if m and m.group(1) in want:
                    drop.append(row[0].row)
            for ridx in reversed(drop):
                ws.delete_rows(ridx, 1)
            removed = len(drop)
            if removed:
                tmp = path + ".clean.tmp"
                ok = False
                for _ in range(4):
                    try:
                        wb.save(tmp)
                        os.replace(tmp, path)
                        ok = True
                        break
                    except PermissionError:
                        time.sleep(2)
                if not ok:
                    wb.save(path)
            return removed
        finally:
            try:
                wb.close()
            except Exception:
                pass
    except Exception as e:
        log(f"  ! 选品表删行失败(不影响采集): {type(e).__name__} {e}")
        return 0


def _maybe_autoclean():
    """采集收尾钩子: 设置里开了(XP_AUTOCLEAN!=0, 默认开)就清理空壳/素材过少目录。
    移入回收站后同步删除选品表对应行，避免商品池残留「待下载」幽灵行。"""
    if os.environ.get("XP_AUTOCLEAN", "1") == "0":
        return
    try:
        moved, trash = clean_empty_product_dirs(OUT_ROOT)
        if moved:
            log(f"🧹 自动清理 {len(moved)} 个商品目录(空壳或视频≤3条) -> {trash}")
            log(f"   已移走: {', '.join(moved[:12])}" +
                (f" …等{len(moved)}个" if len(moved) > 12 else ""))
            n = _sheet_delete_pids(moved)
            if n:
                log(f"   同步从选品表删除 {n} 行（对应已移入回收站的空壳/素材过少商品）")
    except Exception as e:
        log(f"  ! 自动清理失败(不影响采集结果): {e}")


def _maybe_ai_copy():
    """采集收尾钩子: 设置里开了(AI_WEB_AUTO=1)且本进程未触发过,
    就自动跑网页版 AI 批量生成文案(DeepSeek/豆包)。只触发一次, 失败不影响采集结果。"""
    if os.environ.get("AI_WEB_AUTO", "0") != "1":
        return
    # 递归续跑的子进程用 XP_DRAIN 传递; 只在最终轮(本进程)触发, 避免多轮重复
    try:
        if int(os.environ.get("XP_DRAIN", "0") or 0) > 0:
            return
    except Exception:
        pass
    log("=" * 66)
    log("🤖 采集完成 -> 自动打开网页 AI 批量生成文案（可在面板关闭此自动步骤）")
    try:
        import subprocess as _sp
        env = os.environ.copy()
        env["AI_WEB_TRIGGERED"] = "1"      # 标记: 防止 ai_copy_web 反向再触发采集
        rc = _sp.call([sys.executable, os.path.join(HERE, "ai_copy_web.py")],
                      cwd=HERE, env=env)
        log(f"   网页 AI 文案任务结束(退出码 {rc})")
    except Exception as e:
        log(f"  ! 网页 AI 文案自动任务失败(不影响采集结果): {e}")


# ============ 解析失败企业微信告警 ============
PARSE_ALERT = {"streak": 0, "sent": False}   # 连续解析失败计数 / 每轮任务只推送一次


def wecom_alert(msg):
    """复用 webui/wecom.py 的 send_text 推送告警；失败不影响采集主流程。
    PARSE_ALERT['sent'] 保证同一轮任务最多发一条，避免几百条解析失败刷屏。"""
    if PARSE_ALERT["sent"]:
        return
    PARSE_ALERT["sent"] = True
    try:
        webui_dir = os.path.join(os.path.dirname(HERE), "webui")
        if webui_dir not in sys.path:
            sys.path.insert(0, webui_dir)
        import wecom
        r = wecom.send_text(msg)
        log(f"  [企微] 解析异常告警已推送: {r}")
    except Exception as e:
        log(f"  [企微] 解析异常告警推送失败: {e}")


# ============ 违规词(视频文案过滤) ============
BANNED_JSON = os.environ.get("XP_BANNED_JSON") or os.path.join(APP_DIR, "下载违规词.json")


def load_banned(path=None):
    """优先读 下载违规词.json (GUI 里维护增删); 没有再读 下载违规词.xls 第1列。
    数字单元格作整数处理(999.0 -> 999)"""
    if os.path.exists(BANNED_JSON):
        try:
            data = json.load(open(BANNED_JSON, encoding="utf-8"))
            words = [str(w).strip() for w in data if str(w).strip()]
            log(f"违规词已加载: {len(words)} 个 (下载违规词.json)")
            return list(dict.fromkeys(words))
        except Exception as e:
            log(f"读取 {BANNED_JSON} 失败: {e}, 回退 xls 词表")
    path = path or BANNED_XLS
    try:
        import xlrd
    except ImportError:
        log("缺少 xlrd, 无法读取违规词表: pip install xlrd")
        return []
    if not os.path.exists(path):
        log(f"违规词表不存在: {path} (将不做过滤)")
        return []
    sh = xlrd.open_workbook(path).sheet_by_index(0)
    words = []
    for r in range(sh.nrows):
        v = sh.cell_value(r, 0)
        if isinstance(v, float) and v == int(v):
            v = int(v)
        v = str(v).strip()
        if v and v not in words:
            words.append(v)
    log(f"违规词已加载: {len(words)} 个 ({path})")
    return words


# hit_banned 由 wordfilter 提供: 文案与词表先归一化
# (NFKC全角转半角 + 小写 + 繁转简 + 只留汉字/字母/数字) 再做子串匹配,
# 因此 "测 评" "测-评" "測評" "美·白" 都能命中词表里的 "测评" "美白"。
# 想退回老的严格匹配: 设环境变量 XP_STRICT_WORDS=1


# ============ 读取选品表 ============
def read_products():
    wb = load_workbook(XLSX)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    head = rows[0]
    idx = {h: i for i, h in enumerate(head)}
    out = []
    for r in rows[1:]:
        title = r[idx["标题"]]
        link = r[idx["商品链接"]] or ""
        m = re.search(r"[?&]id=(\d+)", link)
        if not m or not title:
            continue
        out.append({
            "pid": m.group(1),
            "title": str(title).strip(),
            "cat1": (r[idx["一级类目"]] or "").strip() if r[idx["一级类目"]] else "",
        })
    # 去重
    seen, dedup = set(), []
    for p in out:
        if p["pid"] not in seen:
            seen.add(p["pid"])
            dedup.append(p)
    return dedup


# ============ 类目定位 ============
def load_cats():
    """类目映射: 优先运行目录, 其次打包内置资源"""
    for path in (CAT_IDS, os.path.join(getattr(sys, "_MEIPASS", HERE), "cat_ids.json")):
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f)
    log("! 缺少 cat_ids.json: 罗盘榜单无法定位类目(蝉选方式不受影响)")
    return {}


def locate_categories(cat1, cats):
    """Excel一级类目(=罗盘二级类目) -> [(industry_id, category_id, 描述)] 按优先级"""
    cands = []
    for iname, iv in cats.items():
        for sname, sid in iv["subs"].items():
            if sname == cat1:
                cands.append((iv["industry_id"], sid, f"{iname}/{sname}"))
    # 模糊: 类目名互相包含
    if not cands:
        for iname, iv in cats.items():
            for sname, sid in iv["subs"].items():
                if sname in cat1 or cat1 in sname:
                    cands.append((iv["industry_id"], sid, f"{iname}/{sname}"))
    return cands


# ============ 罗盘接口(页面上下文fetch, 与页面自身请求同源同签名) ============
class CompassApi:
    def __init__(self, page):
        self.page = page
        self._lid = str(int(time.time() * 1000))
        self.last_err = ""
        self.last_st = None
        self.last_msg = ""
        self.win_idx = 0     # 当前生效榜单时间窗(全局记忆, 一次探明后续商品直接复用)

    def _get(self, path, params):
        qs = urllib.parse.urlencode(params)
        return self.page.evaluate(
            """async (u) => { const r = await fetch(u, {credentials:'include'}); return {s: r.status, t: await r.text()}; }""",
            f"{path}?{qs}")

    def _post(self, path, body):
        return self.page.evaluate(
            """async (args) => { const r = await fetch(args[0], {method:'POST', credentials:'include',
                headers:{'Content-Type':'application/json'}, body: args[1]});
                return {s: r.status, t: await r.text()}; }""",
            [path, json.dumps(body, ensure_ascii=False)])

    @staticmethod
    def windows():
        """榜单时间窗候选: T-1 7日榜 -> T-2 7日榜 -> 实时榜。
        凌晨 T-1 日级聚合未生成时接口报「调用下游失败」(st=621000704), 自动切后一档。"""
        end = datetime.date.today() - datetime.timedelta(days=1)
        return [
            (end, 21, "7日榜T-1"),
            (end - datetime.timedelta(days=1), 21, "7日榜T-2"),
            (end, 1, "实时榜"),
        ]

    def _downstream_fail(self):
        return self.last_st == 621000704 or "调用下游失败" in (self.last_msg or "")

    def search_rank(self, keyword, industry_id, category_id, end_day, date_type, days=7):
        begin = end_day - datetime.timedelta(days=days - 1)
        params = {
            "page_no": 1, "page_size": 10, "industry_id": industry_id,
            "category_id": f"{category_id},0", "brand_type": -1,
            "price_bin": "不限", "search_info": keyword, "rank_data_type": 1,
            "begin_date": f"{begin:%Y/%m/%d} 00:00:00",
            "end_date": f"{end_day:%Y/%m/%d} 00:00:00",
            "date_type": date_type, "activity_id": "", "_lid": self._lid,
        }
        res = self._get("/compass_api/shop/product/product_rank/video_bring_good", params)
        self.last_st, self.last_msg = None, ""
        try:
            d = json.loads(res["t"])
            self.last_st = d.get("st")
            self.last_msg = d.get("msg") or ""
            return (d.get("data") or {}).get("data_result") or []
        except Exception:
            self.last_msg = "接口异常"
            log(f"  榜单接口异常 {res['s']}: {res['t'][:120]}")
            return []

    def search_rank_auto(self, keyword, industry_id, category_id):
        """按当前生效时间窗搜索; 遇「调用下游失败」(T-1数据未就绪)自动试下一档并记住。"""
        wins = self.windows()
        for off in range(len(wins)):
            i = (self.win_idx + off) % len(wins)
            end_day, date_type, wdesc = wins[i]
            rows = self.search_rank(keyword, industry_id, category_id, end_day, date_type)
            if rows or not self._downstream_fail():
                if rows:
                    self.win_idx = i      # 记住可用时间窗, 后续商品直接复用
                return rows, wdesc
        return [], wins[self.win_idx][2]

    def ref_to_video(self, ref):
        res = self._post("/compass_api/shop/common/market/entity_by_ref",
                         {"ref": ref, "access_type": 1, "_lid": self._lid})
        try:
            j = json.loads(res["t"])
            ent = j.get("entity") or {}
            return {"video_id": (ent.get("video") or {}).get("video_id"),
                    "remaining": j.get("remaining_cnt")}
        except Exception:
            return {"video_id": None, "remaining": None, "err": res["t"][:120]}

    def product_meta(self, pid):
        """商品名 + 罗盘类目链(cid_info) + 主图, 用于不在选品表里的商品/补图"""
        res = self._get("/compass_api/shop/product/compete_product_detail/basic_info",
                        {"product_id": pid})
        try:
            d = json.loads(res["t"])
            data = d.get("data") or {}
            self.last_err = d.get("msg") or ""
            cid = data.get("cid_info") or []
            return {"title": (data.get("product_name") or "").strip(),
                    "cat1": cid[0] if cid else "",
                    "cid_info": cid,
                    "cover": (data.get("product_cover") or "").strip()}
        except Exception:
            self.last_err = "解析异常"
            return None


def _backfill_cat(pid, desc):
    """罗盘榜单命中后, 把定位到的类目回填进选品表(只填空缺行, 不覆盖已有值)。
    手动选品写入的表格行没有类目, 全类目ID扫描命中一次后即可永久补上。"""
    loc = (desc or "").split(" | ")[0]          # "个护家清/个人护理"
    if "/" not in loc or "蝉选" in loc or "异常" in loc:
        return
    iname, sname = loc.split("/", 1)
    try:
        import process_cards as pc
        import openpyxl
        if not os.path.exists(pc.OUTPUT_XLSX):
            return
        wb = openpyxl.load_workbook(pc.OUTPUT_XLSX)
        ws = wb.active
        for row in ws.iter_rows(min_row=2):
            if str(pid) not in str(row[1].value or ""):
                continue
            if row[5].value:                    # F列已有一级类目
                return
            row[5].value = sname
            pc._save_workbook(wb)
            log(f"  类目已回填表格: {iname}/{sname}")
            return
    except Exception as e:
        log(f"  类目回填失败(不影响下载): {type(e).__name__} {e}")


def _record_new_product(pid, title, cat1=""):
    """爆款补录: --only 指定且不在选品表的商品, 素材下载成功后写进选品表。
    已存在同商品ID → 只补空标题; 不存在 → 表尾追加一行(来源=爆款补录)。
    写表失败只记日志, 不影响下载。"""
    try:
        import process_cards as pc
        import openpyxl
        if not os.path.exists(XLSX):
            return
        wb = openpyxl.load_workbook(XLSX)
        ws = wb.active
        head = [c.value for c in ws[1]] if ws.max_row >= 1 else []
        tcol = next((i for i, h in enumerate(head)
                     if h and ("标题" in str(h) or "商品名" in str(h))), 0)
        lcol = next((i for i, h in enumerate(head)
                     if h and ("链接" in str(h) or "url" in str(h).lower())), 1)
        for row in ws.iter_rows(min_row=2):
            if len(row) <= lcol:
                continue
            m = re.search(r"[?&]id=(\d{15,25})", str(row[lcol].value or ""))
            if not m or m.group(1) != str(pid):
                continue
            if title and len(row) > tcol and not str(row[tcol].value or "").strip():
                row[tcol].value = title
                pc._save_workbook(wb)
                log(f"  选品表补录: {pid} 已补填标题")
            return
        bak = XLSX + ".bak-爆款补录"
        if not os.path.exists(bak):
            shutil.copy2(XLSX, bak)
        pc._compact_blank_rows(ws)
        r = [""] * max(8, len(head))
        r[tcol] = title or ""
        r[lcol] = ("https://haohuo.jinritemai.com/ecommerce/trade/detail/"
                   f"index.html?id={pid}")
        r[2] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        r[3] = "爆款补录"
        if cat1:
            r[5] = cat1
        ws.append(r)
        pc._save_workbook(wb)
        log(f"  选品表补录: {pid} 已写进选品表（来源=爆款补录）"
            + (f" 标题={title[:20]}" if title else "（标题待补）"))
    except Exception as e:
        log(f"  ! 选品表补录失败(不影响下载): {type(e).__name__} {e}")


def find_product_videos(api, product, cats, cache):
    """返回 (video_list, 定位描述, product_info) 或 (None, 原因, None)。
    搜索词: 商品ID优先(榜单支持 ID+类目 精确搜索, 不依赖详情接口的商品名), 标题变体兜底;
    类目: Excel一级类目 -> 历史缓存 -> 都没有则全类目按商品ID扫描(44个子类目)。"""
    pid = product["pid"]
    title = (product.get("title") or "").strip()
    keywords = [pid]
    t = re.sub(r"【[^】]*】", "", title).strip()
    for k in [title, t, title[:12], t[:12] if t else ""]:
        k = (k or "").strip()
        if k and k not in keywords:
            keywords.append(k)

    cands = []
    if pid in cache:
        ind, cid, desc = cache[pid]
        cands.append((ind, cid, desc))
    cat1 = product.get("cat1") or ""
    have = {(i, c) for i, c, _ in cands}
    if cat1:
        cands += [c for c in locate_categories(cat1, cats) if (c[0], c[1]) not in have]
    sweep = not cands   # 类目未知(如罗盘详情限次拿不到类目): 全类目按商品ID扫描
    if sweep:
        cands = [(iv["industry_id"], sid, f"{iname}/{sname}")
                 for iname, iv in cats.items() for sname, sid in iv["subs"].items()]
        log(f"  类目未知, 全 {len(cands)} 类目按商品ID扫描...")

    for kw in keywords:
        for ind, cid, desc in cands:
            if sweep and kw != pid:
                continue   # 全类目扫描只按ID搜(标题不知类目, 命中无意义且浪费请求)
            rows, wdesc = api.search_rank_auto(kw, ind, cid)
            for row in rows:
                pi = row.get("product_info") or {}
                if pi.get("id") == pid:
                    cache[pid] = (ind, cid, desc)
                    return row.get("video_list") or [], f"{desc} | {wdesc}", pi
        if sweep:
            break   # 扫描模式只跑一轮(仅商品ID)
    if sweep:
        return None, "全类目按商品ID未扫到(可能近7天未上榜)", None
    return None, "未在榜单搜到", None


# ============ 第三方解析 + 下载 (对齐影刀"抖音原画视频解析与下载"指令) ============
ORIGIN_API = "http://api.keeey.cn:8099/api/origin.php"   # 影刀同款通用入口(抖音/快手/B站)
ZW_CHARS = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"), None)
PARSE_FATAL = {"hit": False, "msg": ""}   # 卡密无效(401/403)/额度用尽(430) -> 终止后续所有解析


def _norm(s):
    """统一成可比较文本: 数字转字符串、去零宽字符、全角空格转半角、去首尾空白"""
    if s is None:
        return ""
    if isinstance(s, (int, float)):
        s = str(s)
    return str(s).translate(ZW_CHARS).replace("\u3000", " ").strip()


def _pick_title(d):
    """接口返回的标题: 顶层优先, 再 data 内(影刀用 title/desc/description/caption/text/content)"""
    data = d.get("data") if isinstance(d.get("data"), dict) else {}
    for src in (d, data):
        for k in ("title", "desc", "description", "caption", "text", "content"):
            t = _norm(src.get(k))
            if t:
                return t
    return ""


def _referer_of(url):
    if "kuaishou" in url:
        return "https://www.kuaishou.com/"
    if "bilibili" in url or "bilivideo" in url:
        return "https://www.bilibili.com/"
    return "https://www.douyin.com/"


def parse_origin(video_id="", retries=3, share_url=""):
    """解析原画直链。影刀是把原始分享链接直接交给接口, 这里 ID / 链接都支持。

    返回 (直链, 清晰度, 标题或失败原因); 直链为 None 表示失败。
    错误码分级: 429 按 retry_after 等待重试(最多5次); 401/402/403/430 致命中止后续所有解析。
    (402 = 卡密余额不足, HTTP 状态和 JSON code 都可能是 402; 接口把原因放在 error 字段)
    """
    url = share_url or (f"https://www.douyin.com/video/{video_id}" if video_id else "")
    if not url:
        return None, None, "缺少视频ID/链接"
    if PARSE_FATAL["hit"]:
        return None, None, PARSE_FATAL["msg"]
    msg = "未知错误"
    rate_wait = 0
    for i in range(retries):
        try:
            r = requests.get(ORIGIN_API, params={"url": url, "key": API_KEY},
                             timeout=120, verify=False, headers={"User-Agent": UA})
            # HTTP 402 = 卡密余额不足（响应可能不是 JSON 或只有 error 字段）：
            # 直接判致命，别再逐条重试，否则整轮会刷几百条「解析失败: code=402」
            if r.status_code == 402:
                reason = "余额不足(HTTP 402)"
                try:
                    _d = r.json()
                    reason = _norm(_d.get("error") or _d.get("msg")
                                   or _d.get("message")) or reason
                except Exception:
                    pass
                PARSE_FATAL.update(hit=True, msg=f"解析接口402: {reason}")
                log(f"  ⛔ {PARSE_FATAL['msg']} — 终止后续解析(请给 keeey 卡密充值)")
                wecom_alert("⚠️ 采集视频解析失败，可能卡密余额不足\n"
                            f"原因：{PARSE_FATAL['msg']}\n"
                            "请检查/充值 keeey 解析卡密（xuanpin/batch_download.py 的 API_KEY），"
                            "充值后重新采集即可。")
                return None, None, PARSE_FATAL["msg"]
            d = r.json()
            code = d.get("code")
            if code == 200:
                data = d.get("data") if isinstance(d.get("data"), dict) else {}
                # 图集/实况没有视频直链
                if data.get("type") == "images":
                    return None, None, "图集/实况, 无视频直链"
                # 直链兜底顺序: data.url -> data.stable_url -> 顶层 url -> 顶层 stable_url
                cands = [u for u in (data.get("url"), data.get("stable_url"),
                                     d.get("url"), d.get("stable_url")) if u]
                if not cands:
                    raise ValueError("接口未返回直链(图集/已删除?)")
                return cands[0], (data.get("quality") or ""), _pick_title(d)
            msg = _norm(d.get("msg") or d.get("message")
                        or d.get("error")) or f"code={code}"
            # 429: 按 retry_after 等待后重试, 不占用普通重试次数
            if code == 429 and rate_wait < 5:
                rate_wait += 1
                try:
                    ra = float(d.get("retry_after") or 5)
                except Exception:
                    ra = 5
                ra = max(1, min(ra, 60))
                log(f"  解析限流, {int(ra)}s 后重试 ({rate_wait}/5)")
                time.sleep(ra)
                continue
            # 卡密无效 / 余额不足 / 今日额度用尽: 立即中止剩余所有解析
            if code in (401, 402, 403, 430):
                PARSE_FATAL.update(hit=True, msg=f"解析接口{code}: {msg}")
                log(f"  ⛔ {PARSE_FATAL['msg']} — 终止后续解析")
                wecom_alert("⚠️ 采集视频解析失败，可能卡密余额不足\n"
                            f"原因：{PARSE_FATAL['msg']}\n"
                            "请检查/充值 keeey 解析卡密（xuanpin/batch_download.py 的 API_KEY），"
                            "充值后重新采集即可。")
                return None, None, PARSE_FATAL["msg"]
            if "积分" in msg or "卡密" in msg:
                PARSE_FATAL.update(hit=True, msg=msg)
                log(f"  解析API额度不足: {msg}")
                wecom_alert("⚠️ 采集视频解析失败，可能卡密余额不足\n"
                            f"原因：{msg}\n"
                            "请检查/充值 keeey 解析卡密（xuanpin/batch_download.py 的 API_KEY），"
                            "充值后重新采集即可。")
                return None, None, msg
        except Exception as e:
            msg = str(e)
        if i + 1 < retries:
            time.sleep(1)
    return None, None, msg


def download(url, path, referer=None, timeout=600):
    """流式下载(影刀同款): 断点续传 + 416=已下完 + 206=追加 + 总时长超时"""
    headers = {
        "User-Agent": UA, "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "identity", "Connection": "keep-alive",
        "Referer": referer or _referer_of(url),
    }
    existing = os.path.getsize(path) if os.path.exists(path) else 0
    if existing:
        headers["Range"] = f"bytes={existing}-"
    t0 = time.time()
    with requests.get(url, headers=headers, stream=True, timeout=(10, 60), verify=False) as r:
        if r.status_code == 416:
            return existing
        r.raise_for_status()
        mode = "ab" if existing and r.status_code == 206 else "wb"
        n = existing if mode == "ab" else 0
        with open(path, mode) as f:
            for chunk in r.iter_content(1048576):
                if chunk:
                    f.write(chunk)
                    n += len(chunk)
                if time.time() - t0 > timeout:
                    raise TimeoutError(f"下载超过 {timeout}s")
    return n


COVER_EXTS = (".jpg", ".jpeg", ".png", ".webp")


def _img_ext(content):
    """按文件头判断真实图片格式, 保持与百应/罗盘原图一致的扩展名"""
    if content[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if content[:2] == b"\xff\xd8":
        return ".jpg"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return ".webp"
    if content[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    return ".jpg"


def existing_cover(pid, out_dir):
    """返回已存在的商品主图路径(任意扩展名)"""
    for ext in COVER_EXTS:
        p = os.path.join(out_dir, f"{pid}{ext}")
        if os.path.exists(p) and os.path.getsize(p) > 10240:
            return p
    return None


def download_cover(cover_url, pid, out_dir):
    """下载商品主图 -> {商品ID}.jpg/.png (与百应下载的原图 1:1 一致)"""
    os.makedirs(out_dir, exist_ok=True)
    old = existing_cover(pid, out_dir)
    if old:
        return old, os.path.getsize(old), True
    if not cover_url:
        return None, 0, False
    headers = {"User-Agent": UA, "Accept": "image/*,*/*"}
    if "chanmama" in str(cover_url) or "chanxuan" in str(cover_url):
        headers["Referer"] = "https://www.chanxuan.com/"
    else:
        headers["Referer"] = "https://www.douyin.com/"
    for i in range(3):
        try:
            r = requests.get(cover_url, headers=headers, timeout=60, verify=False)
            r.raise_for_status()
            if len(r.content) < 1024:
                raise ValueError(f"图片过小 {len(r.content)}B")
            fpath = os.path.join(out_dir, f"{pid}{_img_ext(r.content)}")
            with open(fpath, "wb") as f:
                f.write(r.content)
            return fpath, len(r.content), False
        except Exception as e:
            if i == 2:
                log(f"    x 主图下载失败: {e}")
                return None, 0, False
            time.sleep(1)


def ensure_chrome():
    """CDP 不可用时用专用 profile 启动 Chrome(登录态已持久化)"""
    try:
        urllib.request.urlopen(f"{CDP}/json/version", timeout=1)
        wcommon.ensure_extension(9222)   # 已在跑也补一次(扩展不持久, 幂等)
        return True
    except Exception:
        pass
    import subprocess, urllib.request as ur
    try:
        chrome = wcommon._chrome_exe()
    except Exception:
        chrome = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    profile = os.environ.get("XP_PROFILE") or os.path.join(HERE, "chrome-profile")
    wcommon.clean_singletons(profile)
    args = [chrome, f"--remote-debugging-port=9222", f"--user-data-dir={profile}",
            "--no-first-run", "--no-default-browser-check",
            "--no-sandbox", "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled", "--window-size=1440,900",
            "https://compass.jinritemai.com/shop"]
    if os.name == "nt":
        DETACHED = 0x00000008 | 0x00000200
        popen_kw = {"creationflags": DETACHED}
    else:
        popen_kw = {"start_new_session": True}
    subprocess.Popen(args, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, **popen_kw)
    for _ in range(30):
        time.sleep(0.5)
        try:
            ur.urlopen(f"{CDP}/json/version", timeout=1)
            log("Chrome 已自动启动(专用profile)")
            wcommon.ensure_extension(9222)   # CDP 就绪后加载罗盘插件
            return True
        except Exception:
            continue
    log("x Chrome 启动失败, 请手动打开")
    return False


# ============ 主流程 ============
def done_info(out_dir):
    """读 _done.txt 里的统计, 无标记返回 None"""
    p = os.path.join(out_dir, "_done.txt")
    if not os.path.exists(p):
        return None
    info = {}
    try:
        for line in open(p, encoding="utf-8"):
            if "=" in line:
                k, v = line.strip().split("=", 1)
                try:
                    info[k] = int(v)
                except ValueError:
                    info[k] = v
    except Exception:
        pass
    if "videos" not in info:
        info["videos"] = 1 if info else 0
    return info


def _auto_copy(pid, n=2):
    """素材+特效就绪后自动补 n 条文案进文案库。
    失败不影响下载主流程；AI 未配置时自动走本地引擎兜底。"""
    try:
        dm_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "dymatrix")
        if dm_dir not in sys.path:
            sys.path.insert(0, os.path.abspath(dm_dir))
        import app_settings as _dym_settings
        import batch_copy as _dym_batch_copy
        cfg = _dym_settings.load_config()
        r = _dym_batch_copy.generate(cfg, [str(pid)], per_product=n)
        eng = (cfg.get("ai") or {}).get("model") or ""
        log(f"  文案自动生成: 成功 {r['ok']} 跳过 {r['skip']} 失败 {r['fail']}"
            f"（引擎 {eng or '本地'}）")
    except Exception as e:
        log(f"  文案自动生成失败(不影响下载): {type(e).__name__} {str(e)[:80]}")


def cart_settled(msg):
    """_done.txt 里记录的选品车处理结果是否已"了结"(不必再试)"""
    m = str(msg or "")
    return ("已从选品车移除" in m) or ("不在选品车" in m)


def _is_transient_fail(desc):
    """失败原因是否属于临时故障(弹窗遮挡/超时/浏览器异常) -> 不写完成标记, 下次重试"""
    s = str(desc or "")
    for k in ("异常", "超时", "Timeout", "timeout", "Target closed", "crash"):
        if k in s:
            return True
    return False


def _compass_logged_in(pg):
    """罗盘页面是否处于登录态(url/页面文本启发式)"""
    u = (pg.url or "").lower()
    if "login" in u:
        return False
    try:
        txt = pg.evaluate("document.body ? document.body.innerText.slice(0, 4000) : ''") or ""
    except Exception:
        return True
    for kw in ("扫码登录", "请先登录", "登录后查看", "登录抖音"):
        if kw in txt:
            return False
    return True


class AccountSwitcher:
    """罗盘多账号切换器
    账号1 = 主浏览器(chrome-profile); 账号2+ = compass-accounts 里逐个尝试。
    当前账号配额用尽时调 switch(): 启动下一个账号的专用 Chrome(独立 profile,
    登录态互不影响), 连上后换用其页面发罗盘接口请求。"""
    def __init__(self, playwright, main_api, enabled):
        self.p = playwright
        self.enabled = bool(enabled) and bool(multi_account.list_accounts())
        self.api = main_api          # 当前生效的 CompassApi
        self.cur = multi_account.MAIN_NAME   # 账号1 = 主浏览器
        self.used = set()            # 已用尽/已试过的账号名
        self._conns = []             # 保住 playwright 连接引用

    def switch(self, exhausted=True):
        """切到下一个已登录的备用罗盘账号。
        exhausted=True 表示当前账号是「确实配额用尽」才离开 → 把当前账号记为 0；
        exhausted=False 表示只是当前账号请求失败(临时故障/换号重试) → 不能把它的
        配额误写成 0，否则一次失败会把后面所有账号的配额都记成 0 全部失效。"""
        if not self.enabled:
            return False
        if exhausted:
            multi_account.record_quota(self.cur, 0)   # 当前账号配额已用尽, 记下来供界面显示
        for acc in multi_account.list_accounts():
            if acc["name"] in self.used or acc["name"] == self.cur:
                continue
            if multi_account.quota_of(acc["name"]) == 0:
                log(f"  账号[{acc['name']}] 今日配额已用完(记录), 跳过")
                self.used.add(acc["name"])
                continue
            try:
                if not multi_account.launch_chrome(acc, wait=15, load_ext=False):
                    log(f"  账号[{acc['name']}] 浏览器启动失败, 跳过")
                    self.used.add(acc["name"])
                    continue
                br = self.p.chromium.connect_over_cdp(
                    f"http://127.0.0.1:{acc['port']}")
                self._conns.append(br)
                # 复用外层 Playwright 连接加载罗盘插件（不能嵌套 sync_playwright）
                ext_id = wcommon.ensure_extension(acc["port"], browser=br)
                ctx = br.contexts[0]
                pg = None
                for q in ctx.pages:
                    if "compass.jinritemai.com" in q.url:
                        pg = q
                        break
                navigated = False
                if pg is None:
                    pg = ctx.new_page()
                    pg.goto(wcommon.COMPASS_URL, wait_until="domcontentloaded", timeout=60000)
                    navigated = True
                elif "compass.jinritemai.com" not in pg.url:
                    pg.goto(wcommon.COMPASS_URL, wait_until="domcontentloaded", timeout=60000)
                    navigated = True
                if ext_id and not navigated:
                    # 页面在插件加载前就打开了: 刷新一次让 content script 注入
                    try:
                        pg.reload(wait_until="domcontentloaded", timeout=60000)
                    except Exception:
                        pass
                pg.wait_for_timeout(4000)
                if not _compass_logged_in(pg):
                    log(f"  账号[{acc['name']}] 罗盘未登录, 跳过 (界面点「罗盘多账号管理」补登录)")
                    self.used.add(acc["name"])
                    continue
                new_api = CompassApi(pg)
                new_api.win_idx = self.api.win_idx   # 沿用已探明的时间窗
                self.used.add(self.cur)
                self.api = new_api
                self.cur = acc["name"]
                log(f"  ✓ 已切换罗盘账号: {self.cur} (独立浏览器, 其余账号登录态不受影响)")
                return True
            except Exception as e:
                log(f"  账号[{acc['name']}] 切换失败: {type(e).__name__} {str(e)[:60]}")
                self.used.add(acc["name"])
                continue
        log("  没有更多可用的罗盘账号了")
        return False


# ============ 罗盘每日视频配额(200条) ============
def quota_lock_info():
    """今天是否已确认配额用尽; 返回记录 dict 或 None"""
    if not os.path.exists(QUOTA_FILE):
        return None
    try:
        d = json.load(open(QUOTA_FILE, encoding="utf-8"))
    except Exception:
        return None
    return d if d.get("date") == datetime.date.today().isoformat() else None


def lock_quota(note=""):
    d = {"date": datetime.date.today().isoformat(),
         "time": datetime.datetime.now().strftime("%H:%M:%S"),
         "limit": QUOTA_DAILY, "remaining": 0, "note": note}
    try:
        json.dump(d, open(QUOTA_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    except Exception:
        pass


def quota_pause_banner(extra=""):
    log("=" * 66)
    log(f"⏸  罗盘今日视频配额已用完 (每日上限 {QUOTA_DAILY} 条), 下载已暂停")
    if extra:
        log(f"   {extra}")
    log("   明天 0 点配额刷新后重跑即可, 已完成的商品会自动跳过。")
    log("   如果只想下'之前已看过的视频'(不消耗新配额), 加 --ignore-quota")
    log("=" * 66)


def download_video_list(videos, out_dir, words_upper, api, qstate, chanxuan_src=False,
                        known_rows=None):
    """违规词过滤 + 解析 + 下载一个商品的视频列表。
    qstate: {"left": 罗盘剩余配额或None, "exhausted": bool} (仅罗盘来源会改写)
    known_rows: 上一次尝试已产生的行（换号重试时沿用旧 video_id，且已存在的文件
    直接跳过、不再调 entity_by_ref 浪费新账号配额）
    返回 (rows, excluded, got, quota_stop)"""
    rows, excluded = [], []
    got = 0
    quota_stop = False
    for v in videos:
        vname = (v.get("video_name") or "").strip()
        author = (v.get("author_name") or "").strip()
        hits = hit_banned(f"{vname} {author}", words_upper)
        if hits:
            excluded.append([len(excluded) + 1, vname, author, "/".join(hits)])
            log(f"  - 排除[{'/'.join(hits)}] {vname[:30]}")
            continue
        if got >= MAX_VIDEOS:
            break
        # 已下载过的视频先跳过（必须在 ref_to_video 之前判断，否则会白耗新账号配额）
        _seq = got + 1
        _fp = os.path.join(out_dir, f"视频-{_seq}.mp4")
        if os.path.exists(_fp) and os.path.getsize(_fp) > 1048576:
            log("    - 已存在, 跳过下载")
            old_vid = ""
            try:
                if known_rows and len(known_rows) >= _seq:
                    old_vid = str(known_rows[_seq - 1][1] or "")
            except Exception:
                old_vid = ""
            rows.append([_seq, old_vid or v.get("video_id") or "", vname, author, "",
                         f"{os.path.getsize(_fp)/1048576:.1f}", "已存在"])
            got += 1
            continue
        if v.get("video_id"):
            # 蝉选来源: 已有抖音视频ID, 不消耗罗盘配额
            vid = v["video_id"]
            log(f"  [{got + 1}] video_id={vid} (蝉选)")
        else:
            ref = v.get("video_ref") or ""
            if not ref:
                continue
            r2 = api.ref_to_video(ref)
            if r2.get("remaining") is not None:
                qstate["left"] = r2["remaining"]
            vid = r2.get("video_id")
            if not vid:
                if r2.get("remaining") == 0:
                    qstate["exhausted"] = True
                    log(f"  ⛔ 罗盘今日视频配额已用完 (0/{QUOTA_DAILY})")
                else:
                    _err = r2.get("err") or ""
                    log(f"  未取到视频ID (今日剩余配额: {qstate['left']})"
                        + (f" err={_err[:100]}" if _err else "") + ", 停止本商品")
                quota_stop = True
                rows.append([got + 1, "", vname, author, "", "", "配额不足或失败"])
                break
            log(f"  [{got + 1}] video_id={vid}")
        url, quality, vtitle = parse_origin(vid, share_url=v.get("aweme_url") or "")
        if not url:
            log(f"    x 解析失败: {vtitle}")
            rows.append([got + 1, vid, vname or vtitle, author, "", "", f"解析失败:{vtitle}"])
            # 普通失败(非致命码)连续 3 条也告警一次；图集/实况属于正常无直链，不算异常
            if not PARSE_FATAL["hit"] and "图集" not in (vtitle or ""):
                PARSE_ALERT["streak"] += 1
                if PARSE_ALERT["streak"] >= 3:
                    wecom_alert("⚠️ 采集视频解析失败，可能卡密余额不足\n"
                                f"连续 {PARSE_ALERT['streak']} 条解析失败，最近原因：{vtitle}\n"
                                "请检查/充值 keeey 解析卡密（xuanpin/batch_download.py 的 API_KEY）。")
            if PARSE_FATAL["hit"]:
                quota_stop = True
                break
            continue
        PARSE_ALERT["streak"] = 0   # 有成功解析就清零，避免偶发失败误报
        seq = got + 1
        fpath = os.path.join(out_dir, f"视频-{seq}.mp4")
        # 比例过滤: 不是 9:16 竖屏 / 16:9 横屏的直接排除，不下载
        if ASPECT_FILTER:
            dim = probe_aspect(url)
            if dim and not aspect_ok(*dim):
                log(f"    - 排除[比例不符 {dim[0]}x{dim[1]}] {(vname or vtitle)[:30]}")
                excluded.append([len(excluded) + 1, vname or vtitle, author,
                                 f"比例{dim[0]}x{dim[1]}"])
                continue
        size = 0
        last_err = ""
        for attempt in range(DL_RETRIES + 1):
            try:
                size = download(url, fpath)      # 断点续传: 重试会接着上次的字节继续
                last_err = ""
                break
            except Exception as e:
                last_err = str(e)
                log(f"    x 下载失败({attempt + 1}/{DL_RETRIES + 1}): {e}")
                if attempt < DL_RETRIES:
                    time.sleep(1.5)
        if size > 0 and not last_err:
            log(f"    v {quality} {size/1048576:.1f}MB -> 视频-{seq}.mp4")
            rows.append([seq, vid, vname, author, quality, f"{size/1048576:.1f}", "成功"])
            got += 1
        else:
            rows.append([seq, vid, vname, author, quality, "", f"下载失败:{last_err}"])
        time.sleep(0.5)
    return rows, excluded, got, quota_stop


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="只处理前N个商品(调试)")
    ap.add_argument("--only", type=str, default="", help="只处理指定商品ID, 逗号分隔")
    ap.add_argument("--from-last", action="store_true", help="只处理上次选品(process_cards)新增的商品")
    ap.add_argument("--from-cart", action="store_true",
                    help="商品来源=百应选品车: 枚举选品车里的商品逐个下素材(仅下载素材模式)")
    ap.add_argument("--newest", type=int, default=0, help="只处理选品表最近 N 个商品")
    ap.add_argument("--fix-cover", action="store_true", help="只补商品主图(扫描输出目录里缺图的商品)")
    ap.add_argument("--dry-run", action="store_true", help="只预演违规词过滤结果, 不下载不耗配额")
    ap.add_argument("--no-fx", action="store_true", help="下载后不生成特效视频")
    ap.add_argument("--fx-only", action="store_true", help="只补特效视频(扫描已有素材目录)")
    ap.add_argument("--no-cart-del", action="store_true", help="下载完成后不从选品车移除")
    ap.add_argument("--cart-sync", action="store_true",
                    help="只清理选品车: 把素材已下载完(_done.txt)的商品从选品车移除")
    ap.add_argument("--ignore-quota", action="store_true",
                    help="配额已用尽时仍继续(只能下此前已看过的视频, 不消耗新配额)")
    ap.add_argument("--source", choices=["auto", "compass", "chanxuan"], default="auto",
                    help="素材下载方式: auto=罗盘优先, 配额用尽自动切蝉选(默认); "
                         "compass=只用罗盘(配额用尽暂停); chanxuan=只用蝉选")
    ap.add_argument("--switch-account", action="store_true",
                    help="罗盘多账号: 当前账号 200 条/日配额用尽后, 自动切到下一个已登录账号继续"
                         "(GUI 勾选「自动切换罗盘账号」会通过环境变量 XP_SWITCH_ACC 开启)")
    ap.add_argument("--clean-empty", action="store_true",
                    help="只清理空壳商品目录(移入回收站), 不做采集(配合 webui 按钮/定时任务)")
    args = ap.parse_args()

    if args.clean_empty:
        moved, trash = clean_empty_product_dirs(OUT_ROOT)
        if moved:
            log(f"🧹 手动清理 {len(moved)} 个空壳目录 -> {trash}")
            for pid in moved:
                log(f"   - {pid}")
            n = _sheet_delete_pids(moved)
            if n:
                log(f"   同步从选品表删除 {n} 行（对应已移入回收站的空壳/素材过少商品）")
        else:
            log("🧹 没有需要清理的空壳目录 ✅")
        return 0

    # ---- 罗盘今日配额已用尽: --source compass 时直接暂停; auto/chanxuan 切蝉选继续 ----
    # 多账号模式(--switch-account / XP_SWITCH_ACC=1)例外: 配额锁只代表主账号用尽,
    # 运行时先自动尝试切下一个罗盘账号, 都不可用才走暂停/蝉选兜底
    use_cx_only = (args.source == "chanxuan")   # 强制走蝉选
    switch_enabled = bool(args.switch_account or os.environ.get("XP_SWITCH_ACC") == "1")
    if not (args.cart_sync or args.fix_cover or args.fx_only) and not args.ignore_quota:
        lock = quota_lock_info()
        if lock:
            if args.source == "compass" and not switch_enabled:
                quota_pause_banner(f"今天 {lock.get('time', '')} 已确认用尽 (每日 {QUOTA_DAILY} 条)")
                return 4
            if not use_cx_only:
                if switch_enabled:
                    log("=" * 66)
                    log(f"⏸  罗盘主账号今日配额已用完 (今日 {lock.get('time', '')} 确认), "
                        f"多账号模式: 运行中自动切换下一个账号")
                    log("=" * 66)
                else:
                    use_cx_only = True
                    log("=" * 66)
                    log(f"⏸  罗盘今日视频配额已用完 (今日 {lock.get('time', '')} 确认), 本次自动改用蝉选下载")
                    log("   (想强制只用罗盘并暂停: --source compass)")
                    log("=" * 66)

    words = load_banned()
    words_upper = prepare_words(words)
    _mode = "严格(原样子串)" if WF_STRICT else "宽松(去空格/符号+繁转简)"
    log(f"违规词匹配方式: {_mode}, 有效词 {len(words_upper)}/{len(words)} 个")
    products = read_products()
    only_ids = []
    if args.only:
        only_ids = [x.strip() for x in args.only.split(",") if x.strip()]
        products = [p for p in products if p["pid"] in set(only_ids)]
    elif args.from_last:
        only_ids = wcommon.read_last_selected()
        if only_ids:
            log(f"上次选品新增 {len(only_ids)} 个商品")
            products = [p for p in products if p["pid"] in set(only_ids)]
        elif args.from_cart:
            # 组合模式(--from-last --from-cart): 没有选品记录/没有新增 -> 直接进选品车阶段
            log("上次选品没有新增商品, 直接进入选品车下载阶段")
            products = []
        elif os.path.exists(wcommon.LAST_SELECTED):
            log("上次选品没有新增商品, 无需下载。要跑整张表请去掉 --from-last")
            return
        else:
            if args.from_cart:
                log("未找到上次选品记录(last_selected.json), 直接处理选品车商品")
                products = []
            else:
                log("未找到上次选品记录(last_selected.json), 改为处理整张选品表")
    elif args.newest:
        products = products[-args.newest:]
        log(f"只处理选品表最近 {len(products)} 个商品")
    if args.from_cart:
        log("商品来源: 百应选品车 (启动浏览器后枚举)")
    else:
        log(f"选品表内待处理商品: {len(products)} 个")

    cats = load_cats()
    state_path = os.path.join(HERE, "download_state.json")
    state = json.load(open(state_path, encoding="utf-8")) if os.path.exists(state_path) else {}
    cache = state.get("cat_cache", {})

    if not ensure_chrome():
        return
    with sync_playwright() as p:
        br = p.chromium.connect_over_cdp(CDP)
        ctx = br.contexts[0]
        page = None
        for pg in ctx.pages:
            if "compass.jinritemai.com" in pg.url:
                page = pg
                break
        if page is None:
            page = ctx.new_page()
            page.goto("https://compass.jinritemai.com/shop/chance/product-rank",
                      wait_until="domcontentloaded")
            page.wait_for_timeout(5000)
        api = CompassApi(page)
        mgr = AccountSwitcher(p, api, switch_enabled)
        if mgr.enabled:
            n_extra = len(multi_account.list_accounts())
            log(f"罗盘多账号切换: 已开启 (主浏览器 + {n_extra} 个备用账号, 配额用尽自动切换)")
            if multi_account.quota_of(multi_account.MAIN_NAME) == 0:
                log("账号1(主浏览器) 今日配额已用完(历史记录), 先尝试切换备用账号...")
                if not mgr.switch(exhausted=True):
                    log("没有可用备用账号, 仍用主浏览器(配额接口会按实际返回处理)")
        cart_page = None

        # ---- 只清理选品车: 已下完素材的商品移出选品车 ----
        if args.cart_sync:
            cart_page = cart.ensure_page(ctx)
            t0 = cart.total(cart_page)
            log(f"选品车当前商品数: {t0 if t0 is not None else '未知'}")
            pids = sorted((d for d in os.listdir(OUT_ROOT)
                           if d.isdigit() and os.path.isdir(os.path.join(OUT_ROOT, d))),
                          key=lambda x: os.path.getmtime(os.path.join(OUT_ROOT, x)))
            todo, legacy = [], 0
            for pid in pids:
                d = os.path.join(OUT_ROOT, pid)
                info = done_info(d)
                has_video = any(f.startswith("视频-") and f.lower().endswith(".mp4")
                                for f in os.listdir(d))
                if (info and info.get("videos", 0) > 0) or has_video:
                    todo.append(pid)
                    if not info:
                        legacy += 1
            log(f"素材已下载的商品 {len(todo)} 个 (其中 {legacy} 个是早期/影刀下载的目录)")
            removed = in_cart = not_in = fail = 0
            for k, pid in enumerate(todo, 1):
                if args.dry_run:
                    hit = cart.find(cart_page, pid)
                    if hit is None:
                        not_in += 1
                        continue
                    if hit.get("error"):
                        log(f"[{k}/{len(todo)}] {pid} 查询失败: {hit['error']}")
                        fail += 1
                        continue
                    in_cart += 1
                    log(f"[{k}/{len(todo)}] {pid} 在选品车 -> 预演移除 ({hit.get('title', '')})")
                    continue
                ok, msg = cart.delete(cart_page, pid)
                if ok:
                    if "不在选品车" in msg:
                        not_in += 1
                    else:
                        removed += 1
                        log(f"[{k}/{len(todo)}] {pid} {msg}")
                else:
                    fail += 1
                    log(f"[{k}/{len(todo)}] {pid} {msg}")
                time.sleep(0.3)
            t1 = cart.total(cart_page)
            if args.dry_run:
                log(f"预演完成: 选品车里还有 {in_cart} 个已下完素材的商品待清理"
                    f"(已不在车中 {not_in}, 查询失败 {fail}); 未做任何删除")
            else:
                log(f"清理完成: 移除 {removed} 个, 本就不在车中 {not_in} 个, 失败 {fail} 个")
                log(f"选品车商品数: {t0} -> {t1}")
            return

        # ---- 只补商品素材段模式（原 --fx-only）----
        if args.fx_only:
            _all = [d for d in os.listdir(OUT_ROOT) if os.path.isdir(os.path.join(OUT_ROOT, d))]
            if only_ids:
                pids = [d for d in _all if d in set(only_ids)]
            else:
                pids = sorted(d for d in _all if d.isdigit())
            log(f"素材目录 {len(pids)} 个")
            done = skip = fail = 0
            for k, pid in enumerate(pids, 1):
                d = os.path.join(OUT_ROOT, pid)
                have = seg_count(d)
                need = SEG_TARGET - have
                if need <= 0:
                    skip += 1
                    continue
                log(f"[{k}/{len(pids)}] {pid} 补齐素材段（已有{have}，生成{need}）")
                made = render_segments(pid, d)
                if made:
                    done += 1
                    _auto_copy(pid)
                else:
                    fail += 1
            log(f"素材段: 补齐 {done} 个商品, 已满 {skip}, 失败 {fail}")
            return

        # ---- 只补主图模式 ----
        if args.fix_cover:
            pids = sorted(d for d in os.listdir(OUT_ROOT)
                          if d.isdigit() and os.path.isdir(os.path.join(OUT_ROOT, d)))
            need = []
            for pid in pids:
                if not existing_cover(pid, os.path.join(OUT_ROOT, pid)):
                    need.append(pid)
            log(f"素材目录 {len(pids)} 个, 缺主图 {len(need)} 个")
            done = 0
            for k, pid in enumerate(need, 1):
                cover = ""
                # 蝉选来源: 详情接口自带商品图(不受罗盘详情页次数限制)
                if args.source in ("chanxuan", "auto"):
                    try:
                        _v, _d, _c = chanxuan.get_aweme_list(ctx, pid, "", need=1)
                        cover = _c or ""
                    except Exception:
                        cover = ""
                if not cover:
                    meta = api.product_meta(pid)
                    if meta is None and "超限" in (api.last_err or ""):
                        log(f"  罗盘详情页次数已超限({api.last_err}), 剩余 {len(need)-k+1} 个明天再补")
                        break
                    cover = (meta or {}).get("cover") or ""
                p2, sz, _ = download_cover(cover, pid, os.path.join(OUT_ROOT, pid))
                if p2:
                    done += 1
                    log(f"[{k}/{len(need)}] {pid} 主图 {sz/1024:.0f}KB")
                else:
                    log(f"[{k}/{len(need)}] {pid} 失败 {api.last_err}")
            log(f"补图完成: {done}/{len(need)}")
            return

        # ---- 商品来源: 百应选品车 (纯选品车模式: 来源只有 --from-cart 一个参数) ----
        # 组合模式(--from-last/--only + --from-cart): 先下载选品/指定商品, 选品车放到结尾自动清空
        if args.from_cart and not (args.from_last or args.only or args.newest):
            cart_page = cart.ensure_page(ctx)
            items = cart.list_items(cart_page)
            log(f"选品车商品: {len(items)} 个")
            excel_map = {p["pid"]: p for p in products}
            merged = []
            for it in items:
                pid = it["product_id"]
                if pid in excel_map:
                    merged.append(excel_map[pid])
                else:
                    merged.append({"pid": pid, "title": it["title"] or "", "cat1": ""})
                    if it["title"]:
                        log(f"  车内商品(不在选品表, 按车里的标题处理): {pid} {it['title'][:24]}")
            products = merged
            if not products:
                log("选品车里没有待处理商品, 结束。")
                return 0

        # --only 中不在选品表的商品: 尽量补齐名称与类目; 补不到也不跳过(按商品ID直接搜榜单)
        if only_ids:
            have = {p["pid"] for p in products}
            for pid in only_ids:
                if pid in have:
                    continue
                meta = api.product_meta(pid)
                if meta and meta.get("title"):
                    products.append({"pid": pid, "title": meta["title"], "cat1": meta.get("cat1") or "",
                                     "_new": True})
                    log(f"补充商品信息: {pid} {meta['title'][:20]} 类目={meta.get('cat1')}")
                else:
                    # 详情接口每日限次(约10次)拿不到名称/类目: 占位, 后续按商品ID全类目搜榜单
                    products.append({"pid": pid, "title": "", "cat1": "", "_new": True})
                    log(f"  {pid} 罗盘商品信息不可用({getattr(api, 'last_err', '') or '无返回'}), "
                        f"改为按商品ID直接搜榜单")

        if args.limit:
            products = products[:args.limit]
        log(f"待处理商品: {len(products)} 个 (罗盘视频配额 {QUOTA_DAILY} 条/天, "
            f"用尽{'自动切蝉选' if args.source == 'auto' else ('暂停' if args.source == 'compass' else '走蝉选')}; "
            f"罗盘搜不到的商品{'也会' if args.source == 'auto' else '不会'}自动切蝉选兜底)")
        q = state.get("quota") or {}
        if q.get("date") == datetime.date.today().isoformat() and q.get("remaining") is not None:
            log(f"  今日配额记录: 上次查到的剩余 {q['remaining']} 条")

        qstate = {"left": None, "exhausted": False}
        quota_left = None          # 罗盘今日视频配额剩余(接口回报)
        quota_exhausted = False    # 罗盘配额已确认用尽
        ok_count = fail_count = cart_removed = 0
        parse_fatal = False   # 第三方解析接口额度/卡密异常: 整轮暂停(不影响罗盘配额锁)
        stopped_at = 0
        cx_notified = use_cx_only        # 是否已打印过"切蝉选"横幅

        for n, prod in enumerate(products, 1):
            pid, title = prod["pid"], prod["title"]
            # 罗盘配额用尽后的处理: 多账号=切下一个账号继续; compass=暂停; auto=切蝉选
            if not args.ignore_quota and (qstate["exhausted"] or qstate["left"] == 0):
                multi_account.record_quota(mgr.cur, 0)   # 界面显示: 当前账号今日已用尽
                if mgr.enabled and mgr.switch(exhausted=True):
                    qstate = {"left": None, "exhausted": False}
                    quota_exhausted = False
                elif args.source == "compass":
                    stopped_at = n - 1
                    break
                elif not use_cx_only:
                    use_cx_only = True
                    log("=" * 66)
                    log("⏸  罗盘所有账号配额已用完 -> 后续商品自动改用蝉选方式下载")
                    log("=" * 66)
            out_dir = os.path.join(OUT_ROOT, pid)
            marker = os.path.join(out_dir, "_done.txt")
            if os.path.exists(marker):
                log(f"[{n}/{len(products)}] {pid} 已完成, 跳过")
                if prod.get("_new"):
                    _record_new_product(pid, prod.get("title") or "", prod.get("cat1") or "")
                # 早期完成的商品(或上次移除失败): 顺手补做选品车移除
                if not args.no_cart_del:
                    info = done_info(out_dir) or {}
                    if info.get("videos", 0) > 0 and not cart_settled(info.get("cart")):
                        if cart_page is None:
                            cart_page = cart.ensure_page(ctx)
                        ok, msg = cart.delete(cart_page, pid)
                        if ok:
                            cart_removed += 1
                            lines = [l for l in open(marker, encoding="utf-8").read().splitlines()
                                     if not l.startswith("cart=")]
                            lines.append(f"cart={msg}")
                            with open(marker, "w", encoding="utf-8") as f:
                                f.write("\n".join(lines) + "\n")
                        log(f"  选品车: {msg}")
                continue
            log(f"[{n}/{len(products)}] {pid} {title[:24]}")
            os.makedirs(out_dir, exist_ok=True)

            # ---- 1) 取视频列表: 蝉选创作灵感 或 罗盘短视频榜 ----
            meta = None
            if use_cx_only:
                try:
                    videos, desc, cx_cover = chanxuan.get_aweme_list(ctx, pid, title, need=MAX_VIDEOS)
                except Exception as e:
                    # 双保险: 蝉选内部已兜底, 这里再防一次, 单商品异常不能中断整轮
                    videos, desc, cx_cover = None, f"蝉选异常({type(e).__name__}): {str(e)[:80]}", ""
                videos = (videos or [])[:MAX_VIDEOS]
                pinfo = {"image_url": cx_cover} if cx_cover else None
            else:
                videos, desc, pinfo = find_product_videos(mgr.api, prod, cats, cache)
                if not prod.get("title") and pinfo:
                    prod["title"] = ((pinfo.get("name") or "")).strip()
                    if prod["title"]:
                        log(f"  从榜单取得商品名: {prod['title'][:24]}")
                if not videos:
                    meta = mgr.api.product_meta(pid)
                    if meta and meta.get("cat1") and meta["cat1"] != prod.get("cat1"):
                        prod["cat1"] = meta["cat1"]
                        log(f"  按罗盘类目重试: {meta['cat1']}")
                        videos, desc, pinfo = find_product_videos(mgr.api, prod, cats, cache)
                # 罗盘命中且表格行缺类目(手动选品): 把扫到的类目回填表格
                if videos:
                    _backfill_cat(pid, desc)
                # ---- 罗盘未命中 -> 蝉选兜底 (接口风控/未上榜时保证商品不断流) ----
                if not videos:
                    log(f"  罗盘未命中({desc}), 自动切蝉选兜底")
                    try:
                        videos, desc2, cx_cover = chanxuan.get_aweme_list(
                            ctx, prod["pid"], prod["title"], need=MAX_VIDEOS)
                    except Exception as e:
                        desc2, cx_cover = f"蝉选异常: {e}", ""
                    videos = (videos or [])[:MAX_VIDEOS]
                    if videos:
                        desc = f"蝉选兜底({desc2})"
                        if cx_cover:
                            pinfo = {"image_url": cx_cover}
                    else:
                        log(f"  蝉选兜底也未取到: {desc2}")
            state["cat_cache"] = cache
            json.dump(state, open(state_path, "w", encoding="utf-8"), ensure_ascii=False)

            # ---- 2) 商品主图 {商品ID}.jpg (榜单图与详情图 MD5 一致) ----
            cover = (pinfo or {}).get("image_url") or ""
            cpath, csize, cexist = download_cover(cover, pid, out_dir)
            if not cpath:
                if meta is None:
                    meta = mgr.api.product_meta(pid)
                cpath, csize, cexist = download_cover((meta or {}).get("cover") or "", pid, out_dir)
            if cpath:
                log(f"  主图 {'已存在' if cexist else '已下载'} {os.path.basename(cpath)} ({csize/1024:.0f}KB)")
            else:
                log(f"  ! 主图未取到 (可用 --fix-cover 事后补)")

            if not videos:
                log(f"  x {desc}")
                fail_count += 1
                if args.dry_run:
                    log("  (预演模式: 不写完成标记, 正式跑会重试)")
                elif _is_transient_fail(desc):
                    # 弹窗遮挡/超时等临时故障: 不写标记, 下次运行自动重试这个商品
                    log("  (临时故障, 不写完成标记, 下次运行会重试)")
                else:
                    with open(marker, "w", encoding="utf-8") as f:
                        f.write(f"not_on_rank\ncover={os.path.basename(cpath) if cpath else 'missing'}\n")
                continue
            log(f"  {'蝉选' if use_cx_only else '榜单'}命中({desc}), 视频 {len(videos)} 条")

            # ---- 预演: 只看违规词过滤结果 ----
            if args.dry_run:
                keep = 0
                for v in videos:
                    vname = (v.get("video_name") or "").strip()
                    author = (v.get("author_name") or "").strip()
                    hits = hit_banned(f"{vname} {author}", words_upper)
                    if hits:
                        log(f"  - 排除[{'/'.join(hits)}] {vname[:34]}")
                    else:
                        keep += 1
                        log(f"  v 保留 {vname[:34]}")
                log(f"  预演: 保留 {keep} / 排除 {len(videos)-keep} (未下载, 未耗配额)")
                continue

            # ---- 3) 违规词过滤 + 解析 + 下载 (统一走 download_video_list) ----
            csv_path = os.path.join(out_dir, "视频清单.csv")
            rows, excluded, got, quota_stop = download_video_list(
                videos, out_dir, words_upper, mgr.api, qstate, chanxuan_src=use_cx_only)
            if qstate.get("exhausted"):
                quota_exhausted = True
            if qstate.get("left") is not None:
                quota_left = qstate["left"]
                # 无论是否开启多账号切换, 都按当前生效账号回写配额(供界面显示)
                multi_account.record_quota(mgr.cur, quota_left)
            # ---- 罗盘配额中途用尽 + 多账号: 切下一个账号, 立刻把本商品剩余视频下完 ----
            acc_retry = 0
            while (quota_stop and not use_cx_only and mgr.enabled
                   and acc_retry < 10):
                was_exhausted = bool(qstate.get("exhausted")
                                     or qstate.get("left") == 0 or quota_exhausted)
                if not mgr.switch(exhausted=was_exhausted):
                    break
                qstate = {"left": None, "exhausted": False}
                quota_exhausted = False
                quota_stop = False
                log(f"  用新账号[{mgr.cur}]继续下载本商品剩余视频")
                # 罗盘榜单的 video_ref 与取它的账号绑定：换号后必须用新账号重新取一次
                # 本商品视频列表，不能拿旧账号的 video_ref 去请求（会直接失败并把
                # 新账号误判成配额为 0）。
                v_new, d_new = None, ""
                for _try in range(2):
                    try:
                        v_new, d_new, _pi = find_product_videos(
                            mgr.api, prod, cats, cache)
                    except Exception as e:
                        v_new, d_new = None, f"重新获取异常: {e}"
                    if v_new:
                        break
                    try:
                        mgr.api.page.wait_for_timeout(1500)
                    except Exception:
                        pass
                if not v_new:
                    log(f"  新账号重新获取素材列表失败({d_new})，换下一个账号（不扣该号配额）")
                    quota_stop = True
                    acc_retry += 1
                    continue
                videos = v_new
                rows, excluded, got, quota_stop = download_video_list(
                    videos, out_dir, words_upper, mgr.api, qstate,
                    chanxuan_src=False, known_rows=rows)
                if qstate.get("exhausted"):
                    quota_exhausted = True
                if qstate.get("left") is not None:
                    quota_left = qstate["left"]
                    multi_account.record_quota(mgr.cur, quota_left)
                acc_retry += 1
            if PARSE_FATAL["hit"]:
                parse_fatal = True

            with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["序号", "视频ID", "标题(含话题)", "作者", "画质", "大小MB", "状态"])
                w.writerows(rows)
            if excluded:
                with open(os.path.join(out_dir, "排除清单.csv"), "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.writer(f)
                    w.writerow(["序号", "标题(含话题)", "作者", "命中违规词"])
                    w.writerows(excluded)

            # ---- 第三方解析接口异常(卡密/积分): 整轮暂停, 不写罗盘配额锁 ----
            if parse_fatal:
                stopped_at = n
                log("  ⛔ 第三方原画解析接口额度用尽或卡密失效 -> 整轮暂停")
                break

            # ---- 配额用尽: compass=整轮暂停; auto/chanxuan=改用蝉选继续 ----
            if quota_exhausted and not args.ignore_quota:
                if args.source == "compass":
                    stopped_at = n
                    log(f"  本商品只下到 {got} 条, 未完成 -> 不标记完成, 明天续跑")
                    break
                if not use_cx_only:
                    use_cx_only = True
                    cx_notified = True
                    log("=" * 66)
                    log("⏸  罗盘今日视频配额已用完 -> 后续商品自动改用蝉选方式下载")
                    log("=" * 66)
                else:
                    log(f"  本商品只下到 {got} 条, 未完成 -> 不标记完成, 稍后由蝉选/下次运行补齐")

            # ---- 素材下载完成 -> 从选品车移除(选品车=待办列表, 避免越堆越多) ----
            # 配额用尽没下完的商品(quota_stop)不移出, 留在选品车里下次补齐
            cart_msg = ""
            if got > 0 and not quota_stop and not args.no_cart_del:
                if cart_page is None:
                    cart_page = cart.ensure_page(ctx)
                ok, cart_msg = cart.delete(cart_page, pid)
                if ok:
                    cart_removed += 1
                    log(f"  选品车: {cart_msg}")
                else:
                    log(f"  ! 选品车移除失败: {cart_msg} (可用 --cart-sync 事后补)")

            # 只有真下到视频才算完成(全部命中违规词不能标记完成, 否则明天不再重试)
            if not quota_stop and got > 0:
                with open(marker, "w", encoding="utf-8") as f:
                    f.write(f"videos={got}\nexcluded={len(excluded)}\n"
                            f"cover={os.path.basename(cpath) if cpath else 'missing'}\n"
                            f"cart={cart_msg or 'kept'}\n")
                ok_count += 1
                if prod.get("_new"):
                    _record_new_product(pid, prod.get("title") or "", prod.get("cat1") or "")
            elif got == 0:
                fail_count += 1

            # ---- 4) 商品素材段（补齐到 SEG_TARGET 个，发布时与账号模板拼接）----
            # 2026-12-05 起：不再生成特效视频，改为预生成商品维度的素材段。
            if got > 0 and not args.no_fx:
                have = seg_count(out_dir)
                need = SEG_TARGET - have
                if need > 0:
                    log(f"  生成商品素材段 x{need}（已有{have}，目标{SEG_TARGET}）...")
                    made = render_segments(pid, out_dir)
                    if made:
                        _auto_copy(pid)   # 素材段出片成功后自动补 2 条文案
                else:
                    log(f"  素材段已有 {have} 条，跳过")

            log(f"  完成: 下载{got}条, 排除{len(excluded)}条 (今日罗盘视频配额剩余: {quota_left})")

        log(f"\n全部处理完毕: 成功 {ok_count} 商品, 未上榜/失败 {fail_count} 商品, "
            f"选品车移除 {cart_removed} 个, 配额剩余 {quota_left}")
        state["quota"] = {"date": datetime.date.today().isoformat(),
                          "remaining": quota_left, "account": mgr.cur}
        try:
            json.dump(state, open(state_path, "w", encoding="utf-8"), ensure_ascii=False)
        except Exception:
            pass

        # 今日配额用尽: compass=写锁并暂停; auto/chanxuan=已切蝉选, 正常收尾
        if parse_fatal:
            quota_pause_banner("第三方原画解析接口额度用尽/卡密失效, 已暂停(罗盘配额未占用)")
            _maybe_autoclean()
            return 5
        if quota_exhausted and not args.ignore_quota:
            lock_quota(f"本次跑到第 {stopped_at or len(products)}/{len(products)} 个商品时配额用尽")
            multi_account.record_quota(mgr.cur, 0)   # 界面显示: 当前账号今日已用尽
            if args.source == "compass":
                left = max(0, len(products) - stopped_at + 1)
                quota_pause_banner(f"本次完成 {ok_count} 个商品, 还有 {left} 个商品没下(明天继续)")
                _maybe_autoclean()
                return 4
            log("=" * 66)
            log(f"⏸  罗盘今日配额已用尽 (每日 {QUOTA_DAILY} 条), 本次已自动改用蝉选继续下载, "
                f"共完成 {ok_count} 个商品")
            log("   罗盘配额明天 0 点刷新, 之后自动恢复罗盘优先; 已写配额锁, 下次运行直接走蝉选。")
            log("   本次罗盘配额用尽时未下完的商品, 下次运行会自动补齐。")
            log("=" * 66)
        # ---- 选品车循环清空 (--from-cart): 本轮下完还有剩余 -> 自动再开一轮, 直至选品车没商品 ----
        if args.from_cart and not parse_fatal and not (quota_exhausted and args.source == "compass"):
            try:
                if cart_page is None:
                    cart_page = cart.ensure_page(ctx)
                remain = cart.total(cart_page)
            except Exception as e:
                remain = None
                log(f"(查选品车剩余失败: {e}, 不再续跑)")
            drain = int(os.environ.get("XP_DRAIN", "0") or 0)
            made_progress = ok_count > 0 or cart_removed > 0 or len(products) == 0
            if remain and drain < 4 and made_progress:
                log("=" * 66)
                log(f"🔄 选品车还有 {remain} 个商品 -> 自动再开一轮继续下载 (直至选品车没商品)")
                log("=" * 66)
                # 重开一轮: 去掉 --from-last/--only(选品阶段已完成), 只保留选品车下载
                skip_next = False
                argv2 = [sys.executable, os.path.abspath(__file__)]
                for a in sys.argv[1:]:
                    if skip_next:
                        skip_next = False
                        continue
                    if a == "--from-last":
                        continue
                    if a == "--only":
                        skip_next = True
                        continue
                    argv2.append(a)
                env = os.environ.copy()
                env["XP_DRAIN"] = str(drain + 1)
                import subprocess as _sp
                return _sp.call(argv2, env=env)
            if remain == 0:
                log("✅ 选品车已清空, 全部素材下载完毕")
        _maybe_autoclean()
        _maybe_ai_copy()   # 采集完成 -> 自动打开网页 AI 批量生成文案(AI_WEB_AUTO=1 时)
        return 0


if __name__ == "__main__":
    sys.exit(main())
