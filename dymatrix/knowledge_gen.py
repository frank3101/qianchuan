# -*- coding: utf-8 -*-
"""养号主题池自动扩充：文本大模型生成 → 严格校验/查重 → 落盘 _topics_extra.json。

触发：
  - 夜间补健康分（知识卡 / 实拍）选主题时没有可用主题 → auto_extend() 自动补一批再选；
  - 手动：python run.py gen-topics --count 6 [--dry]
规则：
  - 只生成 7 个非节气领域（节气时令涉及时令事实/月份限制，不让模型编）；
  - 字段齐全、长度合规、无医疗/理财/营销/绝对化违禁词、无 emoji；
  - id 不合规/冲突自动改成 auto_<hash>；标题与已有重复直接丢弃；
  - 与全库已有主题（内置 + 已扩充）文案 4-gram Jaccard ≥ 0.60 直接丢弃；
  - 生成的主题与内置主题共用 pick_topic 的「全库只用一次 / 领域轮换 / 相似度查重」。
"""
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request

import health_assets
import knowledge_topics

ALLOWED_DOMAINS = ["厨房窍门", "收纳家居", "清洁去污", "食材保存",
                   "出行小常识", "职场效率", "生活好习惯"]
DEFAULT_COUNT = 6
MAX_PER_CALL = 8

_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u2B00-\u2BFF]")
_QUOTES_RE = re.compile(r"[“”\"'‘’「」『』《》【】]")
_BAD_WORDS = [
    # 医疗 / 用药 / 疾病
    "治疗", "疗效", "处方", "偏方", "用药", "吃药", "药物", "降压", "降糖",
    "降血压", "降血糖", "抗癌", "医院", "医生", "病人", "病症",
    # 理财 / 借贷
    "理财", "投资", "股票", "基金", "收益", "赚钱", "贷款", "信用卡",
    "利息", "炒币", "虚拟币",
    # 营销 / 促销
    "秒杀", "包邮", "促销", "优惠", "折扣", "白菜价", "旗舰店", "官方店",
    "正品", "下单", "购买链接", "点击购买",
    # 绝对化
    "100%", "百分之百", "绝对", "万能", "永久", "最好", "最强", "最有效",
]


# ---------------------------------------------------------------- 基础清理
def _clean(s):
    s = str(s or "")
    s = _EMOJI_RE.sub("", s)
    s = s.replace("#", "").replace("＃", "")
    s = _QUOTES_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _norm_title(s):
    return re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", str(s or "")).lower()


def _title_too_close(title, existing):
    """标题近重复：完全相同 / 互相包含 / 有连续 4 字重合 / 双字重合度 ≥0.5。"""
    a = _norm_title(title)
    if not a:
        return ""
    ab = {a[i:i + 2] for i in range(len(a) - 1)} if len(a) > 1 else {a}
    for t in existing:
        b = _norm_title(t.get("title"))
        if not b:
            continue
        if a == b or a in b or b in a:
            return t.get("title") or ""
        if len(a) >= 4 and any(a[i:i + 4] in b for i in range(len(a) - 3)):
            return t.get("title") or ""
        bb = {b[i:i + 2] for i in range(len(b) - 1)} if len(b) > 1 else {b}
        if ab and bb and len(ab & bb) / float(len(ab | bb)) >= 0.5:
            return t.get("title") or ""
    return ""


# ---------------------------------------------------------------- 单主题校验
def validate_topic(raw, existing):
    """校验/规范化一个模型生成的主题；通过返回 (topic, "")，否则 (None, 原因)。"""
    if not isinstance(raw, dict):
        return None, "不是对象"
    dom = str(raw.get("domain") or "").strip()
    if dom not in ALLOWED_DOMAINS:
        return None, f"领域不允许: {dom[:12]}"
    title = _clean(raw.get("title"))
    if not (4 <= len(title) <= 20):
        return None, f"标题长度不合规({len(title)})"
    tag = _clean(raw.get("tag"))
    if not (2 <= len(tag) <= 14):
        return None, f"标签长度不合规({len(tag)})"
    cover = raw.get("cover")
    if isinstance(cover, str):
        cover = [cover]
    if not isinstance(cover, list):
        return None, "封面行数不对"
    parts = []
    for x in cover:
        x = _clean(x)
        if not x:
            continue
        # 一行里塞了两句（带逗号且超长）→ 拆成两行
        if len(x) > 9 and re.search(r"[，,、；;]", x):
            parts.extend([y for y in re.split(r"[，,、；;]", x) if y])
        else:
            parts.append(x)
    lines = [_clean(y) for y in parts if _clean(y)]
    lines = lines[:2]  # 超 2 行取前 2 行
    if not lines or any(not (2 <= len(x) <= 9) for x in lines):
        return None, f"封面每行需 2~9 字: {lines or cover}"
    cover = lines
    sub = _clean(raw.get("sub"))
    if not (2 <= len(sub) <= 26):
        return None, f"副标题长度不合规({len(sub)})"
    seeds_raw = raw.get("seeds")
    if isinstance(seeds_raw, str):
        seeds_raw = [x for x in re.split(r"[，,、\s]+", seeds_raw) if x]
    if not isinstance(seeds_raw, list):
        return None, "seeds 不是数组"
    seeds = []
    for x in seeds_raw:
        c = _clean(x)
        if c and c not in seeds:
            seeds.append(c)
    if not (2 <= len(seeds) <= 4) or any(not (2 <= len(s) <= 8) for s in seeds):
        return None, f"话题词需 2~4 个且每个 2~8 字: {seeds}"
    seeds = seeds[:3]
    pages_raw = raw.get("pages")
    if not isinstance(pages_raw, list) or len(pages_raw) < 3:
        return None, "正文页不足 3 页"
    pages = []
    for pg in pages_raw[:3]:
        if not isinstance(pg, dict):
            return None, "正文页格式不对"
        pt = re.sub(r"^\s*\d+\s*[\.、)）]\s*", "", _clean(pg.get("title")))
        pb = re.sub(r"^\s*\d+\s*[\.、)）]\s*", "", _clean(pg.get("body")))
        if pt in ("小标题", "标题", "正文", "内容", "页面标题", "页面", "文本"):
            return None, f"小标题像是占位词: {pt}"
        if not (2 <= len(pt) <= 10):
            return None, f"小标题长度不合规: {pt[:12]}"
        if not (10 <= len(pb) <= 90):
            return None, f"正文长度不合规({len(pb)})"
        pages.append({"title": pt, "body": pb})
    text = " ".join([tag, title, sub] + cover + seeds
                    + [p["title"] + " " + p["body"] for p in pages])
    for w in _BAD_WORDS:
        if w in text:
            return None, f"含违禁词「{w}」"
    # id：不合规或冲突 → 自动生成唯一 auto_<hash>
    ids = {t.get("id") for t in existing}
    rid = str(raw.get("id") or "").strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9_]{2,39}", rid or "") or rid in ids:
        rid = "auto_" + hashlib.sha1(title.encode("utf-8")).hexdigest()[:8]
        salt = 2
        while rid in ids:
            rid = "auto_" + hashlib.sha1(
                (title + str(salt)).encode("utf-8")).hexdigest()[:8]
            salt += 1
    topic = {"id": rid, "domain": dom, "tag": tag, "title": title,
             "cover": cover, "sub": sub, "seeds": seeds, "pages": pages}
    # 标题近重复 / 文案相似度查重（against 全库 existing）
    near = _title_too_close(title, existing)
    if near:
        return None, f"标题与已有主题太像: {title} ≈ {near}"
    sim, sid = health_assets.max_similarity(topic, existing)
    if sim >= health_assets.SIM_THRESHOLD:
        return None, f"文案与已有主题「{sid}」相似度 {sim:.2f} 过高"
    return topic, ""


# ---------------------------------------------------------------- 模型调用
def _call_ai(ai, prompt, timeout=60, temperature=None):
    """调用 OpenAI 兼容 chat/completions，支持 model + fallback_models 轮询。
    temperature：可选覆盖本次采样温度（提示词创意生成用更高温度，默认仍读配置）。"""
    ai = ai or {}
    try:
        temp = float(ai.get("temperature") or 0.85) if temperature is None else float(temperature)
    except Exception:
        temp = 0.85
    temp = max(0.0, min(1.0, temp))
    base = str(ai.get("api_base") or "").strip().rstrip("/")
    if not base:
        raise RuntimeError("AI 文本模型未配置接口地址（settings.ai.api_base）")
    if ai.get("enabled") is False:
        raise RuntimeError("AI 文本模型已停用（settings.ai.enabled=false）")
    key = str(ai.get("api_key") or "").strip()
    is_local = "ollama" in str(ai.get("provider") or "").lower() or "127.0.0.1" in base
    if not key and not is_local:
        raise RuntimeError("AI 文本模型未配置密钥（settings.ai.api_key）")
    models = []
    for m in [ai.get("model")] + list(ai.get("fallback_models") or []):
        m = str(m or "").strip()
        if m and m not in models:
            models.append(m)
    models = models or ["glm-4.7-flash"]
    last = ""
    for model in models:
        body = json.dumps({
            "model": model,
            "messages": [
                {"role": "system",
                 "content": "你只输出 JSON，不要解释，不要 markdown 代码块。"},
                {"role": "user", "content": prompt},
            ],
            "temperature": temp,
        }, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(base + "/chat/completions",
                                     data=body, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
            txt = data["choices"][0]["message"]["content"]
            if txt and str(txt).strip():
                return str(txt)
            last = f"{model} 返回为空"
        except urllib.error.HTTPError as e:
            raw = ""
            try:
                raw = e.read().decode("utf-8", "ignore")
            except Exception:
                pass
            last = f"{model} HTTP {e.code}: {raw[:120]}"
        except Exception as e:
            last = f"{model} {type(e).__name__}: {str(e)[:120]}"
    raise RuntimeError("AI 主题生成失败：" + last)


def _salvage_objects(text):
    """数组 JSON 解析失败时的兜底：从文本里逐个抠出能解析的 {...} 对象。"""
    out = []
    s = str(text or "")
    i = 0
    n = len(s)
    while i < n:
        if s[i] != "{":
            i += 1
            continue
        depth, j, in_str, esc = 0, i, False, False
        while j < n:
            c = s[j]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
            else:
                if c == '"':
                    in_str = True
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        break
            j += 1
        if j >= n:
            break
        chunk = s[i:j + 1]
        chunk = re.sub(r",\s*([}\]])", r"\1", chunk)   # 去尾逗号
        try:
            obj = json.loads(chunk)
            if isinstance(obj, dict):
                out.append(obj)
        except Exception:
            pass
        i = j + 1
    return out


def _extract_topics(text):
    """从模型输出提取 JSON 数组（容错 markdown 代码块 / 外层对象 / 坏数组逐个抢救）。"""
    t = str(text or "").strip()
    t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.I)
    t = re.sub(r"\s*```$", "", t)
    d = None
    try:
        d = json.loads(t)
    except Exception:
        i, j = t.find("["), t.rfind("]")
        if i >= 0 and j > i:
            try:
                d = json.loads(re.sub(r",\s*([}\]])", r"\1", t[i:j + 1]))
            except Exception:
                d = None
        if d is None:
            d = _salvage_objects(t)
            if not d:
                raise RuntimeError("模型返回不是合法 JSON 数组")
    if isinstance(d, dict):
        d = d.get("topics") or d.get("data") or []
    if not isinstance(d, list):
        raise RuntimeError("模型返回格式不对（需要 JSON 数组）")
    return d


def _build_prompt(n, existing):
    titles = "、".join(f"{t.get('title')}（{t.get('domain')}）" for t in existing)
    return f"""你是生活类图文/短视频选题编辑。请原创 {n} 个全新的生活小常识主题，内容要实用、具体、没有争议。

只输出一个严格合法的 JSON 数组（不要解释、不要 markdown 代码块、不要尾逗号），每个元素格式：
[{{"id":"英文小写下划线标识","domain":"领域","tag":"封面胶囊标签","title":"作品标题","cover":["封面第一行","封面第二行"],"sub":"封面副标题","seeds":["话题词1","话题词2"],"pages":[{{"title":"小标题","body":"正文"}}, {{"title":"小标题","body":"正文"}}, {{"title":"小标题","body":"正文"}}]}}]

硬性要求（逐条照做，违反任何一条该主题作废）：
1. domain 只能从这些里选：{('、'.join(ALLOWED_DOMAINS))}；{n} 个主题尽量分散在不同领域，不要全挤在一个领域。
2. title 7~14 个字（最多 20 字）；cover 固定 2 行，每行 4~8 个汉字（含标点每行不超过 9 个字符，千万不要写长句）；sub 8~26 个字；tag 4~14 个字。
3. seeds 给 2~3 个 2~6 字的中文话题词，不带 # 号、不带营销词。
4. pages 固定 3 页，每页 title 3~10 个字、body 30~65 个字（少于 20 字作废）；内容必须具体可执行（步骤、顺序、时间、数量、判断方法），有生活经验感，不要空话套话和「多喝热水」这类老生常谈。
5. 禁止医疗用药/疾病、偏方、理财投资借贷、政策新闻、商品品牌、促销词、绝对化用语（100%、绝对、最好、最强、万能等）、emoji、引号、书名号和感叹号堆叠。
6. 不要与下列已有主题重复或换汤不换药（同一件事换个说法也不行）：
{titles}
7. 每个主题的 id 用不重复的英文小写下划线标识（如 kitchen_rice_water），不要沿用上面已有主题的 id。
8. 每个主题都必须能通过常识核对：不要编造数据、研究或「专家说」，只写普通人生活里验证过的做法。"""


# ---------------------------------------------------------------- 生成 + 落盘
def gen_topics(root_dir, cfg, count=DEFAULT_COUNT, log=print, dry=False):
    """生成一批新主题并通过校验/去重后追加到 _topics_extra.json。

    返回 {"added": [...], "rejected": [{"title","reason"}], "dry": bool}
    模型未配置/调用失败且没有新增时抛 RuntimeError（调用方决定是否兜底）。
    """
    cfg = cfg or {}
    tcfg = dict(cfg.get("topics_gen") or {})
    ai = dict(cfg.get("ai") or {})
    if tcfg.get("model"):
        ai["model"] = tcfg.get("model")
    existing = health_assets.all_topics(root_dir)
    added, rejected = [], []
    rounds = max(1, int(tcfg.get("max_rounds") or 3))
    want = max(1, int(count or tcfg.get("gen_count") or DEFAULT_COUNT))
    last_err = ""
    for rnd in range(1, rounds + 1):
        need = want - len(added)
        if need <= 0:
            break
        n = min(MAX_PER_CALL, max(need, 3))
        try:
            txt = _call_ai(ai, _build_prompt(n, existing),
                           timeout=int(ai.get("timeout") or 60))
            raws = _extract_topics(txt)
        except Exception as e:
            last_err = str(e)[:200]
            log(f"    [主题生成] 第{rnd}/{rounds}轮调用失败：{last_err}")
            continue
        if not raws:
            last_err = "模型返回空数组"
            log(f"    [主题生成] 第{rnd}/{rounds}轮返回空数组")
            continue
        for raw in raws:
            t, why = validate_topic(raw, existing)
            if t is None:
                title = (raw or {}).get("title") if isinstance(raw, dict) else raw
                rejected.append({"title": str(title or "")[:30], "reason": why})
                log(f"    [主题生成] 丢弃《{str(title or '')[:16]}》：{why}")
                continue
            existing.append(t)
            added.append(t)
            if len(added) >= need:
                break
    if not added and last_err:
        raise RuntimeError(last_err)
    if added and not dry:
        extra = health_assets.load_extra(root_dir)
        have = ({t.get("id") for t in extra}
                | {t.get("id") for t in knowledge_topics.TOPICS})
        new_extra = [t for t in added if t.get("id") not in have]
        if new_extra:
            extra.extend(new_extra)
            health_assets.save_extra(root_dir, extra)
        try:
            write_topic_list(root_dir)
        except Exception as e:
            log(f"    [主题生成] 更新主题池清单失败：{str(e)[:120]}")
    log(f"    [主题生成] 通过 {len(added)} 个 / 丢弃 {len(rejected)} 个"
        + ("（dry 不落盘）" if dry else ""))
    return {"added": added, "rejected": rejected, "dry": bool(dry)}


def auto_extend(root_dir, cfg, need=1, log=print):
    """主题池不够时自动扩充：默认一次补 topics_gen.gen_count 个。

    返回新增主题列表；AI 未配置/失败返回 []（不抛异常，上层继续按原逻辑报没主题）。
    """
    tcfg = dict((cfg or {}).get("topics_gen") or {})
    if tcfg.get("auto") is False:
        log("    [主题池] 自动扩充已关闭（settings.topics_gen.auto=false）")
        return []
    n = max(int(tcfg.get("gen_count") or DEFAULT_COUNT), int(need or 1))
    try:
        res = gen_topics(root_dir, cfg, count=n, log=log, dry=False)
    except Exception as e:
        log(f"    [主题池] 自动生成失败：{str(e)[:180]}")
        return []
    return res.get("added") or []


# ---------------------------------------------------------------- 可读清单
def write_topic_list(root_dir):
    """把 主题池（内置 + 自动扩充）写成可读的 主题池清单.md（含使用状态）。"""
    led = health_assets.load_ledger(root_dir)
    topics_led = led.get("topics") or {}
    topics = health_assets.all_topics(root_dir)

    def used_info(tid):
        rec = topics_led.get(tid)
        if not rec:
            return "未使用"
        if isinstance(rec, dict):
            return "已用（%s 账号%s %s）" % (
                rec.get("kind") or "", rec.get("seq", "?"), rec.get("date") or "")
        return "已使用"

    lines = ["# 养号主题池清单（共 %d 个）\n" % len(topics)]
    lines.append("知识卡图文（card）与自拍实拍视频（real）共用；**每个主题全库只用一次**。")
    lines.append("其中内置 %d 个、自动扩充 %d 个（自动扩充在选不到主题时由文本模型生成，"
                 "校验查重通过才写入 _topics_extra.json）。"
                 % (len(knowledge_topics.TOPICS),
                    len(topics) - len(knowledge_topics.TOPICS)))
    lines.append("状态同步时间：%s（数据来自同目录 _ledger.json）。\n"
                 % time.strftime("%Y-%m-%d %H:%M"))
    domains = []
    for t in topics:
        if t.get("domain") not in domains:
            domains.append(t.get("domain"))
    for dom in domains:
        items = [t for t in topics if t.get("domain") == dom]
        lines.append("\n## %s（%d 个）\n" % (dom, len(items)))
        for t in items:
            st = used_info(t.get("id"))
            auto = "自动生成" if t.get("id") not in {
                x.get("id") for x in knowledge_topics.TOPICS} else ""
            months = t.get("months")
            mstr = ("｜可选月份：" + "/".join(str(x) for x in months)) if months else ""
            lines.append("### %s  `%s`  [%s]%s%s" % (
                t.get("title"), t.get("id"), st, mstr,
                "  [%s]" % auto if auto else ""))
            lines.append("- 封面：%s ｜ 副标题：%s" % (
                " / ".join(t.get("cover") or []), t.get("sub", "")))
            lines.append("- 标签：%s ｜ 话题词：%s" % (
                t.get("tag", ""), "、".join(t.get("seeds") or [])))
            for i, p in enumerate(t.get("pages") or [], 1):
                body = (p.get("body") or "").replace("\n", " ")
                if len(body) > 80:
                    body = body[:80] + "…"
                lines.append("  - 第%d页「%s」：%s" % (i, p.get("title", ""), body))
            lines.append("")
    p = os.path.join(root_dir, "主题池清单.md")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    os.replace(tmp, p)
    return p
