# -*- coding: utf-8 -*-
"""自动设置选品广场筛选条件: 月销≥X / 佣金≥Y% / 流量助推=自动投千川
==============================================================
从 set_filters.py / final_filters.py 调试脚本沉淀而来。
process_cards 选品前调用 ensure_filters(), 不再依赖手工在页面上设置。

用法:
    ok, chips = filters.ensure_filters(page, min_sale=10000, min_commission=30, log=log)
    ok=False 表示设置后页面上仍检测不到筛选条件(需至少两项)
"""
import time

# ---- 页面操作脚本 (类名/结构以 GroupBoxWrapper / quickFilterV2CombineSelect 为锚点) ----
OPEN_LABEL = r"""
(label) => {
  const norm = s => (s||'').replace(/\s+/g,'');
  const boxes = Array.from(document.querySelectorAll('[class*="GroupBoxWrapper"]'));
  const t = boxes.find(e => norm(e.innerText).indexOf(norm(label)) === 0);
  if (!t) return 'NOT_FOUND';
  const btn = t.querySelector('[class*="quickFilterV2CombineSelect"]') || t;
  btn.click();
  return 'CLICKED';
}
"""

CLICK_BTN_NORM = r"""
(text) => {
  const norm = s => (s||'').replace(/\s+/g,'');
  const els = Array.from(document.querySelectorAll('button, [role="button"], .aurora-btn'));
  const t = els.find(e => norm(e.textContent) === norm(text) && e.getBoundingClientRect().width > 0);
  if (!t) return 'NO_MATCH';
  t.click();
  return 'CLICKED';
}
"""

# 点击文本等于目标(忽略空白差异)的元素
CLICK_TEXT_NORM = r"""
(text) => {
  const norm = s => (s||'').replace(/\s+/g,'');
  const els = Array.from(document.querySelectorAll('*'));
  const cands = els.filter(e => {
    const t = norm(e.textContent);
    if (t !== norm(text)) return false;
    if (e.children.length > 3) return false;
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  });
  if (!cands.length) return 'NO_MATCH';
  const el = cands[cands.length-1];
  el.click();
  return 'CLICKED';
}
"""

# 给弹层里的「最低」输入框赋值 (React 受控组件, 要用原生 setter)
SET_MIN_INPUT = r"""
(value) => {
  const els = Array.from(document.querySelectorAll('input'));
  const t = els.find(e => (e.placeholder||'').includes('最低') && e.getBoundingClientRect().width>0);
  if (!t) return 'NO_INPUT';
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set;
  setter.call(t, String(value));
  t.dispatchEvent(new Event('input', {bubbles:true}));
  t.dispatchEvent(new Event('change', {bubbles:true}));
  return 'SET';
}
"""

# 读取流量助推弹层里的勾选状态
BOOST_CHECKS = r"""
(boost) => {
  const out = [];
  for (const e of Array.from(document.querySelectorAll('*'))) {
    const t = (e.textContent||'').trim();
    if (t !== boost && t !== '商家投千川') continue;
    if (e.children.length > 0 && e.children.length < 3) {
      const r = e.getBoundingClientRect();
      if (r.width === 0) continue;
      const parent = e.closest('[class*="checkbox"],[class*="item"],label,div');
      out.push({text: t, checked: /checked|active|selected/i.test(String(parent ? parent.className : ''))});
    }
  }
  return out;
}
"""

# 读取页面上已生效的筛选 chips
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


def _SALE_LADDER():
    """百应月销只有预设档位，没有输入框（2026-11-23 按页面实际档位核对，
    没有 ≥2w 这一档）。返回 [(文本, 门槛数值), ...] 从小到大。"""
    return [("≥500", 500), ("≥1000", 1000), ("≥5000", 5000),
            ("≥1w", 10000), ("≥5w", 50000),
            ("≥10w", 100000), ("≥50w", 500000)]


def _sale_preset(min_sale):
    """直接用页面真实档位文本：0 -> '500以下'，10000 -> '≥1w'，
    20000(页面没有这档) -> '≥5w'（向上取档，保证结果 ≥ 填的门槛）"""
    if min_sale is None or min_sale <= 0:
        return "500以下"
    for text, th in _SALE_LADDER():
        if min_sale <= th:
            return text
    return "≥50w"


# 在弹层区域内点文本目标 (排除商品卡上的同名标签)。
# 先把候选滚进可视区再量坐标再点——月销档位列表是可滚动的，
# ≥2w 以下的选项经常在可视区外，不滚就永远「不可点」。
CLICK_TEXT_IN_POPUP = r"""
(args) => {
  const norm = s => (s||'').replace(/\s+/g,'');
  const els = Array.from(document.querySelectorAll('*'));
  const cands = els.filter(e => {
    const t = norm(e.textContent);
    if (t !== norm(args.text)) return false;
    if (e.children.length > 3) return false;
    if (String(e.className).indexOf('label-configuration') >= 0) return false;
    return true;
  });
  if (!cands.length) return 'NO_MATCH';
  const el = cands[cands.length-1];
  try { el.scrollIntoView({block:'center'}); } catch(_) {}
  const r = el.getBoundingClientRect();
  if (r.width === 0 || r.height === 0) return 'NO_VISIBLE';
  if (args.ymax && r.y > args.ymax) return 'OFFSCREEN';
  el.click();
  return 'CLICKED';
}
"""


def _open_group(page, label, tries=6, log=print):
    """打开某个筛选分组弹层; 页面刚加载时筛选栏可能未渲染, 多等几次"""
    for i in range(tries):
        try:
            r = page.evaluate(OPEN_LABEL, label)
        except Exception:
            r = "NOT_FOUND"
        if r != "NOT_FOUND":
            return True
        time.sleep(1.5)
    log(f"  筛选[{label}] 没找到入口(页面结构可能变了), 跳过该项")
    return False


def _confirm(page, log, tag):
    """点弹层内的确定; 找不到就按 Esc 收起弹层"""
    r = page.evaluate(CLICK_BTN_NORM, "确 定")
    if r == "NO_MATCH":
        r = page.evaluate(CLICK_BTN_NORM, "确定")
    if r == "NO_MATCH":
        page.keyboard.press("Escape")
        log(f"  筛选[{tag}] 无确定按钮, 已收起弹层")
    else:
        log(f"  筛选[{tag}] 已确认")
    time.sleep(1.5)


# 清空页面顶部的关键词搜索框 (React 受控组件, 用原生 setter 触发 input 事件)
CLEAR_KEYWORD_INPUT = r"""
() => {
  const cleared = [];
  for (const inp of document.querySelectorAll('input')) {
    if (!inp.value) continue;
    const r = inp.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    if (inp.type === 'number') continue;          // 佣金/月销数值框不动
    if (r.y > 160 || r.width < 150) continue;     // 只清顶部宽搜索框
    const setter = Object.getOwnPropertyDescriptor(
      window.HTMLInputElement.prototype, 'value').set;
    setter.call(inp, '');
    inp.dispatchEvent(new Event('input', {bubbles: true}));
    inp.dispatchEvent(new Event('change', {bubbles: true}));
    cleared.push(true);
  }
  return cleared.length ? 'CLEARED' : 'EMPTY';
}
"""

# 移除「已筛选」行里残留的「搜索: xxx」关键词筛选 chip (点它后面的 ×)
REMOVE_KEYWORD_CHIP = r"""
() => {
  const norm = s => (s||'').replace(/\s+/g,'');
  const els = Array.from(document.querySelectorAll('*'));
  const chips = els.filter(e => {
    const t = norm(e.textContent);
    if (!t.startsWith('搜索:') || t.length > 30) return false;
    if (e.children.length > 6) return false;
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  });
  if (!chips.length) return 'NO_CHIP';
  const chip = chips[chips.length - 1];
  // 在 chip 自身及两层祖先里找关闭按钮(×图标)
  const scopes = [chip, chip.parentElement,
                  chip.parentElement && chip.parentElement.parentElement].filter(Boolean);
  for (const s of scopes) {
    if (!s) continue;
    const nodes = Array.from(s.querySelectorAll('*')).reverse();
    const icon = nodes.find(e => {
      const t = norm(e.textContent);
      if (e.children.length <= 1 && (t === 'x' || t === '×' || t === '✕' || t === 'X')) return true;
      const c = String(e.className);
      if (/close|del|clear|empty|icon/i.test(c) && e.getBoundingClientRect().width > 0
          && e.getBoundingClientRect().width < 40) return true;
      return false;
    });
    if (icon) { icon.click(); return 'REMOVED'; }
  }
  return 'NO_ICON';
}
"""

def ensure_filters(page, min_sale=10000, min_commission=30,
                   boost="自动投千川", log=print):
    """自动设置三个筛选条件, 返回 (ok, chips)。
    min_sale: 月销门槛(数字, 10000=≥1w); min_commission: 佣金百分比(30=≥30%)
    刷新页面移除残留关键词筛选, 再逐个打开弹层设置三条件; 页面会自动刷新, 不点「搜索」
    (仅在条件未自动生效时兜底清空关键词后点一次)。最后校验 chips。"""
    # ---- 0) 刷新页面, 摆脱残留的弹层开合状态 ----
    try:
        page.reload(wait_until="domcontentloaded", timeout=30000)
        time.sleep(4)
    except Exception as e:
        log(f"  页面刷新失败(继续用当前状态): {e}")

    # ---- 0.5) 移除已生效的「搜索: xxx」关键词筛选(可能由 URL/历史状态恢复) ----
    # 不移除的话商品列表会被关键词限死, 后面选品全在这个错误范围里
    for _ in range(4):
        try:
            r = page.evaluate(REMOVE_KEYWORD_CHIP)
        except Exception:
            r = "NO_CHIP"
        if r == "NO_CHIP":
            break
        log(f"  已移除残留关键词筛选: {r}")
        time.sleep(2.5)
    try:
        rc = page.evaluate(CLEAR_KEYWORD_INPUT)
        if rc == "CLEARED":
            log("  已清空搜索框内未应用的文字")
            time.sleep(0.5)
    except Exception:
        pass

    def _set_group(label, inner, tag):
        """打开分组 -> inner() 里点选项 -> 确定或收起; 弹层开合有翻转状态, 失败再试一轮"""
        for attempt in (1, 2):
            try:
                page.keyboard.press("Escape")
                time.sleep(0.6)
                if not _open_group(page, label, log=log):
                    return False
                if inner():
                    _confirm(page, log, tag)
                    return True
            except Exception as e:
                log(f"  筛选[{tag}] 第{attempt}次尝试异常: {e}")
            time.sleep(1)
        return False

    # ---- 1) 月销 ----
    preset = _sale_preset(min_sale)

    def _do_sale():
        # 页面只有预设档位（≥500/≥1000/≥5000/≥1w/≥2w/≥5w/≥10w/≥50w），
        # 没有数值输入框；档位可能需要滚动才能看到，先滚再点，多试几轮
        r2 = "NO_MATCH"
        for _ in range(4):
            r2 = page.evaluate(CLICK_TEXT_IN_POPUP, {"text": preset, "ymax": 760})
            if r2 == "CLICKED":
                break
            time.sleep(1.2)
        if r2 != "CLICKED":
            log(f"  筛选[月销] 预设{preset}点不到({r2}；页面只有档位没有输入框，"
                f"可在百应页面手动选档或换个整档数值)")
            return False
        log(f"  筛选[月销] 已选 {preset}")
        time.sleep(1)
        return True

    try:
        _set_group("月销", _do_sale, "月销")
    except Exception as e:
        log(f"  筛选[月销] 设置异常: {e}")

    # ---- 2) 佣金区间 ----
    def _do_comm():
        r2 = page.evaluate(SET_MIN_INPUT, min_commission)
        log(f"  筛选[佣金] 最低 {min_commission}%: {r2}")
        time.sleep(0.8)
        return r2 == "SET"

    try:
        _set_group("佣金区间", _do_comm, "佣金")
    except Exception as e:
        log(f"  筛选[佣金] 设置异常: {e}")

    # ---- 3) 流量助推 ----
    def _do_boost():
        r2 = "NO_MATCH"
        for _ in range(3):
            r2 = page.evaluate(CLICK_TEXT_IN_POPUP, {"text": boost, "ymax": 760})
            if r2 != "NO_MATCH":
                break
            time.sleep(1.2)
        log(f"  筛选[流量助推] 勾选 {boost}: {r2}")
        time.sleep(1)
        return r2 == "CLICKED"

    try:
        _set_group("流量助推", _do_boost, "流量助推")
    except Exception as e:
        log(f"  筛选[流量助推] 设置异常: {e}")

    # ---- 4) 不点「搜索」! 选品广场在筛选条件变化后会自动刷新列表 ----
    # 点「搜索」会把顶部搜索框残留的关键词一并应用(变成「搜索: xxx」把商品范围限死)
    # 仅当等待后筛选条件仍未生效时, 才清空关键词后兜底点一次「搜索」
    try:
        rc = page.evaluate(CLEAR_KEYWORD_INPUT)
        if rc == "CLEARED":
            log("  已清空搜索框内未应用的文字")
            time.sleep(0.5)
    except Exception:
        pass

    # ---- 5) 验证真实 chips (带冒号的筛选条件) ----
    def _real_chips():
        try:
            raw = page.evaluate(READ_FILTERS)
        except Exception:
            return []
        # 真正的筛选条件 chip 形如 月销: ≥1w / 佣金区间: ≥30% / 流量助推: 自动投千川
        return [t for t in raw if t.count(":") >= 1 and
                (t.startswith("月销:") or t.startswith("佣金") or t.startswith("流量助推:"))]

    chips = []
    joined = ""
    for _ in range(8):          # 等页面自动刷新, 最多约 12 秒
        chips = _real_chips()
        joined = "".join(chips)
        if "月销:" in joined and "佣金" in joined:
            break
        time.sleep(1.5)

    if not ("月销:" in joined and "佣金" in joined):
        # 兜底: 条件没自动生效, 清空关键词后点一次「搜索」
        log("  筛选条件未自动生效, 兜底清空关键词后点「搜索」")
        try:
            page.evaluate(CLEAR_KEYWORD_INPUT)
            time.sleep(0.5)
            page.evaluate(CLICK_BTN_NORM, "搜索")
        except Exception:
            pass
        for _ in range(6):
            chips = _real_chips()
            joined = "".join(chips)
            if "月销:" in joined and "佣金" in joined:
                break
            time.sleep(1.5)

    # ---- 6) 若「搜索: xxx」关键词筛选仍在, 移除它 (可能由 URL/历史状态恢复) ----
    for _ in range(3):
        try:
            r = page.evaluate(REMOVE_KEYWORD_CHIP)
        except Exception:
            r = "NO_CHIP"
        if r == "NO_CHIP":
            break
        log(f"  已移除残留关键词筛选: {r}")
        time.sleep(2.5)

    ok = ("月销:" in joined) and ("佣金" in joined)
    if "流量助推:" not in joined:
        log("  ⚠ 流量助推条件未生效(不影响月销/佣金筛选, 可到页面手动勾选)")
    return ok, chips
