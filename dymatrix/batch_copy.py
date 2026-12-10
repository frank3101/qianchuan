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


def _is_chatter(line):
    """识别网页 AI 爱加的前言/客套话（非文案），避免被当成某商品的补充说明。
    只过滤「无话题 + 命中明显客套模式」的短句，正常文案不含这些模式。"""
    s = (line or "").strip()
    if not s:
        return True
    # 带话题的基本都是真文案，直接放行
    if "#" in s or "＃" in s:
        return False
    chatter = (
        r"^(好的|没问题|当然|以下是|下面是|这是|根据|您的|为你|为您)",
        r"(希望.*(有帮助|喜欢|满意)|如果.*(需要|还有)|欢迎.*(继续|补充)|"
        r"以上|祝|谢谢|仅供参考|希望能帮|对您有帮助|对您有用)",
        r"^(文案|标题)[:：]?\s*$",
    )
    for pat in chatter:
        if _re.search(pat, s):
            return True
    return False


def import_pasted_bulk(cfg, pids, titles, text, dry_run=False):
    """纯批量粘贴导入：把整段网页 AI 文案按顺序/锚点绑定到商品清单。

    匹配优先级：
      1. 商品ID锚点：`1234567890. 文案` / `【1234567890】文案`
      2. 序号锚点：`1. 文案` / `①文案` / `【1】文案` -> 清单第 N 个商品
      3. 无任何锚点但有效行数 == 商品数：按清单顺序逐行对应
    一个锚点后可以有多行文案，全部归到该商品；空行/分隔线结束当前归属。
    dry_run=True 只返回预览，不入库。
    """
    pids = [str(p).strip() for p in (pids or []) if str(p).strip()]
    if not pids:
        return {"ok": 0, "matched": 0, "total_pids": 0,
                "items": [], "unmatched": [{"raw": "", "reason": "商品清单为空"}]}
    title_map = {p: "" for p in pids}
    for p, t in zip(pids, titles or []):
        if str(p) in title_map:
            title_map[str(p)] = str(t or "").strip()
    idx2pid = {i + 1: p for i, p in enumerate(pids)}
    pidset = set(pids)

    groups = {}       # pid -> [parsed_copy, ...]
    unmatched = []
    current = None
    for raw in (text or "").splitlines():
        line = (raw or "").strip()
        if not line:
            continue
        if line in ("---", "———", "==="):
            current = None
            continue
        # 过滤 AI 前言/客套话（避免"希望对您有帮助"被当成某商品的第N条文案）
        if _is_chatter(line):
            continue

        pid = None
        rest = line
        # 1) 商品ID锚点（8-25 位数字，避免把正文里的数字误当序号）
        m = _re.match(r"^[【\[\(（]?\s*(\d{8,25})\s*(?:[】\]））]\s*|[.、)）:：|]\s*)(.*)$", line)
        if m and m.group(1) in pidset:
            pid, rest = m.group(1), m.group(2)
        # 2) 阿拉伯数字序号：1. / 1、/ 1) / 1： / 【1】
        if pid is None:
            m = _re.match(r"^(?:第\s*)?(\d{1,3})\s*[.、)）:：]\s*(.*)$", line)
            if m and int(m.group(1)) in idx2pid:
                pid, rest = idx2pid[int(m.group(1))], m.group(2)
            else:
                m = _re.match(r"^[【\[\(（]\s*(\d{1,3})\s*[】\]\)）]\s*(.*)$", line)
                if m and int(m.group(1)) in idx2pid:
                    pid, rest = idx2pid[int(m.group(1))], m.group(2)
                else:
                    # 3) 圆圈序号：①-⑳
                    m = _re.match(r"^([①-⑳])\s*(.*)$", line)
                    if m:
                        n = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳".index(m.group(1)) + 1
                        if n in idx2pid:
                            pid, rest = idx2pid[n], m.group(2)
        if pid is not None:
            current = pid

        one = _parse_pasted_line(rest)
        if not one:
            continue
        if current is None:
            unmatched.append({"raw": line, "reason": "未识别到序号或商品ID，且未按顺序对应"})
            continue
        groups.setdefault(current, []).append(one)

    # 完全无锚点：若每个商品恰好一行，按清单顺序直接对应
    if not groups:
        parsed = [one for one in
                  (_parse_pasted_line(l) for l in (text or "").splitlines()) if one]
        if len(parsed) == len(pids):
            groups = {p: [one] for p, one in zip(pids, parsed)}

    items = [{"pid": p, "product_title": title_map[p],
              "copies": groups.get(p, [])} for p in pids]
    ok = sum(len(v) for v in groups.values())
    if not dry_run:
        for pid, copies in groups.items():
            for one in copies:
                copy_lib.add(cfg, pid, one, model="manual-paste-bulk")
    return {"ok": ok, "matched": len(groups), "total_pids": len(pids),
            "items": items, "unmatched": unmatched}


if __name__ == "__main__":
    import app_settings
    import assets
    cfg = app_settings.load_config()
    ps = assets.pids(cfg, verbose=True)
    print(f"素材商品 {len(ps)} 个")

    def show(d):
        print(f"[{d['idx']}/{d['total']}] {d['msg']} {d['title']}")

    print(generate(cfg, ps, per_product=2, cb=show))
