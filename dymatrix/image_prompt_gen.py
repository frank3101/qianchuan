# -*- coding: utf-8 -*-
"""带货图文 AI 提示词自动生成（让每张 AI 商品图场景/构图/光线都不一样，尽量不像模板）。

做法：
  - 每次生成一批 AI 商品图前，用已配置的文本模型（settings.ai）按商品标题
    现写 n 条「画面描述」（场景环境 / 道具搭配 / 拍摄视角构图 / 光线 / 色调氛围 / 风格），
    每条外面统一套固定「保真前缀 + 质量后缀」：
      前缀：严格保留参考图产品本体/款式/颜色/材质/标识/细节，不得改变外观、增减部件
      后缀：画面干净真实、商业摄影质感、不出现文字/水印/边框/拼贴/二维码/品牌 logo
    这样模型只负责「换画面」，商品保真和合规约束由代码兜底。
  - 随机性：每批给文本模型发一张「创作种子」——每条随机分配不同的主题、场景类型、
    时段天气、镜头构图、主色氛围、点缀道具、细节灵感（人物模式下还有人物方向），
    并用更高的采样温度（约 0.95）生成；要求每条开头句式不同、禁止万能布景和空泛套话。
    文本模型返回不足时再补请求一次，还不够才用内置模板补齐。
  - 「人物出镜」（image_ai.person_mode，默认 hand）：
      off    纯商品静物（不出现任何人物）；
      hand   每批约一半为「手部局部出镜使用商品」（手/手腕/小臂，不露脸）；
      person 每批约一半为「真人侧身/背影/半身出镜使用商品」（不露正脸、不看镜头）；
    人物图放在纯商品图之后；人物只作陪衬，提示词强约束不遮挡商品、不露正脸、
    五指完整比例正常、不写功效承诺；人物图多套一条 PERSON_RULES 规则。
  - 同一批 n 条之间、以及与这个商品历史用过的描述之间都做 2-gram Jaccard 查重
    （阈值 0.46，越严越不重复）。
  - 内置兜底模板：大容量池（场景 48 / 视角 16 / 光线 16 / 道具 42 / 色调 18 /
    细节 18）+ 多套句式随机混排 + 同批各要素尽量不重复抽取，避免所有描述一个腔调。
  - 用过的描述会记到 ai_images/_manifest.json 的 prompt_history（按商品），
    后续批次自动避开，越用场景越不重复。
"""
import functools
import json
import os
import random
import re

import knowledge_gen
import product_meta

FIDELITY = ("基于输入的产品参考图重新拍摄生成一张电商产品图，严格保留参考图中产品的本体、"
            "款式造型、颜色、材质纹理、标识位置和核心卖点细节，不得改变产品外观、不得增减部件；")
PACK_RULE = ("若参考图是多件组合装（多瓶/多袋/多盒），须完整保留全部件数与组合样式，"
             "不得拆成单件或只画其中一部分。")
PERSON_PACK_RULE = "人物出镜时也只能整体托住或轻扶整组产品，不得只画或只拿其中单件。"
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
STILL_RULES = ("纯静物摄影，画面中只有产品与静物道具：产品独立摆放在台面、托盘或开阔平面上，"
               "周围没有任何人、手、手指、手腕、手臂、脸部、身体部位、模特或人像海报。")
STILL_TAIL = " 这张图是纯静物商品图：画面里只有产品和静物道具，没有人、手、手指或人像。"

_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u2B00-\u2BFF]")
_QUOTES_RE = re.compile(r"[“”\"'‘’「」『』《》【】]")
_BAD_WORDS = [
    "治疗", "疗效", "处方", "偏方", "用药", "吃药", "药品", "保健",
    "药水", "药膏", "药瓶", "药液", "药剂", "中药", "西药",
    "理财", "投资", "赚钱", "贷款", "秒杀", "包邮", "促销", "优惠", "折扣",
    "100%", "百分之百", "绝对", "万能", "最好", "最强", "第一",
]

# ---- 内置多样化要素池（数量尽量大、具体可拍、彼此不重复） ----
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
    "浴室白色洗手台面，镜子边缘凝着薄薄水汽，旁边摆着叠好的毛巾",
    "傍晚的窗边飘台，窗外是虚化的城市灯光",
    "复古水磨石台面，旁边放着一块折叠的格子布和藤编小篮",
    "户外露营折叠桌，背景是虚化的树林与帐篷",
    "厨房燃气灶旁的台面，锅里冒着热气，旁边是木质锅铲",
    "床头柜上，旁边有暖光小台灯与一本翻开的书",
    "老式搪瓷白盘与深色胡桃木桌面，窗格影子斜落在桌角",
    "海边木栈道旁的长椅，远处是虚化的海面与浪花",
    "天台露台的小边桌，背景是傍晚渐变的天空与城市轮廓",
    "面包店木质展示台，背景是暖光玻璃柜与藤篮",
    "图书馆临窗长桌，桌角有一盏黄铜台灯和几本旧书",
    "深色岩板中岛台，冷调薄雾感光线与极简金属器皿",
    "玄关换鞋凳上的藤编托盘，背景是木衣架与帆布包",
    "洗衣房白色折叠台面，旁边是藤编收纳篮与插着小雏菊的玻璃瓶",
    "车里副驾座椅的皮革表面，午后阳光透过车窗落进来",
    "健身房瑜伽垫一角，旁边是运动水壶与叠好的毛巾",
    "花园红砖小径旁的铁艺小桌，周围是盛开的绣球花",
    "宠物窝旁的木地板，散落着毛线球与食盆",
    "极简浅灰影棚背景纸，无缝弧形背景，两侧柔光板",
    "复古红砖墙前的旧木箱，旁边有黑胶唱片与干花",
    "冬日窗台的针织毯上，旁边有一杯冒着热气的可可",
    "夏季泳池边的白色躺椅小桌，旁边是草编帽与柠檬水",
    "秋日公园长椅上的牛皮纸袋，周围落叶与暖阳",
    "便利店冷柜旁的金属货架台面，整齐排列着同色系物品",
    "民宿木质小圆桌，背景是白纱窗帘和干枝花瓶",
    "开放式厨房的早餐吧台，旁边有高脚凳与果盘",
    "书房飘窗的软垫上，旁边是一盆龟背竹与陶瓷杯",
    "手工陶艺工作室的长木桌，旁边有素坯陶罐与布料",
    "复古绿皮沙发前的矮几，背景是唱片机与落地灯",
    "雨后湿润的阳台栏杆边，玻璃上凝着细密水珠",
    "雪天木屋窗边的毛绒地毯，旁边是壁炉火光",
    "会议室浅色长桌一角，旁边有笔记本和玻璃水杯",
    "儿童房的矮书桌，背景是积木与绘本",
    "房车内的折叠小桌，窗外是公路与晚霞",
    "摄影棚浅木色阶梯上，产品摆在亚麻布上",
    "菜市场竹编摊位，旁边有当季蔬果与旧竹筐",
    "烘焙操作台的撒粉台面，旁边是木擀面杖和面粉",
    "茶室榻榻米上的黑漆茶盘，旁边是青瓷杯与线香",
    "黄昏的屋顶花园木平台，旁边有太阳能小灯与绿植",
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
    "贴近台面的超低视角，前景虚化道具，产品位于中景",
    "85mm 中长焦压缩背景，产品干净立于画面右侧三分线",
    "35mm 广角略仰拍，环境占画面六成",
    "自上而下 70 度高机位俯拍，产品位于对角线上",
    "侧逆光剪影角度，产品轮廓被勾亮",
    "贴近产品的 100mm 微距斜拍，背景化成奶油状虚化",
    "轻微倾斜的抓拍视角，像日常自然记录下的画面，构图松弛",
    "半俯拍俯身视角，镜头略高于桌面 30 厘米",
]
LIGHTS = [
    "清晨柔和自然窗光，冷调清新",
    "午后暖色侧逆光，带明显高光与阴影",
    "傍晚金色时刻暖光，长阴影",
    "室内影棚柔光箱均匀布光，浅色背景",
    "阴天漫射光，低对比度",
    "单侧硬光打亮主体，另一侧自然落影",
    "暖黄台灯局部照明，背景压暗",
    "窗边百叶窗光影，光斑斜落在台面上",
    "清晨逆光穿过纱帘，边缘有柔和光晕",
    "傍晚蓝调时刻的冷暖对比光，窗外微蓝室内暖黄",
    "正午顶光透过树叶缝隙，形成斑驳光点",
    "一盏复古钨丝灯泡自上方打下暖光",
    "闪光灯直打的复古胶片感，背景有清晰硬影",
    "烛光或小夜灯的摇曳暖光，四周略暗",
    "阴雨天的冷灰天光，玻璃反光柔和",
    "影棚环形灯正面均匀补光，产品细节清晰",
]
PROPS = [
    "新鲜香草", "粗陶餐具", "亚麻布", "木质托盘", "小碟蘸料", "简约玻璃杯",
    "藤编小篮", "干花小瓶", "折好的格子布", "木质砧板", "陶瓷小碗", "一片柠檬",
    "尤加利叶", "牛皮纸袋", "草编杯垫", "复古银勺", "粗麻餐垫", "手冲咖啡壶",
    "小盆多肉", "切开的无花果", "蜂蜡蜡烛", "铜制小秤", "搪瓷杯", "松果与干枝",
    "手工陶罐", "玻璃花瓶", "金属漏斗", "几本旧书", "一杯热茶", "针织毯",
    "竹蒸笼", "小石子", "贝壳", "松针枝", "柿子与枫叶", "青花小碟",
    "素色布巾", "干橙片", "木勺", "黄铜钥匙",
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
    "清晨冷白与浅蓝的清透色调",
    "夏日柑橘黄与草绿的明快色调",
    "傍晚橘粉与紫灰的温柔渐变",
    "深棕与琥珀的复古油润色调",
    "日系清新低对比，略带青绿",
    "北欧灰白与原木的冷静色调",
    "暖粉与奶杏的甜美柔和色调",
    "深海蓝与银灰的清冷质感",
    "秋日焦糖棕与橄榄绿的大地色调",
    "高饱和撞色的复古波普色调",
]
DETAILS = [
    "窗格投下的斜影", "玻璃上的细密水珠", "桌角散落的几片干花", "刚切开的柠檬截面",
    "布料的自然褶皱", "木纹与使用痕迹", "清晨的薄雾感", "金属器皿的细反光",
    "亚麻布的经纬纹理", "面包屑般的生活痕迹", "水汽在镜面留下的朦胧", "蜡烛熔化的一圈蜡油",
    "树叶缝隙的斑驳光点", "远处虚化的灯串", "书本翻开的毛边", "陶器的手工釉色",
    "冰饮杯壁的冷凝水", "牛皮纸的褶皱质感",
]
HAND_ACTIONS = [
    "一只手从画面右侧自然伸入，手指轻握产品中部，做拿起展示的动作",
    "双手在画面下方托着产品，一手扶稳、一手轻点产品正面做展示",
    "一只手握着产品、另一只手轻触瓶盖或开口处，像在展示产品细节",
    "一只手握住产品，手腕微微转向镜头，让产品正面完整朝向画面",
    "一只手刚把产品轻放在台面上，手指自然放松，像日常取用",
    "一只手从侧边拿着产品递向镜头，手指放松不遮挡产品正面",
    "双手掌心向上托着产品做展示，指甲干净整洁",
    "一只手轻扶产品立在台面上，另一只手在旁做轻轻摆放的动作",
    "一只手拿着产品靠近镜头，像正准备日常使用",
    "一只手从画面下方托起产品，拇指轻搭在产品侧面",
    "一只手轻捏产品边缘将其摆正，动作轻柔自然",
    "一只手把产品举到画面中部高度，五指自然张开托底",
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
    "一位男性侧身站在厨房水槽边，手里拿着产品，画面只到胸口以下",
    "一位女性侧身坐在飘窗边，双腿自然蜷起，手里拿着产品看向窗外",
    "一位男性蹲在露营桌旁整理物品，手里拿着产品，侧脸被帽子阴影遮住",
    "一位女性站在超市货架前，侧身伸手拿取产品，背影虚化不露正脸",
]

# ---- 给文本模型的随机「创作种子」池（每批随机抽样，条条方向不同） ----
SCENE_TYPES = [
    "居家餐桌", "厨房台面", "厨房灶台", "客厅茶几", "书房书桌", "卧室床头",
    "浴室洗手台", "阳台窗边", "咖啡馆", "面包店", "户外草地野餐", "露营营地",
    "海边", "天台露台", "花园庭院", "图书馆或书店", "极简影棚", "复古老房子",
    "玄关走廊", "洗衣房", "车内或后备箱", "健身房", "节日餐桌", "茶室",
    "民宿房间", "手工工作室", "超市或便利店", "菜市场",
]
THEMES = [
    "周末慢生活", "下班后的松弛时刻", "换季收纳", "早餐仪式感", "午后咖啡时间",
    "雨天宅家", "周末野餐计划", "旅途中行李一角", "运动后的补给", "深夜书房",
    "厨房小实验", "节日聚餐桌", "周末大扫除后的清爽", "换季新发现", "阳台小花园",
    "朋友来访前的准备", "一个人的安静下午", "清晨唤醒时刻",
]
TIMES = [
    "清晨", "上午", "正午", "午后", "傍晚金色时刻", "蓝调时刻", "夜晚暖灯",
    "雨天", "阴天", "雪天", "起雾的早晨", "夏夜", "秋日午后", "春日",
]
SHOT_STYLES = [
    "俯拍平铺", "45 度斜俯拍", "平视近景", "微距特写", "低角度仰拍",
    "长焦压缩背景", "广角带环境", "窗边侧逆光", "生活抓拍感", "对称居中构图",
    "三分线偏置构图", "前景遮挡框架构图", "大留白极简构图", "对角线构图",
]
COLOR_MOODS = [
    "奶油白暖调", "冷白清透", "低饱和莫兰迪", "胶片颗粒复古", "高对比黑白灰",
    "焦糖暖棕", "清新浅绿米白", "明亮蓝白", "柑橘黄与草绿", "橘粉与紫灰暮色",
    "深海蓝银灰", "大地棕与橄榄绿", "柔和奶杏粉", "日式侘寂素雅",
]
ACTION_DIRECTIONS = [
    "从画面侧上方伸入轻握产品", "双手从下方托住产品展示", "单手扶产品、另一手轻点正面",
    "把产品轻放回台面的一瞬间", "手拿产品稍微转向镜头", "手提产品包装一角展示",
    "掌心向上托起产品", "手指轻触产品顶部或瓶盖", "从画面右下角伸入拿起产品",
    "双手拿着产品在画面中部展示",
]
POSE_DIRECTIONS = [
    "侧身坐在桌边低头看产品", "背对镜头站在窗边", "半身入镜站在台面前",
    "侧身走过货架伸手拿取", "坐在沙发上翻看产品", "站在户外树荫下侧脸虚化",
    "蹲在露营桌旁整理产品", "靠在厨房中岛边拿着产品", "站在阳台栏杆旁侧身展示",
    "坐在床边把产品放在膝上",
]

# ---- 品类→场景池约束（避免随机场景与商品不搭：锅刷出现在咖啡馆/草地、美妆出现在菜市场等） ----
# 关键词顺序即优先级；只用于限制「场景/道具/氛围」的候选池，不改变保真与合规规则。
_DOMAIN_KEYWORDS = [
    ("beauty", [
        "口红", "唇泥", "唇釉", "唇彩", "唇膏", "遮瑕", "眼线", "睫毛", "眉刀", "修眉",
        "化妆", "美妆", "面膜", "面贴", "素颜霜", "隔离", "妆前", "粉底", "气垫", "散粉",
        "腮红", "眼影", "高光", "修容", "卸妆", "洁面", "洗面", "精华", "乳液", "面霜",
        "水乳", "护肤", "身体乳", "护手霜", "香水", "指甲", "美甲", "粉扑", "化妆棉",
        "湿敷", "发夹", "抓夹", "发饰", "头绳", "发圈", "牙刷", "牙膏", "漱口", "洗发",
        "护发", "沐浴", "脱毛", "剃毛", "刮毛", "美容", "补水", "防晒", "唇部",
    ]),
    ("kitchen", [
        "锅刷", "刷锅", "锅铲", "锅具", "炒锅", "平底锅", "汤锅", "菜刀", "水果刀",
        "削皮", "砧板", "案板", "菜板", "碗", "盘", "碟", "筷", "勺", "餐具", "厨具",
        "水槽", "沥水", "保鲜膜", "保鲜袋", "保鲜盒", "密封袋", "厨房", "烘焙", "擀面",
        "围裙", "隔热", "洗碗", "杯刷", "奶瓶刷", "茶具", "茶壶", "茶盘", "饭盒",
        "调料", "调味", "油壶",
        "米桶", "洗菜", "菜篮", "蒸笼", "煎蛋", "打蛋", "量杯", "漏斗", "锅盖",
        "开瓶", "餐垫", "刀叉",
    ]),
    ("clean", [
        "洗衣", "清洁", "去污", "去渍", "除垢", "漂白", "柔顺", "鞋油", "擦鞋", "洗鞋",
        "干洗", "拖把", "抹布", "除尘", "除螨", "除味", "消毒", "洗洁", "漂洗",
        "衣物清洁", "垃圾袋", "拖布", "扫把", "洗衣液", "洗衣粉", "皂",
        "钢丝球", "清洁球", "海绵擦", "百洁布", "魔力擦",
    ]),
    ("food", [
        "茶叶", "红茶", "绿茶", "花茶", "果茶", "调味", "调料", "酱油", "食醋", "白糖",
        "红糖", "冰糖", "食盐", "食用盐", "食用油", "橄榄油", "辣椒", "花椒", "八角",
        "桂皮", "孜然", "咖喱", "芥末", "鸡精", "味精", "蚝油", "番茄酱", "沙拉酱",
        "蜂蜜", "坚果", "零食", "饼干", "糕点", "面包", "蛋糕", "糖果", "巧克力",
        "麦片", "燕麦", "杂粮", "面粉", "淀粉", "粉条", "粉丝", "面条", "挂面", "米线",
        "米粉", "豆皮", "腐竹", "豆干", "豆制品", "罐头", "榨菜", "泡菜", "咸菜",
        "酱菜", "红枣", "枸杞", "木耳", "香菇", "紫菜", "海带", "牛肉", "猪肉", "鸡肉",
        "羊肉", "鸭肉", "香肠", "火腿", "腊肉", "肉干", "鱼干", "虾皮", "水果", "苹果",
        "橙子", "葡萄", "西瓜", "酸奶", "牛奶", "果汁", "饮料", "咖啡豆", "咖啡粉",
        "速溶咖啡", "奶茶", "矿泉水", "气泡水", "苏打水", "白酒", "红酒", "啤酒",
        "粮油", "方便速食", "速食", "自热", "调味料",
    ]),
    ("fashion", [
        "腰带", "皮带", "腰链", "收腰", "帽子", "棒球帽", "鸭舌帽", "渔夫帽", "针织帽",
        "围巾", "丝巾", "袜子", "短袜", "中筒袜", "长筒袜", "船袜", "丝袜", "手套",
        "口罩", "面罩", "护膝", "护腕", "袖套", "耳钉", "耳环", "耳饰", "项链", "手链",
        "戒指", "手镯", "胸针", "发箍", "发卡", "头饰", "配饰", "牛仔裤", "外套",
        "卫衣", "衬衫", "T恤", "连衣裙", "半身裙", "裤", "睡衣", "家居服", "内衣",
        "文胸", "背心", "吊带", "打底", "马甲", "冲锋衣", "防晒衣", "雨衣", "运动鞋",
        "帆布鞋", "凉鞋", "拖鞋", "短靴", "长靴", "鞋垫", "鞋带",
    ]),
    ("stationery", [
        "胶带", "笔", "本子", "笔记本", "日记本", "橡皮", "文具", "文件", "文件夹",
        "档案袋", "便签", "贴纸", "书皮", "书签", "笔袋", "笔筒", "钢笔", "中性笔",
        "铅笔", "圆珠笔", "荧光笔", "墨水", "尺子", "直尺", "三角尺", "圆规", "订书",
        "回形针", "票夹", "画本", "画纸", "水彩", "彩铅", "蜡笔", "毛笔", "字帖",
        "练习册",
    ]),
    ("pet", ["猫", "狗", "犬", "宠物", "猫粮", "狗粮", "猫砂", "猫抓板", "逗猫",
             "遛狗", "牵绳"]),
    ("sport", ["瑜伽", "健身", "运动", "哑铃", "拉力", "跳绳", "跑步", "篮球", "足球",
               "羽毛球", "露营", "登山", "徒步", "骑行", "水壶", "护具", "泳", "钓鱼",
               "户外"]),
    ("home", [
        "收纳", "置物", "衣架", "挂钩", "挂衣", "鞋架", "书架", "纸巾", "抽纸",
        "卫生纸", "垃圾桶", "防尘", "防潮", "靠垫", "抱枕", "坐垫", "床垫", "被",
        "枕头", "四件套", "床单", "被套", "毛巾", "浴巾", "地毯", "窗帘", "桌布",
        "沙发", "遥控", "闹钟", "台灯", "小夜灯", "灯泡", "插座", "插排", "排插",
        "充电", "数据线", "耳机", "手机支架", "雨伞", "杯子", "水杯", "保温杯",
        "马桶", "椅子", "凳子", "整理", "打包", "搬家", "旅行", "洗漱", "镜子",
        "梳子", "风扇", "加湿器", "暖手", "热水袋", "冰袋", "伞", "垃圾袋",
    ]),
]
DOMAIN_LABELS = {
    "kitchen": "厨房/餐厨用品",
    "clean": "清洁洗护用品",
    "beauty": "美妆个护",
    "fashion": "服饰配饰",
    "home": "家居日用/收纳",
    "food": "食品饮料",
    "stationery": "文具办公",
    "pet": "宠物用品",
    "sport": "运动户外",
    "general": "日用百货",
}
# 每个品类允许的内置场景下标（SCENES）、文本模型场景类型下标（SCENE_TYPES）、
# 主题下标（THEMES）与道具下标（PROPS）；未列出的品类用全量池。
_DOMAIN_SCENES = {
    "kitchen": [0, 2, 5, 7, 11, 13, 15, 20, 27, 34, 45],
    "clean": [2, 7, 9, 11, 13, 20, 22, 27, 38, 43],
    "beauty": [6, 8, 9, 10, 14, 15, 27, 29, 33, 35, 37, 43],
    "fashion": [6, 8, 10, 14, 21, 27, 28, 29, 33, 35, 37, 43],
    "home": [0, 2, 4, 6, 7, 8, 9, 10, 11, 13, 14, 20, 21, 22, 27, 29, 33, 34, 35,
             37, 38, 39, 41, 42, 43, 47],
    "food": [0, 1, 2, 5, 7, 11, 15, 18, 27, 32, 33, 34, 44, 45, 46],
    "stationery": [6, 8, 10, 14, 19, 27, 33, 35, 40, 41, 43],
    "pet": [4, 6, 8, 14, 26, 27, 29, 35, 37, 39, 43, 47],
    "sport": [1, 4, 7, 12, 16, 17, 24, 25, 27, 30, 38, 43, 47],
}
_DOMAIN_SCENE_TYPES = {
    "kitchen": [0, 1, 2, 16],
    "clean": [1, 2, 6, 7, 16, 19],
    "beauty": [3, 4, 5, 6, 7, 16, 17, 24],
    "fashion": [3, 4, 5, 7, 16, 17, 18, 24],
    "home": [0, 1, 3, 4, 5, 6, 7, 16, 17, 18, 19, 22, 24, 25],
    "food": [0, 1, 9, 10, 11, 16, 22, 23, 26],
    "stationery": [3, 4, 5, 7, 15, 16, 17, 24],
    "pet": [3, 4, 5, 6, 7, 14, 16, 17, 24],
    "sport": [7, 10, 11, 12, 13, 14, 16, 21, 27],
}
_DOMAIN_THEMES = {
    "kitchen": [0, 3, 5, 6, 10, 11, 12, 15, 16, 17],
    "clean": [1, 2, 5, 12, 13, 15, 16, 17],
    "beauty": [0, 1, 3, 4, 5, 8, 13, 14, 15, 16, 17],
    "fashion": [0, 1, 2, 5, 7, 13, 15, 16, 17],
    "home": [0, 1, 2, 5, 6, 7, 12, 13, 14, 15, 16, 17],
    "food": [0, 1, 3, 4, 5, 6, 8, 10, 11, 15, 16, 17],
    "stationery": [0, 1, 4, 5, 7, 9, 15, 16, 17],
    "pet": [0, 1, 5, 6, 8, 14, 16, 17],
    "sport": [0, 1, 6, 7, 8, 12, 14, 16, 17],
}
_DOMAIN_PROPS = {
    "kitchen": [0, 1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 14, 15, 16, 22, 30, 35, 36, 38],
    "clean": [1, 2, 4, 5, 8, 10, 14, 15, 16, 22, 24, 35, 36],
    "beauty": [1, 2, 5, 7, 8, 10, 12, 14, 18, 20, 24, 25, 28, 36, 39],
    "fashion": [2, 5, 7, 8, 13, 14, 18, 20, 23, 24, 25, 27, 29, 39],
    "home": list(range(40)),
    "food": [0, 1, 3, 4, 5, 8, 9, 10, 11, 14, 15, 16, 17, 19, 22, 28, 30, 35, 37, 38],
    "stationery": [2, 3, 5, 8, 13, 14, 18, 20, 24, 27, 28, 29, 36, 39],
    "pet": [2, 3, 6, 8, 14, 18, 20, 23, 27, 29, 31, 32, 33, 39],
    "sport": [2, 5, 6, 8, 14, 18, 23, 28, 29, 31, 32, 33, 39],
}
_DOMAIN_SCENE_HINTS = {
    "kitchen": "厨房台面、灶台、水槽边、餐桌、烘焙台等做饭吃饭的地方",
    "clean": "洗衣房、浴室洗手台、卫生间、厨房水槽边、阳台洗衣区等需要清洁洗护的地方",
    "beauty": "梳妆台、浴室洗手台、卧室床头、书桌、窗边等梳妆护肤的地方",
    "fashion": "卧室、衣帽间、玄关、镜前、客厅、街拍或出行场景等穿戴搭配的地方",
    "home": "客厅、卧室、书房、玄关、阳台、洗衣房、厨房等居家空间",
    "food": "餐桌、厨房台面、茶室、野餐垫、露营桌、菜市场或便利店等吃喝/食材场景",
    "stationery": "书桌、书房、教室、办公室、图书馆等学习办公的地方",
    "pet": "客厅、阳台、宠物窝旁、户外遛宠等养宠场景",
    "sport": "健身房、瑜伽垫、户外草地、公园、泳池、露营地、山野步道等运动户外场景",
    "general": "与商品日常使用相符的生活场景",
}
# 人物出镜姿态池也按品类筛（避免厨房锅刷配「蹲在露营桌旁」、美妆配「厨房水槽边」）
_DOMAIN_PERSON_POSES = {
    "kitchen": [0, 1, 2, 8, 9],
    "clean": [0, 1, 2, 4, 8, 9],
    "beauty": [0, 2, 3, 4, 5, 9, 11],
    "fashion": [0, 2, 3, 4, 5, 6, 9, 11],
    "home": [0, 1, 2, 3, 4, 7, 8, 9, 11],
    "food": [0, 1, 2, 3, 4, 5, 6, 7, 9, 11],
    "stationery": [0, 2, 4, 9],
    "pet": [0, 2, 4, 5, 6, 9],
    "sport": [1, 2, 4, 5, 6, 7, 8, 9, 11],
}
_DOMAIN_POSE_DIRS = {
    "kitchen": [0, 1, 2, 4, 7, 8, 9],
    "clean": [0, 1, 2, 4, 7, 8, 9],
    "beauty": [0, 1, 2, 3, 4, 5, 7, 8, 9],
    "fashion": [0, 1, 2, 3, 4, 5, 7, 8, 9],
    "home": [0, 1, 2, 3, 4, 7, 8, 9],
    "food": list(range(10)),
    "stationery": [0, 1, 2, 4, 8, 9],
    "pet": list(range(10)),
    "sport": list(range(10)),
}


def infer_domain(title):
    """按商品标题关键词推断品类（用于约束随机场景池），识别不到返回 general。"""
    s = str(title or "")
    if not s:
        return "general"
    for dom, kws in _DOMAIN_KEYWORDS:
        for k in kws:
            if k in s:
                return dom
    return "general"


def _pool_for(domain, key):
    """取某品类的候选要素池；unknown/general 或空池回退全量池。"""
    base = {"scenes": SCENES, "scene_types": SCENE_TYPES,
            "themes": THEMES, "props": PROPS}[key]
    table = {"scenes": _DOMAIN_SCENES, "scene_types": _DOMAIN_SCENE_TYPES,
             "themes": _DOMAIN_THEMES, "props": _DOMAIN_PROPS}[key]
    idx = table.get(domain)
    if not idx:
        return base
    vals = [base[i] for i in idx if 0 <= i < len(base)]
    return vals or base


def _poses_for(domain):
    idx = _DOMAIN_PERSON_POSES.get(domain)
    if not idx:
        return PERSON_POSES
    vals = [PERSON_POSES[i] for i in idx if 0 <= i < len(PERSON_POSES)]
    return vals or PERSON_POSES


def _pose_dirs_for(domain):
    idx = _DOMAIN_POSE_DIRS.get(domain)
    if not idx:
        return POSE_DIRECTIONS
    vals = [POSE_DIRECTIONS[i] for i in idx if 0 <= i < len(POSE_DIRECTIONS)]
    return vals or POSE_DIRECTIONS


# 品类违和场景词：描述里出现就直接拒收（文本模型/内置模板都过一遍，确保场景不跑偏）
_DOMAIN_BAD_WORDS = {
    "kitchen": ["咖啡馆", "咖啡厅", "草地", "野餐", "海边", "沙滩", "露营", "泳池",
                "菜市场", "面包店", "健身房", "瑜伽", "图书馆", "会议室", "教室",
                "洗衣房", "书店"],
    "clean": ["咖啡馆", "咖啡厅", "草地", "野餐", "海边", "沙滩", "露营", "泳池",
              "菜市场", "面包店", "健身房", "瑜伽", "图书馆", "会议室", "教室",
              "书店"],
    "beauty": ["咖啡馆", "咖啡厅", "草地", "野餐", "露营", "泳池", "菜市场",
               "厨房灶台", "燃气灶", "水槽", "烘焙操作台", "洗衣房", "会议室",
               "菜市场", "健身房", "瑜伽垫"],
    "fashion": ["菜市场", "厨房灶台", "燃气灶", "水槽", "烘焙操作台", "洗衣房",
                "洗手台", "会议室", "教室"],
    "home": [],
    "food": ["泳池", "健身房", "瑜伽", "厨房灶台", "燃气灶", "水槽", "洗衣房",
             "化妆台", "洗手间", "洗手台"],
    "stationery": ["草地", "野餐", "露营", "泳池", "菜市场", "厨房灶台", "燃气灶",
                   "水槽", "烘焙", "洗衣房", "洗手台"],
    "pet": ["咖啡馆", "咖啡厅", "草地野餐", "露营", "泳池", "菜市场", "厨房灶台",
            "燃气灶", "水槽", "烘焙", "化妆", "洗手台"],
    "sport": ["咖啡馆", "咖啡厅", "厨房灶台", "燃气灶", "水槽", "菜市场", "面包店",
              "烘焙", "化妆台", "洗衣房"],
    "general": [],
}


def _domain_desc_ok(desc, domain):
    """品类场景校验：描述里不得出现与本品类明显违和的场所词。"""
    bad = _DOMAIN_BAD_WORDS.get(domain) or []
    d = str(desc or "")
    return not any(w in d for w in bad)


def _domain_constraint_line(title):
    dom = infer_domain(title)
    label = DOMAIN_LABELS.get(dom, DOMAIN_LABELS["general"])
    hint = _DOMAIN_SCENE_HINTS.get(dom, _DOMAIN_SCENE_HINTS["general"])
    return ("品类场景约束：这是「%s」类商品，场景与道具必须来自真实会用到它的日常环境（%s）；"
            "每条的种子场景已按品类筛过，若某条种子与商品用途仍显得违和，请往该品类真实使用环境靠拢，"
            "不要自行硬换到与本品类明显不搭的场所。" % (label, hint))


# ---- 多套句式模板（内置兜底用，随机选一套、要素随机组合） ----
_STILL_TEMPLATES = [
    "把产品放在{scene}，采用{angle}，{light}，整体呈现{tone}，{prop}自然点缀在画面边缘。",
    "{scene}，产品摆在画面主体位置，{angle}；{light}，整体风格为{tone}，旁边用{prop}增加生活感。",
    "拍摄场景选在{scene}，{prop}作陪衬，{angle}；{light}，整体风格为{tone}。",
    "{angle}；{scene}，{light}，用{prop}点缀前景，画面风格为{tone}，产品完整清晰。",
    "取景在{scene}：{angle}，{light}；周围散落{prop}，整体风格为{tone}，还有{detail}。",
    "产品置于{scene}，{prop}随意摆放，{angle}；{light}，整体风格为{tone}，留白干净不杂乱。",
    "以{light}照亮{scene}，产品放在画面视觉中心，{angle}，{prop}在前景或背景虚化，整体呈现{tone}。",
    "场景是{scene}：{prop}与产品构成生活小景，{angle}，{light}，整体风格为{tone}。",
]
_HAND_TEMPLATES = [
    "把产品放在{scene}，{act}；{angle}，{light}，{prop}散落一旁，整体风格为{tone}，手部不遮挡产品正面。",
    "{scene}，{act}，{angle}；{light}，{prop}作环境点缀，整体风格为{tone}，手部只做辅助、产品完整可见。",
    "近景记录使用瞬间：{scene}，{act}，{angle}；{light}，整体风格为{tone}，{prop}点缀在旁，不遮挡产品正面。",
    "{angle}；{scene}，{act}，{light}，用{prop}丰富画面层次，整体风格为{tone}，手部动作自然克制。",
    "镜头贴近手部与产品：{scene}，{act}，{angle}，{light}，周围有{prop}，整体风格为{tone}。",
]
_PERSON_TEMPLATES = [
    "把产品放在{scene}，{pose}；{angle}，{light}，{prop}作环境点缀，整体风格为{tone}，衣着简约纯色，人物仅作陪衬、产品完整清晰。",
    "{scene}，{pose}，采用{angle}；{light}，{prop}丰富环境细节，整体风格为{tone}，不露正脸、不遮挡产品。",
    "{angle}；{scene}，{pose}，{light}，{prop}自然摆放，整体风格为{tone}，人物侧身或背影出镜，产品是视觉主体。",
    "生活感抓拍：{scene}，{pose}，{angle}；{light}，整体风格为{tone}，旁边有{prop}，人物不看镜头。",
]


# ---------------------------------------------------------------- 工具
def _norm(s):
    return re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", str(s or "")).lower()


@functools.lru_cache(maxsize=8192)
def _bigrams(s):
    s = _norm(s)
    if len(s) > 1:
        return frozenset({s[i:i + 2] for i in range(len(s) - 1)})
    return frozenset({s}) if s else frozenset()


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


_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _num_of_token(tok):
    tok = str(tok or "").strip()
    if tok.isdigit():
        return int(tok)
    if tok in _CN_DIGITS:
        return _CN_DIGITS[tok]
    if len(tok) == 2 and tok[0] == "十" and tok[1] in _CN_DIGITS:
        return 10 + _CN_DIGITS[tok[1]]
    return 0


def detect_pack_count(title):
    """从商品标题识别组合装件数（如「拍1发3」「3瓶装」「2件套」），识别不到返回 0。"""
    s = str(title or "")
    if not s:
        return 0
    num = r"[0-9一二两三四五六七八九十]+"
    for pat, grp in (
        (r"拍\s*" + num + r"\s*发\s*(" + num + r")", 1),
        (r"(" + num + r")\s*(?:瓶|支|袋|盒|包|罐|条|片|粒|只|个|件|组)\s*(?:装|组合|套装|/|共)", 1),
        (r"(" + num + r")\s*件套", 1),
    ):
        m = re.search(pat, s)
        if m:
            n = _num_of_token(m.group(grp))
            if 2 <= n <= 9:
                return n
    return 0


def pack_note(pack_n, person=False):
    """组合装件数的硬性保真提示（标题能识别出件数时注入，避免模型把 N 件画成 1 件）。"""
    try:
        pack_n = int(pack_n or 0)
    except Exception:
        pack_n = 0
    if pack_n < 2:
        return ""
    note = (f"本商品参考图是 {pack_n} 件组合装（{pack_n} 件同款产品一起出现），"
            f"画面必须完整保留全部 {pack_n} 件及原有排列组合，绝不能少画、只画 1 件或拆成单件；")
    if person:
        note += f"人物出镜时手部必须一次性轻扶/托住整组 {pack_n} 件，不能只拿其中 1 件；"
    return note


def wrap_prompt(desc, person_mode="off", pack_n=0):
    """画面描述 → 完整图生图提示词（保真前缀 + 组合装件数 + 画面描述 + 人物/静物规则 + 质量后缀）。"""
    d = _clean_desc(desc).rstrip("。.;；")
    mode = normalize_person_mode(person_mode)
    pnote = pack_note(pack_n, person=(mode != "off"))
    if mode == "off":
        # 静物图：用不含「人物出镜/托住/轻拿」字样的保真前缀，纯静物规则前置 + 尾置强调，
        # 避免图生图模型被文字暗示自动补人像或手部
        return (FIDELITY + pnote + PACK_RULE + STILL_RULES + "画面要求：" + d + "。"
                + STILL_TAIL + TAIL)
    return (FIDELITY + pnote + PACK_RULE + PERSON_PACK_RULE + "画面要求：" + d + "。"
            + PERSON_RULES[mode] + TAIL)


def _to_item(desc, source, person=False, person_mode="off", pack_n=0):
    d = _clean_desc(desc)
    mode = normalize_person_mode(person_mode) if person else "off"
    return {"prompt": wrap_prompt(d, mode, pack_n=pack_n), "desc": d,
            "source": source, "person": bool(person)}


_STILL_PEOPLE_WORDS = [
    "人物", "人像", "人脸", "模特", "博主", "女孩", "女生", "男孩", "男生",
    "女性", "男性", "美女", "少女", "青年", "背影", "侧脸", "肩膀",
    "手部", "手指", "手掌", "手腕", "双手", "单手", "手持", "手拿", "握着",
    "拿着", "托着", "手",
]
_STILL_SAFE_WORDS = ["手工", "手冲", "手绘", "手写", "手册", "手机", "手作",
                     "洗手", "手感"]
# 静物图里暗示需要人手拿着/悬挂/藏进容器的摆放写法（易把图生图模型带出手部或拆坏产品）
_STILL_BAD_PLACEMENT = [
    "挂", "悬", "漂浮", "浮在", "举起", "端在", "托在", "握着", "托着", "拿着",
    "捧着", "递向", "递到", "拎", "提起", "夹着", "抱着", "佩戴", "指尖", "掌心",
    "装进", "装入", "装在", "装着", "放进", "放入", "塞进", "藏在", "袋口",
    "袋里", "袋中", "包里", "包中", "盒内", "盒中", "盒里", "箱内", "箱中",
    "篮中", "篮里", "篮内", "容器里", "容器中",
]


def _has_people(desc):
    """描述里是否出现人物/手部（静物图里要拒绝，避免诱导模型画人像或手）。"""
    d = str(desc or "")
    for w in _STILL_SAFE_WORDS:
        d = d.replace(w, "")
    return any(w in d for w in _STILL_PEOPLE_WORDS)


def _still_desc_ok(desc):
    """静物描述校验：不含人物/手部，且产品摆放方式是独立静置（非手持/悬挂/藏进容器）。"""
    if _has_people(desc):
        return False
    return not any(w in str(desc or "") for w in _STILL_BAD_PLACEMENT)


def _accept(desc, avoid, chosen, min_len=25, max_len=300, sim_limit=0.46,
            still=False, domain="general"):
    if not (min_len <= len(desc) <= max_len):
        return False
    if any(w in desc for w in _BAD_WORDS):
        return False
    if not _domain_desc_ok(desc, domain):
        return False
    if still and not _still_desc_ok(desc):
        return False
    if any(similarity(desc, x) >= sim_limit for x in avoid):
        return False
    if any(similarity(desc, c["desc"]) >= sim_limit for c in chosen):
        return False
    return True


def _sample(pool, n):
    """从池中随机抽 n 个（尽量不重复）。"""
    pool = list(pool)
    n = max(0, int(n or 0))
    if n <= 0:
        return []
    if n <= len(pool):
        return random.sample(pool, n)
    out = []
    while len(out) < n:
        random.shuffle(pool)
        out.extend(pool)
    return out[:n]


# ---------------------------------------------------------------- 内置模板
def _pool_pick(pool, bucket, used):
    """优先从本批没用过的元素里随机取一个，用完再允许重复。"""
    s = used.setdefault(bucket, set())
    avail = [x for x in pool if x not in s]
    v = random.choice(avail if avail else list(pool))
    s.add(v)
    return v


def _builtin_parts(mode, kind, used, domain="general"):
    parts = {
        "scene": _pool_pick(_pool_for(domain, "scenes"), "scene", used),
        "angle": _pool_pick(ANGLES, "angle", used),
        "light": _pool_pick(LIGHTS, "light", used),
        "prop": _pool_pick(_pool_for(domain, "props"), "prop", used),
        "tone": _pool_pick(TONES, "tone", used),
        "detail": _pool_pick(DETAILS, "detail", used),
    }
    if kind == "person":
        if mode == "hand":
            parts["act"] = _pool_pick(HAND_ACTIONS, "act", used)
        else:
            parts["pose"] = _pool_pick(_poses_for(domain), "pose", used)
    return parts


def _render_builtin(parts, mode, kind):
    if kind == "person":
        tpls = _HAND_TEMPLATES if mode == "hand" else _PERSON_TEMPLATES
    else:
        tpls = _STILL_TEMPLATES
    return random.choice(tpls).format(**parts)


def _builtin_desc(mode, kind, domain="general"):
    """单条内置描述（无去重状态，供外部或测试直接调用）。"""
    return _render_builtin(_builtin_parts(mode, kind, {}, domain), mode, kind)


def _make_builtin(kind, count, mode, avoid, chosen, used=None, pack_n=0,
                  domain="general"):
    used = used if used is not None else {}
    out = []
    min_len = 35 if kind == "person" else 25
    for _ in range(max(0, int(count or 0))):
        desc = ""
        for _try in range(140):
            trial = {k: set(v) for k, v in used.items()}
            parts = _builtin_parts(mode, kind, trial, domain=domain)
            cand = _render_builtin(parts, mode, kind)
            if _accept(cand, avoid, chosen + out, min_len=min_len,
                       max_len=300, sim_limit=0.46, still=(kind != "person"),
                       domain=domain):
                desc = cand
                used = trial       # 仅接受时才占用这批独有的要素
                break
        if not desc:
            desc = _builtin_desc(mode, kind, domain=domain)
        out.append(_to_item(desc, "builtin", person=(kind == "person"),
                            person_mode=(mode if kind == "person" else "off"),
                            pack_n=pack_n))
    return out


def builtin_prompts(n, avoid=None, title="", person_mode="off"):
    """内置模板生成 n 条互不重复的提示词，返回 [{prompt, desc, source, person}]。
    人物模式下：前 (n-人物张数) 条为纯商品静物，后若干条为人物使用图。"""
    n = max(1, min(9, int(n or 1)))
    avoid = [str(x) for x in (avoid or []) if str(x or "").strip()]
    mode = normalize_person_mode(person_mode)
    k = person_count_for(n, mode)
    used = {}
    pack_n = detect_pack_count(title)
    dom = infer_domain(title)
    out = _make_builtin("still", n - k, "off", avoid, [], used, pack_n=pack_n,
                        domain=dom)
    if k:
        out += _make_builtin("person", k, mode, avoid, out, used, pack_n=pack_n,
                             domain=dom)
    return out


# ---------------------------------------------------------------- 随机构思种子
def _make_seeds(n, mode="off", k=0, title=""):
    """为一批 n 条描述生成随机创作种子（前 n-k 条静物，后 k 条人物）。
    场景类型/主题/道具按商品品类筛选（title 推断），避免场景与品类不搭。"""
    n = max(0, int(n or 0))
    k = max(0, min(int(k or 0), n))
    mode = normalize_person_mode(mode)
    still_n = n - k
    dom = infer_domain(title)
    d = {
        "theme": _sample(_pool_for(dom, "themes"), n),
        "scene_type": _sample(_pool_for(dom, "scene_types"), n),
        "time": _sample(TIMES, n),
        "shot": _sample(SHOT_STYLES, n),
        "color": _sample(COLOR_MOODS, n),
        "prop": _sample(_pool_for(dom, "props"), n),
        "detail": _sample(DETAILS, n),
        "pdir": _sample(ACTION_DIRECTIONS if mode == "hand"
                        else _pose_dirs_for(dom), k),
    }
    seeds = []
    for i in range(n):
        s = {key: vals[i] for key, vals in d.items() if key != "pdir"}
        s["person"] = i >= still_n
        if s["person"]:
            s["person_dir"] = d["pdir"][i - still_n]
        seeds.append(s)
    return seeds


def _seed_lines(title, seeds):
    lines = []
    for i, s in enumerate(seeds, 1):
        line = (f"第{i}条｜主题={s['theme']}；场景类型={s['scene_type']}；"
                f"时段天气={s['time']}；镜头构图={s['shot']}；主色氛围={s['color']}；"
                f"点缀道具={s['prop']}；细节灵感={s['detail']}")
        if s.get("person_dir"):
            line += f"；人物出镜方向={s['person_dir']}"
        lines.append(line)
    return lines


# ---------------------------------------------------------------- 文本模型
def _ai_still_prompt(title, n, avoid, seeds=None, pack_n=0):
    seeds = seeds or _make_seeds(n, title=title)
    pack_n = int(pack_n or 0) or detect_pack_count(title)
    lines = [
        "你是电商视觉摄影指导。我要用图生图模型为下面这个商品生成 %d 张纯商品静物的带货图文配图，"
        "模型会严格保留商品本体、只更换拍摄画面。" % n,
    ]
    if title:
        lines.append("商品：%s" % title)
        lines.append(_domain_constraint_line(title))
    if pack_n and int(pack_n) >= 2:
        lines.append("组合装：本商品是 %d 件组合装（参考图有 %d 件同款），画面里必须完整出现全部 %d 件、"
                     "保持同样的并排/成组样式，不要写成单件、也不要只描述其中一瓶。"
                     % (int(pack_n), int(pack_n), int(pack_n)))
    lines += [
        "本批给每条画面分配了不同的创作种子，请按各自方向扩写成自然、具体、可直接拍摄的中文画面描述：",
    ]
    lines += _seed_lines(title, seeds)
    lines += [
        "写作要求：",
        "1. 每条 55~140 字，必须写出具体材质、颜色、器物、时间感与空间细节，不要空话。",
        "2. 不要把种子词原样照抄，要自然扩写；但不要偏离该条种子指定的大方向，"
        "同一批各条的单一素材、构图、时段、主色不要重样；"
        "「主题」只作情绪氛围灵感，若与场景类型不搭，以场景类型、时段、镜头和主色为准。",
        "3. 开头句式要有变化：同一批至少 3 种不同开头，不要条条都以「产品放在/置于/摆在…」开头，"
        "可以轮流从环境、光线、道具、镜头或时间写起。",
        "4. 拒绝模板套话：同一批里「高级感」「氛围感」「ins风」「奶油风」「极简风」「干净整洁」"
        "「自然柔和」「治愈」这类空泛词每条最多出现 1 个；不要反复用同一套万能布景（白墙+木桌+绿植）凑数。",
        "5. 每条只写：场景环境、道具搭配、拍摄视角与构图、光线、色调氛围、画面风格；"
        "真实生活化、干净不杂乱、适合竖屏 9:16 构图。产品必须完整外露、独立摆在台面/托盘/开阔平面上，"
        "立着或平放都可以；不要写放进袋子/盒子/篮子/抽屉等容器里，不要写悬挂、漂浮、举起等"
        "需要手拿才成立的摆放方式。",
        "6. 画面里只有产品和静物道具：没有任何人物、手、手指或身体部位，不写人像海报、假人模特。",
        "7. 不要写保留商品外观之类的要求（系统会统一加），不要写文字/水印相关要求，"
        "不要写产品参数、品牌名、促销文字、价格、功效承诺或医疗或夸大宣传用语。",
        "只输出一个 JSON 字符串数组，例如 [\"第一条画面描述\", \"第二条画面描述\"]，"
        "数组里每个元素必须是一整段完整的中文字符串，不要拆成对象字段；不要解释、不要 markdown 代码块。",
    ]
    if avoid:
        recent = [str(x)[:50] for x in avoid[-20:]]
        lines.append("这个商品以前用过的画面（新描述不要和它们雷同；场景类型、道具、构图至少换两项）：")
        for x in recent:
            lines.append("- " + x)
    return "\n".join(lines)


def _ai_person_prompt(title, n, avoid, mode, seeds=None, pack_n=0):
    mode = normalize_person_mode(mode)
    pack_n = int(pack_n or 0) or detect_pack_count(title)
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
    seeds = seeds or _make_seeds(n, mode=mode, k=n, title=title)
    lines = [
        "你是电商视觉摄影指导。我要用图生图模型为下面这个商品生成 %d 张「有真人出镜使用」的"
        "带货图文配图，模型会严格保留商品本体、只更换拍摄画面。" % n,
    ]
    if title:
        lines.append("商品：%s" % title)
        lines.append(_domain_constraint_line(title))
    if pack_n and int(pack_n) >= 2:
        lines.append("组合装：本商品是 %d 件组合装（参考图有 %d 件同款），画面里必须完整出现全部 %d 件、"
                     "保持同样的并排/成组样式；人物手部要一次拿住/托住整组 %d 件，"
                     "不能只拿其中 1 件，也不要写成单件。"
                     % (int(pack_n), int(pack_n), int(pack_n), int(pack_n)))
    lines += [
        "出镜方式：%s" % how,
        "本批给每条画面分配了不同的创作种子，请按各自方向扩写成自然、具体、可直接拍摄的中文画面描述：",
    ]
    lines += _seed_lines(title, seeds)
    lines += [
        "写作要求：",
        "1. 每条 60~150 字，必须写出具体场景、材质、器物与时间感，不要空话。",
        "2. 不要把种子词原样照抄，要自然扩写；但不要偏离该条种子指定的大方向，"
        "同一批各条的场景、人物姿态或手部动作、构图、时段、主色不要重样；"
        "「主题」只作情绪氛围灵感，若与场景类型不搭，以场景类型、人物方向和镜头为准。",
        "3. 开头句式要有变化：同一批至少 3 种不同开头，不要条条都以「产品放在/置于…」或"
        "「一位女性…」开头，可以轮流从环境、光线、动作、道具或镜头写起。",
        "4. 拒绝模板套话：同一批里「高级感」「氛围感」「ins风」「奶油风」「极简风」「干净整洁」"
        "「自然柔和」「治愈」这类空泛词每条最多出现 1 个；不要反复用同一套万能布景凑数。",
        "5. 人物动作要符合这个商品的日常真实用法，但只写简单动作（拿在手里、托着、握着、轻按泵头或瓶盖、"
        "举起展示、递向镜头、轻放在台面上等），不要编造额外工具（刷子、锡纸、碗碟、调色碗、剪刀等）"
        "和分步骤操作流程，不要描述使用后的效果；自然克制、生活化、不夸张；产品完整可见且不被手部遮挡。",
        "6. 画面里只保留产品和参考图原有配件，不要新增其他容器、工具或产品；真实生活化场景、干净不杂乱、"
        "适合竖屏 9:16 构图，产品是画面主体，人物只作陪衬。",
        "7. 不要写保留商品外观之类的要求（系统会统一加），不要写文字/水印相关要求；"
        "不要写具体明星/网红/真实身份，不要出现品牌名、促销文字、价格、医疗或夸大功效用语，"
        "不要写使用效果承诺。",
        "只输出一个 JSON 字符串数组，例如 [\"第一条画面描述\", \"第二条画面描述\"]，"
        "数组里每个元素必须是一整段完整的中文字符串，不要拆成对象字段；不要解释、不要 markdown 代码块。",
    ]
    if avoid:
        recent = [str(x)[:50] for x in avoid[-20:]]
        lines.append("这个商品以前用过的画面（新描述不要和它们雷同；场景类型、道具、构图至少换两项）：")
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
                    txt = str(x.get("desc") or x.get("prompt")
                              or x.get("description") or x.get("text") or "")
                    if not txt.strip():
                        # 兼容模型按画面要素返回对象：{"场景环境":"…","道具搭配":"…",…}
                        vals = []
                        for k, v in x.items():
                            if str(k).lower() in ("id", "index", "no", "num", "序号", "编号"):
                                continue
                            if isinstance(v, (str, int, float)) and str(v).strip():
                                vals.append(str(v).strip())
                        txt = "；".join(vals)
                    out.append(txt)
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
    pack_n = detect_pack_count(title)
    dom = infer_domain(title)
    ai = (cfg or {}).get("ai") or {}
    out = []
    if ai and ai.get("enabled") is not False:
        timeout = int(ai.get("timeout") or 60) + 15
        try:
            ai_temp = min(1.0, max(0.9, float(ai.get("temperature") or 0.85)))
        except Exception:
            ai_temp = 0.95
        ai_temp = max(ai_temp, 0.95)
        seeds_all = _make_seeds(n, mode=mode, k=k, title=title)

        def _ai_batch(prompt_fn, need, is_person, seeds=None):
            got = []
            if need <= 0:
                return got
            tries = 0
            while len(got) < need and tries < 2:
                tries += 1
                rem = need - len(got)
                used_descs = (avoid + [x["desc"] for x in out]
                              + [x["desc"] for x in got])
                try:
                    txt = knowledge_gen._call_ai(
                        ai, prompt_fn(rem, used_descs, seeds),
                        timeout=max(30, timeout), temperature=ai_temp)
                except Exception as e:
                    if log:
                        log(f"    [AI提示词] 文本模型生成失败（{str(e)[:140]}）")
                    break
                parsed = _extract_strings(txt)
                added = 0
                for raw in parsed:
                    desc = _clean_desc(raw)
                    min_len = 35 if is_person else 25
                    if _accept(desc, avoid + [x["desc"] for x in out], got,
                               min_len=min_len, max_len=300, sim_limit=0.46,
                               still=(not is_person), domain=dom):
                        got.append(_to_item(desc, "ai", person=is_person,
                                            person_mode=(mode if is_person else "off"),
                                            pack_n=pack_n))
                        added += 1
                    if len(got) >= need:
                        break
                seeds = None   # 补请求时重新随机抽一批种子
                if added == 0 and tries < 2 and log:
                    log(f"    [AI提示词] 文本模型本轮 {len(parsed)} 条描述未通过校验"
                        f"（重复/长度/违禁词），换一批种子重试")
            return got

        out.extend(_ai_batch(
            lambda rem, used, sd: _ai_still_prompt(title, rem, used, seeds=sd,
                                                   pack_n=pack_n),
            n - k, False, seeds_all[:n - k]))
        if k > 0:
            out.extend(_ai_batch(
                lambda rem, used, sd: _ai_person_prompt(title, rem, used, mode,
                                                        seeds=sd, pack_n=pack_n),
                k, True, seeds_all[n - k:]))
        if log and len(out) < n:
            log(f"    [AI提示词] 文本模型给出 {len(out)}/{n} 条可用描述，其余用内置模板补齐")
    if len(out) < n:
        got_person = sum(1 for x in out if x.get("person"))
        got_still = len(out) - got_person
        need_still = max(0, (n - k) - got_still)
        need_person = max(0, k - got_person)
        used = {}
        if need_still:
            out.extend(_make_builtin("still", need_still, "off", avoid, out, used,
                                     pack_n=pack_n, domain=dom))
        if need_person:
            out.extend(_make_builtin("person", need_person,
                                     mode if mode != "off" else "hand", avoid, out,
                                     used, pack_n=pack_n, domain=dom))
    # 顺序：纯商品静物在前、人物使用图在后（不足时同上补齐）
    stills = [x for x in out if not x.get("person")]
    persons = [x for x in out if x.get("person")]
    return (stills + persons)[:n]
