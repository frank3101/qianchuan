# -*- coding: utf-8 -*-
"""Step1：在创作者中心发布特效视频

已实测校准（账号1 萍艺百货）：
  发布页        https://creator.douyin.com/creator-micro/content/post/video?enter_from=publish_page
  上传入口      input[type=file][accept*="video"]  直接 set_input_files
  标题(30字)    input[placeholder*="作品标题"]
  正文编辑器    .editor-kit-container (contenteditable)
  话题输入      聚焦编辑器 execCommand('insertText','#xxx') -> 出联想 -> 点
                span[class*="tag-hash-view-name"] 第一个建议项（3个话题实测均成功）
  挂购物车      扩展信息>添加标签 下拉选「购物车」
                1) input[placeholder*="粘贴商品链接"] 填链接
                2) 点 span[class*="cart-mybtn"]  即「添加链接」
                3) 弹出「确认商品」弹窗：商品图/短标题(选填)/自动标题开关
                   点 button[class*="modal-btn"][class*="primary"] 即「完成编辑」
                4) 成功标志：页面出现「已选商品 (1)」卡片
  发布          ⚠ 底部主按钮 = button[class*="primary"][class*="fixed"]
                （不要用 text="发布"，会命中顶部导航的发布入口 -> 跳 content/upload）

默认不真发：config.publish.confirm=false 时走完挂车就停，标状态「待确认发布」。
"""
import datetime
import json
import os
import re
import shutil
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from title_gen import generate, generate_content  # noqa: E402,F401
from tag_picker import pick_tags  # noqa: E402
import assets  # noqa: E402
import copy_lib  # noqa: E402
import product_meta  # noqa: E402

PUBLISH_URL = ("https://creator.douyin.com/creator-micro/content/post/video"
               "?enter_from=publish_page")
S_TIMEOUT = 20000


def title_gen_short(src):
    """商品短标题：优先取「修饰词+品类」，兜底截前10字"""
    try:
        from title_gen import subject
        s = (subject(src or "") or "").strip()
        if s:
            return s[:10]
    except Exception:
        pass
    return (src or "好物").strip()[:10]


health_low_hit = False    # 本轮该号健康分不足/购物车配额已用完（run.py 检查）
verify_hit = False        # 本轮该号发布触发手机验证码（已企微通知；run.py 检查）
_VERIFY_ALERT_KEYS = set()   # 验证码企微去重：本轮运行内同号同类型只推一次


def reset_health_low():
    """每个账号发布前重置健康分信号和通知去重（防跨账号污染）"""
    global health_low_hit, verify_hit, _HEALTH_ALERT_SENT
    health_low_hit = False
    _HEALTH_ALERT_SENT = False
    verify_hit = False
    _VERIFY_ALERT_KEYS.clear()


def run(page, account, ledger, cfg, products):
    global health_low_hit, verify_hit
    results = []
    used_vids = set()   # 本次会话已抓到的作品ID：发布列表缓存时避免两个商品抓到同一个
    for p in products:
        try:
            _check_health_quota(account, ledger)
            vid = _publish_one(page, account, ledger, cfg, p, used_vids)
            results.append(vid)
        except NotImplementedError:
            raise
        except HealthQuotaError as e:
            # 购物车日/周配额已用完：停止本号后续发布，但不影响已发作品建千川
            health_low_hit = True
            ledger.log(account["seq"], "step1_publish", False,
                       f"{p['pid']}: {e}")
            print(f"    [健康分限额] {p['pid']}: {str(e)[:200]}")
            break
        except HealthLowError as e:
            # 账号级问题（企微已通知）：记台账后停止该号后续发布；
            # run.py 检查 health_low_hit 跳过补发，已发布作品的千川计划照常建
            health_low_hit = True
            ledger.log(account["seq"], "step1_publish", False,
                       f"{p['pid']}: {e}")
            print(f"    [健康分不足] {p['pid']}: {str(e)[:200]}")
            break
        except PublishVerifyError as e:
            # 发布弹出手机验证码（已立即企微通知）：停止该号后续发布
            verify_hit = True
            ledger.log(account["seq"], "step1_publish", False,
                       f"{p['pid']}: {e}")
            print(f"    [需要验证码] {p['pid']}: {str(e)[:200]}")
            break
        except HoldTimeoutError as e:
            # 人工确认模式：等待主人验证超时（未点发布/未等到结果），已企微通知
            print(f"    [人工确认超时] {p['pid']}: {str(e)[:200]}")
            break
        except PublishRestrictedError as e:
            # 健康分不足/投稿功能受限（已打今晚受限标记）：停止本号后续发布
            health_low_hit = True
            ledger.log(account["seq"], "step1_publish", False,
                       f"{p['pid']}: {e}")
            print(f"    [投稿受限] {p['pid']}: {str(e)[:240]}")
            break
        except Exception as e:
            ledger.log(account["seq"], "step1_publish", False, f"{p['pid']}: {e}")
            print(f"    [失败] {p['pid']}: {str(e)[:300]}")
    return results


def _prod_dir(cfg, product):
    """商品目录：台账里的商品不带 dir，用 assets_root/pid 拼"""
    return product.get("dir") or os.path.join(cfg.get("assets_root") or "",
                                              product["pid"])


# 发票资质拦截：商家设「有开票能力的作者才带货」，当前账号没开佣金发票权限，
# 商品加不进购物车。这类商品其他号也带不了，留着只会每次发布都卡 20s 超时再报错。
# 命中就把整张商品文件夹移入回收站，并同步从选品表删掉对应行（只移文件夹不删行，
# 商品池会一直把残留行显示成「待下载」）。
_INVOICE_MARKERS = (
    "有开具发票能力的作者才带货",
    "支持开具佣金发票",
    "开具佣金发票",
)


def _invoice_blocked(body):
    """页面正文是否出现发票资质拦截提示"""
    return any(m in body for m in _INVOICE_MARKERS)


def _remove_invoice_blocked_product(cfg, product):
    """把发票拦截商品的文件夹移入回收站（可恢复），并同步从选品表删掉对应行。

    返回 (回收站路径, 选品表删除行数)；文件夹未移动时回收站路径为空串。
    任何一步失败只打印日志（不影响主流程报错）。
    """
    pid = str(product.get("pid") or "")
    prod_dir = _prod_dir(cfg, product)
    root = cfg.get("assets_root") or os.path.dirname(prod_dir.rstrip("/"))
    trash_root = ""
    if pid.isdigit() and os.path.isdir(prod_dir):
        try:
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            trash_root = os.path.join(os.path.dirname(root.rstrip("/")) or "/data",
                                      "素材清理回收", f"{ts}-发票拦截")
            os.makedirs(trash_root, exist_ok=True)
            shutil.move(prod_dir, os.path.join(trash_root, pid))
        except Exception as e:
            print(f"    [发票拦截] 商品文件夹移入回收站失败: {e}")
            trash_root = ""
    excel_n = 0
    try:
        sheet = cfg.get("selection_sheet") or ""
        if pid.isdigit() and sheet:
            excel_n = _sheet_delete_pid(sheet, pid)
    except Exception as e:
        print(f"    [发票拦截] 选品表删行失败（Excel 可能被占用）: {e}")
    return trash_root, excel_n


class InvoiceBlockedError(RuntimeError):
    """商品因发票资质被拦截（已移入回收站），跳过、继续下一个"""


# 商品推广状态关闭拦截：挂车点「添加链接」后弹窗
# 「未搜索到对应商品 / 该商品的推广状态已关闭，请商家开启该商品的推广状态或选择其他商品推广」。
# 这类商品所有账号都挂不上车，留着只会每个号都白等 20s 再失败。
# 命中即整件商品从商品池清除（可恢复 / 有备份）：
#   ① 素材 <pid> 整个文件夹移入 <素材根同级>/素材清理回收/<ts>-推广关闭/
#   ② 选品表 Excel 删对应行（首次删除前备份 .bak-删除商品）
#   ③ 台账 products 表删该商品记录（run_log 发布历史保留）
_CART_CLOSED_MARKERS = (
    "推广状态已关闭",
    "请商家开启该商品的推广状态",
)
_CART_CLOSED_PAIR = ("未搜索到对应商品", "选择其他商品推广")
_SHEET_ID_RE = re.compile(r"[?&]id=(\d{15,25})")


def _cart_closed_blocked(body):
    """页面正文是否出现「未搜索到对应商品/商品推广状态已关闭」弹窗"""
    body = body or ""
    if any(m in body for m in _CART_CLOSED_MARKERS):
        return True
    return all(m in body for m in _CART_CLOSED_PAIR)


def _sheet_delete_pid(sheet, pid):
    """选品表 Excel 删链接列命中该商品ID的行（首次删除前备份 .bak-删除商品）。"""
    if not sheet or not os.path.exists(sheet):
        return 0
    from openpyxl import load_workbook
    bak = sheet + ".bak-删除商品"
    if not os.path.exists(bak):
        shutil.copy2(sheet, bak)
    wb = load_workbook(sheet)
    removed = 0
    try:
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
                m = _SHEET_ID_RE.search(link)
                if m and m.group(1) == str(pid):
                    drop.append(row[0].row)
            for ridx in reversed(drop):
                ws.delete_rows(ridx)
            removed += len(drop)
            break     # 只处理第一个能识别表头的工作表（与商品池手动删除一致）
        wb.save(sheet)
    finally:
        try:
            wb.close()
        except Exception:
            pass
    return removed


def _remove_closed_product(cfg, product):
    """商品推广关闭：整件商品从商品池清除（可恢复 / 有备份）。

    返回 (回收站目录, 选品表删除行数, 台账 products 删除条数)。
    任何一步失败只打印日志，不影响抛出业务异常跳过该商品。
    """
    pid = str(product.get("pid") or "")
    trash = ""
    if pid.isdigit():
        prod_dir = _prod_dir(cfg, product)
        root = cfg.get("assets_root") or os.path.dirname(prod_dir.rstrip("/"))
        if os.path.isdir(prod_dir):
            try:
                ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                trash_root = os.path.join(
                    os.path.dirname(root.rstrip("/")) or "/data",
                    "素材清理回收", f"{ts}-推广关闭")
                os.makedirs(trash_root, exist_ok=True)
                shutil.move(prod_dir, os.path.join(trash_root, pid))
                trash = trash_root
            except Exception as e:
                print(f"    [推广关闭] 商品文件夹移入回收站失败: {e}")
    excel_n = 0
    try:
        sheet = cfg.get("selection_sheet") or ""
        if pid.isdigit() and sheet:
            excel_n = _sheet_delete_pid(sheet, pid)
    except Exception as e:
        print(f"    [推广关闭] 选品表删行失败（Excel 可能被占用）: {e}")
    ledger_n = 0
    try:
        dbf = cfg.get("db_file") or ""
        if pid.isdigit() and dbf and os.path.exists(dbf):
            con = sqlite3.connect(dbf)
            try:
                cur = con.execute("DELETE FROM products WHERE pid=?", (pid,))
                ledger_n = max(0, cur.rowcount or 0)
                con.commit()
            finally:
                con.close()
    except Exception as e:
        print(f"    [推广关闭] 台账商品记录删除失败: {e}")
    return trash, excel_n, ledger_n


class CartClosedError(RuntimeError):
    """商品推广状态已关闭（所有号都挂不上车，整件商品已清除），跳过继续下一个"""


# 健康分不足拦截：抖音提示「账号健康分不足，无法使用此标签」——购物车标签
# 被禁用，商品挂不上去，继续发只会反复失败。这是账号级问题（不是商品问题）：
# ① 企业微信通知「xxx号健康分不足」（每轮任务最多一条）
# ② 停止该号后续发布（HealthLowError 逐层转成 break，不中断已发布作品的
#    千川建计划——已发布的计划照常创建）
_HEALTH_MARKERS = (
    "账号健康分不足",
    "健康分不足，无法使用此标签",
)
_HEALTH_ALERT_SENT = False    # 每轮任务只推送一次企微通知


def _health_low_blocked(body):
    """页面正文是否出现健康分拦截提示"""
    return any(m in body for m in _HEALTH_MARKERS)


def _notify_health_low(account):
    """企业微信通知「xxx号健康分不足」；复用 webui/wecom.py，失败不影响发布。"""
    global _HEALTH_ALERT_SENT
    if _HEALTH_ALERT_SENT:
        return
    _HEALTH_ALERT_SENT = True
    name = (account or {}).get("name") or \
        f"{(account or {}).get('seq')}号"
    try:
        webui_dir = os.path.join(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))), "webui")
        if webui_dir not in sys.path:
            sys.path.insert(0, webui_dir)
        import wecom
        r = wecom.send_text(
            f"⚠️ {name}健康分不足\n"
            f"抖音提示：账号健康分不足，无法使用此标签（购物车挂不了）\n"
            f"限制：每天最多添加购物车 1 次，每周最多 3 次\n"
            f"→ 本轮已停止该号后续发布；已发布作品的千川计划照常创建")
        print(f"    [企微] 健康分通知已推送: {r}")
    except Exception as e:
        print(f"    [企微] 健康分通知推送失败: {e}")


class HealthLowError(RuntimeError):
    """账号健康分不足（购物车标签被禁用）：已企微通知，本轮该号停止发布；
    已发布作品的千川计划照常创建。"""


class PlatformCartQuotaError(HealthLowError):
    """抖音平台提示「您可发布的购物车视频数量已经达到限额，请下周或明天
    再尝试添加购物车」：账号级购物车额度用完（常见于已多次挂车/低权重号）。
    本轮该号停止继续发布（第二天恢复），已发布作品的千川计划照常创建。"""


_PLATFORM_CART_QUOTA_MARKERS = (
    "购物车视频数量已经达到限额",
    "可发布的购物车视频数量",
)


def _platform_cart_quota_blocked(body):
    """页面是否弹出抖音「购物车视频数量已达限额」提示"""
    return any(m in (body or "") for m in _PLATFORM_CART_QUOTA_MARKERS)


def _check_platform_cart_quota(page, account, body=None):
    """命中平台购物车数量限额 → 抛 PlatformCartQuotaError（账号级，停止该号发布）。"""
    if body is None:
        try:
            body = page.inner_text("body")
        except Exception:
            return
    if not _platform_cart_quota_blocked(body):
        return
    seq = account.get("seq")
    name = account.get("name") or f"{seq}号"
    msg = (f"{name} 抖音平台提示：您可发布的购物车视频数量已经达到限额"
           f"（请明天/下周再试）→ 本号本轮停止继续发布；"
           f"已发布作品的千川计划照常创建")
    print(f"    [平台限额] {msg}")
    raise PlatformCartQuotaError(msg)


# 发布时弹出手机验证码/安全验证：抖音常弹「身份验证 / 手机验证 / 请输入验证码」
# 等浮层（或可见验证 iframe）。自动化无法替人收短信，必须立刻企微通知主人，
# 并停止该号后续发布（否则每个商品都要白等 30~40s 超时再失败一遍）。
_VERIFY_JS = r"""() => {
  const vis = e => {
    if (!e) return false;
    const s = getComputedStyle(e);
    if (s.display === 'none' || s.visibility === 'hidden'
        || parseFloat(s.opacity || '1') === 0) return false;
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  // 1) 可见的验证码 / 滑块 iframe（常驻的 0x0 无感 SDK 不算）
  for (const f of document.querySelectorAll('iframe')) {
    const r = f.getBoundingClientRect();
    if (r.width > 150 && r.height > 100
        && /verifycenter|captcha|verify|sec/i.test(f.src || '')) {
      return '安全验证控件（iframe）';
    }
  }
  // 2) 可见弹窗/浮层里的验证类文案（限短文本，避免整页正文误判）
  const KW = /验证码|短信验证|手机验证|身份验证|安全验证|扫码验证|实名验证|完成验证|验证身份/;
  const hits = [];
  for (const e of document.querySelectorAll(
      'div,section,dialog,form,p,span,label,button')) {
    if (!vis(e)) continue;
    const t = (e.innerText || '').replace(/\s+/g, ' ').trim();
    if (!t || t.length > 180) continue;
    if (!KW.test(t)) continue;
    const r = e.getBoundingClientRect();
    if (r.height < 14) continue;
    hits.push(t);
  }
  if (hits.length) {
    hits.sort((a, b) => b.length - a.length);
    return hits[0].slice(0, 160);
  }
  // 3) 可见的验证码输入框（兜底）
  for (const i of document.querySelectorAll('input')) {
    if (!vis(i)) continue;
    const ph = ((i.getAttribute('placeholder') || '') + ' '
                + (i.getAttribute('aria-label') || '')).trim();
    if (/验证码/.test(ph)) return ('验证码输入框：' + ph).slice(0, 80);
  }
  return '';
}"""


def detect_publish_verify(page):
    """发布页是否弹出手机验证码/安全验证；命中返回可见提示文本，否则返回 ""。"""
    try:
        return str(page.evaluate(_VERIFY_JS) or "").strip()
    except Exception:
        return ""


class PublishVerifyError(RuntimeError):
    """发布时弹出手机验证码/安全验证：已企微通知，本轮停止该号继续发布。"""


def _notify_verify_required(account, kind="作品", detail="", note=""):
    """企业微信立即通知「xxx号发布需要手机验证码」（每次验证事件推一次，不按天去重）。
    2026-12-26 起：该号浏览器窗口会保留不关（run.py 调 pool.keep_current），
    主人可打开远程桌面在弹窗里完成验证；其他账号自动继续发布。"""
    seq = (account or {}).get("seq")
    name = (account or {}).get("name") or f"{seq}号"
    key = (seq, kind)
    if key in _VERIFY_ALERT_KEYS:
        return False
    _VERIFY_ALERT_KEYS.add(key)
    lines = [f"🔐 {name}发布{kind}需要手机验证码"]
    if detail:
        lines.append(f"抖音弹窗提示：{detail[:160]}")
    if note:
        lines.append(str(note)[:120])
    lines.append("→ 该号本轮已跳过后续发布，其他账号自动继续；"
                 "该号浏览器窗口保留不关，请尽快打开远程桌面完成验证：")
    lines.append("远程桌面：http://192.168.31.200:16080/vnc.html")
    try:
        webui_dir = os.path.join(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))), "webui")
        if webui_dir not in sys.path:
            sys.path.insert(0, webui_dir)
        import wecom
        r = wecom.send_text("\n".join(lines))
        print(f"    [企微] 验证码通知已推送: {r}")
    except Exception as e:
        print(f"    [企微] 验证码通知推送失败: {e}")
    return True


def check_publish_verify(page, account, kind="作品", note=""):
    """点发布后每轮调用：检测到手机验证码弹窗 → 立即企微通知 + 抛 PublishVerifyError。"""
    detail = detect_publish_verify(page)
    if not detail:
        return False
    global verify_hit
    verify_hit = True
    seq = (account or {}).get("seq")
    name = (account or {}).get("name") or f"{seq}号"
    try:
        shot = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            f"publish_verify_{seq or 0}.png")
        page.screenshot(path=shot, full_page=False)
        print(f"    [验证码] 截图: {shot}")
    except Exception:
        pass
    _notify_verify_required(account, kind, detail, note)
    raise PublishVerifyError(
        f"账号{name}发布{kind}需要手机验证码（{detail[:100]}）"
        f"→ 已通知企业微信，本轮停止该号后续发布")


# ---------- 抖音发布接口 create_v2 响应监听（2026-12-29） ----------
# 点「发布」后前端会 POST /web/api/media/aweme/create_v2/，失败时返回
# {"status_code": -2162, "status_msg": "作品发布失败，健康分不足投稿功能受限…"}。
# 页面 toast 几秒就消失，之前等满 40 秒只剩发文助手自带的「温馨提示」。
# 点击前挂响应监听：失败立即拿到真实原因，不再空等；
# 命中健康分不足/投稿受限 → 给账号打「当晚受限」标记并抛错，当晚不再重试。
_PUBLISH_RESTRICT_MARKERS = ("健康分不足", "投稿功能受限", "发布功能受限",
                             "投稿受限", "发布受限")


class PublishCreateError(RuntimeError):
    """create_v2 返回 status_code != 0 的真实发布失败。"""


class PublishRestrictedError(PublishCreateError):
    """create_v2 返回健康分不足/投稿功能受限（账号级限制，当晚不再重试）。"""


def parse_create_v2_response(data):
    """从 create_v2 响应 JSON 提取 (status_code, status_msg)；解析不了返回 None。"""
    if not isinstance(data, dict):
        return None
    sc = data.get("status_code")
    if sc is None:
        return None
    msg = (data.get("status_msg") or data.get("status_msg_v2") or
           data.get("message") or "")
    return sc, str(msg)


def is_publish_restricted_msg(msg):
    s = str(msg or "")
    return any(k in s for k in _PUBLISH_RESTRICT_MARKERS)


class CreateV2Watcher:
    """挂在 page 的 response 事件上，记录最近一次 create_v2 的 status_code/status_msg。"""

    def __init__(self, page):
        self.page = page
        self.result = None          # {"status_code": sc, "status_msg": msg, "url": ...}
        self._enabled = True
        try:
            page.on("response", self._on_response)
        except Exception as e:
            print(f"    [发布监听] 挂载失败（不影响发布）：{e}")

    def _on_response(self, resp):
        if not self._enabled:
            return
        try:
            url = resp.url or ""
            if "create_v2" not in url:
                return
            req = getattr(resp, "request", None)
            if req is not None and str(getattr(req, "method", "")).upper() != "POST":
                return
            data = resp.json()
            parsed = parse_create_v2_response(data)
            if parsed is None:
                return
            sc, msg = parsed
            self.result = {"status_code": sc, "status_msg": msg, "url": url}
            if sc not in (0, "0"):
                print(f"    [发布接口] create_v2 返回失败 status_code={sc}：{msg[:160]}")
        except Exception:
            return

    def close(self):
        self._enabled = False
        try:
            self.page.remove_listener("response", self._on_response)
        except Exception:
            pass


def watch_publish_response(page):
    """点击发布前调用：返回 CreateV2Watcher（.result 为 None 表示还没收到响应）。"""
    return CreateV2Watcher(page)


def create_fail_result(watcher):
    """watcher 已收到失败响应时返回 (status_code, status_msg)，否则 None。"""
    r = getattr(watcher, "result", None) if watcher is not None else None
    if not r:
        return None
    sc = r.get("status_code")
    if sc in (0, "0", None):
        return None
    return sc, str(r.get("status_msg") or "")


def _mark_publish_restricted(account, msg):
    """健康分不足/投稿受限：给账号打「当晚受限」标记（当天跳过夜间补发重试）。"""
    account = account or {}
    seq = account.get("seq")
    day = time.strftime("%Y-%m-%d")
    account["night_block_date"] = day
    account["night_block_msg"] = str(msg or "")[:300]
    if seq is not None:
        try:
            import accounts_mgr
            accounts_mgr.mark_night_block(seq, msg, day=day)
        except Exception as e:
            print(f"    [warn] 当晚受限标记保存失败: {e}")
    print(f"    [健康分受限] 账号{seq} 今晚已标记投稿受限，今晚不再重试补发：{str(msg)[:160]}")


def raise_if_publish_failed(watcher, account=None):
    """每轮等待时调用：create_v2 已返回失败则立即抛错（带真实 status_msg）。
    健康分不足/投稿受限会同时给账号打「当晚受限」标记。"""
    err = create_fail_result(watcher)
    if not err:
        return
    sc, msg = err
    if is_publish_restricted_msg(msg):
        _mark_publish_restricted(account, msg)
        raise PublishRestrictedError(
            f"抖音发布受限（status_code={sc}）：{msg or '健康分不足/投稿功能受限'}")
    raise PublishCreateError(
        f"抖音发布接口返回失败（status_code={sc}）：{msg or '未知原因'}")


# ---------- 发布前人工确认（一次性开关）：暂停在「发布」前等主人验证 ----------
# 触发：在数据目录(output_dir，容器里 /data/dymatrix)放 hold_publish.json，
#       如 {"seqs": [3]}（或 {"seqs": ["all"]}）。该号内容填好（标题/话题/挂车/
#       声明）后不点发布，企微通知 + 每轮轮询，最多等 HOLD_WAIT_SEC：
#         a) 主人在远程桌面(noVNC)自己点「发布」→ 页面离开发布页 → 视为成功继续收尾
#         b) 主人验证/确认后写 publish_release_<seq>.txt（内容 go）→ 自动点发布
#       点发布后若弹手机验证码：不再中止，企微通知后一直等主人完成验证；
#       弹窗消失仍停在发布页 → 自动再点一次发布，直到离开发布页或超时。
# 未放该文件时完全不影响原有自动流程（弹验证码仍按原逻辑通知并停止）。
HOLD_WAIT_SEC = 40 * 60       # 发布前等主人验证/确认（秒）
VERIFY_WAIT_SEC = 15 * 60     # 点发布后等主人完成手机验证（秒）
_HOLD_FILE = "hold_publish.json"
_RELEASE_TMPL = "publish_release_{seq}.txt"


class HoldTimeoutError(RuntimeError):
    """发布前人工确认 / 等待人工验证超时：未点发布或未等到发布结果。"""


def _data_dir(cfg):
    d = ((cfg or {}).get("output_dir")
         or os.environ.get("DYM_DATA_DIR") or "/data/dymatrix")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def _wecom_send(lines):
    """发企业微信文本通知（复用 webui/wecom.py，失败不影响主流程）"""
    try:
        webui_dir = os.path.join(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))), "webui")
        if webui_dir not in sys.path:
            sys.path.insert(0, webui_dir)
        import wecom
        r = wecom.send_text("\n".join(lines))
        print(f"    [企微] 通知已推送: {r}")
        return r
    except Exception as e:
        print(f"    [企微] 通知推送失败: {e}")
        return None


def _shot_page(page, cfg, name):
    """截图到 <output_dir>/shots/，返回路径（失败返回空串）"""
    try:
        d = os.path.join(_data_dir(cfg), "shots")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, name)
        page.screenshot(path=p, full_page=False)
        print(f"    [截图] {p}")
        return p
    except Exception:
        return ""


_HINT_JS = """() => {
  const vis = (e) => { const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.bottom > 0 && r.right > 0; };
  const sel = '[role="dialog"],[role="alert"],[class*="toast"],[class*="Toast"],'
    + '[class*="notification"],[class*="message"],[class*="modal"],'
    + '[class*="dialog"],[class*="tip"],[class*="Tip"],[class*="alert"],'
    + '[class*="warning"],[class*="captcha"],[class*="verify"]';
  const out = [];
  for (const e of document.querySelectorAll(sel)) {
    if (!vis(e)) continue;
    const t = (e.innerText || '').replace(/\\s+/g, ' ').trim();
    if (!t || t.length < 2 || t.length > 80) continue;
    if (!out.includes(t)) out.push(t);
    if (out.length >= 4) break;
  }
  return out;
}"""


def publish_fail_hint(page, cfg, seq, tag="publish"):
    """点发布后没离开发布页：抓页面可见的 toast/弹窗提示 + 截一张图方便排查。
    返回提示文本（没有则空串），只做诊断，不改流程。"""
    hint = ""
    try:
        arr = page.evaluate(_HINT_JS) or []
        hint = " / ".join(str(x) for x in arr if str(x).strip())[:160]
    except Exception:
        hint = ""
    if hint:
        print(f"    [诊断] 页面提示: {hint}")
    try:
        name = f"fail_{tag}_{seq or 0}_{time.strftime('%Y%m%d_%H%M%S')}.png"
        _shot_page(page, cfg, name)
    except Exception:
        pass
    return hint


def _hold_seq_on(cfg, seq):
    """hold_publish.json 里是否包含该账号（seq 或 all）"""
    p = os.path.join(_data_dir(cfg), _HOLD_FILE)
    if not os.path.exists(p):
        return False
    try:
        d = json.load(open(p, encoding="utf-8"))
    except Exception:
        return False
    seqs = d.get("seqs") if isinstance(d, dict) else d
    if not isinstance(seqs, (list, tuple, set)):
        return False
    tags = [str(x).strip().lower() for x in seqs]
    return "all" in tags or str(seq) in tags


def _hold_seq_consume(cfg, seq):
    """用掉该号的 hold 标记（从文件里删掉该号，空了删文件），返回剩余 seqs"""
    p = os.path.join(_data_dir(cfg), _HOLD_FILE)
    try:
        d = json.load(open(p, encoding="utf-8"))
    except Exception:
        return []
    seqs = list(d.get("seqs") if isinstance(d, dict) else (d or []))
    left = [x for x in seqs if str(x).strip().lower() != str(seq)]
    try:
        if left:
            if isinstance(d, dict):
                d["seqs"] = left
                json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False)
            else:
                json.dump(left, open(p, "w", encoding="utf-8"))
        else:
            os.remove(p)
    except Exception as e:
        print(f"    [人工确认] 清理 hold 标记失败: {e}")
    return left


def _hold_gate(page, account, ledger, cfg, product, kind, log_step):
    """发布前人工确认闸门。
    返回: "off"  未启用（走原有自动流程）
          "done" 主人在浏览器里已自行发布成功（页面离开了发布页）
          "go"   主人放行，调用方用 _click_publish_wait_verify 点发布并等验证
    超时抛 HoldTimeoutError（未点发布，台账已记）。"""
    seq = account.get("seq")
    name = account.get("name") or f"{seq}号"
    if not _hold_seq_on(cfg, seq):
        return "off"
    left = _hold_seq_consume(cfg, seq)
    pid = (product or {}).get("pid", "")
    rel = os.path.join(_data_dir(cfg), _RELEASE_TMPL.format(seq=seq))
    try:
        os.remove(rel)
    except OSError:
        pass
    print(f"    [人工确认] {name} 内容已填好，暂不点发布，等主人验证"
          f"（hold_publish.json 剩余: {left or '无'}）")
    ledger.log(seq, log_step, True,
               f"[待人工验证] {pid} 已填好待发布，未点发布，等待主人验证/确认")
    shot = _shot_page(page, cfg, f"hold_ready_{seq}.png")
    _wecom_send([
        f"⏸️ {name}发布{kind}已就绪，停在发布前未点发布",
        f"商品：{pid}",
        "→ 等你验证：远程桌面看完/验完回我「继续」，我再点发布；",
        "   你也可以在远程桌面自己点「发布」，我等你验证完自动接着跑",
        "远程桌面：http://192.168.31.200:16080/vnc.html",
        f"（截图 {os.path.basename(shot) if shot else '无'}，最多等 "
        f"{HOLD_WAIT_SEC // 60} 分钟）",
    ])
    deadline = time.time() + HOLD_WAIT_SEC
    verify_notified = 0.0
    while time.time() < deadline:
        try:
            if "/content/post/" not in page.url:
                print("    [人工确认] 页面已离开发布页（主人已自行发布成功），继续收尾")
                ledger.log(seq, log_step, True,
                           f"[人工验证] {pid} 主人已在浏览器发布成功，继续收尾")
                return "done"
        except Exception:
            pass
        detail = detect_publish_verify(page)
        if detail and (not verify_notified
                       or time.time() - verify_notified > 600):
            verify_notified = time.time()
            print(f"    [人工确认] 页面弹出验证：{detail[:80]}，继续等主人验证…")
            _shot_page(page, cfg, f"hold_verify_{seq}.png")
            ledger.log(seq, log_step, True,
                       f"[待人工验证] {pid} 页面弹出手机验证码，等待主人完成验证")
            _wecom_send([
                f"🔐 {name}发布{kind}弹出手机验证码",
                f"抖音提示：{detail[:160]}",
                "→ 请直接在远程桌面浏览器里完成验证，我不关页面不取消，"
                "验证完自动继续",
                "远程桌面：http://192.168.31.200:16080/vnc.html",
            ])
        try:
            if os.path.exists(rel):
                content = open(rel, encoding="utf-8").read().strip().lower()
                os.remove(rel)
                print(f"    [人工确认] 收到放行信号: {content!r}")
                if content in ("", "go", "click", "ok", "1", "yes", "继续", "发布"):
                    return "go"
                if content in ("manual", "done", "self", "自己"):
                    ledger.log(seq, log_step, True,
                               f"[人工验证] {pid} 主人接手发布，等待页面跳转…")
                else:
                    print(f"    [人工确认] 未识别信号 {content!r}，继续等待")
        except Exception as e:
            print(f"    [人工确认] 读取放行信号失败: {e}")
        page.wait_for_timeout(1000)
    _shot_page(page, cfg, f"hold_timeout_{seq}.png")
    _wecom_send([
        f"⏰ {name}发布{kind}等待验证超时（{HOLD_WAIT_SEC // 60}分钟），"
        f"未点发布，本次放弃",
        f"商品：{pid}",
    ])
    ledger.log(seq, log_step, False, f"{pid}: 人工确认等待超时，未点发布")
    raise HoldTimeoutError(
        f"人工确认等待超时（{HOLD_WAIT_SEC // 60}分钟）：未点发布 {page.url}")


def _click_publish_wait_verify(page, account, ledger, cfg, product, kind,
                               log_step, btn, max_wait=None):
    """人工确认模式专用：点发布并等结果。中途弹手机验证码不报错不中止，
    企微通知后一直等主人完成验证；弹窗消失仍停在发布页则自动再点发布。
    离开发布页即返回；超时抛 HoldTimeoutError。"""
    seq = account.get("seq")
    name = account.get("name") or f"{seq}号"
    pid = (product or {}).get("pid", "")
    max_wait = max_wait or VERIFY_WAIT_SEC
    st = {"last_click": 0.0}

    def _safe_click():
        try:
            if "/content/post/" not in page.url or detect_publish_verify(page):
                return False
            btn.click(timeout=S_TIMEOUT)
            st["last_click"] = time.time()
            return True
        except Exception as e:
            print(f"    [发布] 点发布失败（稍后重试）: {str(e)[:100]}")
            return False

    watcher = watch_publish_response(page)
    try:
        _safe_click()
        notified_at = 0.0
        popup_was = False
        reclicks = 0
        deadline = time.time() + max_wait
        while time.time() < deadline:
            page.wait_for_timeout(1000)
            raise_if_publish_failed(watcher, account)
            if "/content/post/" not in page.url:
                print("    [等待验证] 页面已离开发布页，发布成功")
                return
            detail = detect_publish_verify(page)
            if detail:
                popup_was = True
                if not notified_at or time.time() - notified_at > 600:
                    notified_at = time.time()
                    print(f"    [等待验证] 发布弹出验证：{detail[:80]}，等主人完成验证…")
                    _shot_page(page, cfg, f"publish_verify_{seq}_hold.png")
                    ledger.log(seq, log_step, True,
                               f"[待人工验证] {pid} 发布弹手机验证码，"
                               f"等待主人完成验证: {detail[:100]}")
                    _wecom_send([
                        f"🔐 {name}发布{kind}弹出手机验证码",
                        f"抖音提示：{detail[:160]}",
                        "→ 请在远程桌面浏览器里完成短信验证，我在这等着，"
                        "验证完自动继续（不关页面不取消）",
                        "远程桌面：http://192.168.31.200:16080/vnc.html",
                    ])
                continue
            if popup_was:
                # 验证弹窗消失：先等它自动续发，仍在发布页再补点一次发布
                popup_was = False
                still = True
                for _ in range(8):
                    page.wait_for_timeout(1000)
                    raise_if_publish_failed(watcher, account)
                    if "/content/post/" not in page.url:
                        return
                    if detect_publish_verify(page):
                        popup_was = True
                        still = False
                        break
                if not still:
                    continue
                if reclicks < 3:
                    reclicks += 1
                    print("    [等待验证] 验证弹窗已消失但还停在发布页，"
                          f"自动再点一次发布（第{reclicks}次）")
                    _safe_click()
            elif reclicks < 3 and time.time() - st["last_click"] > 25:
                reclicks += 1
                print(f"    [等待验证] 点发布后 25 秒仍在发布页，自动再点一次（第{reclicks}次）")
                _safe_click()
        _shot_page(page, cfg, f"publish_verify_timeout_{seq}.png")
        _wecom_send([
            f"⏰ {name}发布{kind}等待验证/发布结果超时（{max_wait // 60}分钟）",
            f"商品：{pid}",
        ])
        ledger.log(seq, log_step, False,
                   f"{pid}: 等待人工验证/发布结果超时，仍停在发布页")
        raise HoldTimeoutError(
            f"等待人工验证/发布超时（{max_wait // 60}分钟）：仍停在发布页 {page.url}")
    finally:
        watcher.close()


class HealthQuotaError(RuntimeError):
    """健康分账号购物车日/周配额已用完，停止本号后续发布。"""


def _check_health_quota(account, ledger):
    """健康分账号发布前校验购物车配额：每天 1 次、本周 3 次。"""
    if not (account or {}).get("health_low"):
        return
    today, week = ledger.cart_usage(account["seq"])
    if today >= 1 or week >= 3:
        name = (account or {}).get("name") or f"{account.get('seq')}号"
        raise HealthQuotaError(
            f"{name}健康分不足，购物车配额已用完"
            f"（今日 {today}/1 次，本周 {week}/3 次）"
            f"→ 停止后续发布；已发布作品的千川计划照常创建")


def _check_health_low(page, account, body=None):
    """页面出现健康分拦截提示则企微通知并抛 HealthLowError；否则无事发生。
    检测本身失败不抛错（不应打断正常发布）。body 已取过时直接传入复用。"""
    if body is None:
        try:
            body = page.inner_text("body")
        except Exception:
            return
    if _health_low_blocked(body):
        # 持久标记，后续任务在打开页面前就按日/周购物车配额拦截
        account["health_low"] = True
        try:
            import accounts_mgr
            accounts_mgr.set_flag(account["seq"], "health_low", True)
        except Exception as e:
            print(f"    [warn] 健康分标记保存失败: {e}")
        _notify_health_low(account)
        name = (account or {}).get("name") or \
            f"{(account or {}).get('seq')}号"
        raise HealthLowError(
            f"账号{name}健康分不足（抖音：账号健康分不足，无法使用此标签）"
            f"→ 本轮已停止该号后续发布；已发布作品的千川计划照常创建")


def prepare_fx(cfg, product, ledger=None, account=None):
    """抖音发布前把特效视频准备好（发布的就是它）。

    2026-12-05 起统一走「账号固定模板 + 商品素材段」链路：
      tpl_fx.compose = 模板绿幕换商品图（跟随绿幕变化） + 随机一个素材段。
    所有账号都必须绑定模板（fx_templates/templates.json）；
    旧特效视频生成器已下线——商品缺素材段时 compose 内部会现场预生成。
    没绑定模板的账号直接报错（防止悄悄走回旧生成器）。
    """
    prod_dir = _prod_dir(cfg, product)
    if not os.path.isdir(prod_dir):
        raise RuntimeError(f"商品目录不存在: {prod_dir}")
    import tpl_fx
    tpl = tpl_fx.account_template(account, cfg) if account else None
    if not tpl:
        name = (account or {}).get("name") or "?"
        raise RuntimeError(f"账号 {name} 未绑定开头模板"
                           f"（fx_templates/templates.json 里没有该号的配置）")
    fx = tpl_fx.compose(prod_dir, product["pid"], account, cfg=cfg)
    if fx and os.path.isfile(fx):
        product["fx_video"] = fx
        return fx
    raise RuntimeError("模板拼接失败（检查模板文件/素材段/音乐库）")


def _add_declaration(page, decl, tries=3):
    """发布页添加「自主声明」（默认 内容由AI生成）。

    页面结构：「自主声明」标签行 -> 点开 -> 弹层里点目标声明项 -> 确定。
    已选过（页面出现声明名且无「请选择自主声明」占位）则跳过。
    失败重试 tries 次，仍失败截图 debug_declaration.png 并抛错（发布中断，
    保证每条作品都带声明）。
    """
    for i in range(1, tries + 1):
        try:
            body = page.inner_text("body")
            if decl in body and "请选择自主声明" not in body:
                print(f"    [自主声明] 已有「{decl}」，跳过")
                return
            # 1) 点开「自主声明」行：找精确文本叶子节点，向上找到含占位文案的行容器
            opened = page.evaluate("""(label) => {
              const leaf = [...document.querySelectorAll('div,span,p')]
                .find(e => !e.children.length &&
                       (e.textContent||'').trim() === '自主声明');
              if (!leaf) return 'NO_ROW';
              let n = leaf, row = null;
              while (n && n !== document.body) {
                if ((n.textContent||'').includes('请选择自主声明')) { row = n; break; }
                if ((n.textContent||'').length > 400) break;
                n = n.parentElement;
              }
              (row || leaf.parentElement || leaf).click();
              return 'OK';
            }""", decl)
            if opened != 'OK':
                raise RuntimeError('页面上没有「自主声明」行')
            page.wait_for_timeout(1500)
            # 2) 弹层里点目标声明项（取精确文本的叶子节点，优先弹层内最后一个）
            #    真实鼠标点 span 会被外层 <label class="semi-radio"> 拦截，这里
            #    用 JS 点最近的 label（视频页/图文页弹层结构一致，实测都能选中）
            picked = page.evaluate("""(label) => {
              const els = [...document.querySelectorAll('div,span,li,label')]
                .filter(e => !e.children.length &&
                        (e.textContent||'').trim() === label);
              if (!els.length) return false;
              const leaf = els[els.length - 1];
              const lab = leaf.closest('label') || leaf.parentElement || leaf;
              lab.click();
              const inp = lab.querySelector ? lab.querySelector('input[type=radio]') : null;
              if (inp && !inp.checked) inp.click();
              return true;
            }""", decl)
            if not picked:
                raise RuntimeError(f'弹层里没有「{decl}」选项')
            page.wait_for_timeout(800)
            # 3) 弹层若有「确定/保存」按钮则点掉
            page.evaluate("""() => {
              const btns = [...document.querySelectorAll('button')]
                .filter(b => ['确定','保存'].includes((b.textContent||'').trim())
                         && b.offsetParent !== null);
              if (btns.length) btns[btns.length - 1].click();
            }""")
            page.wait_for_timeout(1200)
            body = page.inner_text("body")
            if decl in body:
                print(f"    [自主声明] 已添加「{decl}」")
                return
            raise RuntimeError('声明后页面未见声明名（可能没生效）')
        except Exception as e:
            print(f"    [自主声明] 第 {i}/{tries} 次失败: {e}")
            if i == tries:
                try:
                    shot = os.path.join(os.path.dirname(os.path.dirname(
                        os.path.abspath(__file__))), "debug_declaration.png")
                    page.screenshot(path=shot)
                    print(f"    [debug] 截图: {shot}")
                except Exception:
                    pass
                raise RuntimeError(f"自主声明添加失败: {e}") from e
            page.wait_for_timeout(2000)


def _prepare_copy(cfg, product, meta, title_override=None, seq=None):
    """准备标题 + 话题种子。

    title_override 用于夜间健康分作品：标题直接=当天日期，不带话题、
    不读文案库也不调 AI。
    """
    if title_override:
        print(f"    [文案/夜间日期] {title_override}（不挂购物车、不带话题）")
        return title_override, [], 0, None, "夜间日期"
    title_src = meta["title"] or product["pid"]
    # 文案：优先取「文案库」里批量预生成的；没有库存才现场调 AI
    # 真实发布时用原子领取（reserve_seq=当前账号）：并发发同一商品时
    # 不同账号不会拿到同一条文案；演练模式不占用文案库存。
    _real = bool((cfg.get("publish") or {}).get("confirm"))
    lib = copy_lib.peek(cfg, product["pid"],
                        reserve_seq=seq if (_real and seq is not None) else None)
    if lib:
        content = lib
        content["desc"] = ""
        content["engine"] = "文案库"
        import title_gen as _tg
        cc = cfg.get("content") or {}
        _tg._fit_qc(content, tag_count=int(cc.get("tag_count", 5)),
                    budget=int(cc.get("qc_budget", _tg.QC_BUDGET)))
    else:
        content = generate_content(cfg, product["pid"], product_title=title_src)
        try:
            copy_lib.add(cfg, product["pid"], content,
                         model=(cfg.get("ai") or {}).get("model", ""))
        except Exception as e:
            print(f"    [warn] 文案入库失败: {e}")
    desc = content["title"]
    seeds = content["tag_seeds"]
    need = int((cfg.get("content") or {}).get("tag_count", 5))
    if not seeds:   # 文案库里只写了标题没话题：按标题自动补种子
        import title_gen as _tg3
        seeds = [t.lstrip("#＃") for t in _tg3.build_tags(desc, max(need, 3))]
        content["tag_seeds"] = seeds
        if seeds:
            print(f"    [话题] 没写话题，按标题补种子：{' '.join(seeds[:3])}")
    engine = content.get("engine", "库")
    print(f"    [文案/{engine}] {desc}")
    print(f"    [话题种子] {' '.join(seeds[:need + 3])}")
    return desc, seeds, need, lib, engine


def _handle_cart_blocked(page, account, ledger, cfg, product, body=None):
    """挂车「添加链接」后检测页面拦截：健康分不足 / 发票资质 / 商品推广关闭。
    命中即抛对应业务异常；未命中正常返回。"""
    if body is None:
        try:
            body = page.inner_text("body")
        except Exception:
            return
    _check_health_low(page, account, body)
    _check_platform_cart_quota(page, account, body)
    if _invoice_blocked(body):
        pid_s = str(product.get("pid") or "")
        trash, excel_n = _remove_invoice_blocked_product(cfg, product)
        parts = [f"素材文件夹已移入回收站({os.path.basename(trash)})"
                 if trash else
                 "素材文件夹未移动（原目录已不存在或移动失败）"]
        if excel_n:
            parts.append(f"选品表删 {excel_n} 行")
        else:
            parts.append("选品表未删行")
        msg = ("商品需开票资质（有开具发票能力的作者才带货），"
               "其他号也无法挂车，已清除该商品：" + "，".join(parts))
        print(f"    [发票拦截] {pid_s}: {msg}")
        raise InvoiceBlockedError(msg)
    if _cart_closed_blocked(body):
        pid_s = str(product.get("pid") or "")
        # 尽量点掉「未搜索到对应商品」弹窗的「确定」（失败不影响清理）
        try:
            page.evaluate("""() => {
              const b = [...document.querySelectorAll('button')]
                .filter(x => (x.textContent || '').trim() === '确定'
                           && x.offsetParent !== null);
              if (b.length) b[b.length - 1].click();
            }""")
        except Exception:
            pass
        trash, excel_n, ledger_n = _remove_closed_product(cfg, product)
        parts = [f"素材文件夹已移入回收站({os.path.basename(trash)})"
                 if trash else
                 "素材文件夹未移动（原目录已不存在或移动失败）"]
        if excel_n:
            parts.append(f"选品表删 {excel_n} 行")
        if ledger_n:
            parts.append(f"台账删 {ledger_n} 条商品记录")
        msg = ("商品推广状态已关闭（未搜索到对应商品），所有账号都无法挂车，"
               "已清除该商品：" + "，".join(parts))
        print(f"    [推广关闭] {pid_s}: {msg}")
        raise CartClosedError(msg)


def _attach_cart(page, account, ledger, cfg, product, meta):
    """发布页挂购物车（含健康分拦截、发票拦截、推广关闭清商品、自主声明前的全部校验）。"""
    seq = account["seq"]
    # ---------- 3. 挂购物车 ----------
    cart = meta["cart"]
    # 3.1 「添加标签」下拉默认是「位置」，需先切到「购物车」才会出现链接输入框
    #     2026-11-09：偶发「找不到『添加标签』下拉」（面板渲染慢、或外层
    #     容器多包一层文字导致文本长度超过旧阈值）。改为：取「最内层的
    #     添加标签文字节点」再向上找 semi-select 容器点开，整段轮询重试
    #     6 次；全部失败先截图留证再报错，不再一击即溃。
    OPEN_TAG_JS = """() => {
      const vis = e => { const r = e.getBoundingClientRect();
          return r.width > 0 && r.height > 0; };
      let label = null, best = 61;
      for (const e of document.querySelectorAll('div,span,label,p')) {
        const t = (e.textContent || '').trim();
        if (!t.includes('添加标签') || t.length >= best) continue;
        if (!vis(e)) continue;
        label = e; best = t.length;
      }
      if (!label) return 'no-label';
      label.scrollIntoView({block: 'center'});
      let n = label;
      for (let i = 0; i < 6 && n && n.tagName !== 'BODY';
           i++, n = n.parentElement) {
        const sel = n.querySelector('.semi-select');
        if (sel) {
          (sel.querySelector('.semi-select-selection') || sel).click();
          return 'clicked';
        }
      }
      label.click();          // 兜底：有的版本点文字本身也能展开下拉
      return 'label-clicked';
    }"""
    CART_OPT_JS = """() => {
      const opt = Array.from(document.querySelectorAll('.semi-select-option'))
        .find(e => e.innerText.trim() === '购物车');
      if (!opt) throw new Error('下拉里没有「购物车」选项');
      opt.click();
    }"""
    for i in range(6):
        if i:
            try:            # 关掉可能开着的下拉再重试（避免层层叠加）
                page.keyboard.press("Escape")
                page.wait_for_timeout(500)
            except Exception:
                pass
        st = page.evaluate(OPEN_TAG_JS)
        page.wait_for_timeout(1000)
        try:
            page.evaluate(CART_OPT_JS)
            break
        except Exception as e:
            print(f"    [挂车] 切「购物车」第 {i + 1}/6 次没成功"
                  f"（{st}: {str(e).splitlines()[0][:70]}），重试…")
    else:
        try:
            shot = os.path.join(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))), "debug_addtag_fail.png")
            page.screenshot(path=shot)
            body = page.inner_text("body")
            i = body.find("添加标签")
            print(f"    [debug] 截图: {shot}")
            print(f"    [debug] 添加标签区域: {body[max(0, i - 40):i + 160]!r}")
        except Exception:
            pass
        # 购物车选项可能因健康分不足被禁用：先查拦截提示再报普通错误
        _check_health_low(page, account)
        _check_platform_cart_quota(page, account)
        raise RuntimeError("找不到「添加标签」下拉（重试 6 次未果，"
                           "截图 debug_addtag_fail.png）")
    page.wait_for_timeout(1800)

    # 3.2 粘贴商品链接 -> 添加链接
    link_input = "input[placeholder*='商品链接']"
    page.wait_for_selector(link_input, timeout=S_TIMEOUT)
    page.fill(link_input, cart, timeout=S_TIMEOUT)
    page.wait_for_timeout(800)
    page.locator("span[class*='cart-mybtn']").first.click(timeout=S_TIMEOUT)
    page.wait_for_timeout(3000)

    # 3.2.1 拦截检测：添加链接后可能出现
    #   ① 健康分不足（账号级）：企微通知 + 抛 HealthLowError 停止该号发布
    #   ② 发票资质拦截：商品加不进购物车 → 移入回收站 + 选品表删行
    #   ③ 商品推广状态已关闭/未搜索到对应商品：所有号都挂不了车
    #      → 整件商品清除（素材文件夹移回收站 + 选品表删行 + 台账删记录）
    # 这些情况短标题弹窗都不会出现，必须在这里拦住，否则 3.3 白等 20s 超时。
    try:
        _handle_cart_blocked(page, account, ledger, cfg, product)
    except (InvoiceBlockedError, CartClosedError, HealthLowError):
        raise
    except Exception:
        pass    # 检测本身失败不应打断正常发布

    # 3.3 「编辑商品」弹窗：商品短标题为必填（最多10字），填完才能点「完成编辑」
    fixed_short = ((cfg.get("cart") or {}).get("short_title") or "").strip()
    short_title = fixed_short or title_gen_short(meta["title"])
    try:
        page.wait_for_selector("input[placeholder*='商品短标题']", timeout=S_TIMEOUT)
        page.fill("input[placeholder*='商品短标题']", short_title, timeout=S_TIMEOUT)
        page.wait_for_timeout(800)
        confirm = page.locator("button[class*='modal-btn'][class*='primary']").first
        confirm.wait_for(state="visible", timeout=S_TIMEOUT)
        confirm.click(timeout=S_TIMEOUT)
        page.wait_for_timeout(2500)
    except Exception:
        # 兜底：拦截弹窗晚于 3.2.1 那次检测才出现时，超时报错前再判一次，
        # 命中同样按对应拦截处理（清商品 / 移回收站 / 停发该号），不白等 20s。
        try:
            _handle_cart_blocked(page, account, ledger, cfg, product)
        except (InvoiceBlockedError, CartClosedError, HealthLowError):
            raise
        except Exception:
            pass
        hint = publish_fail_hint(page, cfg, seq, "cart")
        if hint and _platform_cart_quota_blocked(hint):
            _check_platform_cart_quota(page, account, body=hint)
        if hint:
            raise RuntimeError(
                f"挂购物车失败（未出现「编辑商品」短标题弹窗；"
                f"页面提示：{hint}）")
        raise

    body = page.inner_text("body")
    if "已添加商品" not in body and "已选商品" not in body:
        # 兜底检测：健康分不足时购物车标签被禁、商品挂不上去（debug 截图
        # 场景）。命中则企微通知 + 停止该号发布，不报普通挂车失败。
        try:
            _handle_cart_blocked(page, account, ledger, cfg, product, body)
        except (InvoiceBlockedError, CartClosedError, HealthLowError):
            raise
        except Exception:
            pass
        try:
            shot = os.path.join(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))), "debug_cart_fail.png")
            page.screenshot(path=shot)
            i = body.find("添加标签")
            print(f"    [debug] 截图: {shot}")
            print(f"    [debug] 添加标签区域: {body[i:i+160]!r}")
        except Exception:
            pass
        raise RuntimeError("购物车未挂载成功（页面无「已添加商品」卡片）")

    # 真正添加成功才计次；即使后续发布失败，平台侧的添加次数也已消耗。
    ledger.record_cart_add(seq, product["pid"])
    if account.get("health_low"):
        used_today, used_week = ledger.cart_usage(seq)
        print(f"    [健康分限额] 购物车已添加：今日 {used_today}/1 次，"
              f"本周 {used_week}/3 次")



def _publish_one(page, account, ledger, cfg, product, used_vids=None,
                 skip_cart=False, title_override=None,
                 log_step="step1_publish", save_last=True):
    seq = account["seq"]
    used_vids = used_vids if used_vids is not None else set()
    if not skip_cart:
        _check_health_quota(account, ledger)
    # ---------- 0. 特效视频：抖音要发就是这个文件，发布前先备好（轮换/模板） ----------
    fx = prepare_fx(cfg, product, ledger, account=account)
    print(f"    [特效视频] {os.path.basename(fx)}")
    meta = product_meta.get(cfg, product["pid"])
    desc, seeds, need, lib, engine = _prepare_copy(
        cfg, product, meta, title_override, seq=seq)

    # ---------- 1. 打开发布页 + 上传 ----------
    page.goto(PUBLISH_URL, wait_until="domcontentloaded", timeout=60000)
    # 上传框是 hidden 元素，只能等 attached，不能等 visible
    page.wait_for_selector("input[type=file][accept*='video']",
                           state="attached", timeout=45000)
    page.set_input_files("input[type=file][accept*='video']",
                         product["fx_video"], timeout=120000)
    page.wait_for_selector("input[placeholder*='作品标题']",
                           timeout=180000)
    # 等视频转码推进（否则后续挂车/发布会因视频未就绪被阻）
    page.wait_for_timeout(9000)

    # ---------- 2. 标题 + 简介 + 话题 ----------
    page.fill("input[placeholder*='作品标题']", desc, timeout=15000)
    editor = page.locator(".editor-kit-container").first

    def _caret_end():
        """光标移到编辑器末尾"""
        page.evaluate("""() => {
          const ed = document.querySelector('.editor-kit-container');
          ed.focus();
          const r = document.createRange();
          r.selectNodeContents(ed); r.collapse(false);
          const s = window.getSelection(); s.removeAllRanges(); s.addRange(r);
        }""")

    def _chip_ok(tag):
        return page.evaluate(
            """(t) => [...document.querySelectorAll('div[data-mention]')]
                 .some(e => e.textContent.includes(t))""", tag)

    # 2.1 只填标题和话题，不写简介正文（千川 55 字预算）
    #     先清空编辑器：中断过的上一次可能留下草稿（旧话题蓝条会占位，
    #     导致本次话题插不进去、蓝条校验失败）
    page.click(".editor-kit-container", timeout=15000)
    page.wait_for_timeout(400)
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

    # 2.2 话题：逐个种子词输入 -> 读联想列表播放量 -> 选最热的一项
    #     （必须真实键盘输入，页面才会弹联想；点击坐标点击联想行）
    #     夜间日期作品不带话题，直接跳过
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

    # 2.3 复查总字数（标题 + 话题 ≤ qc_budget，千川 55 上限留余量）
    #     联想里挑的「热词」可能比种子词长，靠这里兜底截标题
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

    # ---------- 3. 挂购物车（夜间健康分作品跳过） ----------
    if skip_cart:
        print("    [挂车] 夜间健康分作品：不添加购物车，直接进入发布")
    else:
        _attach_cart(page, account, ledger, cfg, product, meta)

    # ---------- 3.4 自主声明（默认「内容由AI生成」，可配置）----------
    # config.publish.declaration = "" 可跳过
    decl = ((cfg.get("publish") or {}).get("declaration")
            if isinstance(cfg.get("publish"), dict) else None)
    if decl is None:
        decl = "内容由AI生成"
    if decl:
        _add_declaration(page, decl)

    # ---------- 4. 发布（默认不真发）----------
    confirm_publish = bool((cfg.get("publish") or {}).get("confirm", False))
    if not confirm_publish:
        try:
            shot = os.path.join(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))), "rehearse_ready.png")
            page.screenshot(path=shot, full_page=False)
            print(f"    [截图] {shot}")
        except Exception:
            pass
        ledger.update(seq, status="待确认发布", current_step="step1就绪",
                      error="")
        ledger.log(seq, log_step, True,
                   f"[演练] {product['pid']} 上传+标题+话题+挂车+自主声明就绪，未点发布")
        print("    [演练模式] 内容已就绪但未点发布（config.publish.confirm=false）")
        return {"pid": product["pid"], "vid": "", "dry_run": True}

    btn = page.locator("button[class*='primary'][class*='fixed']").last
    btn.wait_for(state="visible", timeout=S_TIMEOUT)
    before_url = page.url
    gate = _hold_gate(page, account, ledger, cfg, product, "视频作品", log_step)
    if gate == "done":
        pass      # 主人已在浏览器里自行点发布成功，页面已离开发布页
    elif gate == "go":
        _click_publish_wait_verify(page, account, ledger, cfg, product,
                                   "视频作品", log_step, btn)
    else:
        check_publish_verify(page, account, "视频作品", note=f"商品 {product['pid']}")
        watcher = watch_publish_response(page)
        try:
            btn.click(timeout=S_TIMEOUT)
            # 发布成功：离开发布页（跳 content/upload 或 content/manage）
            for _ in range(30):
                page.wait_for_timeout(1000)
                check_publish_verify(page, account, "视频作品", note=f"商品 {product['pid']}")
                raise_if_publish_failed(watcher, account)
                if "/content/post/" not in page.url:
                    break
            else:
                check_publish_verify(page, account, "视频作品", note=f"商品 {product['pid']}")
                raise_if_publish_failed(watcher, account)
                hint = publish_fail_hint(page, cfg, seq, "video")
                extra = f"（页面提示：{hint}）" if hint else ""
                raise RuntimeError(
                    f"点击发布后未离开发布页，可能发布失败{extra}: {page.url}")
        finally:
            watcher.close()

    vid = _grab_latest_vid(page, desc, exclude=used_vids)
    if vid:
        used_vids.add(vid)
    old = json.loads((ledger.get(seq) or {}).get("published_video_ids") or "[]")
    ledger.update(seq,
                  published_video_ids=json.dumps(old + ([vid] if vid else [])),
                  status="已发布", current_step="step1完成", error="")
    # 存档：step2 千川标题要一字不差复用，step3 隐藏要按作品ID定位
    if save_last:
        _save_last(seq, product["pid"], desc, tags, vid)
    if lib:
        try:
            copy_lib.mark_used(cfg, lib["id"], seq, vid)
        except Exception as e:
            print(f"    [warn] 标记文案已用失败: {e}")
    ledger.log(seq, log_step, True,
               f"{product['pid']} 已发布 vid={vid} 标题={desc}|"
               f"话题={' '.join(tags)} 引擎={engine} "
               f"url {before_url} -> {page.url}")
    return {"pid": product["pid"], "vid": vid, "dry_run": False}


def publish_night(page, account, ledger, cfg, product, title=None):
    """【已停用】夜间补健康分旧「商品素材视频模板拼接」发布入口。

    补健康分已改为只用养号素材库的内容（知识卡 / 自拍实拍），
    保留函数只为避免旧代码 import 报错，任何调用都直接拒绝。
    """
    raise RuntimeError("补健康分已停用旧的视频模板发布方式（publish_night），请使用知识卡或实拍")


def _save_last(seq, pid, desc, tags, vid):
    """把本条作品的关键信息写进 last_publish.json（多账号用列表追加）
    desc=作品标题（千川标题复用它）"""
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "last_publish.json")
    try:
        data = json.load(open(p, encoding="utf-8"))
    except Exception:
        data = []
    data.append({"seq": seq, "pid": pid, "title": desc, "desc": desc,
                 "body": "", "tags": tags, "vid": vid,
                 "ts": __import__("time").strftime("%Y-%m-%d %H:%M:%S")})
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data[-50:], f, ensure_ascii=False, indent=1)


def _grab_latest_vid(page, desc, exclude=frozenset()):
    """发布后抓本次作品的 aweme_id。
    1) 发布成功后页面/弹窗里常有 /video/<id> 链接（最准，不用离开当前页）
    2) 内容管理页最新作品列表：取第一个不在 exclude 里的
       （列表可能因缓存没刷新，连发多条会拿到同一条 -> 用 exclude 排除）
    3) 兜底：抖音个人主页第一个卡片"""
    def _from_page(p, n=6):
        try:
            vids = p.evaluate("""() => {
              const out = [];
              for (const a of document.querySelectorAll(
                      'a[href*="video"],a[href*="note"],a[href*="item"]')) {
                const m = (a.href||'').match(/(?:video|note|item)[\\/](\\d{15,25})/);
                if (m) out.push(m[1]);
              }
              return Array.from(new Set(out)).slice(0, 10);
            }""")
            return vids or []
        except Exception:
            return []

    # 1) 当前页面（发布成功提示里通常带作品链接）
    vids = [v for v in _from_page(page) if v not in exclude]
    if vids:
        return vids[0]

    # 2) 内容管理页
    try:
        if "/content/manage" not in page.url:
            page.goto("https://creator.douyin.com/creator-micro/content/manage",
                      wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(6000)
        for _ in range(3):
            vids = [v for v in _from_page(page) if v not in exclude]
            if vids:
                return vids[0]
            page.wait_for_timeout(4000)   # 列表缓存没刷新，再等等重试
    except Exception:
        pass
    # 3) 个人主页
    try:
        page.goto("https://www.douyin.com/user/self",
                  wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(6000)
        vids = [v for v in _from_page(page) if v not in exclude]
        return vids[0] if vids else ""
    except Exception:
        return ""
