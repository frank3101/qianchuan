# -*- coding: utf-8 -*-
"""发布页话题热度择优。

原理：在话题编辑器里真实键盘输入「 #种子词」，抖音会弹联想列表，
每一项自带播放量（如 2.3亿 / 456.7万）。这里把列表整行读出来、
解析播放量、选同类里最热的一项点击 —— 「话题相关且数量多」直接用站内真实数据。

供 step1_publish 调用；任何一步拿不到数据都安全降级（选第一项/跳过该种子）。
"""
import re

# 只接受纯中文/字母/数字的话题名：联想里常混入带 emoji 的热词（如「御寒保暖🔥🔥」），
# 放进千川标题会被算成双字符、也影响观感
SAFE_TAG = re.compile(r"^[\u4e00-\u9fa5A-Za-z0-9]{2,6}$")

COUNT_RE = re.compile(r"([\d.]+)\s*(万|亿|w|W)?")

# 通用大流量话题（最后兜底补位用）
GENERIC_SEEDS = ["好物分享", "实用好物", "居家好物", "生活好物", "购物分享",
                 "提升幸福感", "必买清单", "开箱"]

READ_JS = r"""() => {
  const out = [];
  for (const el of document.querySelectorAll("span[class*='tag-hash-view-name']")) {
    // 只收「当前可见」的节点：上次联想关闭后残留的隐藏节点会污染候选
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    // 向上找尽量小的整行容器（行内文本 < 90 字符），拿到名称 + 播放量
    let box = el, best = el;
    for (let i = 0; i < 6 && box.parentElement; i++) {
      box = box.parentElement;
      const t = (box.innerText || '').replace(/\s+/g, ' ');
      if (t.length > 90) break;
      best = box;
    }
    const name = el.textContent.trim();
    const rowText = (best.innerText || '').replace(/\s+/g, ' ');
    // 行内播放量形如「1201.9亿」「456.7万」，也可能带「次播放」后缀
    const m = rowText.match(/([\d.]+)\s*(万|亿|w|W)?/);
    let count = 0;
    if (m) {
      count = parseFloat(m[1]) || 0;
      const u = (m[2] || '').toLowerCase();
      if (u === '万' || u === 'w') count *= 1e4;
      if (u === '亿') count *= 1e8;
    }
    out.push({name, count});
  }
  // 同名去重，保留最大播放量（保持 DOM 顺序 = 平台相关度顺序）
  const map = new Map();
  for (const it of out) {
    const prev = map.get(it.name);
    if (!prev || it.count > prev.count) map.set(it.name, it);
  }
  return [...map.values()];
}"""


def _tier(name, seed):
    """相关度分级：0=完全一致 1=联想以种子开头 2=联想包含种子 3=种子包含联想
    返回 -1 表示和种子无关（面板里的热门推荐/大家都在搜，一律不要）"""
    if name == seed:
        return 0
    if name.startswith(seed):
        return 1
    if seed in name:
        return 2
    if name in seed and len(name) >= 2:
        return 3
    return -1


def _parse_count(page, seed):
    return page.evaluate(READ_JS)


def _click_name(page, name):
    pos = page.evaluate("""(name) => {
      const el = [...document.querySelectorAll("span[class*='tag-hash-view-name']")]
        .find(e => {
          if (e.textContent.trim() !== name) return false;
          const r = e.getBoundingClientRect();
          return r.width > 0 && r.height > 0;   // 别点到残留的隐藏节点
        });
      if (!el) return null;
      const r = el.getBoundingClientRect();
      return {x: r.x + r.width/2, y: r.y + r.height/2};
    }""", name)
    if pos:
        page.mouse.click(pos["x"], pos["y"])
    return bool(pos)


def _clear_typed(page, n):
    """把刚输入的「 #种子」退格清掉，避免污染正文"""
    page.wait_for_timeout(200)
    for _ in range(n + 2):
        page.keyboard.press("Backspace")
        page.wait_for_timeout(30)


def pick_tag(page, seed, exclude=(), wait_ms=2800):
    """输入一个种子词，返回实际选中的话题名（不带#）；
    没弹联想返回 None。调用方保证编辑器焦点已在末尾。

    选法：只在与种子词相关的联想项里按播放量挑最热——
    面板里「热门推荐/大家都在搜」那种不相关的亿级大词（野生动物、
    百搭裤子之流）一律排除；全都不相关时退回联想第一项（平台按
    相关度排的）。"""
    page.keyboard.type(" #" + seed, delay=120)
    page.wait_for_timeout(wait_ms)
    try:
        items = _parse_count(page, seed)
    except Exception:
        items = []
    tiered = {}          # tier -> [(count, name)]
    for idx, it in enumerate(items):
        name = (it.get("name") or "").strip()
        if len(name) < 2 or name in exclude:
            continue
        if not SAFE_TAG.match(name):
            continue
        t = _tier(name, seed)
        if t < 0:
            continue          # 与种子无关的热词，直接不要
        tiered.setdefault(t, []).append(
            (int(it.get("count") or 0), name, idx))
    best = None
    if tiered:
        t = min(tiered)      # 相关度最高的档位
        cand = sorted(tiered[t], key=lambda x: (-x[0], x[2]))
        best = cand[0][1]
    else:
        # 没有任何相关项：退回联想第一项（平台按相关度排序）
        for it in items:
            name = (it.get("name") or "").strip()
            if len(name) >= 2 and SAFE_TAG.match(name) and name not in exclude:
                best = name
                break
    if not best:
        _clear_typed(page, len(seed) + 2)
        return None
    if _click_name(page, best):
        page.wait_for_timeout(1200)
        return best
    _clear_typed(page, len(seed) + 2)
    return None


def pick_tags(page, seeds, need, exclude=()):
    """依次用多个种子词凑满 need 个话题，返回实际选中的话题列表（带#）"""
    chosen = list(exclude)
    got = []
    tried = list(seeds) + GENERIC_SEEDS
    for seed in tried:
        if len(got) >= need:
            break
        name = pick_tag(page, seed, exclude=set(chosen))
        if name and name not in chosen:
            chosen.append(name)
            got.append("#" + name)
            print(f"    [话题] {seed} -> #{name}")
    return got
