# -*- coding: utf-8 -*-
"""第 1 步: 选品（百应选品广场 -> 加选品车 -> 写 Excel）
=========================================================
前置: 选品广场已登录, 且筛选条件已设置(月销≥1w / 佣金≥30% / 流量助推=自动投千川)
本步产出:
  - 选品结果.xlsx        标题/商品链接/时间/流量助推/佣金率/三级类目
  - last_selected.json   本次新增的商品ID清单(交给第2步下载素材用)

用法:
  python process_cards.py                     # 不限数量, 一直翻到没有新商品
  python process_cards.py -n 50               # 本次最多新增 50 件
  python process_cards.py -n 50 -t 300        # 本次最多新增50件, 且选品表总数达到300就停
  python process_cards.py 50                  # 兼容旧写法(等于 -n 50)
"""
import sys, os, json, re, time, argparse
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
except Exception:
    pass
from datetime import datetime
import openpyxl
from openpyxl.styles import Font
from playwright.sync_api import sync_playwright

from paths import APP_DIR
HERE = APP_DIR
sys.path.insert(0, HERE)
import wcommon
import wordfilter   # 违规词宽松匹配(去空格/符号 + 繁转简), 与素材下载共用

# 选品表 & 违规词表 (与素材下载共用同一份, 全部可用环境变量覆盖)
OUTPUT_XLSX = os.environ.get("XP_XLSX") or os.path.join(HERE, "选品结果.xlsx")
BANNED_XLS = os.environ.get("XP_BANNED_XLS") or r"Z:\抖音\下载违规词.xls"
VIOLATION_XLS = os.environ.get("XP_VIOLATION_XLS") or r"E:\桌面\选品违规词.xls"


VIOLATION_JSON = os.environ.get("XP_VIOLATION_JSON") or os.path.join(APP_DIR, "选品违规词.json")


def load_violation_words():
    """违规词表: 优先读 选品违规词.json (GUI 里维护增删);
    没有再读 xls(选品专用词表优先, 缺失回退下载违规词表), 都不依赖 pandas"""
    if os.path.exists(VIOLATION_JSON):
        try:
            data = json.load(open(VIOLATION_JSON, encoding="utf-8"))
            words = [str(w).strip() for w in data if str(w).strip()]
            print(f"违规词表: 选品违规词.json ({len(words)} 个)")
            return list(dict.fromkeys(words))
        except Exception as e:
            print(f"读取 {VIOLATION_JSON} 失败: {e}, 回退 xls 词表")
    try:
        import xlrd
    except ImportError:
        print("缺少 xlrd, 无法读违规词表")
        return []
    path = next((p for p in (VIOLATION_XLS, BANNED_XLS) if os.path.exists(p)), "")
    if not path:
        print(f"违规词表不存在: {VIOLATION_XLS} / {BANNED_XLS} (不做过滤)")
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
    print(f"违规词表: {path}")
    return words


def check_violation(title, words):
    """返回命中的违规词列表 (空=通过)。
    words 需是 wordfilter.prepare_words() 的结果: 标题与词表都归一化后匹配,
    所以标题里写成 "测 评" "测-评" "測評" 也会命中词表里的 "测评"。"""
    return wordfilter.hit_banned(title, words)


HEADERS = ['标题', '商品链接', '时间', '流量助推类型', '佣金率', '一级类目', '二级类目', '三级类目']

def ensure_excel():
    if not os.path.exists(OUTPUT_XLSX):
        wb = openpyxl.Workbook(); ws = wb.active; ws.title = 'Sheet1'
        ws.append(HEADERS)
        for c in range(1, len(HEADERS)+1):
            ws.cell(row=1, column=c).font = Font(bold=True)
        _save_workbook(wb)
    else:
        wb = openpyxl.load_workbook(OUTPUT_XLSX); ws = wb.active
        if ws.cell(row=1, column=6).value is None:
            for i, h in enumerate(HEADERS[5:], start=6):
                ws.cell(row=1, column=i, value=h).font = Font(bold=True)
            _save_workbook(wb)

def pid_of(link):
    """从商品链接里取商品ID(唯一标识, 链接参数会变但ID不变)"""
    m = re.search(r"[?&]id=(\d+)", str(link or ""))
    return m.group(1) if m else (str(link).strip() if link else None)

def load_selected():
    """读已选商品: 返回 (pids, urls, dates)
    pids: 商品ID集合(主判据) / urls: 链接集合(兜底) / dates: pid -> 选品时间"""
    if not os.path.exists(OUTPUT_XLSX):
        return set(), set(), {}
    wb = openpyxl.load_workbook(OUTPUT_XLSX); ws = wb.active
    pids, urls, dates = set(), set(), {}
    for row in ws.iter_rows(min_row=2):
        link = row[1].value
        if not link:
            continue
        urls.add(link)
        p = pid_of(link)
        if p:
            pids.add(p)
            if p not in dates:
                ts = row[2].value
                dates[p] = str(ts)[:10] if ts else ""
    return pids, urls, dates

def dedup_excel():
    """清理表内重复商品(按商品ID保留最早一条), 返回删除行数"""
    if not os.path.exists(OUTPUT_XLSX):
        return 0
    wb = openpyxl.load_workbook(OUTPUT_XLSX); ws = wb.active
    seen, dup_rows = set(), []
    for i, row in enumerate(ws.iter_rows(min_row=2), start=2):
        p = pid_of(row[1].value)
        if not p:
            continue
        if p in seen:
            dup_rows.append(i)
        else:
            seen.add(p)
    for i in reversed(dup_rows):
        ws.delete_rows(i)
    if dup_rows:
        _save_workbook(wb)
    return len(dup_rows)

def _compact_blank_rows(ws):
    """删除全部空行(含中间的: 手动删过内容会留下带格式的空行, 打开表格
    先看到一大片空白像没写入; 行全空才删, 不影响任何有内容的行)"""
    blank = [i for i, row in enumerate(ws.iter_rows(values_only=True), start=1)
             if not any(v is not None and str(v).strip() != "" for v in row)]
    for i in reversed(blank):
        ws.delete_rows(i)

def _save_workbook(wb):
    """安全保存: 先写临时文件再原子替换(防止写到一半崩溃导致表格损坏);
    文件被 Excel/WPS 占用时自动重试(最多4次, 每次隔2秒)。"""
    tmp = OUTPUT_XLSX + ".saving.tmp"
    last = None
    for attempt in range(4):
        try:
            wb.save(tmp)
            os.replace(tmp, OUTPUT_XLSX)   # 同卷原子替换, 不会出现半截文件
            return
        except PermissionError as e:
            last = e
            if attempt < 3:
                time.sleep(2)
    raise last


def append_row(title, link, boost, commission, c1, c2, c3):
    wb = openpyxl.load_workbook(OUTPUT_XLSX); ws = wb.active
    ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    _compact_blank_rows(ws)
    ws.append([title, link, ts, boost, commission, c1, c2, c3])
    _save_workbook(wb)

EXTRACT_CARDS = r"""
() => {
  // 2026-11-25 选品广场改版：卡片不再有 data-react-components 属性，
  // 且 index_module__card 样式类被大量非商品模块复用（fiber 里无 item）。
  // 改用「加选品车」按钮锚定：每个商品卡都有选品车按钮，fiber 上溯
  // ~9 跳拿到完整 item（字段路径与老版一致）。
  // idx 保留在全部匹配按钮列表里的位置，与 locator nth 对齐
  // （非商品按钮 fiber 里无 item 会被过滤，但不影响对齐）。
  const btns = Array.from(document.querySelectorAll('button'))
    .filter(b => /选品车/.test(b.innerText || ''));
  return btns.map((b, idx) => {
    const fkey = Object.keys(b).find(k => k.startsWith('__reactFiber$'));
    let item = null, f = fkey ? b[fkey] : null;
    for (let hop = 0; hop < 16 && f; hop++) {
      const p = f.memoizedProps;
      if (p && p.item && p.item.product_id) { item = p.item; break; }
      f = f.return;
    }
    if (!item) return null;
    const pi = item.base_model?.product_info || {};
    let cos_ratio = item.base_model?.promotion_info?.cos_info?.cos?.cos_ratio?.origin;
    if (cos_ratio === undefined || cos_ratio === null) {
      // 改版后部分卡片 cos.cos_ratio 为空，佣金率藏在埋点字段（如 R:30,-）
      const m = String(item.data_report?._f_CosRatio || '').match(/R:(\d+(?:\.\d+)?)/);
      if (m) cos_ratio = parseFloat(m[1]);
    }
    const cat = pi.category || {};
    return {
      idx,
      pid: String(item.product_id || ''),
      title: pi.name || '',
      url: pi.detail_url || '',
      month_sale: pi.month_sale?.origin || 0,
      cos_ratio: (cos_ratio === undefined || cos_ratio === null) ? null : cos_ratio,
      cat1: cat.first_category?.category_name || '',
      cat2: cat.second_category?.category_name || '',
      cat3: cat.third_category?.category_name || '',
      // 已加购优先用数据字段（按钮文字/类名改版后不稳）
      added: !!(item.extend_info && item.extend_info.is_in_cart)
             || /已加选品车/.test(b.innerText || ''),
      btn: null
    };
  }).filter(Boolean);
}
"""

# 读取页面上已生效的筛选条件(用于自检)
READ_FILTERS = r"""
() => {
  const out = [];
  for (const e of Array.from(document.querySelectorAll('*'))) {
    const t = (e.textContent||'').trim();
    if (t.length < 40 && (t.startsWith('月销:') || t.startsWith('佣金') || t.startsWith('流量助推'))) {
      if (out.indexOf(t) < 0) out.push(t);
    }
  }
  return out;
}
"""

def get_fresh_btn(page, pid):
    """点击前重新提取目标按钮坐标（避免布局偏移导致坐标过期）
    2026-11-25 改版后坐标点击已弃用（一律 locator 点击），此函数保留兼容"""
    cards = page.evaluate(EXTRACT_CARDS)
    c = next((x for x in cards if x["pid"] == pid), None)
    if not c or c["added"]:
        return None
    return c

def close_extra_tabs(page, base_count):
    """点击后若误开了商品决策页标签，关掉并返回关闭数"""
    n = 0
    for pg in page.context.pages:
        if "merch-promoting" in pg.url:
            try:
                pg.close()
                n += 1
            except Exception:
                pass
    return n

def real_click(page, x, y):
    page.mouse.move(x, y); time.sleep(0.12)
    page.mouse.down(); time.sleep(0.06); page.mouse.up()

def locator_click_card(page, idx):
    """用 Playwright locator 点击第 idx 个加选品车按钮（自动等待稳定、自动重试）
    2026-11-25 改版：直接按「选品车」文字定位按钮（与 EXTRACT_CARDS 的
    按钮锚定顺序一致）"""
    btn = page.locator("button", has_text="选品车").nth(idx)
    try:
        btn.click(timeout=8000)
    except Exception:
        page.evaluate(r"""
        (idx) => {
          const btns = Array.from(document.querySelectorAll('button'))
            .filter(b => /选品车/.test(b.innerText||''));
          const btn = btns[idx];
          if (btn) { btn.scrollIntoView({block: 'center'}); }
        }""", idx)
        time.sleep(1.2)
        btn.click(timeout=8000)

def wait_added(page, pid, timeout=8.0):
    """2026-11-25 选品广场改版后确认加购成功只能靠页面 toast：
    实测按钮文字永远显示「加选品车」不变，fiber 也没有 is_in_cart
    字段，唯一可靠信号是 toast「加选品车成功」。
    toast 提示「已在选品车」也按成功算（该商品在车里，后续
    append_row 会补记录到选品表）。"""
    deadline = time.time() + timeout
    while True:
        try:
            if page.evaluate(TOAST_ADDED_JS):
                return True
        except Exception:
            pass
        if time.time() >= deadline:
            return False
        time.sleep(0.4)

def try_skip_promo(page):
    """若出现「推广提示」弹窗：勾选7天内不再提醒 → 点「暂不推广」。返回是否处理了弹窗"""
    r = page.evaluate(r"""
    () => {
      const norm = s => (s||'').replace(/\s+/g,'');
      const wrap = Array.from(document.querySelectorAll('[class*="modal"],[class*="dialog"]')).find(e => {
        const r = e.getBoundingClientRect();
        return r.width > 200 && (e.innerText||'').includes('暂不推广');
      });
      if (!wrap) return 'NO_MODAL';
      const t7 = Array.from(wrap.querySelectorAll('*')).find(e =>
        norm(e.textContent).includes('7天内不再提醒') && e.children.length === 0);
      if (t7) t7.click();
      const btn = Array.from(wrap.querySelectorAll('button')).find(b => norm(b.textContent) === '暂不推广');
      if (btn) { btn.click(); return 'SKIPPED'; }
      return 'NO_BTN';
    }
    """)
    if r == "SKIPPED":
        time.sleep(1)
        return True
    return False

SCROLL_JS = r"""
(dy) => {
  const els = Array.from(document.querySelectorAll('div')).filter(e => {
    const s = getComputedStyle(e);
    return (s.overflowY === 'auto' || s.overflowY === 'scroll') &&
           e.scrollHeight > e.clientHeight + 50 && e.clientHeight > 300;
  });
  if (!els.length) return -1;
  const el = els[0];
  if (dy === 0) { el.scrollTop = 0; return 0; }
  el.scrollTop += dy;
  return el.scrollTop;
}
"""

def scroll(page, dy):
    return page.evaluate(SCROLL_JS, dy)

SCROLL_INFO_JS = r"""
() => {
  const els = Array.from(document.querySelectorAll('div')).filter(e => {
    const s = getComputedStyle(e);
    return (s.overflowY === 'auto' || s.overflowY === 'scroll') &&
           e.scrollHeight > e.clientHeight + 50 && e.clientHeight > 300;
  });
  if (!els.length) return {top: 0, h: 0, ch: 0, bottom: true};
  const el = els[0];
  return {top: Math.round(el.scrollTop), h: el.scrollHeight, ch: el.clientHeight,
          bottom: el.scrollTop + el.clientHeight >= el.scrollHeight - 30};
}
"""

def scroll_info(page):
    try:
        return page.evaluate(SCROLL_INFO_JS)
    except Exception:
        return {"top": 0, "h": 0, "ch": 0, "bottom": False}

def card_count(page):
    return page.evaluate(
        "() => Array.from(document.querySelectorAll('button'))"
        ".filter(b => /选品车/.test(b.innerText||'')).length")

CLICK_DIALOG_SKIP = r"""
() => {
  const norm = s => (s||'').replace(/\s+/g,'');
  const els = Array.from(document.querySelectorAll('button, .aurora-btn'));
  const t = els.find(e => norm(e.textContent) === '暂不推广' && e.getBoundingClientRect().width > 0);
  if (!t) return 'NO';
  t.click();
  return 'CLICKED';
}
"""

TOAST_ADDED_JS = r"""
() => {
  // 改版后加购成功/已存在的唯一页面信号是 toast 消息
  const els = document.querySelectorAll(
    '[class*="toast"],[class*="Toast"],[class*="message"],[class*="Message"],'
    + '[class*="notice"],[class*="Notice"]');
  for (const e of els) {
    const t = e.innerText || '';
    if (/加选品车成功|添加成功/.test(t)) return 'added';
    if (/已在选品车|已在车中|已经选过/.test(t)) return 'exists';
  }
  return '';
}
"""

def captcha_present(page):
    """检测是否出现【可见的】风控验证码。
    2026-11-25 修正：页面常驻一个 0x0 尺寸的 rc-verifycenter 无感验证
    SDK iframe（不是真验证码），旧版按 src 一律命中导致误判停机。
    现在要求验证码 iframe 有可见尺寸，或出现可见的小弹窗含风控词。"""
    try:
        return page.evaluate(r"""
() => {
  for (const f of document.querySelectorAll(
      'iframe[src*="verifycenter"],iframe[src*="captcha"]')) {
    const r = f.getBoundingClientRect();
    if (r.width > 200 && r.height > 150) return true;
  }
  for (const e of document.querySelectorAll('div,section')) {
    const r = e.getBoundingClientRect();
    if (r.width < 100 || r.height < 40 || r.width > innerWidth * 0.9) continue;
    const t = (e.innerText || '').trim();
    if (t.length < 200 && /安全验证|拖动滑块|完成拼图|向右拖动/.test(t)) return true;
  }
  return false;
}""")
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser(description="第1步: 选品(加选品车 -> 写Excel)")
    ap.add_argument("-n", "--limit", type=int, default=0, help="本次最多新增 N 件到选品表(0=不限)")
    ap.add_argument("-t", "--max-total", type=int, default=0, help="选品表总数达到 N 件就停(0=不限)")
    ap.add_argument("--ignore-filters", action="store_true",
                    help="不自动设置也不检查筛选条件 (用页面上手动设置的筛选)")
    ap.add_argument("--min-sale", type=int, default=10000,
                    help="月销门槛 (10000=月销≥1w, 1000=≥1000)")
    ap.add_argument("--min-commission", type=int, default=30,
                    help="佣金率门槛百分比 (30=佣金≥30%%)")
    ap.add_argument("--dedup", action="store_true", help="只清理选品表里重复的商品(按商品ID保留最早一条)")
    ap.add_argument("legacy_limit", nargs="?", type=int, default=None, help="兼容旧写法: 位置参数=数量")
    args = ap.parse_args()

    LIMIT = args.limit or args.legacy_limit or 0
    MAX_TOTAL = args.max_total or 0

    words = wordfilter.prepare_words(load_violation_words())
    print(f"违规词匹配方式: {'严格(原样子串)' if wordfilter.STRICT else '宽松(去空格/符号+繁转简)'}, "
          f"有效词 {len(words)} 个")
    ensure_excel()

    if args.dedup:
        n = dedup_excel()
        *_, dates = load_selected()
        print(f"已清理重复行 {n} 条, 现共 {len(dates)} 个不重复商品")
        return 0

    seen_pids, seen_urls, seen_dates = load_selected()
    log = wcommon.log
    log(f"违规词 {len(words)} 个 | 选品表已有 {len(seen_pids)} 个商品(按商品ID去重) "
        f"| 本次上限={LIMIT or '不限'} | 总数上限={MAX_TOTAL or '不限'}")

    if MAX_TOTAL and len(seen_pids) >= MAX_TOTAL:
        log(f"选品表已有 {len(seen_pids)} 个, 已达总数上限 {MAX_TOTAL}, 无需再选")
        wcommon.save_last_selected([], {"limit": LIMIT, "max_total": MAX_TOTAL,
                                        "excel_total": len(seen_pids), "new": 0})
        return 0

    if not wcommon.ensure_chrome(wcommon.SELECT_URL):
        return 2

    selected_ids = []
    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp(wcommon.CDP)
        ctx = b.contexts[0]
        page = wcommon.find_page(ctx, "merch-picking", wcommon.SELECT_URL,
                                 wait_selector=wcommon.CARD_SEL, timeout=40)
        if page is None:
            log("x 没能打开选品广场页面")
            return 2
        if "login" in (page.url or "") or "douyinec.com" in (page.url or "") or not (page.url or "").startswith("https://buyin.jinritemai.com"):
            log("x 百应未登录（自动登录未成功）：请先在界面「一键自动登录百应」或扫码登录后重跑")
            return 4

        # ---- 筛选条件: 程序自动设置 (月销/佣金/流量助推), 不依赖手工 ----
        if args.ignore_filters:
            log("跳过筛选设置/检查 (--ignore-filters): 按页面当前筛选直接选品")
        else:
            import filters
            ok, chips = filters.ensure_filters(
                page, min_sale=args.min_sale,
                min_commission=args.min_commission, log=log)
            log(f"页面筛选条件: {chips if chips else '未检测到'}")
            if not ok:
                log("x 筛选条件自动设置后仍未检测到(需 月销/佣金/流量助推 至少两项生效)。")
                log("  请打开选品广场页面手动检查, 或在界面里调整月销/佣金门槛后重跑。")
                log("  (确认页面筛选已生效时, 可勾选『不自动设置/检查筛选条件』跳过)")
                wcommon.save_last_selected([], {"limit": LIMIT, "max_total": MAX_TOTAL,
                                                "excel_total": len(seen_pids), "new": 0,
                                                "error": "filters_not_detected"})
                return 3

        scroll(page, 0)  # 回到顶部
        time.sleep(1.5)

        done_pids = set()
        new_added = sync_back = skip_word = skip_dup = skip_promo = fail = skip_cart = 0
        unconfirmed = 0   # 连续加购未确认计数(连续3次 -> 判定页面异常, 停止防误加)
        idle_rounds = 0
        rounds = 0
        stop_reason = ""

        while True:
            rounds += 1
            if rounds > 400:
                stop_reason = "max_rounds"
                print("已达最大轮次(400)，停止")
                break
            cards = page.evaluate(EXTRACT_CARDS)
            processed_this_round = 0

            for c in cards:
                pid = c["pid"]
                if pid in done_pids:
                    continue
                title, url = c["title"], c["url"]

                if c["added"]:
                    done_pids.add(pid)
                    processed_this_round += 1
                    if pid in seen_pids or (url and url in seen_urls):
                        skip_cart += 1   # 以前选过且已在选品车, 静默跳过
                        continue
                    # 已在选品车里但Excel没记录 -> 补写一条(按商品ID判断, 防重复行)
                    if url:
                        cos = c["cos_ratio"]
                        append_row(title, url, "自动投千川",
                                   round(cos/100, 4) if cos is not None else None,
                                   c["cat1"], c["cat2"], c["cat3"])
                        seen_pids.add(pid); seen_urls.add(url); sync_back += 1
                        print(f"[补记录] {title[:30]}")
                    continue

                # 不再要求卡片在视口内：locator 点击会自动滚动到元素
                done_pids.add(pid)
                processed_this_round += 1
                hits = check_violation(title, words)
                if hits:
                    skip_word += 1
                    print(f"[违规] {title[:28]} ← {hits}")
                    continue
                # 以前选过 -> 跳过(按商品ID比对, 链接参数变了也能认出来)
                if pid in seen_pids or (url and url in seen_urls):
                    skip_dup += 1
                    d = seen_dates.get(pid, "")
                    print(f"[已选过{('·' + d) if d else ''}] {title[:26]}")
                    continue

                try:
                    try_skip_promo(page)   # 点前先清掉残留弹窗，避免遮罩挡点击
                    # 每次点击前重取索引: 页面可能已重排/懒加载, 旧 idx 会点错卡片
                    fresh = {x["pid"]: x for x in page.evaluate(EXTRACT_CARDS)}
                    tgt = fresh.get(pid)
                    if not tgt:
                        print(f"[卡片消失] {title[:26]}")
                        continue
                    locator_click_card(page, tgt["idx"])
                    time.sleep(1.2)
                    if try_skip_promo(page):
                        skip_promo += 1
                        print(f"[跳过-推广提示] {title[:28]}")
                        time.sleep(1)
                        continue
                    close_extra_tabs(page, None)
                    ok = wait_added(page, pid, timeout=6)
                    if not ok:
                        # 补一次点击重试
                        try_skip_promo(page)
                        fresh = {x["pid"]: x for x in page.evaluate(EXTRACT_CARDS)}
                        tgt = fresh.get(pid)
                        if tgt and not tgt["added"]:
                            locator_click_card(page, tgt["idx"])
                            ok = wait_added(page, pid, timeout=6)
                        else:
                            ok = bool(tgt and tgt["added"])
                    if ok:
                        cos = c["cos_ratio"]
                        append_row(title, url, "自动投千川",
                                   round(cos/100, 4) if cos is not None else None,
                                   c["cat1"], c["cat2"], c["cat3"])
                        seen_pids.add(pid); seen_urls.add(url); new_added += 1
                        unconfirmed = 0
                        selected_ids.append(pid)
                        print(f"[✓] {title[:28]} 佣金{cos}% {c['cat3']}")
                        time.sleep(1 + (hash(pid) % 10) / 10)
                    else:
                        fail += 1
                        unconfirmed += 1
                        print(f"[✗未确认] {title[:28]} (可能已加购但页面未刷新, 下轮重跑会补记录)")
                        if unconfirmed >= 3:
                            stop_reason = "confirm_lag"
                            print("\n⚠️ 连续 3 次加购无法确认(页面响应异常), 已停止, 避免误加大量商品。")
                            print("   稍后重跑即可: 本次已加购的商品下轮会被识别并自动补记录到选品表。")
                            break
                        if captcha_present(page):
                            stop_reason = "captcha"
                            print("\n⚠️ 检测到风控验证码！已停止。请在浏览器手动完成验证后重新运行。")
                            break
                except Exception as e:
                    fail += 1
                    print(f"[✗异常] {title[:28]} {type(e).__name__} {str(e)[:60]}")

                if LIMIT and new_added >= LIMIT:
                    stop_reason = "limit"
                    print(f"已加满 {LIMIT} 件，停止")
                    break
                if MAX_TOTAL and len(seen_pids) >= MAX_TOTAL:
                    stop_reason = "max_total"
                    print(f"选品表已达 {len(seen_pids)} 个商品(上限 {MAX_TOTAL})，停止")
                    break

            if stop_reason:
                break

            # 滚动加载下一屏：有活干就走小步，没活干就大步跳到下方找新商品
            before_cnt = len(cards)
            step = 700 if processed_this_round else 2600
            scroll(page, step)
            time.sleep(2 if processed_this_round else 1.5)
            after_cnt = card_count(page)
            info = scroll_info(page)

            # 只有「本轮没处理任何卡片」+「卡片不再增加」+「已经滚到底」才算真的翻完了
            if processed_this_round == 0 and after_cnt <= before_cnt and info.get("bottom"):
                idle_rounds += 1
                if idle_rounds >= 3:
                    stop_reason = "exhausted"
                    print("已滚到底且连续3轮无新内容，任务结束")
                    break
                time.sleep(2)
            else:
                idle_rounds = 0

    # ---- 交接给第2步 ----
    path = wcommon.save_last_selected(selected_ids, {
        "limit": LIMIT, "max_total": MAX_TOTAL,
        "new": new_added, "excel_total": len(seen_pids), "stop": stop_reason or "done",
    })
    log(f"汇总: 新加{new_added} 补记录{sync_back} 已在车中{skip_cart} 已选过{skip_dup} 违规{skip_word} 推广提示{skip_promo} 失败{fail}")
    log(f"选品表共 {len(seen_pids)} 个商品 | 本次新增ID清单 -> {os.path.basename(path)} ({len(selected_ids)} 个)")
    return 0


if __name__ == '__main__':
    sys.exit(main())
