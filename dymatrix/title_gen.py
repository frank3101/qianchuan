# -*- coding: utf-8 -*-
"""作品文案生成：标题 + 话题种子（无简介正文）。
千川标题框上限 55 字（标题+话题合计），故 标题+话题 总长控制在 45 字内。

设计原则（按用户要求）：
  · 内容由 AI 依据「商品本身的信息」现场创作，不用固定模板套；
  · 标题要勾人，但**不许出现品牌名、价格、促销词**；
  · 话题给 8 个相关种子词，交给发布页按「播放量」挑最热的 5 个；
  · 未配置 AI（或调用失败）时才用本地组合引擎兜底，并且会避开重复。

对外：
  generate_content(cfg, pid) -> {"title","desc","tag_seeds","engine"}
  generate(cfg, product_title) -> (title, ["#标签"...])   兼容旧调用
"""
import hashlib
import json
import os
import random
import re
import urllib.error
import urllib.request

import app_settings

DESC_LIMIT = 30          # 抖音作品标题上限
QC_BUDGET = 45           # 千川标题+话题总长预算（55 上限留余量）
BODY_MAX = 300           # 正文里留给简介的字数余量
SEED_COUNT = 8

# 营销噪音：这些词一律不进文案
NOISE = re.compile(
    r"(预售|新品|包邮|爆款|网红同款|抖音同款|官方旗舰店|旗舰店|专柜正品|正品|"
    r"厂家直销|限时|秒杀|特价|清仓|直播间|小黄车|同款|现货|"
    r"【[^】]*】|\[[^\]]*\]|\([^)]*\)|（[^）]*）|「[^」]*」)")
# 价格与促销数字
PRICE = re.compile(
    r"([¥￥$]\s*\d+([.,]\d+)?|\d+([.,]\d+)?\s*元|拍\d+发\d+|"
    r"到手价\s*\d+|\d+\.\d+|\d+折)")
# 品牌/货号类拉丁串（VANPSAO、CB020、L4476345、bd1424-8）
BRAND_CODE = re.compile(r"[A-Za-z]{2,}[\d\-]*|[\d]{2,}[A-Za-z]{2,}[\d\-]*")

# 品类知识库：品类名 / 量词 / 话题种子 / 使用场景 / 卖点属性
CATS = [
    {"kw": ["卫裤", "运动裤", "休闲裤", "长裤", "裤子", "裤"],
     "name": "休闲裤", "unit": "条",
     "seeds": ["男士穿搭", "休闲裤", "秋冬穿搭", "显腿长", "男生日常", "运动风",
               "百搭单品", "小个子穿搭"],
     "scene": ["上班通勤", "周末出门", "居家躺着", "运动遛弯"],
     "attr": ["宽松", "显瘦", "加绒", "直筒"]},
    {"kw": ["卫衣"], "name": "卫衣", "unit": "件",
     "seeds": ["卫衣穿搭", "秋冬穿搭", "男生穿搭", "休闲风", "学生党穿搭",
               "加绒卫衣", "百搭上衣", "减龄穿搭"],
     "scene": ["早晚温差大的秋天", "上课通勤", "约会逛街", "出门买咖啡"],
     "attr": ["加绒", "宽松", "百搭", "加厚"]},
    {"kw": ["T恤", "t恤", "打底"], "name": "打底衫", "unit": "件",
     "seeds": ["秋冬穿搭", "保暖内搭", "男士穿搭", "打底衫", "基础款",
               "内搭推荐", "秋冬必备", "平价穿搭"],
     "scene": ["降温的第一天", "穿外套的里面", "办公室空调房", "早上赶时间"],
     "attr": ["加绒", "加厚", "亲肤", "长袖"]},
    {"kw": ["咖喱"], "name": "咖喱粉", "unit": "袋",
     "seeds": ["宝宝辅食", "儿童辅食", "咖喱饭", "在家做饭", "快手菜",
               "母婴好物", "辅食教程", "厨房好物"],
     "scene": ["给娃做晚饭", "周末在家做饭", "孩子挑食的时候", "下班快手菜"],
     "attr": ["不辣", "配料干净", "果蔬"]},
    {"kw": ["帽"], "name": "棒球帽", "unit": "顶",
     "seeds": ["棒球帽", "帽子推荐", "显脸小", "大头围帽子", "男生穿搭",
               "遮阳帽", "配饰分享", "穿搭小心机"],
     "scene": ["没洗头出门", "太阳大的中午", "周末出游", "搭配外套"],
     "attr": ["加大版", "硬顶", "显脸小", "遮阳"]},
    {"kw": ["毛巾", "水巾", "浴巾", "洗脸巾"], "name": "小毛巾", "unit": "条",
     "seeds": ["母婴好物", "宝宝用品", "新生儿用品", "待产包", "婴儿洗护",
               "宝妈日常", "育儿好物", "宝宝护理"],
     "scene": ["给宝宝擦脸擦手", "洗澡之后", "喂奶溢奶的时候", "出门装在包里"],
     "attr": ["纯棉", "亲肤", "柔软", "吸水"]},
    {"kw": ["围兜", "口水巾"], "name": "围兜", "unit": "个",
     "seeds": ["母婴好物", "宝宝吃饭", "辅食工具", "待产包", "育儿好物",
               "宝宝用品", "新手妈妈", "宝宝日常"],
     "scene": ["宝宝吃辅食", "喂饭的时候", "出门吃饭", "刚加辅食那阵子"],
     "attr": ["防水", "好清洗", "柔软"]},
    {"kw": ["身体乳", "素颜霜", "面霜", "精华", "水乳", "护肤"], "name": "身体乳",
     "unit": "瓶",
     "seeds": ["身体护理", "秋冬护肤", "干皮救星", "护肤日常", "平价护肤",
               "身体乳推荐", "好皮肤养成", "换季护肤"],
     "scene": ["洗完澡的晚上", "换季皮肤干痒", "早上出门前", "空调房里"],
     "attr": ["滋润", "不油腻", "好吸收", "大瓶"]},
    {"kw": ["风衣", "外套", "大衣"], "name": "外套", "unit": "件",
     "seeds": ["秋冬穿搭", "风衣穿搭", "通勤穿搭", "气质穿搭", "外套推荐",
               "显高穿搭", "早秋穿搭", "职场穿搭"],
     "scene": ["早晚凉的中午", "上班通勤", "约会", "出差"],
     "attr": ["显瘦", "垂感", "百搭", "两穿"]},
    {"kw": ["针织", "毛衣", "毛衫", "开衫"], "name": "针织衫", "unit": "件",
     "seeds": ["针织衫", "秋冬穿搭", "温柔风", "毛衣穿搭", "内搭推荐",
               "气质穿搭", "显瘦上衣", "秋冬必备"],
     "scene": ["降温天", "办公室", "约会", "拍照片"],
     "attr": ["柔软", "显瘦", "不扎人", "百搭"]},
    {"kw": ["牛仔"], "name": "牛仔裤", "unit": "条",
     "seeds": ["牛仔裤", "显瘦穿搭", "秋冬穿搭", "直筒裤", "百搭单品",
               "腿粗穿搭", "小个子穿搭", "裤子推荐"],
     "scene": ["日常通勤", "周末逛街", "拍照出片", "约会"],
     "attr": ["直筒", "显瘦", "高腰", "做旧"]},
    {"kw": ["羽绒", "棉服", "棉衣"], "name": "羽绒服", "unit": "件",
     "seeds": ["羽绒服", "保暖穿搭", "过冬必备", "显瘦穿搭", "秋冬外套",
               "北方过冬", "通勤穿搭", "保暖好物"],
     "scene": ["零下的早上", "骑车上班", "回老家过年", "下雪天"],
     "attr": ["轻薄", "保暖", "显瘦", "不臃肿"]},
    {"kw": ["鞋", "靴"], "name": "鞋子", "unit": "双",
     "seeds": ["鞋子推荐", "百搭鞋款", "秋冬穿搭", "通勤鞋", "显腿长",
               "平底鞋", "穿搭分享", "鞋子上新"],
     "scene": ["每天通勤走很多路", "搭配裙子裤子", "逛街一整天", "上班站着"],
     "attr": ["软底", "不磨脚", "百搭", "显腿长"]},
    {"kw": ["包"], "name": "包", "unit": "个",
     "seeds": ["包包推荐", "通勤包", "百搭包包", "小包", "穿搭分享",
               "上班背什么", "学生党", "大容量"],
     "scene": ["上班通勤", "周末出门", "旅行", "约会"],
     "attr": ["大容量", "轻便", "百搭", "多层"]},
    {"kw": ["裙"], "name": "半身裙", "unit": "条",
     "seeds": ["半身裙", "显瘦穿搭", "秋冬穿搭", "梨形身材", "通勤穿搭",
               "裙子推荐", "显高穿搭", "气质穿搭"],
     "scene": ["上班", "约会", "逛街", "拍照"],
     "attr": ["显瘦", "垂感", "高腰", "百搭"]},
    {"kw": ["套", "家居服", "睡衣"], "name": "家居服", "unit": "套",
     "seeds": ["家居服", "居家好物", "秋冬保暖", "睡衣推荐", "居家穿搭",
               "提升幸福感", "送妈妈", "舒服到不想脱"],
     "scene": ["下班回家", "周末宅家", "冬天睡觉", "视频通话"],
     "attr": ["加厚", "柔软", "不勒", "保暖"]},
    {"kw": ["神器", "专用扑", "涂抹刷", "收纳", "架", "器"], "name": "小工具",
     "unit": "个",
     "seeds": ["生活小妙招", "居家好物", "实用好物", "懒人神器", "收纳",
               "提升幸福感", "居家必备", "生活好物"],
     "scene": ["每天收拾的时候", "一个人住", "家里乱糟糟", "打扫卫生"],
     "attr": ["省事", "好用", "不脏手", "便携"]},
]

FALLBACK_CAT = {"name": "好物", "unit": "个",
                "seeds": ["好物分享", "生活好物", "实用好物", "居家好物",
                          "提升幸福感", "日常分享", "平价好物", "必买清单"],
                "scene": ["日常生活", "家里", "上班", "出门"],
                "attr": ["实用", "好用", "方便"]}

# 标题/正文句式（仅本地兜底引擎使用；AI 可用时不走这里）
TITLE_TPL = [
    "{scene}，我现在只认这个{attr}{name}",
    "{attr}{name}，{scene}终于不用将就了",
    "谁懂啊，{scene}真的需要一个{attr}{name}",
    "{scene}救星，{attr}{name}用了一个月",
    "别再凑合了，{scene}换个{attr}{name}",
    "{scene}回来第一件事，就是找这个{attr}{name}",
    "{attr}{name}，我愿称之为{scene}标准答案",
    "被{scene}烦到不行，直到遇到这个{attr}{name}",
]
DESC_TPL = [
    "以前{scene}总是将就，现在有它，{attr}这点很看得见，用完顺手一放就行，"
    "{scene}轻松不少。",
    "{scene}最怕麻烦，这个东西上手就会用，{attr}又{attr2}，"
    "用完直接收起来，不用再折腾。",
    "买之前没抱期待，{scene}用下来发现离不开，{attr}做得比想象中扎实，"
    "日常用完全够。",
    "{scene}，它真能解决点问题，{attr}、{attr2}都做到了，"
    "用一次就明白为什么这么多人推。",
]


# ---------------------------------------------------------------- 清洗
def clean_title(t):
    t = NOISE.sub(" ", t or "")
    t = re.sub(r"[/\\|]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def strip_brand(t):
    """去掉品牌前缀 / 英文货号 / 店铺名，保留商品本身描述"""
    t = t or ""
    # "VANPSAO/梵奥冬季…"、"西子/…" 这种「前缀+斜杠」
    t = re.sub(r"^[^\u4e00-\u9fa5]{0,20}[/／]\s*", " ", t)
    t = re.sub(r"^[\u4e00-\u9fa5A-Za-z0-9&·]{1,12}[/／]\s*", " ", t)
    # 品牌代码 / 英文名
    t = BRAND_CODE.sub(" ", t)
    # 店铺后缀
    t = re.sub(r"(旗舰店|专营店|专卖店|官方店|工厂店|严选|优选|●|·)", " ", t)
    t = re.sub(r"&", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    # 中文品牌名：紧跟在开头的 2-5 个汉字，后面直接接季节/款式/人群词
    t = re.sub(
        r"^[\u4e00-\u9fa5]{2,5}\s*(?=(?:\d{4}|秋冬|冬季|春夏|春季|夏季|秋|冬|"
        r"新款|加绒|加厚|男士|女士|儿童|婴儿|宝宝|复古|精梳|纯棉|美式|韩版|"
        r"极简|运动|休闲|半硬|硬挺|加大|宽松|高腰|显瘦|可|精|新))",
        "", t)
    return re.sub(r"\s+", " ", t).strip(" -—_,，。!！")


def strip_price(t):
    return re.sub(r"\s+", " ", PRICE.sub(" ", t or "")).strip()


def brief_of(title):
    """给 AI 看的商品信息（已净化）"""
    t = strip_price(strip_brand(clean_title(title)))
    return t.strip(" -—_,，。")


def pick_cat(title):
    t = brief_of(title)
    best = None
    for c in CATS:
        for kw in c["kw"]:
            if kw in t:
                if best is None or len(kw) > best[0]:
                    best = (len(kw), c)
    return best[1] if best else FALLBACK_CAT


def attrs_of(title, cat):
    t = brief_of(title)
    got = [a for a in cat.get("attr", []) if a in t]
    for a in ("加绒", "加厚", "纯棉", "长袖", "加大", "显瘦", "百搭", "防水",
              "保暖", "亲肤", "宽松", "高腰"):
        if a in t and a not in got:
            got.append(a)
    return got or cat.get("attr", ["实用"])


def subject(t):
    """商品短标题用：修饰词+品类（≤10字）"""
    cat = pick_cat(t)
    attrs = attrs_of(t, cat)
    return (attrs[0] if attrs else "") + cat["name"]


def build_tags(title, n=5):
    """仅本地兜底用：品类种子取满 n 个"""
    cat = pick_cat(title)
    out = []
    for s in cat["seeds"] + FALLBACK_CAT["seeds"]:
        tag = "#" + s
        if tag not in out:
            out.append(tag)
        if len(out) >= n:
            break
    return out[:n]


# ---------------------------------------------------------------- 本地引擎
def _seed_num(pid, salt=""):
    h = hashlib.md5(f"{pid}|{salt}".encode()).hexdigest()
    return int(h[:8], 16)


def compose_local(pid, title):
    """无 AI 时的兜底：按商品属性组合，同商品稳定、不同商品不同"""
    cat = pick_cat(title)
    attrs = attrs_of(title, cat)
    rnd = random.Random(_seed_num(pid))
    scene = rnd.choice(cat["scene"])
    tpl = rnd.choice(TITLE_TPL)
    name = cat["name"]
    title_out = tpl.format(scene=scene, attr=attrs[0], name=name)[:DESC_LIMIT]
    seeds = list(cat["seeds"])
    rnd.shuffle(seeds)
    return {"title": title_out, "desc": "",
            "tag_seeds": seeds[:SEED_COUNT], "engine": "local"}


# ---------------------------------------------------------------- AI 引擎
PROMPT = """你是抖音带货短视频的文案策划，最擅长写让人愿意点开、看完就想买的文案。
商品原始信息（已去掉品牌名和价格）：{brief}
品类：{cat}；可以强调的属性：{attrs}

请现场创作，不要套用固定句式：
1) title：作品标题，12-{title_max}个字（越短越有力）。要有钩子——用具体场景、人群、
   痛点或反差抓人；口语化、像真人说话；禁止出现品牌名/店铺名/价格/促销词
   （如"官方、旗舰、正品、包邮、秒杀"）以及价格暗示词（"性价比、划算、便宜、优惠、
   白菜价"）；不要 emoji、引号、书名号、话题符号；不要堆规格参数；结尾别用"好物分享"这类空话。
2) tag_seeds：{seed_count}个中文短词，2-4 个字（超过 4 个字的话题会挤占标题空间，不要给长的），
   不带 # 号。必须和这个商品强相关，优先选抖音上"用的人多的大话题"
   （品类大词、人群词、场景词），不要品牌名，不要宽泛到没意义的词（如"生活""日常"
   单独一个词），也不要同义重复；每个词都要是抖音上真实存在、一搜就能搜到的话题，不要自己造词。

只输出一行 JSON，不要任何解释：
{{"title":"","tag_seeds":["",""]}}"""


def _ai_call(ai, prompt, timeout):
    key = (ai.get("api_key") or "").strip()
    base = (ai.get("api_base") or "").strip().rstrip("/")
    if not base:
        raise RuntimeError("未配置 AI 接口地址")
    body = json.dumps({
        "model": ai.get("model") or "deepseek-chat",
        "messages": [
            {"role": "system",
             "content": "你只输出 JSON，不要解释，不要 markdown 代码块。"},
            {"role": "user", "content": prompt},
        ],
        "temperature": float(ai.get("temperature") or 1.0),
    }, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(base + "/chat/completions", data=body,
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", "ignore")
        except Exception:
            pass
        hint = {
            401: "Key 无效或已删除，请重新创建",
            402: "接口余额不足：给平台充值，或改用免费的智谱 GLM-4.7-Flash",
            403: "无权限：检查 Key 是否开通了该模型",
            404: "接口地址或模型名不对（地址要以 /v1 这类版本号结尾）",
            429: "请求太频繁被限流，等几秒再试",
        }.get(e.code, "接口返回异常")
        raise RuntimeError(f"[{e.code}] {hint} {raw[:160]}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"连不上接口：{e.reason}") from None
    txt = data["choices"][0]["message"]["content"]
    return _extract_json(txt)


def _scrub(text, cfg_content):
    t = (text or "").strip().strip('"“”\'')
    if cfg_content.get("no_price", True):
        t = strip_price(t)
    if cfg_content.get("no_brand", True):
        t = strip_brand(t)
    t = re.sub(r"[#＃]", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _used_path():
    return os.path.join(app_settings.data_dir(), "used_copy.json")


def _load_used():
    try:
        return json.load(open(_used_path(), encoding="utf-8"))
    except Exception:
        return []


def _push_used(rec):
    data = _load_used()
    data.append(rec)
    try:
        with open(_used_path(), "w", encoding="utf-8") as f:
            json.dump(data[-400:], f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _extract_json(txt):
    """从模型回复里抠出 JSON。模型常带 markdown、中文引号、尾逗号、裸换行，
    逐个 '}' 位置尝试解析，能修的都修一遍。"""
    t = (txt or "").strip()
    t = re.sub(r"^```[a-zA-Z]*|```$", "", t, flags=re.M).strip()
    start = t.find("{")
    if start < 0:
        raise RuntimeError("AI 回复里没有 JSON")
    tail = t[start:]
    ends = [i + 1 for i, ch in enumerate(tail) if ch == "}"]
    for end in reversed(ends):
        cand = tail[:end]
        for fix in (
            lambda s: s,
            lambda s: re.sub(r",\s*([}\]])", r"\1", s),
            lambda s: re.sub(r"[\x00-\x1f]", " ", s),
            lambda s: re.sub(r"[\u201c\u201d]", "'", s),
        ):
            try:
                obj = json.loads(fix(cand))
                if isinstance(obj, dict):
                    return obj
            except Exception:
                continue
    raise RuntimeError("AI 回复的 JSON 无法解析")


def _ai_generate(ai, prompt, timeout):
    """主模型失败（限流/无权限/不存在/JSON 坏了）自动换备用模型"""
    models = [ai.get("model") or "glm-4.5-flash"]
    for m in (ai.get("fallback_models") or []):
        if m and m not in models:
            models.append(m)
    last = None
    for m in models:
        one = dict(ai)
        one["model"] = m
        for attempt in range(2):
            p = prompt
            if attempt:
                p += ("\n注意：直接输出一段合法 JSON，不要在字符串里用中文引号，"
                      "不要换行，不要代码块标记。")
                one["temperature"] = 0.4
            try:
                obj = _ai_call(one, p, timeout)
                if m != models[0]:
                    print(f"    [AI] 主模型不可用，已切到 {m}")
                return obj
            except Exception as e:
                last = e
                msg = str(e)
                soft = any(k in msg for k in ("429", "403", "404", "连不上",
                                              "1305", "访问量过大", "JSON",
                                              "timed out", "timeout",
                                              "Timeout"))
                if not soft:
                    raise
                if attempt == 0:
                    __import__("time").sleep(2.0)
    raise last


def _fit_qc(result, tag_count=5, budget=QC_BUDGET, title_cap=DESC_LIMIT):
    """把 标题 + #话题 总长压进千川预算（默认 45 字，55 上限留余量）。
    发布时实际选中的话题可能是 8 个种子里的任意 5 个，
    所以按「最长的 5 个话题」做最坏情况估算。"""
    title = (result.get("title") or "").strip()
    seeds = [s for s in (result.get("tag_seeds") or []) if s]
    lens = sorted((len(s) + 1 for s in seeds), reverse=True)[:tag_count]
    worst = sum(lens)
    max_title = min(title_cap, budget - worst)
    if max_title < 8:
        max_title = 8  # 标题至少保 8 字，宁可超预算也不能没标题
    if len(title) > max_title:
        cut = title[:max_title]
        # 尽量在标点处断句，别把词切一半
        for p in ("，", "。", "？", "！", "；", "、"):
            i = cut.rfind(p)
            if i >= max_title - 6:
                cut = cut[:i]
                break
        title = cut.rstrip("，。？！；、 　")
    result["title"] = title
    result["tag_seeds"] = seeds
    result["qc_len"] = len(title) + worst
    return result


def generate_content(cfg, pid, product_title=None, allow_local=True):
    """主入口：AI 优先生成；返回 dict(title, desc, tag_seeds, engine)"""
    import product_meta
    meta = product_meta.get(cfg, pid) if product_title is None else \
        {"title": product_title}
    raw = (meta.get("title") or "").strip()
    if not raw or raw.isdigit():
        # 没有真实商品标题：AI 只会拿到一串编号瞎编（堵车/神器之类不相关文案）
        raise RuntimeError("商品缺标题，拒绝生成瞎编文案；"
                           "请先在商品池跑「📝 补充标题」再生成文案")
    brief = brief_of(raw) or raw or str(pid)
    cat = pick_cat(brief)
    attrs = attrs_of(brief, cat)
    content_cfg = cfg.get("content") or {}
    ai = cfg.get("ai") or {}

    prompt = PROMPT.format(
        brief=brief, cat=cat["name"], attrs="、".join(attrs[:4]),
        title_max=int(content_cfg.get("title_max_len", 20)),
        seed_count=int(content_cfg.get("tag_count", 5)) + 3,
    )

    used = {u.get("title") for u in _load_used() if u.get("title")}
    result = None
    if ai.get("enabled") and ai.get("api_base") and \
            (ai.get("api_key") or "ollama" in (ai.get("provider") or "")):
        for attempt in range(2):
            p = prompt
            if attempt and result:
                p += (f"\n注意：上一个标题「{result.get('title')}」已经用过，"
                      f"请换一个完全不同的切入角度和句式。")
            try:
                obj = _ai_generate(ai, p, int(ai.get("timeout") or 45))
                title = _scrub(obj.get("title"), content_cfg)
                seeds = [re.sub(r"^[#＃]", "", str(s)).strip()
                         for s in (obj.get("tag_seeds") or [])]
                seeds = [s for s in seeds if 2 <= len(s) <= 6]
                if not title or not seeds:
                    raise RuntimeError("AI 返回字段缺失")
                if title in used and attempt == 0:
                    result = {"title": title, "desc": "",
                              "tag_seeds": seeds, "engine": "ai"}
                    continue
                result = {"title": title, "desc": "",
                          "tag_seeds": seeds, "engine": "ai"}
                break
            except Exception as e:
                print(f"[warn] AI 文案生成失败: {e}")
                break

    if not result:
        if not allow_local:
            raise RuntimeError("AI 未配置或调用失败")
        result = compose_local(pid, brief)

    # 话题种子补齐到 8 个（保证发布页有得挑）
    seeds = []
    for s in result["tag_seeds"] + cat["seeds"] + FALLBACK_CAT["seeds"]:
        s = s.strip().lstrip("#")
        if s and s not in seeds:
            seeds.append(s)
    result["tag_seeds"] = seeds[:max(SEED_COUNT, 6)]
    # 标题+话题 总长压进千川预算（默认 45 字）
    _fit_qc(result, tag_count=int(content_cfg.get("tag_count", 5)),
            budget=int(content_cfg.get("qc_budget", QC_BUDGET)))
    result["brief"] = brief
    result["cat"] = cat["name"]
    _push_used({"pid": str(pid), "title": result["title"],
                "ts": __import__("time").strftime("%Y-%m-%d %H:%M:%S")})
    return result


def generate(cfg, product_title):
    """兼容旧接口：返回 (标题, ["#话题"...])，话题为种子词（发布时按热度再选）"""
    r = generate_content(cfg, str(product_title)[:20], product_title=product_title)
    n = int((cfg.get("content") or {}).get("tag_count", 5))
    tags = ["#" + s.replace(" ", "") for s in r["tag_seeds"][:n]]
    return r["title"], tags


if __name__ == "__main__":
    cfg = app_settings.load_config()
    demos = [
        "3517603590359366220",
        "VANPSAO/梵奥冬季加绒加厚长袖T恤男士圆领休闲保暖卫衣百搭打底",
        "博士先生【配料干净】儿童果蔬咖喱粉宝宝不辣泰式正宗咖喱家用调料",
        "硬挺有型！大头可戴！半硬顶磨毛棒球帽加大版遮阳显脸小加宽帽檐",
        "秋冬加绒棉质新款青少年美式重磅三条杠运动卫裤宽松直筒百搭裤子",
    ]
    for d in demos:
        r = generate_content(cfg, d if d.isdigit() else "demo" + d[:6], product_title=d)
        print(f"\n[{r['engine']}/{r['cat']}] {r['title']}  "
              f"({len(r['title'])}字, 标题+话题最坏 {r.get('qc_len')} 字)")
        print("  种子:", " ".join(r["tag_seeds"]))
