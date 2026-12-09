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


if __name__ == "__main__":
    import app_settings
    import assets
    cfg = app_settings.load_config()
    ps = assets.pids(cfg, verbose=True)
    print(f"素材商品 {len(ps)} 个")

    def show(d):
        print(f"[{d['idx']}/{d['total']}] {d['msg']} {d['title']}")

    print(generate(cfg, ps, per_product=2, cb=show))
