# -*- coding: utf-8 -*-
"""批量预生成文案：把素材目录里所有商品一次性写好，存进文案库。

发布时 step1 直接取用，不再临场调用 AI（也不会因为限流耽误发布）。

命令行：
    python run.py gen-copy                 # 素材目录全部商品，每个补到 2 条
    python run.py gen-copy --count 3       # 每个商品补到 3 条
    python run.py gen-copy --pid 3517...   # 只生成指定商品
    python run.py gen-copy --force         # 已有库存也重新生成
"""
import time

import copy_lib
import product_meta
import title_gen


def generate(cfg, pids, per_product=2, cb=None, stop=None, force=False):
    """cb(dict) 进度回调：{pid, idx, total, title, engine, ok, msg}"""
    total = len(pids) * per_product
    done = ok = fail = skip = 0
    model = (cfg.get("ai") or {}).get("model", "")
    for pid in pids:
        meta = product_meta.get(cfg, pid)
        if not meta.get("title"):
            # 选品表里没标题：生成只会瞎编（AI 拿到编号胡诌），直接跳过
            skip += 1
            done += per_product
            if cb:
                cb({"pid": pid, "idx": done, "total": total, "ok": False,
                    "title": "", "engine": "skip",
                    "msg": f"{pid} 缺标题，跳过（先跑「📝 补充标题」）"})
            continue
        have, _ = copy_lib.count(cfg, pid)
        need = per_product if force else max(0, per_product - have)
        if need == 0:
            skip += 1
            done += per_product
            if cb:
                cb({"pid": pid, "idx": done, "total": total, "ok": True,
                    "title": "", "engine": "skip",
                    "msg": f"已有 {have} 条，跳过"})
            continue
        for i in range(need):
            if stop and stop():
                if cb:
                    cb({"pid": pid, "idx": done, "total": total, "ok": False,
                        "title": "", "engine": "stop", "msg": "已停止"})
                return {"ok": ok, "fail": fail, "skip": skip, "stopped": True}
            try:
                r = title_gen.generate_content(cfg, pid)
                copy_lib.add(cfg, pid, r, model=model)
                ok += 1
                msg = r["title"]
            except Exception as e:
                fail += 1
                r = {"engine": "error"}
                msg = f"{type(e).__name__}: {e}"[:120]
            done += 1
            if cb:
                cb({"pid": pid, "idx": done, "total": total, "ok": "error" not in r.get("engine", ""),
                    "title": msg, "engine": r.get("engine"),
                    "msg": f"{pid} 第{i + 1}条"})
            time.sleep(0.6)   # 免费模型别打太猛
    return {"ok": ok, "fail": fail, "skip": skip, "stopped": False}


# ---------- 手动粘贴导入文案 ----------
# 用户在豆包/Kimi 等网页版 AI 问好文案后，整段复制粘贴进来，按商品入库。
# 解析规则（宽松）：
#   - 逐行处理；空行忽略；形如「1. 」「① 」「- 」的序号前缀剥掉
#   - 每行可带 #话题（中英文 # 均可），话题抽到 tag_seeds
#   - 剩下的正文作为 title（发布用的主标题）
#   - 也兼容「标题 | 话题」竖线分隔，或「标题：xxx 话题：#a #b」
#   - 支持用「---」或空行分段；总之能抠出标题就算一条
import re as _re


def _parse_pasted_line(line):
    """解析一行粘贴文案 -> dict(title, tag_seeds) 或 None"""
    s = (line or "").strip()
    if not s or s in ("---", "———"):
        return None
    # 剥序号：1. / 1、/ ① / (1) / -  / •
    s = _re.sub(r"^\s*(?:\d+\s*[.、)）]|[①-⑳]|[（(]\d+[)）]|[-•*])\s*", "", s).strip()
    if not s:
        return None
    # 提取话题（#后面到空白/标点为止，允许中文）
    seeds = _re.findall(r"[#＃]([^\s#＃,，。;；|]+)", s)
    seeds = [x.strip() for x in seeds if 2 <= len(x.strip()) <= 8]
    # 去掉话题部分，剩下当标题
    title = _re.sub(r"[#＃][^\s#＃,，。;；|]+", " ", s)
    # 兼容「标题：xxx」「话题：xxx」标签
    title = _re.sub(r"^\s*(?:标题|文案|标题文案)\s*[:：]\s*", "", title)
    title = _re.sub(r"\s*(?:话题|标签)\s*[:：].*$", "", title)
    # 兼容竖线：标题 | #话题#话题
    if "|" in title:
        left, right = title.split("|", 1)
        extra = _re.findall(r"[#＃]([^\s#＃,，。;；|]+)", right)
        seeds += [x.strip() for x in extra if 2 <= len(x.strip()) <= 8]
        title = left
    title = _re.sub(r"\s+", " ", title).strip(" ，,。.、:：-—")
    if not title:
        return None
    # 去重保序
    seen = set()
    seeds = [x for x in seeds if not (x in seen or seen.add(x))][:8]
    return {"title": title, "desc": "", "tag_seeds": seeds, "engine": "manual"}


def import_pasted(cfg, pid, text, per_seg=1):
    """把粘贴文本解析成多条文案存进文案库。返回统计 dict。"""
    items = []
    for raw in (text or "").splitlines():
        one = _parse_pasted_line(raw)
        if one:
            items.append(one)
    ok = 0
    model = "manual-paste"
    for it in items:
        copy_lib.add(cfg, pid, it, model=model)
        ok += 1
    return {"ok": ok, "pid": str(pid), "previews": items[:20]}


if __name__ == "__main__":
    import app_settings
    import assets
    cfg = app_settings.load_config()
    ps = assets.pids(cfg, verbose=True)
    print(f"素材商品 {len(ps)} 个")

    def show(d):
        print(f"[{d['idx']}/{d['total']}] {d['msg']} {d['title']}")

    print(generate(cfg, ps, per_product=2, cb=show))
