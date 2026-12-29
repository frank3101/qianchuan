# -*- coding: utf-8 -*-
"""企业微信互通（自建应用）。

链路：微信发指令 -> 企业微信回调 -> 云服务器中转(转发) -> NAS /api/wecom/callback
      NAS 处理后加密回复 / 主动发消息走 云服务器 /qyapi 反代（出口IP=云服务器=可信IP）。

支持指令（用户在应用里发文本消息）：
  状态            检测全部账号的 抖音/千川 登录状态
  获取素材 20     自动选品20个 + 下载素材 + 特效 + 文案（回复 Y 确认执行）
  发布            列出账号，回复「发布 1,3」或「发布 all」确认执行一键发布
  爆款 <商品ID>   多个ID用英文逗号分隔，全员分发（回复 Y 确认执行）
  Y / 确认        确认上一步待执行的操作
  N / 取消        取消待执行操作
  帮助            查看指令菜单
"""
import base64
import binascii
import hashlib
import json
import os
import re
import struct
import sys
import threading
import time
import xml.etree.ElementTree as ET
from collections import deque

try:
    from Crypto.Cipher import AES
except ImportError:                      # 容器首次启动自动装依赖
    import subprocess as _sp
    import sys as _sys
    try:
        _sp.run([_sys.executable, "-m", "pip", "install", "--quiet",
                 "--disable-pip-version-check", "pycryptodome"],
                check=True, timeout=180)
        from Crypto.Cipher import AES
    except Exception as _e:              # 装不上时回调功能不可用，但不影响其他功能
        AES = None
        print("[wecom] pycryptodome 安装失败，回调加解密不可用:", _e)

import requests

CFG_PATH = os.environ.get("WECOM_CFG",
                          os.path.join(os.environ.get("PIPE_DATA_DIR", "/data"),
                                       "wecom.json"))
DEFAULT_CFG = {
    "enabled": False,
    "corpid": "", "agentid": 0, "secret": "",
    "token": "", "aes_key": "",            # 接收消息页生成的 Token / EncodingAESKey(43位)
    "proxy_base": "",                      # 留空 = 直连 https://qyapi.weixin.qq.com
                                           # 走云服务器代理时填 http://<云IP>/qyapi
    "notify": True,                        # 任务结束自动推送
}
_cfg_lock = threading.Lock()
_token_cache = {"v": "", "exp": 0.0}
_pending = {}                              # user -> {"action","data","expire"}
_pending_lock = threading.Lock()
MON = {"running": set(), "started": False}
PUSH_LOG = deque(maxlen=50)                # 推送日志（页面「推送日志」卡展示）


def _push_log(msg):
    PUSH_LOG.append(f"[{time.strftime('%H:%M:%S')}] {msg}")


def _app_mod():
    """拿主 app 模块（uvicorn 以 webui.app:app 或 app:app 加载都能取到）"""
    import sys
    return (sys.modules.get("webui.app") or sys.modules.get("app")
            or sys.modules.get("__main__"))


# ---------------------------------------------------------------- 配置
def load_cfg():
    with _cfg_lock:
        try:
            c = json.load(open(CFG_PATH, encoding="utf-8"))
        except Exception:
            c = {}
    out = dict(DEFAULT_CFG)
    out.update(c or {})
    return out


def save_cfg(c):
    with _cfg_lock:
        merged = dict(DEFAULT_CFG)
        merged.update(c or {})
        tmp = CFG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CFG_PATH)
        _token_cache["v"] = ""
    return merged


def _api_base():
    base = (load_cfg().get("proxy_base") or "").strip().rstrip("/")
    return base if base else "https://qyapi.weixin.qq.com"


# ---------------------------------------------------------------- 加解密（企业微信官方方案）
def _aes_key(cfg):
    raw = (cfg.get("aes_key") or "").strip()
    if len(raw) != 43:
        raise ValueError("EncodingAESKey 必须是 43 位")
    return base64.b64decode(raw + "=")


def _signature(token, ts, nonce, encrypt):
    return hashlib.sha1("".join(sorted([token, ts, nonce, encrypt])).encode()).hexdigest()


def _decrypt(encrypt_b64, cfg):
    key = _aes_key(cfg)
    data = base64.b64decode(encrypt_b64)
    plain = AES.new(key, AES.MODE_CBC, key[:16]).decrypt(data)
    pad = plain[-1]
    if not (1 <= pad <= 32):
        pad = 0
    plain = plain[:-pad] if pad else plain
    _rnd, length = plain[:16], struct.unpack(">I", plain[16:20])[0]
    return plain[20:20 + length].decode("utf-8", "ignore")


def _encrypt(plain, cfg):
    key = _aes_key(cfg)
    msg = plain.encode("utf-8")
    receiveid = (cfg.get("corpid") or "").encode("utf-8")
    data = os.urandom(16) + struct.pack(">I", len(msg)) + msg + receiveid
    pad = 32 - len(data) % 32
    data += bytes([pad]) * pad
    return base64.b64encode(AES.new(key, AES.MODE_CBC, key[:16]).encrypt(data)).decode()


def _xml_text(xml_str, tag):
    try:
        root = ET.fromstring(xml_str)
        el = root.find(tag)
        if el is None:
            return ""
        t = (el.text or "").strip()
        if not t:
            c = el.find("CDATA")     # <![CDATA[...]]> 会被解析成子节点
            if c is not None:
                t = (c.text or "").strip()
        return t
    except ET.ParseError:
        m = re.search(rf"<{tag}>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{tag}>",
                      xml_str, re.S)
        return (m.group(1).strip() if m else "")


def _reply_xml(cfg, plain_msg, nonce, ts, user=""):
    # 关键：企业微信解密后必须拿到一条合法的「被动回复 XML」，而不是纯文本。
    # 之前直接把纯文本加密，客户端解出来不是 XML 就丢弃，表现为「收得到、看不到回复」。
    # 这里按官方协议先把文本包成 text 消息（ToUserName=发消息的成员），再整体加密。
    safe = (plain_msg or "").replace("]]>", "]]&gt;")
    inner = ("<xml>"
             "<ToUserName><![CDATA[{user}]]></ToUserName>"
             "<FromUserName><![CDATA[{corp}]]></FromUserName>"
             "<CreateTime>{ts}</CreateTime>"
             "<MsgType><![CDATA[text]]></MsgType>"
             "<Content><![CDATA[{content}]]></Content>"
             "</xml>").format(user=user or "@all",
                              corp=(cfg.get("corpid") or ""), content=safe, ts=ts)
    enc = _encrypt(inner, cfg)
    sig = _signature(cfg.get("token", ""), ts, nonce, enc)
    # 外层被动响应包只能含这四个字段（企业微信官方协议）
    return ("<xml>"
            "<Encrypt><![CDATA[{enc}]]></Encrypt>"
            "<MsgSignature><![CDATA[{sig}]]></MsgSignature>"
            "<TimeStamp>{ts}</TimeStamp><Nonce><![CDATA[{nonce}]]></Nonce>"
            "</xml>").format(enc=enc, sig=sig, ts=ts, nonce=nonce)


# ---------------------------------------------------------------- API 调用
def create_menu():
    """创建/更新企业微信应用底部菜单（点菜单即发指令，2026-11-25）"""
    cfg = load_cfg()
    if not cfg.get("enabled") or not cfg.get("corpid") or not cfg.get("secret"):
        return {"ok": False, "msg": "企业微信未启用或凭证未配置"}
    body = {"button": [
        {"name": "源素材获取", "sub_button": [
            {"type": "click", "name": "一键获取素材", "key": "mat_get"},
            {"type": "click", "name": "处理选品车", "key": "cart_proc"}]},
        {"name": "千川添素材", "sub_button": [
            {"type": "click", "name": "一键发布", "key": "pub_one"},
            {"type": "click", "name": "爆品发布", "key": "pub_hot"},
            {"type": "click", "name": "今日统计", "key": "today_stats"}]},
        {"type": "click", "name": "健康分", "key": "night_health"},
    ]}
    j = requests.post(f"{_api_base()}/cgi-bin/menu/create",
                      params={"access_token": _token(),
                              "agentid": cfg.get("agentid")},
                      json=body, timeout=15).json()
    if j.get("errcode") != 0:
        _push_log(f"❌ 菜单创建失败 {j.get('errcode')} {j.get('errmsg')}")
        return {"ok": False, "msg": f"{j.get('errcode')} {j.get('errmsg')}"}
    _push_log("✅ 企微菜单已创建/更新")
    return {"ok": True}


def _token():
    cfg = load_cfg()
    now = time.time()
    if _token_cache["v"] and now < _token_cache["exp"]:
        return _token_cache["v"]
    r = requests.get(f"{_api_base()}/cgi-bin/gettoken", params={
        "corpid": cfg.get("corpid", ""), "corpsecret": cfg.get("secret", "")},
        timeout=15)
    j = r.json()
    if j.get("errcode") != 0:
        raise RuntimeError(f"gettoken 失败: {j.get('errcode')} {j.get('errmsg')}")
    _token_cache["v"] = j["access_token"]
    _token_cache["exp"] = now + max(60, j.get("expires_in", 7200) - 300)
    return _token_cache["v"]


def send_text(content, to_user="@all"):
    cfg = load_cfg()
    if not cfg.get("enabled") or not cfg.get("corpid") or not cfg.get("secret"):
        _push_log(f"⚠️ 发送跳过：未启用或凭证未配置（{content[:20]}…）")
        return {"ok": False, "msg": "企业微信未启用或凭证未配置"}
    j = requests.post(f"{_api_base()}/cgi-bin/message/send",
                      params={"access_token": _token()},
                      json={"touser": to_user, "msgtype": "text",
                            "agentid": cfg.get("agentid"),
                            "text": {"content": content[:2000]}},
                      timeout=15).json()
    if j.get("errcode") != 0:
        print(f"[wecom] 发消息失败: {j.get('errcode')} {j.get('errmsg')}")
        _push_log(f"❌ 发送失败 {j.get('errcode')} {j.get('errmsg')}")
        return {"ok": False, "msg": f"{j.get('errcode')} {j.get('errmsg')}"}
    _push_log(f"✅ 已推送到微信（{len(content)} 字）")
    return {"ok": True}


# ---------------------------------------------------------------- 回调入口
def verify_url(params):
    """GET 回调验证：解出 echostr 明文原样返回"""
    cfg = load_cfg()
    if AES is None:
        raise RuntimeError("pycryptodome 不可用")
    sig = _signature(cfg.get("token", ""), params.get("timestamp", ""),
                     params.get("nonce", ""), params.get("echostr", ""))
    if sig != params.get("msg_signature", ""):
        raise ValueError("签名校验失败")
    return _decrypt(params.get("echostr", ""), cfg)


def handle_message(params, xml_body):
    """POST 回调：解密 -> 处理指令/菜单事件 -> 加密回复（超时/异常一律回空串防止重试风暴）"""
    cfg = load_cfg()
    ts, nonce = params.get("timestamp", ""), params.get("nonce", "")
    try:
        enc = _xml_text(xml_body, "Encrypt")
        sig = _signature(cfg.get("token", ""), ts, nonce, enc)
        if sig != params.get("msg_signature", ""):
            print("[wecom] 消息签名校验失败")
            return "", 200
        xml = _decrypt(enc, cfg)
        root = ET.fromstring(xml)
        msg_type = (root.findtext("MsgType") or "").strip()
        if msg_type == "event":
            # 2026-11-25：支持应用底部菜单点击（click 事件）
            ev = (root.findtext("Event") or "").strip().lower()
            key = (root.findtext("EventKey") or "").strip()
            if ev == "click" and key:
                user = (root.findtext("FromUserName") or "").strip()
                reply = _on_click(user, key)
                return _reply_xml(cfg, reply, nonce, ts, user), 200
            return "", 200
        if msg_type != "text":
            return "", 200
        content = (root.findtext("Content") or "").strip()
        user = (root.findtext("FromUserName") or "").strip()
        reply = _dispatch(user, content)
        return _reply_xml(cfg, reply, nonce, ts, user), 200
    except Exception as e:
        print(f"[wecom] 消息处理异常: {e}")
        return "", 200


# ---------------------------------------------------------------- 指令
HELP = ("【免投流工坊 · 企业微信指令】\n"
        "状态 —— 检测所有账号 抖音/千川 登录状态\n"
        "获取素材 20 —— 自动选品20个+下载素材+特效+文案（数字=采集数量）\n"
        "处理选品车 —— 表+池里都有的移出车；没入库/没素材的下载并录表\n"
        "发布 —— 列出账号，回复「发布 1,3」或「发布 all」执行一键发布\n"
        "爆款 <商品ID> —— 多个ID英文逗号分隔，全员多号分发\n"
        "健康分 [序号|all] —— 补健康分作品（仅限开启「夜间补发」的账号，可全选）\n"
        "统计 —— 今日各账号发布情况\n"
        "也可直接点应用底部菜单（源素材获取 / 千川添素材 / 健康分）\n"
        "Y/确认 执行待确认操作；N/取消 放弃\n"
        "帮助 —— 显示本菜单")


def _fmt_status(res):
    lines = [f"【登录状态】{res.get('ts', '')}"]
    for r in res.get("results", []):
        d = "✅" if r.get("douyin") else "❌"
        q = "✅" if r.get("qianchuan") else "❌"
        lines.append(f"{r.get('seq')}. {r.get('name','')}  抖音{d} 千川{q}")
    lines.append(f"合计: 抖音 {res.get('douyin_ok', 0)}/{res.get('checked', 0)}, "
                 f"千川 {res.get('qianchuan_ok', 0)}/{res.get('checked', 0)}")
    return "\n".join(lines)


def _fmt_accounts():
    _app = _app_mod()
    m = _app._dm_acc_mgr()
    rows = m.load_accounts()
    if not rows:
        return "（还没有账号，请先到控制台「账号管理」生成）"
    lines = ["【发布账号】"]
    for a in rows:
        lines.append(f"{a.get('seq')}. {a.get('name','')}")
    lines.append("回复「发布 1,3」发布指定账号；「发布 all」发布全部账号")
    return "\n".join(lines)


def _set_pending(user, action, data):
    with _pending_lock:
        _pending[user] = {"action": action, "data": data,
                          "expire": time.time() + 300}


def _pop_pending(user):
    with _pending_lock:
        p = _pending.pop(user, None)
        if p and p.get("expire", 0) < time.time():
            p = None
        return p


def _peek_pending(user):
    with _pending_lock:
        p = _pending.get(user)
        return p if (p and p.get("expire", 0) >= time.time()) else None


def _night_health_eligible():
    """健康分菜单可选账号：仅「夜间补发」已开启且未封禁的账号。"""
    _app = _app_mod()
    m = _app._dm_acc_mgr()
    rows = m.load_accounts() or []
    out = []
    for a in rows:
        try:
            if not m.night_post_enabled(a) or m.banned(a):
                continue
        except Exception:
            continue
        out.append(a)
    return out, m


def _night_health_menu_text(rows, m):
    lines = ["【健康分 · 补发无购物车作品】",
             "请选择要补发的账号（仅列出已开启「夜间补发」且未封禁的账号）："]
    for a in rows:
        seq = a.get("seq")
        name = a.get("name") or f"{seq}号"
        try:
            mode = m.HEALTH_MODE_LABELS.get(m.health_mode(a), m.health_mode(a))
        except Exception:
            mode = "知识卡"
        tail = f"（{mode}）"
        try:
            if m.night_blocked_today(a):
                tail += " ⚠今晚投稿受限"
        except Exception:
            pass
        lines.append(f"{seq}. {name} {tail}")
    lines.append("回复序号选择单个/多个，如 1 或 1,3")
    lines.append("回复 all 全选（" + ",".join(str(a.get("seq")) for a in rows) + "）")
    lines.append("回复 N 取消")
    return "\n".join(lines)


def _night_health_pick(user, text):
    """处理健康分选号回复：序号列表 / all 全选；校验仅限夜间补发账号。"""
    rows, m = _night_health_eligible()
    if not rows:
        _pop_pending(user)
        return "【健康分】没有可补发的账号：需要先在控制台「账号管理」开启「夜间补发」（且未封禁）。"
    by_seq = {}
    for a in rows:
        try:
            by_seq[int(a.get("seq"))] = a
        except (TypeError, ValueError):
            continue
    raw = (text or "").strip().lower()
    raw = raw.replace("，", ",").replace("、", ",").replace(" ", ",")
    if raw in ("all", "全部", "全选"):
        sel = [int(a.get("seq")) for a in rows if str(a.get("seq")).isdigit()]
    else:
        parts = [x for x in re.split(r"[,\s]+", raw) if x]
        if not parts or not all(p.isdigit() for p in parts):
            return ("格式不对：请回复序号（如 1 或 1,3），或回复 all 全选，N 取消。\n"
                    + _night_health_menu_text(rows, m))
        sel = []
        for p in parts:
            s = int(p)
            if s not in by_seq:
                allowed = ",".join(str(x) for x in by_seq)
                return (f"账号 {p} 不在可选范围（仅限已开启「夜间补发」且未封禁：{allowed}）。\n"
                        "请重新回复序号，或 N 取消。")
            if s not in sel:
                sel.append(s)
    if not sel:
        return "没有选中任何账号，请重新回复序号，或 N 取消。"
    _pop_pending(user)
    acc_txt = ",".join(str(s) for s in sel)
    _set_pending(user, "night_health", acc_txt)
    names = "、".join(f"{s}.{by_seq[s].get('name') or ''}" for s in sel)
    blocked = []
    for s in sel:
        try:
            if m.night_blocked_today(by_seq[s]):
                blocked.append(str(s))
        except Exception:
            pass
    extra = (f"\n⚠ 其中账号 {','.join(blocked)} 今晚已标记投稿受限，执行时会自动跳过。"
             if blocked else "")
    return (f"即将执行【健康分 · 补发作品】，账号：{names}\n"
            "· 各按该号「补健康分」方式（知识卡/实拍）发布 1 条无购物车作品\n"
            "· 当天已成功发过的账号自动跳过" + extra +
            "\n回复 Y 确认，N 取消。")


def _fmt_today():
    """今日各账号发布情况（复用控制台「今日统计与配额」的数据源）"""
    _app = _app_mod()
    sys.path.insert(0, _app.DM_DIR)
    import app_settings
    import stats as dm_stats
    from ledger import Ledger
    cfgm = app_settings.load_config()
    d = dm_stats.today(cfgm)
    cur = {int(a.get("seq", 0)): (a.get("name") or f"账号{a.get('seq')}")
           for a in _app._dm_acc_mgr().load_accounts()}
    by_seq = {a.get("seq"): a for a in d.get("accounts", [])}
    L = Ledger(cfgm)
    lines = [f"【今日统计】{time.strftime('%Y-%m-%d %H:%M')}"]
    tot_fx = tot_plan = tot_ex = tot_hide = 0
    for seq in sorted(cur):
        a = by_seq.get(seq) or {}
        fx, plan = a.get("fx_count", 0), a.get("plan_count", 0)
        ex, hide = a.get("exists_count", 0), a.get("hide_count", 0)
        info = L.get(seq) or {}
        if info.get("manual_count"):
            limit = info["manual_count"]
        elif info.get("fans_updated") and info.get("publish_count"):
            limit = info["publish_count"]
        else:
            limit = None
        pub, extra = L.published_today(seq), L.extra_today(seq)
        left = max(0, limit - pub - extra) if limit else None
        tail = (f" 剩余额度{left}/{limit}" if limit else " 上限未采集")
        lines.append(f"{seq}. {cur[seq]}：已发{fx} 计划{plan}(已存在{ex}) "
                     f"素材{a.get('qc_videos', 0)} 隐藏{hide}{tail}")
        tot_fx += fx; tot_plan += plan; tot_ex += ex; tot_hide += hide
    lines.append(f"合计：已发 {tot_fx}，计划 {tot_plan}（已存在 {tot_ex}），隐藏 {tot_hide}")
    return "\n".join(lines)


def _on_click(user, key):
    """应用底部菜单点击（click 事件）——映射到对应指令/引导"""
    if key == "mat_get":                     # 主菜单1：源素材获取
        _set_pending(user, "mat_await", True)
        return ("【一键获取素材】请回复采集数量（纯数字），如 20\n"
                "流程：自动选品 → 下载素材 → 特效 → 文案\n取消发 N")
    if key == "pub_one":                     # 子菜单：一键发布
        return _fmt_accounts()
    if key == "cart_proc":                   # 子菜单：处理选品车
        _set_pending(user, "cart_proc", None)
        return ("即将执行【处理选品车】：\n"
                "· 在选品表且素材已下载的 → 移出选品车\n"
                "· 没入库/没素材的 → 下载素材并写入选品表\n"
                "耗时与商品数成正比，进度推送到这里。\n回复 Y 确认，N 取消。")
    if key == "pub_hot":                     # 子菜单：爆品发布
        _set_pending(user, "hot_await", True)
        return ("【爆品发布】请回复商品ID（多个用英文逗号分隔）\n"
                "如 3430753562538411077,3441128910748784554\n取消发 N")
    if key == "today_stats":                 # 子菜单：今日统计
        try:
            return _fmt_today()
        except Exception as e:
            return f"今日统计获取失败: {str(e)[:150]}"
    if key == "night_health":                # 主菜单3：健康分
        rows, m = _night_health_eligible()
        if not rows:
            return ("【健康分】没有可补发的账号：\n"
                    "需要先在控制台「账号管理」开启对应账号的「夜间补发」（且未封禁）。")
        _set_pending(user, "night_health_await", None)
        return _night_health_menu_text(rows, m)
    return "未知菜单：" + key


def _dispatch(user, content):
    _app = _app_mod()
    text = content.strip()
    low = text.lower()

    # 1) 确认/取消
    if low in ("y", "yes", "确认", "是", "好"):
        p = _pop_pending(user)
        if not p:
            return "当前没有待确认的操作。发「帮助」查看指令。"
        act, d = p["action"], p["data"]
        try:
            if act == "material":
                r = _app.xuanpin_run(_app.XuanpinReq(mode="all", limit=int(d)))
                return f"✅ 已开始：自动选品 {d} 个 → 下载素材 → 特效 → 文案。\n进度见控制台「源素材获取」运行日志，完成后我会再通知你。"
            if act == "publish":
                r = _app.dymatrix_run(_app.DymatrixReq(
                    cmd="publish", account=d, real=True))
                return f"✅ 一键发布已启动（账号: {('全部' if d=='all' else d)}）。完成后我会通知你。"
            if act == "forced":
                return f"✅ 爆款多号分发已启动（商品: {d}）。完成后我会通知你。"
            if act == "cart_proc":
                r = _app.xuanpin_run(_app.XuanpinReq(mode="cart-process"))
                return "✅ 处理选品车已启动：先同步/清理，再下载剩余商品素材。完成后我会通知你。"
            if act == "night_health":
                acc_arg = str(d or "all")
                _app.dymatrix_run(_app.DymatrixReq(
                    cmd="night-health", account=acc_arg))
                scope = ("全部已开启「夜间补发」的账号" if acc_arg == "all"
                         else f"账号 {acc_arg}")
                return (f"✅ 夜间补发已启动：{scope} 各发布 1 条无购物车作品。\n"
                        "每个账号成功/失败都会通知到这里；当天已成功发过或今晚受限的账号自动跳过。")
        except Exception as e:
            return f"启动失败: {str(e)[:200]}"
        return "未知操作"

    if low in ("n", "no", "取消", "算了"):
        _pop_pending(user)
        return "已取消。"

    # 1.5) 菜单点击后的等待输入：纯采集数量 / 纯商品ID
    p = _peek_pending(user)
    if p and p.get("action") == "mat_await":
        _pop_pending(user)
        if re.fullmatch(r"\d+", text):
            n = int(text)
            _set_pending(user, "material", n)
            return (f"即将执行【一键获取素材】：自动选品 {n} 个 → 下载源素材 → "
                    f"特效视频 → 文案。\n回复 Y 确认，N 取消。")
        return "已退出数量输入。\n\n" + HELP
    if p and p.get("action") == "hot_await":
        _pop_pending(user)
        pids = re.sub(r"[^\d,]", "", text).strip(",")
        if pids and re.fullmatch(r"[\d,，\s]+", text):
            _set_pending(user, "forced", pids)
            return (f"即将执行【爆款多号分发】，商品: {pids}\n"
                    f"所有账号每个号各发一遍，受每日上限限制。\n回复 Y 确认，N 取消。")
        return "已退出商品ID输入。\n\n" + HELP
    if p and p.get("action") == "night_health_await":
        return _night_health_pick(user, text)

    # 1.6) 健康分指令（等价于点击底部「健康分」菜单）
    if text in ("健康分", "补健康分"):
        return _on_click(user, "night_health")
    m = re.match(r"^(?:健康分|补健康分)\s+(.+)$", text)
    if m:
        _set_pending(user, "night_health_await", None)
        return _night_health_pick(user, m.group(1))

    # 2) 状态
    if text in ("状态", "登录状态", "账号状态"):
        res = _app._daily_check_all()
        return _fmt_status(res)

    # 3) 获取素材 N
    m = re.match(r"^(获取素材|采集|一键获取|选品)\s*(\d+)?$", text)
    if m:
        n = int(m.group(2) or 0)
        if n <= 0:
            return "请带上采集数量，例如：获取素材 20\n（自动选品20个 → 下载素材 → 特效 → 文案）"
        _set_pending(user, "material", n)
        return f"即将执行【一键获取素材】：自动选品 {n} 个 → 下载源素材 → 特效视频 → 文案。\n筛选条件按默认（月销≥1w、佣金≥30%）。\n回复 Y 确认，N 取消。"

    # 4) 发布
    if text == "发布":
        return _fmt_accounts()
    m = re.match(r"^发布\s*(all|全部|[\d,\s，、]+)$", text, re.I)
    if m:
        acc = "all" if m.group(1).lower() in ("all", "全部") \
            else re.sub(r"[^\d,]", "", m.group(1)).strip(",")
        if not acc:
            return "账号格式不对，例如：发布 1,3 或 发布 all"
        if acc != "all":
            seqs = [s for s in acc.split(",") if s]
            valid = {str(a.get("seq")) for a in _app._dm_acc_mgr().load_accounts()}
            bad = [s for s in seqs if s not in valid]
            if bad:
                return f"账号 {','.join(bad)} 不存在。先发「发布」查看账号列表。"
            acc = ",".join(seqs)
        _set_pending(user, "publish", acc)
        return f"即将执行【一键发布】，账号: {('全部账号' if acc=='all' else acc)}。\n流程：发布挂车 → 千川建计划 → 按设置暂停 → 隐藏。\n回复 Y 确认，N 取消。"

    # 5) 爆款
    m = re.match(r"^(爆款|分发|全员发布)\s*([\d,，\s]+)$", text)
    if m:
        pids = re.sub(r"[^\d,]", "", m.group(2)).strip(",")
        if not pids:
            return "请填商品ID，例如：爆款 3430753562538411077,3441128910748784554"
        _set_pending(user, "forced", pids)
        return (f"即将执行【爆款多号分发】，商品: {pids}\n"
                f"已发布过该商品的账号自动跳过；发布后是否暂停千川计划跟随发布设置，受每日上限限制。\n回复 Y 确认，N 取消。")

    # 6) 待确认状态下发别的指令 -> 提示覆盖
    if _peek_pending(user):
        _pop_pending(user)
        return "上一条待确认操作已作废（你发了新指令）。\n\n" + HELP

    if text in ("帮助", "菜单", "指令", "help"):
        return HELP
    return "看不懂这条指令。\n\n" + HELP


# ---------------------------------------------------------------- 任务结束推送
def _tail_log(path, n=8, width=400):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 8000))
            lines = [l for l in f.read().decode("utf-8", "ignore").splitlines() if l.strip()]
        return "\n".join(lines[-n:])[:width]
    except Exception:
        return ""


def start_monitor(app_mod):
    """轮询 TASKS：任务从运行到结束 -> 企微推送结果 + 日志尾巴"""
    if MON["started"]:
        return
    MON["started"] = True

    def _run():
        while True:
            try:
                cfg = load_cfg()
                if cfg.get("enabled") and cfg.get("notify"):
                    cur = {}
                    for name, t in dict(app_mod.TASKS).items():
                        if name.startswith("dymatrix_night-health"):
                            continue  # 已由 run_night_health 按账号逐条推送，避免重复通知
                        proc = t.get("proc")
                        if proc is not None:
                            cur[name] = (proc.poll(), t)
                    for name, t in list(MON["running"]):
                        if name not in cur:
                            continue
                        rc, info = cur[name]
                        if rc is None:
                            continue
                        MON["running"].discard(name)
                        ok = rc == 0
                        tail = _tail_log(info.get("log", ""))
                        send_text(f"{'✅' if ok else '⚠️'} 任务 [{name}] 已结束（退出码 {rc}）\n{tail}")
                    for name in cur:
                        if cur[name][0] is None:
                            MON["running"].add(name)
                    # 收尾清理已消失的
                    MON["running"] = {n for n in MON["running"] if n in cur}
            except Exception as e:
                print(f"[wecom] monitor 异常: {e}")
            time.sleep(15)

    threading.Thread(target=_run, daemon=True, name="wecom-monitor").start()
