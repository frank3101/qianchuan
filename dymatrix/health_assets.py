# -*- coding: utf-8 -*-
"""养号素材库台账 + 知识卡生成编排。

目录（root 默认 /千川_免投流/养号素材，容器内挂载自 NAS）：
  _ledger.json         素材台账：已用主题、图片 sha256、最近版式、发布记录
  知识卡/已生成/<date>_<topic>_s<seq>/   每条成品的 4 张图 + meta.json

防重复 / 防同质化：
  1) 主题全库只发一次（topics 表已用即跳过）；同一账号近几天不重复同领域；
     同一天多个账号尽量不同领域；
  2) 版式 54 种组合（6 配色 × 3 封面 × 3 内容页），避开最近 12 次用过的组合；
  3) 图片 sha256 与台账所有历史图比对，撞了就换版式重画，仍撞则报错不发；
  4) 文案字符 4-gram Jaccard 相似度 ≥ 0.60 的主题直接排除。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time

import knowledge_cards
import knowledge_topics

DEFAULT_ROOT = "/千川_免投流/养号素材"
LEDGER_NAME = "_ledger.json"
EXTRA_NAME = "_topics_extra.json"   # 自动扩充主题池（文本模型生成、校验通过后落盘）
SIM_THRESHOLD = 0.60
NGRAM_N = 4
RECENT_VARIANTS_KEEP = 30
VARIANT_AVOID_LAST = 12


def root(cfg=None):
    """养号素材库根目录：优先 cfg / settings 的 health_assets_root，缺省用 NAS 挂载路径。"""
    cfg = cfg or {}
    p = ""
    paths = cfg.get("paths")
    if isinstance(paths, dict):
        p = (paths.get("health_assets_root") or "").strip()
    if not p:
        p = (cfg.get("health_assets_root") or "").strip()
    return p or DEFAULT_ROOT


def ledger_path(root_dir):
    return os.path.join(root_dir, LEDGER_NAME)


def load_ledger(root_dir):
    p = ledger_path(root_dir)
    d = {}
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f) or {}
        except Exception:
            d = {}
    d.setdefault("topics", {})     # topic_id -> {seq, date, variant, dir, hashes, title, ...}
    d.setdefault("images", {})     # sha256 -> {topic, seq, date}
    d.setdefault("variants", [])   # 最近用过的版式 key（新→旧）
    d.setdefault("history", [])    # 发布记录
    return d


def save_ledger(root_dir, data):
    os.makedirs(root_dir, exist_ok=True)
    p = ledger_path(root_dir)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


# ---------------------------------------------------------------- 主题池（内置 + 自动扩充）
def extra_path(root_dir):
    return os.path.join(root_dir, EXTRA_NAME)


def load_extra(root_dir):
    """读取自动扩充的主题列表（_topics_extra.json），缺失/损坏返回 []。"""
    p = extra_path(root_dir)
    if not os.path.exists(p):
        return []
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f) or {}
    except Exception:
        return []
    if isinstance(d, dict):
        d = d.get("topics") or []
    return [t for t in (d or []) if isinstance(t, dict) and t.get("id")]


def save_extra(root_dir, topics):
    os.makedirs(root_dir, exist_ok=True)
    p = extra_path(root_dir)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"topics": list(topics or []),
                   "updated": time.strftime("%Y-%m-%d %H:%M:%S")},
                  f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def all_topics(root_dir):
    """主题池全量 = 内置 41 个 + 自动扩充的（id 去重，内置优先）。"""
    out = list(knowledge_topics.TOPICS)
    seen = {t.get("id") for t in out}
    for t in load_extra(root_dir):
        if t.get("id") not in seen:
            out.append(t)
            seen.add(t.get("id"))
    return out


# ---------------------------------------------------------------- 文案相似度
_norm_re = re.compile(r"[^\u4e00-\u9fa5A-Za-z0-9]")
_ngram_cache: dict = {}


def _norm_text(s):
    return _norm_re.sub("", s or "").lower()


def _ngrams(text):
    s = _norm_text(text)
    if not s:
        return set()
    if len(s) < NGRAM_N:
        return {s}
    return {s[i:i + NGRAM_N] for i in range(len(s) - NGRAM_N + 1)}


def topic_text(topic):
    parts = []
    parts.extend(topic.get("cover") or [])
    parts.append(topic.get("sub") or "")
    parts.append(topic.get("title") or "")
    for pg in (topic.get("pages") or []):
        parts.append(pg.get("title") or "")
        parts.append(pg.get("body") or "")
    return "".join(parts)


def topic_ngrams(topic):
    tid = topic.get("id") or str(hash(topic_text(topic)))
    if tid not in _ngram_cache:
        _ngram_cache[tid] = _ngrams(topic_text(topic))
    return _ngram_cache[tid]


def jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def max_similarity(topic, others):
    """返回 (最大相似度, 最像的主题 id)。"""
    a = topic_ngrams(topic)
    best, bid = 0.0, ""
    for o in others or []:
        if o.get("id") == topic.get("id"):
            continue
        s = jaccard(a, topic_ngrams(o))
        if s > best:
            best, bid = s, o.get("id", "")
    return best, bid


# ---------------------------------------------------------------- 选题
def _recent_domains_for(root_data, seq, limit=3, keep_days=7):
    """该账号最近几天（按日期新→旧）用过的领域。"""
    rows = [(v.get("date", ""), v.get("domain", ""))
            for v in (root_data.get("topics") or {}).values()
            if int(v.get("seq", -1)) == int(seq)]
    rows.sort(reverse=True)
    out = []
    for _, dom in rows[:limit]:
        if dom and dom not in out:
            out.append(dom)
    return out


def today_domains(root_data, today):
    return {v.get("domain") for v in (root_data.get("topics") or {}).values()
            if v.get("date") == today and v.get("domain")}


def pick_topic(root_dir, seq, date_str, month=None, topics=None, ledger=None):
    """选一个未用过、文案不重复、领域尽量不撞的主题；没有可用主题返回 None。
    topics 缺省 = 内置主题 + 自动扩充主题（all_topics）。"""
    topics = topics if topics is not None else all_topics(root_dir)
    d = ledger if ledger is not None else load_ledger(root_dir)
    used = set((d.get("topics") or {}).keys())
    avoid_today = today_domains(d, date_str)
    avoid_recent = set(_recent_domains_for(d, seq))
    seed = f"{date_str}:{seq}"
    # 1) 过滤：未用过、月份符合、文案相似度 < 阈值
    cands = []
    for t in topics:
        tid = t.get("id")
        if not tid or tid in used:
            continue
        months = t.get("months")
        if months and month is not None and int(month) not in months:
            continue
        sim, sim_id = max_similarity(t, topics)
        if sim >= SIM_THRESHOLD:
            continue
        cands.append(t)
    if not cands:
        return None
    # 2) 排序：同一天不撞领域 > 本号近几天不撞领域 > 稳定哈希（按日期/账号散列）
    def rank(t):
        dom = t.get("domain", "")
        same_day = 1 if dom in avoid_today else 0
        recent = 1 if dom in avoid_recent else 0
        h = hashlib.sha1(f"{seed}:{t.get('id')}".encode("utf-8")).hexdigest()
        return (same_day, recent, h)
    cands.sort(key=rank)
    return cands[0]


# ---------------------------------------------------------------- 生成 + 去重
def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _pick_variant(d, seed_text):
    avoid = list(d.get("variants") or [])[:VARIANT_AVOID_LAST]
    return knowledge_cards.choose_variant(seed_text, avoid_keys=avoid)


def generate_cards(root_dir, topic, seq, date_str, max_retries=3, base_dir=None,
                   dry=False):
    """按主题生成 4 张知识卡：选版式 → 渲染 → 图片 sha256 去重校验（撞了换版式重试）。

    base_dir: 输出根（默认 <root>/知识卡/已生成）；生成成功即把主题登记为已用
    （宁可烧掉主题，也绝不重复使用）。dry=True（演练）输出到 知识卡/演练、
    不烧主题、不写台账。返回 {"files", "out_dir", "variant", "hashes"}。
    """
    d = load_ledger(root_dir)
    if not dry and topic.get("id") in (d.get("topics") or {}):
        raise RuntimeError(f"主题已用过: {topic.get('id')}（知识卡全库不重复使用）")
    gen_root = base_dir or os.path.join(
        root_dir, "知识卡", "演练" if dry else "已生成")
    out_dir = os.path.join(gen_root, f"{date_str}_{topic['id']}_s{seq}")
    if os.path.exists(out_dir):
        out_dir += "_" + time.strftime("%H%M%S")
    used_hashes = set((d.get("images") or {}).keys())
    last_err = None
    for attempt in range(max_retries):
        variant = _pick_variant(d, f"{date_str}:{topic['id']}:{seq}:{attempt}:{time.time()}")
        try:
            if os.path.isdir(out_dir):
                import shutil
                shutil.rmtree(out_dir, ignore_errors=True)
            res = knowledge_cards.render_topic(topic, out_dir, variant=variant)
            hashes = [_sha256_file(p) for p in res["files"]]
            clash = [h for h in hashes if h in used_hashes]
            if clash:
                last_err = f"图片与历史素材重复({clash[0][:12]}…)"
                print(f"    [养号素材] {last_err}，换版式重画（第{attempt + 1}/{max_retries}次）")
                continue
            if len(set(hashes)) != len(hashes):
                last_err = "同组图片内部重复"
                print(f"    [养号素材] {last_err}，换版式重画")
                continue
            if dry:
                return {"files": res["files"], "out_dir": out_dir,
                        "variant": variant, "hashes": hashes,
                        "meta": res.get("meta") or {}}
            # 成功：登记主题 + 图片哈希 + 最近版式
            rel_dir = os.path.relpath(out_dir, root_dir).replace("\\", "/")
            rec = {
                "topic_id": topic["id"], "domain": topic.get("domain", ""),
                "title": topic.get("title", ""), "seq": int(seq), "date": date_str,
                "variant": variant["key"], "dir": rel_dir,
                "files": [os.path.basename(p) for p in res["files"]],
                "hashes": hashes, "status": "generated",
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            d["topics"][topic["id"]] = rec
            for h in hashes:
                d["images"][h] = {"topic": topic["id"], "seq": int(seq), "date": date_str}
            vlist = [variant["key"]] + [x for x in (d.get("variants") or []) if x != variant["key"]]
            d["variants"] = vlist[:RECENT_VARIANTS_KEEP]
            save_ledger(root_dir, d)
            return {"files": res["files"], "out_dir": out_dir, "variant": variant,
                    "hashes": hashes, "meta": res.get("meta") or {}}
        except Exception as e:  # 渲染失败/IO错误
            last_err = str(e)[:200]
            print(f"    [养号素材] 生成失败（第{attempt + 1}/{max_retries}次）：{last_err}")
    raise RuntimeError(f"知识卡生成/去重失败: {last_err}")


def record_published(root_dir, topic_id, seq, title="", vid="", tags=None):
    """发布成功后补记：vid、标题、话题、状态。"""
    d = load_ledger(root_dir)
    rec = (d.get("topics") or {}).get(topic_id)
    if rec:
        rec["status"] = "published"
        rec["vid"] = vid
        rec["post_title"] = title
        rec["post_tags"] = list(tags or [])
        rec["published_ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    d.setdefault("history", []).append({
        "topic_id": topic_id, "seq": int(seq), "title": title, "vid": vid,
        "tags": list(tags or []), "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    })
    d["history"] = d["history"][-500:]
    save_ledger(root_dir, d)


def summary(cfg=None):
    """给 WebUI / 日志看的素材库概况。"""
    r = root(cfg)
    d = load_ledger(r) if os.path.isdir(r) else {"topics": {}, "images": {}, "variants": [], "history": []}
    used = d.get("topics") or {}
    topics = all_topics(r)
    total = len(topics)
    by_domain = {}
    for t in topics:
        dom = t.get("domain", "")
        by_domain.setdefault(dom, [0, 0])
        by_domain[dom][1] += 1
        if t.get("id") in used:
            by_domain[dom][0] += 1
    return {
        "root": r, "exists": os.path.isdir(r),
        "topics_total": total, "topics_used": len(used),
        "topics_left": max(0, total - len(used)),
        "topics_builtin": len(knowledge_topics.TOPICS),
        "topics_extra": max(0, total - len(knowledge_topics.TOPICS)),
        "published": sum(1 for v in used.values() if v.get("status") == "published"),
        "domains": [{"domain": k, "used": v[0], "total": v[1]}
                    for k, v in sorted(by_domain.items())],
    }
