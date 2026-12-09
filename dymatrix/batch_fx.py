# -*- coding: utf-8 -*-
"""批量给素材目录里的商品补齐「商品素材段」（2026-12-05 起替代旧特效视频生成）。

素材段 = 商品维度的变形素材片段 + 随机音乐（<pid>/素材段/seg_*.mp4），跟账号无关；
发布时再按各账号固定模板拼接（商品图替换进绿幕）。旧特效视频生成器已下线。
"""
import time

import assets


def generate_all(cfg, pids=None, force=False, cb=None, stop=None):
    """给商品补齐素材段到 SEG_TARGET 个。

    force=False：只补不足 3 个的商品（缺几个补几个，幂等断点续跑）；
    force=True：已有也再补 3 个新的。
    返回 {ok, fail, skip, stopped, total, items:[{pid, path, elapsed, err}]}
    """
    import tpl_fx
    target = int((cfg.get("seg_count") if isinstance(cfg, dict) else None) or 3)
    items = assets.scan(cfg, verbose=False)
    want = set(pids) if pids else None
    todo = []
    for p in items:
        if want and p["pid"] not in want:
            continue
        have = tpl_fx._seg_count(p["dir"])
        need = target if force else max(0, target - have)
        if need > 0:
            todo.append((p, need))

    total = len(todo)
    res = {"ok": 0, "fail": 0, "skip": len(items) - total,
           "stopped": False, "total": total, "items": []}
    for i, (p, need) in enumerate(todo, 1):
        if stop and stop():
            res["stopped"] = True
            break
        t0 = time.time()
        made = []
        try:
            # force=True：已满也再补 target 个新版本（seg 编号顺延）
            have = tpl_fx._seg_count(p["dir"])
            count = target + have if force else target
            made = tpl_fx.prepare_segments(p["dir"], p["pid"], count=count,
                                           cfg=cfg, verbose=False)
        except Exception as e:
            res["items"].append({"pid": p["pid"], "path": "", "elapsed": time.time() - t0,
                                 "err": f"{type(e).__name__}: {e}"})
            res["fail"] += 1
            if cb:
                cb({"idx": i, "total": total, "pid": p["pid"], "ok": False,
                    "msg": "素材段生成失败", "elapsed": time.time() - t0})
            continue
        el = time.time() - t0
        if made:
            res["ok"] += 1
            name = "; ".join(m.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] for m in made[:2])
        else:
            res["fail"] += 1
        res["items"].append({"pid": p["pid"], "path": made[-1] if made else "",
                             "elapsed": el,
                             "err": "" if made else "生成失败"})
        if cb:
            cb({"idx": i, "total": total, "pid": p["pid"], "ok": bool(made),
                "msg": (name + (f" x{len(made)}" if len(made) > 1 else ""))
                if made else "生成失败", "elapsed": el})
    return res
