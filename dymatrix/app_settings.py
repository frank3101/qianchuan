# -*- coding: utf-8 -*-
"""全局设置中心 —— 所有路径不写死，一台电脑配一次。

配置文件位置（每台电脑自动解析，绝不硬编码）：
  Windows : %APPDATA%\\DyMatrix\\settings.json
  macOS   : ~/Library/Application Support/DyMatrix/settings.json
  Linux   : ~/.config/DyMatrix/settings.json
  绿色模式: exe/脚本 同级放一个 portable.txt，则用 <程序目录>/data/settings.json

用法：
    from app_settings import load_cfg, load_settings, save_settings
    cfg = load_cfg()          # config.json + 用户设置 合并后的运行配置
    s   = load_settings()     # 设置界面读写用
"""
import json
import os
import sys

APP_NAME = "DyMatrix"
VERSION = 1


# ---------------------------------------------------------------- 目录定位
def app_dir():
    """程序所在目录（打包成 exe 后是 exe 目录）"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _portable():
    return os.path.exists(os.path.join(app_dir(), "portable.txt"))


def data_dir():
    # Docker/Linux 部署: 用 DYM_DATA_DIR 指定持久化数据目录(settings/ledger/导出都在这里)
    env = os.environ.get("DYM_DATA_DIR", "").strip()
    if env:
        os.makedirs(env, exist_ok=True)
        return env
    if _portable():
        d = os.path.join(app_dir(), "data")
    elif sys.platform == "win32":
        d = os.path.join(os.environ.get("APPDATA") or
                         os.path.expanduser("~"), APP_NAME)
    elif sys.platform == "darwin":
        d = os.path.expanduser("~/Library/Application Support/" + APP_NAME)
    else:
        d = os.path.expanduser("~/.config/" + APP_NAME)
    os.makedirs(d, exist_ok=True)
    return d


def settings_path():
    return os.path.join(data_dir(), "settings.json")


# ---------------------------------------------------------------- 默认值
DEFAULT_PATHS = {
    "selection_sheet": "",   # 选品表文件（xlsx / csv）
    "assets_root": "",       # 素材根目录：每商品一个文件夹，内含 视频-1.mp4… 与 素材段/
    "music_root": "",        # 音乐库目录（模板特效的素材段配乐，默认 /抖音/商家投流/音乐素材）
    "templates_root": "",    # 账号固定开头模板目录（内含 <name>.mp4 与 templates.json）
    "output_dir": "",        # 台账/导出/日志/截图 输出目录（空 = 程序目录）
    "browser_profile": "",   # Chrome 多账号用户数据目录（空 = 程序目录/browser_profiles）
    "lnk_dir": "",           # Chrome 多账号快捷方式目录（生成 accounts.json 用）
    "health_assets_root": "",  # 养号素材库（知识卡）根目录，空 = /千川_免投流/养号素材
}

DEFAULT_AI = {
    "enabled": True,
    "provider": "zhipu",
    "api_base": "https://open.bigmodel.cn/api/paas/v4",
    "api_key": "",
    "model": "glm-4.5-flash",
    # 免费模型常有限流/权限波动，失败自动换下一个
    "fallback_models": ["glm-4.7-flash", "glm-4-flash"],
    "temperature": 1.0,
    "timeout": 45,
}

DEFAULT_CONTENT = {
    "title_max_len": 20,     # 标题字数上限（标题+话题合计≤45，千川55上限留余量）
    "qc_budget": 45,         # 标题 + #话题 总长预算
    "tag_count": 5,          # 话题数量（用户规则：写满 5 个）
    "no_brand": True,        # 标题/简介禁止出现品牌
    "no_price": True,        # 禁止出现价格
    "hot_tags": True,        # 在发布页按播放量挑更热的话题
    "copy_per_product": 2,   # 批量生成时每个商品备几条文案
}

# 商品图 AI（Agnes 图生图）：图文作品发布时用 AI 重绘的商品图
DEFAULT_IMAGE_AI = {
    "enabled": True,
    "api_base": "https://api.agnes-ai.cn/v1",
    "api_keys": "",          # 可多行/逗号分隔，多密钥轮询池
    "model": "agnes-image-2.5-flash",
    "size": "1080x1920",     # 抖音图文推荐 9:16 竖版；也可写 1024x1024/2K 等
    "gen_count": 4,          # 每个商品生成几张 AI 图（发布时全部上传，图文共 4 张）
    "prompt": "",            # 留空=每次自动生成提示词（见下）；填了则所有图共用这一条
    "auto_prompt": True,     # 每次生成自动出 N 条互不相同的提示词（文本模型写场景，失败用内置模板）
    "person_mode": "person",  # 人物出镜（默认开）：off 纯商品静物 / hand 手部试用（不露脸）/ person 真人侧身背影试用（默认）
    "max_retries": 4,
    "concurrency": 2,
    "timeout": 180,
}

DEFAULT_CARD = {
    "declaration": "无需标注",   # 知识卡自主声明（非AI生成图/非营销/非转载）
    "tags_need": 2,             # 每条知识卡最多挂几个内容相关话题
    "stagger_max_sec": 180,     # 夜间多账号随机错峰上限（秒），0=不错峰
}

DEFAULT_REAL = {
    "declaration": "无需标注",   # 实拍作品自主声明（非 AI 生成画面）
    "clips_per_video": 3,       # 每条成片拼几段原片
    "min_clips": 2,             # 池里至少要有几段可用才发
    "min_sec": 4.0,             # 每段最短截取秒数
    "max_sec": 7.0,             # 每段最长截取秒数
    "max_use_per_clip": 1,      # 每段原片全库最多用几次（默认 1 次）
    "tags_need": 2,             # 最多挂几个主题相关话题
    "width": 1080,
    "height": 1920,
    "fps": 30,
    "crf": 23,
}

DEFAULT_TOPICS_GEN = {
    "auto": True,         # 主题池没可用主题时自动用文本模型生成补充
    "gen_count": 6,       # 每次自动补充生成几个
    "max_rounds": 3,      # 最多向模型请求几轮（校验/去重后不够会再要）
    "model": "",          # 留空用 ai.model
}

DEFAULT_SETTINGS = {
    "version": VERSION,
    "paths": dict(DEFAULT_PATHS),
    "ai": dict(DEFAULT_AI),
    "content": dict(DEFAULT_CONTENT),
    "image_ai": dict(DEFAULT_IMAGE_AI),
    "card": dict(DEFAULT_CARD),
    "real": dict(DEFAULT_REAL),
    "topics_gen": dict(DEFAULT_TOPICS_GEN),
}

# 常见 AI 服务商预设（OpenAI 兼容协议）
AI_PRESETS = {
    "deepseek": {"label": "DeepSeek（便宜、中文稳）",
                 "api_base": "https://api.deepseek.com/v1",
                 "model": "deepseek-chat"},
    "qwen": {"label": "通义千问 DashScope",
             "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
             "model": "qwen-plus"},
    "moonshot": {"label": "月之暗面 Kimi",
                 "api_base": "https://api.moonshot.cn/v1",
                 "model": "moonshot-v1-8k"},
    "zhipu": {"label": "智谱 GLM（4.7-Flash 免费）",
              "api_base": "https://open.bigmodel.cn/api/paas/v4",
              "model": "glm-4.7-flash"},
    "zhipu45": {"label": "智谱 GLM（4.5-Flash 免费）",
                "api_base": "https://open.bigmodel.cn/api/paas/v4",
                "model": "glm-4.5-flash"},
    "openai": {"label": "OpenAI",
               "api_base": "https://api.openai.com/v1",
               "model": "gpt-4o-mini"},
    "ollama": {"label": "本地 Ollama（免费、离线）",
               "api_base": "http://127.0.0.1:11434/v1",
               "model": "qwen2.5:7b"},
    "custom": {"label": "自定义（OpenAI 兼容接口）",
               "api_base": "", "model": ""},
}


# ---------------------------------------------------------------- 读写
def _deep_merge(base, over):
    out = json.loads(json.dumps(base))
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _legacy_from_config():
    """首次运行：把旧 config.json 里写死的路径迁移过来"""
    out = json.loads(json.dumps(DEFAULT_SETTINGS))
    p = os.path.join(app_dir(), "config.json")
    if not os.path.exists(p):
        return out
    try:
        c = json.load(open(p, encoding="utf-8"))
    except Exception:
        return out
    out["paths"]["selection_sheet"] = c.get("selection_sheet", "") or ""
    out["paths"]["assets_root"] = c.get("assets_root", "") or ""
    db = c.get("db_file") or ""
    if db:
        out["paths"]["output_dir"] = os.path.dirname(resolve(db)) or ""
    old_ai = c.get("ai_title") or {}
    if old_ai.get("api_base") and old_ai.get("backend") == "ai":
        out["ai"]["api_base"] = old_ai["api_base"]
        out["ai"]["model"] = old_ai.get("model", "")
        key_env = old_ai.get("api_key_env") or ""
        if key_env:
            out["ai"]["api_key"] = os.environ.get(key_env, "")
    return out


def _guess_lnk(s):
    """没填快捷方式目录时，从素材根目录的上一级猜（该机器的目录习惯）"""
    p = (s.get("paths") or {}).get("lnk_dir")
    if p:
        return
    ar = (s.get("paths") or {}).get("assets_root") or ""
    if ar:
        cand = os.path.dirname(resolve(ar))
        if os.path.isdir(cand) and any(f.lower().endswith(".lnk")
                                       for f in os.listdir(cand)):
            s.setdefault("paths", {})["lnk_dir"] = cand


def load_settings():
    p = settings_path()
    if not os.path.exists(p):
        s = _legacy_from_config()
        _guess_lnk(s)
        save_settings(s)
        return s
    try:
        raw = json.load(open(p, encoding="utf-8"))
    except Exception:
        raw = {}
    s = _deep_merge(DEFAULT_SETTINGS, raw)
    _guess_lnk(s)
    return s


def save_settings(s):
    p = settings_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    merged = _deep_merge(DEFAULT_SETTINGS, s or {})
    merged["version"] = VERSION
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)
    return p


# ---------------------------------------------------------------- 路径解析
def resolve(p, base=None):
    """展开 ~ / 环境变量；相对路径按 程序目录 解析"""
    if not p:
        return ""
    p = os.path.expandvars(os.path.expanduser(str(p).strip()))
    if not os.path.isabs(p):
        p = os.path.join(base or app_dir(), p)
    return os.path.normpath(p)


def path_of(settings, key):
    return resolve((settings.get("paths") or {}).get(key, ""))


def resolve_all(settings):
    out = dict(settings.get("paths") or {})
    for k in list(out):
        out[k] = resolve(out[k])
    if not out.get("output_dir"):
        out["output_dir"] = (data_dir() if os.environ.get("DYM_DATA_DIR", "").strip()
                             else app_dir())
    if not out.get("browser_profile"):
        out["browser_profile"] = os.path.join(
            data_dir() if os.environ.get("DYM_DATA_DIR", "").strip() else app_dir(),
            "browser_profiles")
    return out


# ---------------------------------------------------------------- 运行配置
def load_config(cfg_file="config.json"):
    """config.json 的规则 + settings.json 的路径/文案配置，合并成运行时配置"""
    settings = load_settings()
    cfg = {}
    p = os.path.join(app_dir(), cfg_file)
    if os.path.exists(p):
        try:
            cfg = json.load(open(p, encoding="utf-8"))
        except Exception as e:
            print(f"[warn] config.json 读取失败: {e}")
    pp = resolve_all(settings)

    # 路径类：settings 优先，config 兜底（兼容旧脚本）
    if pp.get("selection_sheet"):
        cfg["selection_sheet"] = pp["selection_sheet"]
    elif cfg.get("selection_sheet"):
        cfg["selection_sheet"] = resolve(cfg["selection_sheet"])
    if pp.get("assets_root"):
        cfg["assets_root"] = pp["assets_root"]
    elif cfg.get("assets_root"):
        cfg["assets_root"] = resolve(cfg["assets_root"])
    cfg["music_root"] = pp.get("music_root") or resolve(cfg.get("music_root", ""))
    cfg["templates_root"] = pp.get("templates_root") or resolve(cfg.get("templates_root", ""))
    cfg["lnk_dir"] = pp.get("lnk_dir") or resolve(cfg.get("lnk_dir", ""))
    cfg["output_dir"] = pp.get("output_dir")
    cfg["health_assets_root"] = pp.get("health_assets_root") or cfg.get("health_assets_root", "")
    cfg["browser_profile"] = pp.get("browser_profile")
    cfg["db_file"] = resolve(cfg.get("db_file") or "ledger.db", cfg["output_dir"])
    cfg["export_xlsx"] = resolve(cfg.get("export_xlsx") or "任务台账.xlsx",
                                 cfg["output_dir"])

    # 文案/AI：settings 为主
    cfg["ai"] = dict(settings.get("ai") or {})
    cfg["image_ai"] = dict(DEFAULT_IMAGE_AI,
                           **(settings.get("image_ai") or {}))
    cfg["card"] = dict(DEFAULT_CARD, **(settings.get("card") or {}))
    cfg["real"] = dict(DEFAULT_REAL, **(settings.get("real") or {}))
    cfg["topics_gen"] = dict(DEFAULT_TOPICS_GEN,
                             **(settings.get("topics_gen") or {}))
    cfg["content"] = dict(settings.get("content") or {})
    cfg["settings"] = settings
    cfg["settings_file"] = settings_path()
    return cfg


# ---------------------------------------------------------------- 校验/检测
def validate(s):
    """返回 [(level, text)]，level: error / warn"""
    msgs = []
    pp = resolve_all(s)
    ss = pp.get("selection_sheet")
    if not ss:
        msgs.append(("error", "未选择「选品表」文件"))
    elif not os.path.exists(ss):
        msgs.append(("error", f"选品表不存在：{ss}"))
    ar = pp.get("assets_root")
    if not ar:
        msgs.append(("error", "未选择「素材根目录」"))
    elif not os.path.isdir(ar):
        msgs.append(("error", f"素材根目录不存在：{ar}"))
    ld = pp.get("lnk_dir")
    if ld and not os.path.isdir(ld):
        msgs.append(("warn", f"Chrome 快捷方式目录不存在：{ld}"))
    od = pp.get("output_dir")
    if od and not os.path.isdir(od):
        msgs.append(("warn", f"输出目录不存在，将自动创建：{od}"))
    ai = s.get("ai") or {}
    if ai.get("enabled"):
        if not ai.get("api_base"):
            msgs.append(("error", "AI 已启用但未填接口地址"))
        if not ai.get("api_key") and "ollama" not in (ai.get("provider") or ""):
            msgs.append(("warn", "AI 未填密钥，生成时将回落到本地文案引擎"))
        if not ai.get("model"):
            msgs.append(("error", "AI 已启用但未填模型名"))
    return msgs


def detect_suggestions():
    """首次运行帮用户找文件：桌面/文档/下载 里的 选品表 和 素材目录"""
    home = os.path.expanduser("~")
    roots = [os.path.join(home, "Desktop"), os.path.join(home, "桌面"),
             os.path.join(home, "Documents"), os.path.join(home, "文档"),
             os.path.join(home, "Downloads"), os.path.join(home, "下载"),
             os.environ.get("OneDrive", "")]
    out = {"selection_sheet": "", "assets_root": ""}
    sheet_hits, asset_hits = [], []
    for r in roots:
        if not r or not os.path.isdir(r):
            continue
        try:
            for name in os.listdir(r):
                full = os.path.join(r, name)
                low = name.lower()
                if os.path.isfile(full) and low.endswith((".xlsx", ".csv")) and \
                        ("选品" in name or "商品" in name or "货盘" in name):
                    sheet_hits.append(full)
                if os.path.isdir(full) and "素材" in name:
                    asset_hits.append(full)
        except Exception:
            continue
    if sheet_hits:
        out["selection_sheet"] = sorted(sheet_hits)[0]
    if asset_hits:
        out["assets_root"] = sorted(asset_hits)[0]
    return out


def brief(s=None):
    """一句话描述当前配置状态（启动时打印/界面提示）"""
    s = s or load_settings()
    pp = resolve_all(s)
    ai = s.get("ai") or {}
    ok = "已启用" if (ai.get("enabled") and ai.get("api_key")) else "未配置"
    return (f"选品表={pp.get('selection_sheet') or '未设置'} | "
            f"素材={pp.get('assets_root') or '未设置'} | "
            f"输出={pp.get('output_dir')} | AI={ok}({ai.get('model') or '-'})")


if __name__ == "__main__":
    s = load_settings()
    print("配置文件:", settings_path())
    print(brief(s))
    for lv, m in validate(s):
        print(f"  [{lv}] {m}")
    print("自动检测建议:", detect_suggestions())
