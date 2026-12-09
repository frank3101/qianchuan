# -*- coding: utf-8 -*-
"""全量素材清理 + 特效视频重建（2026-12-03）

1) 扫描每个商品目录下的 视频-1..N.mp4，用 ffprobe 读宽高，
   比例不是 9:16 / 16:9 的移到隔离目录（不直接 rm，可恢复）；
2) 旧特效视频移到隔离目录；
3) 用新版 generate_fx（镜像/变速/色调/噪点/随机背景 pad）重新生成 3 条。

用法:
  python refresh_all_fx.py --scan                    # 只扫描出报告，不改文件
  python refresh_all_fx.py --apply --limit 2         # 试跑 2 个商品
  python refresh_all_fx.py --apply                   # 全量（断点续跑）
  python refresh_all_fx.py --apply --workers 4       # 指定并发
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from multiprocessing import Pool

ROOT = os.environ.get("XP_FX_ROOT", "/抖音/商家投流/发布素材")
QUAR = os.environ.get("XP_FX_QUAR", "/抖音/商家投流/_尺寸不符_已移除_20261203")
OLD_FX = os.path.join(QUAR, "_旧特效视频")
STATE = "/data/fx_refresh_state.json"
REPORT = "/data/logs/aspect_scan_report.json"
LOG = "/data/logs/fx_refresh.log"
FX_TARGET = 3

sys.path.insert(0, "/app/dymatrix")
import generate_fx as fx  # noqa: E402


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def probe(path):
    """ffprobe 只读头部拿宽高；失败返回 None（放行，不误删）"""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_streams", "-probesize", "2M", "-analyzeduration", "5M", path],
            capture_output=True, text=True, timeout=60)
        d = json.loads(r.stdout or "{}")
        for s in d.get("streams") or []:
            if s.get("width") and s.get("height"):
                return int(s["width"]), int(s["height"])
    except Exception:
        return None
    return None


def aspect_ok(w, h):
    r = w / h
    return abs(r - 16 / 9) <= 0.06 or abs(r - 9 / 16) <= 0.06


def safe_move(src, dst_dir):
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, os.path.basename(src))
    if os.path.exists(dst):
        stem, ext = os.path.splitext(os.path.basename(src))
        k = 2
        while os.path.exists(os.path.join(dst_dir, f"{stem}_dup{k}{ext}")):
            k += 1
        dst = os.path.join(dst_dir, f"{stem}_dup{k}{ext}")
    shutil.move(src, dst)
    return dst


def product_dirs():
    if not os.path.isdir(ROOT):
        raise SystemExit(f"素材根目录不存在: {ROOT}")
    return sorted(d for d in os.listdir(ROOT)
                  if os.path.isdir(os.path.join(ROOT, d)))


def scan():
    rows, bad, total, unknown = [], 0, 0, 0
    for pid in product_dirs():
        d = os.path.join(ROOT, pid)
        for f in sorted(os.listdir(d)):
            if not (f.startswith("视频-") and f.lower().endswith(".mp4")):
                continue
            total += 1
            dim = probe(os.path.join(d, f))
            if dim is None:
                unknown += 1
                continue
            if not aspect_ok(*dim):
                rows.append({"pid": pid, "file": f, "w": dim[0], "h": dim[1]})
                bad += 1
    os.makedirs(os.path.dirname(REPORT), exist_ok=True)
    with open(REPORT, "w", encoding="utf-8") as fp:
        json.dump({"total": total, "bad": bad, "unknown": unknown,
                   "items": rows}, fp, ensure_ascii=False, indent=1)
    print(f"扫描完成: 素材 {total} 条，比例不符 {bad} 条，探测失败 {unknown} 条")
    print(f"明细: {REPORT}")
    for r in rows[:30]:
        print(f"  {r['pid']}/{r['file']}  {r['w']}x{r['h']}")


def work(pid):
    """单商品：清理不符素材 + 移走旧特效 + 重新生成 3 条"""
    d = os.path.join(ROOT, pid)
    removed, errs = [], []
    # 1) 尺寸不符素材移入隔离区
    for f in sorted(os.listdir(d)):
        if not (f.startswith("视频-") and f.lower().endswith(".mp4")):
            continue
        p = os.path.join(d, f)
        dim = probe(p)
        if dim and not aspect_ok(*dim):
            try:
                safe_move(p, os.path.join(QUAR, pid))
                removed.append(f"{f}({dim[0]}x{dim[1]})")
            except Exception as e:
                errs.append(f"移走{f}失败:{e}")
    # 2) 旧特效移入隔离区
    fxd = os.path.join(d, "特效视频")
    if os.path.isdir(fxd):
        for f in sorted(os.listdir(fxd)):
            if f.lower().endswith(".mp4") and not f.startswith("_tmp"):
                try:
                    safe_move(os.path.join(fxd, f), os.path.join(OLD_FX, pid))
                except Exception as e:
                    errs.append(f"移走旧特效{f}失败:{e}")
    # 3) 生成新特效
    imgs = [f for f in os.listdir(d)
            if f.lower().endswith((".jpg", ".jpeg", ".png"))]
    if not imgs:
        return pid, removed, errs, ["无商品图, 跳过生成"]
    made = []
    for _ in range(FX_TARGET):
        try:
            out = fx.generate({}, d, duration=10, quiet=True)
            made.append(os.path.basename(out))
        except Exception as e:
            errs.append(f"生成失败:{str(e)[:120]}")
    return pid, removed, errs, made


def apply(limit, workers, force):
    state = {}
    if os.path.exists(STATE) and not force:
        try:
            state = json.load(open(STATE, encoding="utf-8"))
        except Exception:
            state = {}
    dirs = [p for p in product_dirs() if force or p not in state]
    if limit:
        dirs = dirs[:limit]
    log(f"开始处理: 共 {len(dirs)} 个商品, 并发 {workers}, "
        f"目标每商品 {FX_TARGET} 条新特效")
    done = 0
    with Pool(processes=workers) as pool:
        for pid, removed, errs, made in pool.imap_unordered(work, dirs):
            done += 1
            state[pid] = {"removed": removed, "made": made, "errs": errs,
                          "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
            with open(STATE + ".tmp", "w", encoding="utf-8") as fp:
                json.dump(state, fp, ensure_ascii=False, indent=1)
            os.replace(STATE + ".tmp", STATE)
            log(f"[{done}/{len(dirs)}] {pid}: 清理 {len(removed)} 条素材, "
                f"新特效 {len(made)} 条" + (f", 错误 {len(errs)}" if errs else ""))
            for e in errs:
                log(f"    ! {pid}: {e}")
    log(f"全部完成: {done} 个商品。隔离目录: {QUAR}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan", action="store_true", help="只扫描出报告")
    ap.add_argument("--apply", action="store_true", help="执行清理+重建")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--force", action="store_true", help="忽略断点记录重跑")
    a = ap.parse_args()
    if a.scan:
        scan()
    elif a.apply:
        apply(a.limit, a.workers, a.force)
    else:
        print(__doc__)
