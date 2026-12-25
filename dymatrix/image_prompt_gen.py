# -*- coding: utf-8 -*-
"""带货图文 AI 提示词自动生成（让每张 AI 商品图场景/构图/光线都不一样）。

做法：
  - 每次生成一批 AI 商品图前，用已配置的文本模型（settings.ai）按商品标题
    现写 n 条「画面描述」（场景环境 / 道具搭配 / 拍摄视角构图 / 光线 / 色调氛围 / 风格），
    每条外面统一套固定「保真前缀 + 质量后缀」：
      前缀：严格保留参考图产品本体/款式/颜色/材质/标识/细节，不得改变外观、增减部件
      后缀：画面干净真实、商业摄影质感、不出现文字/水印/边框/拼贴/二维码/品牌 logo
    这样模型只负责「换画面」，商品保真和合规约束由代码兜底。
  - 同一批 n 条之间、以及与这个商品历史用过的描述之间都做 2-gram Jaccard 查重，
    避免模型写出重复场景；
  - 文本模型不可用 / 生成失败 / 数量不够时，用内置多样化模板（场景×视角×光线×
    道具×色调 独立随机组合 + 查重）补齐，保证永远有 n 条不同提示词。
  - 用过的描述会记到 ai_images/_manifest.json 的 prompt_history（按商品），
    后续批次自动避开，越用场景越不重复。
"""
import json
import os
import random
import re

import knowledge_gen
import product_meta

FIDELITY = ("基于输入的产品参考图重新拍摄生成一张电商产品图，严格保留参考图中产品的本体、"
            "款式造型、颜色、材质纹理、标识位置和核心卖点细节，不得改变产品外观、不得增减部件。")
TAIL = ("整体画面干净真实，商业摄影质感，产品主体清晰锐利，"
        "不要出现任何文字、水印、边框、拼贴、二维码或品牌 logo。")

_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u2B00-\u2BFF]")
_QUOTES_RE = re.compile(r"[“”\"'‘’「」『』《》【】]")
_BAD_WORDS = [
    "治疗", "疗效", "处方", "偏方", "用药", "吃药", "药品", "保健",
    "理财", "投资", "赚钱", "贷款", "秒杀", "包邮", "促销", "优惠", "折扣",
    "100%", "百分之百", "绝对", "万能", "最好", "最强", "第一",
]

# ---- 内置多样化模板（AI 生成失败/数量不够时兜底） ----
SCENES = [
    "清晨阳光洒入的浅色木质餐桌，旁边摆着少量新鲜香草与亚麻餐巾",
    "户外野餐草地，铺着格子野餐垫，背景是虚化的绿植与蓝天",
    "现代简约的白色大理石厨房台面，后方是浅木色橱柜",
    "靠窗的咖啡馆小圆桌，背景虚化暖色灯光与咖啡杯",
    "带绿植的阳台小圆桌，自然光与柔和阴影",
    "日式原木托盘，旁边有粗陶小碟与竹帘背景",
    "暖色调的居家客厅茶几，背景是虚化的沙发与抱枕",
    "浅灰色水泥台面，搭配金属餐具与极简道具",
    "原木书桌一角，旁边有笔记本、笔筒和一杯热饮",
    "浴室白色洗手台面，镜子边缘挂着水汽，旁边摆着叠好的毛巾",
    "傍晚的窗边飘台，窗外是虚化的城市灯光",
    "复古水磨石台面，旁边放着一块折叠的格子布和藤编小篮",
    "户外露营折叠桌，背景是虚化的树林与帐篷",
    "厨房燃气灶旁的台面，锅里冒着热气，旁边是木质锅铲",
    "床头柜上，旁边有暖光小台灯与一本翻开的书",
]
ANGLES = [
    "45 度俯拍，产品居中偏下，四周留出环境空间",
    "略高于产品 15 度的斜前方视角，产品占画面三分之一",
    "平视侧前方 30 度，背景纵深明显",
    "近景微距特写，突出材质纹理与细节",
    "高角度俯视并留出大面积环境留白",
    "低角度仰拍，产品在画面中显得更挺拔",
    "斜后方 45 度侧拍，露出产品侧面轮廓",
    "正上方俯拍平铺构图，道具围绕产品散落",
]
LIGHTS = [
    "清晨柔和自然窗光，冷调清新",
    "午后暖色侧逆光，带明显高光与阴影",
    "傍晚金色时刻暖光，长阴影",
    "室内影棚柔光箱均匀布光，浅色背景",
    "阴天漫射光，低对比度高级感",
    "单侧硬光打亮主体，另一侧自然落影",
    "暖黄台灯局部照明，背景压暗",
    "窗边百叶窗光影，光斑斜落在台面上",
]
PROPS = [
    "新鲜香草", "粗陶餐具", "亚麻布", "木质托盘", "小碟蘸料", "简约玻璃杯",
    "藤编小篮", "干花小瓶", "折好的格子布", "木质砧板", "陶瓷小碗", "一片柠檬",
]
TONES = [
    "奶油白与浅木色的柔和暖调",
    "低饱和莫兰迪色系，干净高级",
    "高对比胶片感，略带颗粒",
    "清新的浅绿与米白自然风",
    "日式侘寂风，素雅留白",
    "明亮的蓝白清爽色调",
    "复古焦糖色调，温暖怀旧",
    "极简黑白灰，突出产品颜色",
]


# ---------------------------------------------------------------- 工具
def _norm(s):
    return re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", str(s or "")).lower()


def _bigrams(s):
    s = _norm(s)
    if len(s) > 1:
        return {s[i:i + 2] for i in range(len(s) - 1)}
    return {s} if s else set()


def similarity(a, b):
    A, B = _bigrams(a), _bigrams(b)
    if not A or not B:
        return 0.0
    return len(A & B) / float(len(A | B))


def _clean_desc(s):
    s = str(s or "")
    s = _EMOJI_RE.sub("", s)
    s = _QUOTES_RE.sub("", s)
    s = re.sub(r"^\s*\d+\s*[\.、\)）:：]\s*", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def wrap_prompt(desc):
    """画面描述 → 完整图生图提示词（保真前缀 + 画面描述 + 质量后缀）。"""
    d = _clean_desc(desc).rstrip("。.;；")
    return FIDELITY + "画面要求：" + d + "。" + TAIL


def _to_item(desc, source):
    d = _clean_desc(desc)
    return {"prompt": wrap_prompt(d), "desc": d, "source": source}


def _accept(desc, avoid, chosen, min_len=25, max_len=300, sim_limit=0.50):
    if not (min_len <= len(desc) <= max_len):
        return False
    if any(w in desc for w in _BAD_WORDS):
        return False
    if any(similarity(desc, x) >= sim_limit for x in avoid):
        return False
    if any(similarity(desc, c["desc"]) >= sim_limit for c in chosen):
        return False
    return True


# ---------------------------------------------------------------- 内置模板
def builtin_prompts(n, avoid=None, title=""):
    """内置模板生成 n 条互不重复的提示词，返回 [{prompt, desc, source}]。"""
    n = max(1, min(9, int(n or 1)))
    avoid = [str(x) for x in (avoid or []) if str(x or "").strip()]
    out = []
    for _ in range(n):
        desc = ""
        for _try in range(80):
            scene = random.choice(SCENES)
            angle = random.choice(ANGLES)
            light = random.choice(LIGHTS)
            prop = random.choice(PROPS)
            tone = random.choice(TONES)
            cand = (f"把产品置于{scene}，采用{angle}，自然搭配{prop}作为环境点缀，"
                    f"光线为{light}，整体{tone}，背景、道具、视角、光向和色调都与参考图明显不同")
            if _accept(cand, avoid, out, min_len=25, max_len=300, sim_limit=0.55):
                desc = cand
                break
        if not desc:
            desc = (f"把产品置于{random.choice(SCENES)}，采用{random.choice(ANGLES)}，"
                    f"搭配{random.choice(PROPS)}，{random.choice(LIGHTS)}，"
                    f"{random.choice(TONES)}")
        out.append(_to_item(desc, "builtin"))
    return out


# ---------------------------------------------------------------- 文本模型
def _ai_desc_prompt(title, n, avoid):
    lines = [
        "你是电商视觉摄影指导。我要用图生图模型为下面这个商品生成 %d 张风格各异的带货图文配图，"
        "模型会严格保留商品本体、只更换拍摄画面。" % n,
    ]
    if title:
        lines.append("商品：%s" % title)
    lines += [
        "请给出 %d 条互相差异明显的画面描述，每条只写：场景环境、道具搭配、拍摄视角与构图、"
        "光线、色调氛围、画面风格。" % n,
        "不要写保留商品外观之类的要求（系统会统一加），不要写文字/水印相关要求，不要写产品参数和功效。",
        "硬性要求：",
        "1. 每条 50~140 个字，具体可拍（写出材质、颜色、摆件、时间感），不要空话。",
        "2. %d 条之间场景环境、拍摄视角、光线方向、色调氛围至少 3 项明显不同，"
        "不要用同一套布景换个说法。" % n,
        "3. 真实生活化场景、干净整洁、适合竖屏 9:16 构图，产品是唯一主体。",
        "4. 不要出现人物正脸、品牌名、促销文字、价格、医疗或夸大宣传用语。",
        "只输出一个 JSON 字符串数组，例如 [\"第一条画面描述\", \"第二条画面描述\"]，"
        "不要解释、不要 markdown 代码块。",
    ]
    if avoid:
        recent = [str(x)[:60] for x in avoid[-12:]]
        lines.append("这个商品以前用过的画面（新描述不要和它们雷同）：")
        for x in recent:
            lines.append("- " + x)
    return "\n".join(lines)


def _extract_strings(text):
    """从模型输出提取字符串数组（容错 markdown 代码块 / 对象数组 / 多行文本）。"""
    t = str(text or "").strip()
    t = re.sub(r"^```(?:json)?\s*", "", t, flags=re.I)
    t = re.sub(r"\s*```$", "", t)
    out = []

    def _collect(d):
        if isinstance(d, list):
            for x in d:
                if isinstance(x, str):
                    out.append(x)
                elif isinstance(x, dict):
                    out.append(str(x.get("desc") or x.get("prompt")
                                   or x.get("description") or x.get("text") or ""))
        elif isinstance(d, dict):
            for k in ("prompts", "descs", "data", "items", "list"):
                if isinstance(d.get(k), list):
                    _collect(d[k])
                    break

    try:
        _collect(json.loads(t))
    except Exception:
        i, j = t.find("["), t.rfind("]")
        if i >= 0 and j > i:
            try:
                _collect(json.loads(t[i:j + 1]))
            except Exception:
                out = []
        if not out:
            out = re.findall(r'"((?:[^"\\]|\\.)*)"', t)
        if not out:
            out = [x for x in re.split(r"[\n\r]+", t) if x.strip()]
    return [str(x) for x in out if str(x or "").strip()]


def build_prompts(cfg, prod_dir, pid, n, avoid=None, log=print):
    """为一个商品生成 n 条互不相同的图生图提示词。
    返回 [{prompt, desc, source}]，source=ai（文本模型）/ builtin（内置模板兜底）。"""
    try:
        n = max(1, min(9, int(n or 1)))
    except Exception:
        n = 1
    avoid = [str(x) for x in (avoid or []) if str(x or "").strip()]
    title = ""
    try:
        title = str((product_meta.get(cfg, pid) or {}).get("title") or "").strip()
    except Exception:
        title = ""
    if not title:
        title = os.path.basename(os.path.normpath(prod_dir or "")) or str(pid)
    ai = (cfg or {}).get("ai") or {}
    out = []
    if ai and ai.get("enabled") is not False:
        try:
            timeout = int(ai.get("timeout") or 60) + 15
            txt = knowledge_gen._call_ai(ai, _ai_desc_prompt(title, n, avoid),
                                         timeout=max(30, timeout))
            for raw in _extract_strings(txt):
                desc = _clean_desc(raw)
                if _accept(desc, avoid, out):
                    out.append(_to_item(desc, "ai"))
                if len(out) >= n:
                    break
            if len(out) < n and log:
                log(f"    [AI提示词] 文本模型给出 {len(out)}/{n} 条可用描述，其余用内置模板补齐")
        except Exception as e:
            if log:
                log(f"    [AI提示词] 文本模型生成失败（{str(e)[:140]}），改用内置多样化模板")
    if len(out) < n:
        out.extend(builtin_prompts(n - len(out),
                                   avoid=avoid + [c["desc"] for c in out],
                                   title=title))
    return out[:n]
