# -*- coding: utf-8 -*-
"""带货图文 AI 提示词自动生成（让每张 AI 商品图场景/构图/光线都不一样）。

做法：
  - 每次生成一批 AI 商品图前，用已配置的文本模型（settings.ai）按商品标题
    现写 n 条「画面描述」（场景环境 / 道具搭配 / 拍摄视角构图 / 光线 / 色调氛围 / 风格），
    每条外面统一套固定「保真前缀 + 质量后缀」：
      前缀：严格保留参考图产品本体/款式/颜色/材质/标识/细节，不得改变外观、增减部件
      后缀：画面干净真实、商业摄影质感、不出现文字/水印/边框/拼贴/二维码/品牌 logo
    这样模型只负责「换画面」，商品保真和合规约束由代码兜底。
  - 可选「人物出镜」（image_ai.person_mode）：
      off    纯商品静物（不出现任何人物）；
      hand   每批约一半为「手部局部出镜使用商品」（手/手腕/小臂，不露脸）；
      person 每批约一半为「真人侧身/背影/半身出镜使用商品」（不露正脸、不看镜头）；
    人物图放在纯商品图之后；人物只作陪衬，提示词强约束不遮挡商品、不露正脸、
    五指完整比例正常、不写功效承诺；人物图多套一条 PERSON_RULES 规则。
  - 同一批 n 条之间、以及与这个商品历史用过的描述之间都做 2-gram Jaccard 查重，
    避免模型写出重复场景；
  - 文本模型不可用 / 生成失败 / 数量不够时，用内置多样化模板（场景×视角×光线×
    道具×色调 独立随机组合 + 人物动作/姿态模板 + 查重）补齐，保证永远有 n 条不同提示词。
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
            "款式造型、颜色、材质纹理、标识位置和核心卖点细节，不得改变产品外观、不得增减部件；"
            "若参考图是多件组合装（多瓶/多袋/多盒），须完整保留全部件数与组合样式，"
            "人物出镜时也只能整体托住或轻扶整组产品，不得只画或只拿其中单件。")
TAIL = ("整体画面干净真实，商业摄影质感，产品主体清晰锐利，"
        "不要出现任何文字、水印、边框、拼贴、二维码或品牌 logo。")

PERSON_MODES = ("off", "hand", "person")
PERSON_LABELS = {
    "off": "关闭（纯商品静物）",
    "hand": "手部试用（不露脸）",
    "person": "真人试用（侧身/背影，不露正脸）",
}
PERSON_RULES = {
    "hand": ("画面中人物仅手部/手腕/小臂局部出镜，不出现人脸、头部或身体其他部位；"
             "手部五指完整、比例正常、动作自然，手部位于产品侧边或底部辅助，"
             "不遮挡产品正面主体，产品完整清晰可见。"),
    "person": ("画面中人物仅以侧身、背影或半身远景出镜，不出现正脸特写与清晰五官，"
               "不看镜头、表情自然不夸张；手部五指完整、比例正常，自然使用商品但不遮挡"
               "产品主体，产品完整清晰可见。"),
}
STILL_RULES = ("画面中不得出现任何人物、人脸、五官、头发模特、手部或身体部位，"
               "也不得出现人像海报或假人模特，只有产品和环境静物道具。")

_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u2B00-\u2BFF]")
_QUOTES_RE = re.compile(r"[“”\"'‘’「」『』《》【】]")
_BAD_WORDS = [
    "治疗", "疗效", "处方", "偏方", "用药", "吃药", "药品", "保健",
    "药水", "药膏", "药瓶", "药液", "药剂", "中药", "西药",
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
HAND_ACTIONS = [
    "一只手从画面右侧自然伸入，手指轻握产品中部，做拿起展示的动作",
    "双手在画面下方托着产品，一手扶稳产品、一手轻点产品正面做介绍动作",
    "一只手握着产品、另一只手轻触产品边缘，像在展示产品细节",
    "一只手握住产品，手腕微微转向镜头，让产品正面完整朝向画面",
    "一只手刚把产品轻放在台面上，手指自然放松，像日常取用",
    "一只手从侧边拿着产品递向镜头，手指放松不遮挡产品正面",
    "双手手掌摊开，托着产品做刚拿起的动作，指甲干净整洁",
    "一只手轻扶产品立在台面上，另一只手在旁做摆放整理动作",
    "一只手握着产品靠近镜头，像正准备打开使用",
    "一只手拿着产品，另一只手在旁拿着配套小道具，呈现日常使用中的瞬间",
]
PERSON_POSES = [
    "一位年轻女性侧身坐在桌边，双手拿着产品低头看，露出侧脸轮廓但不看镜头",
    "一位年轻男性站在厨房台面前，侧身操作产品，画面只拍到肩部以下与手部",
    "一位女性背对镜头站在窗边，一手拿着产品，头发自然披肩",
    "一位女性坐在沙发上，半身入镜，手里拿着产品放在膝上，头部微微偏向一侧",
    "一位男性坐在书桌前，侧身拿着产品，脸部处于柔和阴影中不清晰",
    "一位女性站在户外树荫下，侧前方半身构图，手拿产品自然展示，目光看向产品",
    "一位年轻人从画面侧面走过，手里拿着产品，侧脸虚化不清晰",
    "一位女性站在冰箱或货架前，伸手拿取产品，背侧身构图不露正脸",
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


def normalize_person_mode(v):
    """人物出镜模式：off / hand（手部局部）/ person（真人侧身背影），未知回退 off。"""
    s = str(v or "").strip().lower()
    if s in ("hand", "手部", "手", "手部试用", "手部出镜", "手模"):
        return "hand"
    if s in ("person", "people", "human", "model", "real", "真人", "人物",
             "真人试用", "人物出镜", "真人出镜", "半身"):
        return "person"
    return "off"


def person_count_for(n, mode="off"):
    """每批人物图张数：off=0；其余约一半（n=4→2、n=3→2、n=2→1、n=1→1）。"""
    mode = normalize_person_mode(mode)
    try:
        n = int(n or 0)
    except Exception:
        n = 0
    if mode == "off" or n <= 0:
        return 0
    if n == 1:
        return 1
    return max(1, (n + 1) // 2)


def wrap_prompt(desc, person_mode="off"):
    """画面描述 → 完整图生图提示词（保真前缀 + 画面描述 + 人物/静物规则 + 质量后缀）。"""
    d = _clean_desc(desc).rstrip("。.;；")
    mode = normalize_person_mode(person_mode)
    extra = " " + (PERSON_RULES.get(mode) or STILL_RULES)
    return FIDELITY + "画面要求：" + d + "。" + extra + TAIL


def _to_item(desc, source, person=False, person_mode="off"):
    d = _clean_desc(desc)
    mode = normalize_person_mode(person_mode) if person else "off"
    return {"prompt": wrap_prompt(d, mode), "desc": d, "source": source,
            "person": bool(person)}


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
def _builtin_desc(mode, kind):
    scene = random.choice(SCENES)
    angle = random.choice(ANGLES)
    light = random.choice(LIGHTS)
    prop = random.choice(PROPS)
    tone = random.choice(TONES)
    if kind == "person":
        if mode == "hand":
            act = random.choice(HAND_ACTIONS)
            return (f"把产品置于{scene}，画面中加入人物局部：{act}，采用{angle}，"
                    f"搭配{prop}环境点缀，光线为{light}，整体{tone}，手部不遮挡产品正面")
        pose = random.choice(PERSON_POSES)
        return (f"把产品置于{scene}，{pose}，衣着简约纯色无品牌图案，采用{angle}，"
                f"搭配{prop}环境点缀，光线为{light}，整体{tone}，"
                f"人物仅作陪衬、产品完整清晰")
    return (f"把产品置于{scene}，采用{angle}，自然搭配{prop}作为环境点缀，"
            f"光线为{light}，整体{tone}，背景、道具、视角、光向和色调都与参考图明显不同")


def _make_builtin(kind, count, mode, avoid, chosen):
    out = []
    for _ in range(max(0, int(count or 0))):
        desc = ""
        for _try in range(80):
            cand = _builtin_desc(mode, kind)
            if _accept(cand, avoid, chosen + out, min_len=25, max_len=300, sim_limit=0.55):
                desc = cand
                break
        if not desc:
            desc = _builtin_desc(mode, kind)
        out.append(_to_item(desc, "builtin", person=(kind == "person"),
                            person_mode=(mode if kind == "person" else "off")))
    return out


def builtin_prompts(n, avoid=None, title="", person_mode="off"):
    """内置模板生成 n 条互不重复的提示词，返回 [{prompt, desc, source, person}]。
    人物模式下：前 (n-人物张数) 条为纯商品静物，后若干条为人物使用图。"""
    n = max(1, min(9, int(n or 1)))
    avoid = [str(x) for x in (avoid or []) if str(x or "").strip()]
    mode = normalize_person_mode(person_mode)
    k = person_count_for(n, mode)
    out = _make_builtin("still", n - k, "off", avoid, [])
    if k:
        out += _make_builtin("person", k, mode, avoid, out)
    return out


# ---------------------------------------------------------------- 文本模型
def _ai_still_prompt(title, n, avoid):
    lines = [
        "你是电商视觉摄影指导。我要用图生图模型为下面这个商品生成 %d 张纯商品静物的带货图文配图，"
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
        "3. 真实生活化场景、干净整洁、适合竖屏 9:16 构图，产品是唯一主体；"
        "画面中不出现人物、手部或身体任何部位。",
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


def _ai_person_prompt(title, n, avoid, mode):
    if mode == "hand":
        how = ("画面中只出现人物的手部/手腕/小臂局部，正在拿着、打开、试用或展示这个商品；"
               "绝对不要出现人脸、头部、肩膀、躯干等身体其他部位。"
               "如果商品是多件组合装（多瓶/多袋/多盒），手部只轻扶整组产品或在旁指向展示，"
               "不要把其中一件单独拿出来。"
               "描述里只写手部局部的动作和场景，不要写人物穿着、身材、表情、发型，"
               "也不要写「人物站在/坐在/走进某处」这类会带出整个人物的写法。")
    else:
        how = ("画面中出现一位普通人（年轻男女皆可，衣着简约纯色、无品牌图案），以侧身、背影或半身入镜，"
               "自然地拿着或使用这个商品；不要出现正脸特写，不要看镜头，五官不清晰。")
    lines = [
        "你是电商视觉摄影指导。我要用图生图模型为下面这个商品生成 %d 张「有真人出镜使用」的"
        "带货图文配图，模型会严格保留商品本体、只更换拍摄画面。" % n,
    ]
    if title:
        lines.append("商品：%s" % title)
    lines += [
        "出镜方式：%s" % how,
        "请给出 %d 条互相差异明显的画面描述，每条只写：场景环境、人物出镜部位/姿态与使用动作、"
        "道具搭配、拍摄视角与构图、光线、色调氛围、画面风格。" % n,
        "不要写保留商品外观之类的要求（系统会统一加），不要写文字/水印相关要求，不要写产品参数和功效。",
        "硬性要求：",
        "1. 每条 60~150 个字，具体可拍，不要空话。",
        "2. %d 条之间场景环境、人物姿态或手部动作、拍摄视角、光线方向、色调氛围至少 4 项明显不同，"
        "不要用同一套布景换个说法。" % n,
        "3. 人物动作要符合这个商品的日常真实用法，但只写简单动作（拿在手里、托着、握着、轻按泵头或瓶盖、"
        "举起展示、递向镜头、轻放在台面上等），不要编造额外工具（刷子、锡纸、碗碟、调色碗、剪刀等）"
        "和分步骤操作流程，不要描述使用后的效果；自然克制、生活化、不夸张；产品完整可见且不被手部遮挡。",
        "4. 画面里只保留产品和参考图原有配件，不要新增其他容器、工具或产品；真实生活化场景、干净整洁、"
        "适合竖屏 9:16 构图，产品是画面主体，人物只作陪衬。",
        "5. 不要写具体明星/网红/真实身份，不要出现品牌名、促销文字、价格、医疗或夸大功效用语，"
        "不要写使用效果承诺。",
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


def build_prompts(cfg, prod_dir, pid, n, avoid=None, log=print, person=None):
    """为一个商品生成 n 条互不相同的图生图提示词。
    返回 [{prompt, desc, source, person}]：source=ai（文本模型）/ builtin（内置模板兜底）。
    person：off / hand / person；默认读 cfg["image_ai"]["person_mode"]。
    人物模式下：先出纯商品静物（n-k 条），再出人物使用图（k 条，约一半）。"""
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
    ia = (cfg or {}).get("image_ai") or {}
    mode = normalize_person_mode(person if person is not None else ia.get("person_mode"))
    k = person_count_for(n, mode)
    ai = (cfg or {}).get("ai") or {}
    out = []
    if ai and ai.get("enabled") is not False:
        timeout = int(ai.get("timeout") or 60) + 15

        def _ai_batch(prompt, need, is_person):
            got = []
            if need <= 0:
                return got
            try:
                txt = knowledge_gen._call_ai(ai, prompt, timeout=max(30, timeout))
            except Exception as e:
                if log:
                    log(f"    [AI提示词] 文本模型生成失败（{str(e)[:140]}）")
                return got
            for raw in _extract_strings(txt):
                desc = _clean_desc(raw)
                min_len = 35 if is_person else 25
                if _accept(desc, avoid, out + got, min_len=min_len):
                    got.append(_to_item(desc, "ai", person=is_person,
                                        person_mode=(mode if is_person else "off")))
                if len(got) >= need:
                    break
            return got

        out.extend(_ai_batch(_ai_still_prompt(title, n - k, avoid), n - k, False))
        if k > 0:
            used = avoid + [x["desc"] for x in out]
            out.extend(_ai_batch(_ai_person_prompt(title, k, used, mode), k, True))
        if log and len(out) < n:
            log(f"    [AI提示词] 文本模型给出 {len(out)}/{n} 条可用描述，其余用内置模板补齐")
    if len(out) < n:
        got_person = sum(1 for x in out if x.get("person"))
        got_still = len(out) - got_person
        need_still = max(0, (n - k) - got_still)
        need_person = max(0, k - got_person)
        if need_still:
            out.extend(_make_builtin("still", need_still, "off", avoid, out))
        if need_person:
            out.extend(_make_builtin("person", need_person,
                                     mode if mode != "off" else "hand", avoid, out))
    # 顺序：纯商品静物在前、人物使用图在后（不足时同上补齐）
    stills = [x for x in out if not x.get("person")]
    persons = [x for x in out if x.get("person")]
    return (stills + persons)[:n]
