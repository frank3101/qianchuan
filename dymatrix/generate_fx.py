# -*- coding: utf-8 -*-
"""特效视频生成器（发布侧，选品侧 make_fx.py 复用同一实现）:
商品主图全屏 Ken Burns 背景(段内平滑缩放/平移, 段间硬切, 亮度微调防雷同)
+ 1 张主卡片(完整商品图) + 3~5 张小切片(商品图随机裁块)漂浮,
各卡片独立轨迹: 大幅漂移 + 固定角度旋转(±8~35°) + 缩放脉冲跳动。
全程只用商品图: 无风景视频背景, 无风景音频(静音轨), 避免素材撞车违规。

规格: 720x1280 @30fps, 固定 10 秒, 输出 {pid}_fx1_<随机数>.mp4。

2026-12-03 差异化升级(防矩阵号画面指纹撞车被判量产/搬运):
每次生成随机取一套「风格」——水平镜像开关 / 播放速度 0.92~1.08 /
RGB 通道增益偏移 / 轻微噪点 / 随机合成的低音量背景pad(不同音高组合)。
同一商品在不同账号生成的视频画面与音频指纹均不同。

用法:
  python generate_fx.py <商品目录或商品编号> [--duration 10]
"""
import os
import random
import re
import sys
import json

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app_settings import app_dir, load_config  # noqa: E402

BASE = app_dir()

OUT_W, OUT_H, OUT_FPS = 720, 1280, 30   # 与参考样片一致
RECENT_WINDOW = 40                      # 最近用过的 N 个风景不重复挑


def _hist_path():
    """风景使用记录（避免连续几条作品抽到同一个风景）"""
    try:
        from app_settings import settings_path
        return os.path.join(os.path.dirname(settings_path()), "scenery_used.json")
    except Exception:
        return os.path.join(BASE, "scenery_used.json")


def _load_hist():
    try:
        with open(_hist_path(), encoding="utf-8") as f:
            return [x for x in json.load(f) if isinstance(x, str)]
    except Exception:
        return []


def _push_hist(name, keep=80):
    hist = [x for x in _load_hist() if x != name] + [name]
    try:
        with open(_hist_path(), "w", encoding="utf-8") as f:
            json.dump(hist[-keep:], f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def pick_scenery(root, rnd, avoid=()):
    """真·随机挑风景：全库候选，排除最近用过的（窗口内不重复）与本次需避开的。

    返回 (文件名, 全库数量, 本次可选数量)
    """
    all_v = sorted(f for f in os.listdir(root)
                   if f.lower().endswith((".mp4", ".mov")))
    if not all_v:
        raise SystemExit(f"{root} 里没有风景视频")
    avoid = {x for x in (avoid or ()) if x}
    hist = _load_hist()
    window = min(max(len(all_v) - 1, 0), RECENT_WINDOW)
    recent = set(hist[-window:]) if window > 0 else set()
    pool = [v for v in all_v if v not in recent and v not in avoid]
    if not pool:                                   # 全被窗口占满：只在需要避开的中挑
        pool = [v for v in all_v if v not in avoid] or all_v
    pick = rnd.choice(pool)
    _push_hist(pick)
    return pick, len(all_v), len(pool)



def _ffmpeg():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _video_info(path):
    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.release()
    return fps, n


def _imread(path):
    """支持中文路径的图片读取"""
    return cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)


def _rand_crop(layer, rnd):
    """从商品图随机裁一块小切片（宽高各取原图 30%~65%），返回 RGBA ndarray"""
    h, w = layer.shape[:2]
    cw = int(w * rnd.uniform(0.30, 0.65))
    ch = int(h * rnd.uniform(0.30, 0.65))
    x = rnd.randint(0, w - cw)
    y = rnd.randint(0, h - ch)
    return layer[y:y + ch, x:x + cw].copy()


def _card_warp(card_rgba, center, scale, angle, out_wh):
    """把 RGBA 卡片缩放+旋转贴到画布坐标，返回 (bgr, alpha) 全画布两张图"""
    W, H = out_wh
    ch, cw = card_rgba.shape[:2]
    tw, th = max(2, int(cw * scale)), max(2, int(ch * scale))
    if tw >= W or th >= H:          # 防止切片异常放大铺满画面
        k = min((W - 8) / tw, (H - 8) / th)
        tw, th = max(2, int(tw * k)), max(2, int(th * k))
        card_rgba = cv2.resize(card_rgba, (tw, th), interpolation=cv2.INTER_AREA)
        ch, cw = th, tw
    scaled = cv2.resize(card_rgba, (tw, th), interpolation=cv2.INTER_AREA)
    M = cv2.getRotationMatrix2D((tw / 2, th / 2), angle, 1.0)
    M[0, 2] += center[0] - tw / 2
    M[1, 2] += center[1] - th / 2
    out = cv2.warpAffine(scaled, M, (W, H), flags=cv2.INTER_LINEAR,
                         borderMode=cv2.BORDER_CONSTANT,
                         borderValue=(0, 0, 0, 0))
    bgr = out[:, :, :3].astype(np.float32)
    a = (out[:, :, 3].astype(np.float32) / 255.0)[:, :, None]
    return bgr, a


def _kb_segments(rnd, dur, seg_range=(0.8, 1.6)):
    """纯商品图背景分段表: 段内平滑缩放+平移, 段间硬切, 每段亮度微调防雷同"""
    segs, t = [], 0.0
    while t < dur - 0.05:
        d = min(rnd.uniform(*seg_range), dur - t)
        if d <= 0.05:
            break
        z0 = rnd.uniform(1.0, 1.3)
        if rnd.random() < 0.55:
            z1 = min(2.2, z0 * rnd.uniform(1.2, 1.6))
        else:
            z1 = max(1.0, z0 / rnd.uniform(1.2, 1.6))
        cx0, cy0 = rnd.uniform(0.38, 0.62), rnd.uniform(0.38, 0.62)
        cx1 = min(0.72, max(0.28, cx0 + rnd.uniform(-0.14, 0.14)))
        cy1 = min(0.72, max(0.28, cy0 + rnd.uniform(-0.14, 0.14)))
        segs.append([t, t + d, z0, z1, cx0, cy0, cx1, cy1,
                     rnd.uniform(0.93, 1.07), rnd.uniform(-7, 7)])
        t += d
    if segs:
        segs[-1][1] = dur + 1
    return segs


def _kb_frame(img, segs, t, W, H):
    """商品图全屏 Ken Burns 一帧"""
    ih, iw = img.shape[:2]
    for seg in segs:
        if seg[0] <= t < seg[1]:
            t0, t1, z0, z1, cx0, cy0, cx1, cy1, alpha, beta = seg
            break
    else:
        t0, t1, z0, z1, cx0, cy0, cx1, cy1, alpha, beta = segs[-1]
    k = min(1.0, max(0.0, (t - t0) / max(0.01, t1 - t0)))
    e = k * k * (3 - 2 * k)
    zoom = z0 + (z1 - z0) * e
    scale = max(W / iw, H / ih) * zoom
    nw, nh = max(W, int(iw * scale + 0.5)), max(H, int(ih * scale + 0.5))
    big = cv2.resize(img, (nw, nh),
                     interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC)
    cx = (cx0 + (cx1 - cx0) * e) * nw
    cy = (cy0 + (cy1 - cy0) * e) * nh
    x0 = int(min(max(cx - W / 2, 0), nw - W))
    y0 = int(min(max(cy - H / 2, 0), nh - H))
    frame = big[y0:y0 + H, x0:x0 + W]
    if abs(alpha - 1.0) > 1e-3 or abs(beta) > 1e-3:
        frame = cv2.convertScaleAbs(frame, alpha=alpha, beta=beta)
    return frame


def _mat_videos(prod_dir):
    """商品目录里的素材视频（视频-1.mp4 ~ 视频-N.mp4，按序号排序）"""
    try:
        return sorted(
            (os.path.join(prod_dir, f) for f in os.listdir(prod_dir)
             if f.startswith("视频-") and f.lower().endswith(".mp4")),
            key=lambda p: int("".join(filter(str.isdigit,
                                              os.path.basename(p))) or 0))
    except OSError:
        return []


def _cover_frame(frame, W, H):
    """任意尺寸帧 cover-fit 居中裁剪到 WxH"""
    ih, iw = frame.shape[:2]
    scale = max(W / iw, H / ih)
    nw, nh = int(iw * scale + 0.5), int(ih * scale + 0.5)
    big = cv2.resize(frame, (nw, nh),
                     interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC)
    x0, y0 = (nw - W) // 2, (nh - H) // 2
    return big[y0:y0 + H, x0:x0 + W]


def generate(cfg, prod_dir, duration=10, seed=None, quiet=False):
    """给商品目录生成一个特效视频（商品图 Ken Burns 背景 + 素材片段穿插），
    返回输出路径"""
    rnd = random.Random(seed)

    # ---------- 本次生成的差异化风格(每次不同, 防多账号画面指纹撞车) ----------
    style = {
        "flip": rnd.random() < 0.5,                     # 水平镜像
        "speed": rnd.uniform(0.92, 1.08),               # 播放速度(输出时长不变)
        "gain": [rnd.uniform(0.94, 1.06) for _ in range(3)],  # BGR 通道增益
        "grain": rnd.uniform(0.0, 1.8),                 # 轻量噪点
        "tones": [rnd.choice((196.0, 220.0, 246.94, 261.63,
                              293.66, 329.63, 392.0, 440.0))
                  for _ in range(3)],                    # 背景 pad 音高
    }

    # 商品图
    pid = os.path.basename(prod_dir.rstrip("\\/"))
    img = None
    for f in os.listdir(prod_dir):
        if f.lower().endswith((".jpg", ".jpeg", ".png")):
            img = os.path.join(prod_dir, f)
            if f.rsplit(".", 1)[0] == pid:      # 优先精确匹配 <pid>.jpg
                break
    if not img:
        raise SystemExit(f"{prod_dir} 里没有商品图片")

    out_dir = os.path.join(prod_dir, "特效视频")
    os.makedirs(out_dir, exist_ok=True)
    out_name = f"{pid}_fx1_{rnd.randint(10 ** 8, 10 ** 9 - 1)}.mp4"
    silent = os.path.join(out_dir, "_tmp_silent.mp4")
    out_path = os.path.join(out_dir, out_name)

    dur = float(duration)
    n_frames = int(dur * OUT_FPS)
    segs = _kb_segments(rnd, dur)

    # ---------- 素材片段窗口（2026-12-01 多样化：从视频-1~N 里随机抽
    # 1~2 段各 1~2 秒穿插进时间线，每次生成窗口位置/片段/起始帧都不同）
    mat_windows = []
    mats = _mat_videos(prod_dir)
    if mats:
        placed = []
        for _ in range(rnd.randint(1, 2)):
            wlen = rnd.uniform(1.0, 2.0)
            if wlen > dur - 0.8:
                break
            t0 = rnd.uniform(0.3, max(0.31, dur - wlen - 0.3))
            if any(t0 < b and t0 + wlen > a for a, b in placed):
                continue          # 窗口重叠，跳过
            placed.append((t0, t0 + wlen))
            v = rnd.choice(mats)
            try:
                fps_v, nfr = _video_info(v)
            except Exception:
                continue
            if nfr <= 5:
                continue
            start = rnd.randint(0, max(0, nfr - int(wlen * fps_v) - 1))
            mat_windows.append({"t0": t0, "t1": t0 + wlen,
                                "path": v, "start": start, "fps": fps_v,
                                "cap": None})

    # ---------- 准备卡片 ----------
    img_bgr = _imread(img)
    img_rgba = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2BGRA)

    cards = []
    # 主卡片：完整商品图，宽 15%~22%，居中附近缓慢漂移
    mw = int(OUT_W * rnd.uniform(0.15, 0.22))
    mh = int(mw * img_rgba.shape[0] / img_rgba.shape[1])
    main = cv2.resize(img_rgba, (mw, mh), interpolation=cv2.INTER_AREA)
    cards.append({
        "layer": main,
        "base": (rnd.uniform(0.42, 0.58), rnd.uniform(0.42, 0.55)),  # 画面比例
        "amp": (rnd.uniform(0.08, 0.14), rnd.uniform(0.10, 0.18)),   # 漂移幅度(比例)
        "freq": (rnd.uniform(0.10, 0.20), rnd.uniform(0.23, 0.38)),
        "ang": rnd.uniform(-10, 10),          # 基础角度
        "wob": rnd.uniform(3, 8),             # 摆动幅度
        "wf": rnd.uniform(0.15, 0.35),
        "pulse": rnd.uniform(0.04, 0.07),
        "pf": rnd.uniform(1.1, 2.0),
        "ph": [rnd.uniform(0, 6.28) for _ in range(6)],
    })
    # 小切片：3~5 张，随机裁块，宽 7%~15%，散布全画面（避开与主卡片过近）
    for _ in range(rnd.randint(3, 5)):
        crop = _rand_crop(img_rgba, rnd)
        cw = int(OUT_W * rnd.uniform(0.07, 0.15))
        ch = int(cw * crop.shape[0] / crop.shape[1])
        small = cv2.resize(crop, (cw, ch), interpolation=cv2.INTER_AREA)
        cards.append({
            "layer": small,
            "base": (rnd.uniform(0.12, 0.88), rnd.uniform(0.10, 0.90)),
            "amp": (rnd.uniform(0.10, 0.22), rnd.uniform(0.10, 0.22)),
            "freq": (rnd.uniform(0.08, 0.25), rnd.uniform(0.15, 0.45)),
            "ang": rnd.uniform(-35, 35),
            "wob": rnd.uniform(4, 12),
            "wf": rnd.uniform(0.12, 0.40),
            "pulse": rnd.uniform(0.05, 0.10),
            "pf": rnd.uniform(1.2, 2.2),
            "ph": [rnd.uniform(0, 6.28) for _ in range(6)],
        })

    # ---------- 逐帧合成 ----------
    writer = cv2.VideoWriter(silent, cv2.VideoWriter_fourcc(*"mp4v"),
                             OUT_FPS, (OUT_W, OUT_H))
    grain_rng = np.random.default_rng(rnd.randint(0, 2 ** 31 - 1))
    for i in range(n_frames):
        t = i / OUT_FPS
        te = t * style["speed"]       # 差异化: 内容时间轴变速(输出时长不变)
        # 素材片段窗口内：背景换成素材视频帧（商品图卡片继续在上面漂浮）
        win = next((w for w in mat_windows if w["t0"] <= t < w["t1"]), None)
        ok_mat = False
        if win is not None:
            cap = win["cap"]
            if cap is None:
                cap = cv2.VideoCapture(win["path"])
                cap.set(cv2.CAP_PROP_POS_FRAMES, win["start"])
                win["cap"] = cap
            # 变速时按目标帧号跳帧(加速)或顺序读(减速)
            want = win["start"] + int((t - win["t0"]) * style["speed"] *
                                      (win.get("fps") or 30))
            cur = int(cap.get(cv2.CAP_PROP_POS_FRAMES))
            if want > cur + 1:
                cap.set(cv2.CAP_PROP_POS_FRAMES, want)
            okf, fr = cap.read()
            if okf:
                canvas = _cover_frame(fr, OUT_W, OUT_H).astype(np.float32)
                ok_mat = True
        if not ok_mat:
            canvas = _kb_frame(img_bgr, segs, te, OUT_W, OUT_H).astype(np.float32)
        for c in cards:
            ph = c["ph"]
            scale = 1.0 + c["pulse"] * np.sin(2 * np.pi * c["pf"] * te + ph[0])
            angle = c["ang"] + c["wob"] * np.sin(2 * np.pi * c["wf"] * te + ph[1])
            cx = OUT_W * (c["base"][0]
                          + c["amp"][0] * np.sin(2 * np.pi * c["freq"][0] * te + ph[2])
                          + 0.4 * c["amp"][0] * np.sin(2 * np.pi * c["freq"][1] * te + ph[3]))
            cy = OUT_H * (c["base"][1]
                          + c["amp"][1] * np.sin(2 * np.pi * c["freq"][1] * te + ph[4])
                          + 0.4 * c["amp"][1] * np.sin(2 * np.pi * c["freq"][0] * te + ph[5]))
            fg, a = _card_warp(c["layer"], (cx, cy), scale, angle, (OUT_W, OUT_H))
            canvas = canvas * (1 - a) + fg * a
        # 差异化: 通道增益 + 镜像 + 噪点
        canvas *= np.array(style["gain"], dtype=np.float32)
        if style["flip"]:
            canvas = canvas[:, ::-1]
        if style["grain"]:
            canvas += grain_rng.normal(0, style["grain"], canvas.shape)
        writer.write(np.clip(canvas, 0, 255).astype(np.uint8))
    writer.release()
    for w in mat_windows:
        try:
            if w["cap"] is not None:
                w["cap"].release()
        except Exception:
            pass

    # 合成 h264 + 随机音高的轻柔背景 pad(不用风景音频, 避免素材撞车)
    # 每次音高组合不同 -> 多账号音频指纹也不同
    ff = _ffmpeg()
    f1, f2, f3 = style["tones"]
    bgm_expr = (f"0.022*sin(2*PI*{f1:.2f}*t)"
                f"+0.018*sin(2*PI*{f2:.2f}*t+0.7)"
                f"+0.012*sin(2*PI*{f3:.2f}*t+1.3)")
    audio_cmd = [ff, "-y", "-i", silent,
                 "-f", "lavfi", "-i", f"aevalsrc={bgm_expr}:s=44100:d={dur:.1f}",
                 "-map", "0:v:0", "-map", "1:a:0",
                 "-af", f"afade=t=in:st=0:d=1,afade=t=out:st={max(0, dur - 1.5):.1f}:d=1.5",
                 "-c:v", "libx264", "-preset", "fast", "-crf", "20",
                 "-c:a", "aac", "-b:a", "96k", "-shortest",
                 "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path]
    import subprocess
    p = subprocess.run(audio_cmd, capture_output=True, text=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if p.returncode != 0 or not os.path.exists(out_path):
        os.replace(silent, out_path)   # 退回无声版
    else:
        os.remove(silent)

    if not quiet:
        print(f"输出: {out_path}")
        print(f"  商品图: {os.path.basename(img)}  模式: 商品图+素材穿插")
        if mat_windows:
            print(f"  素材穿插: {len(mat_windows)} 段 "
                  f"({', '.join(os.path.basename(w['path']) for w in mat_windows)})")
        print(f"  卡片: {len(cards)}切片  背景分段: {len(segs)}  时长: {dur:.2f}s"
              f"  规格: {OUT_W}x{OUT_H}@{OUT_FPS}")
        print(f"  风格: 镜像={'是' if style['flip'] else '否'} "
              f"速度={style['speed']:.2f}x 音高={style['tones']}")
    return out_path


def main():
    cfg = load_config()
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dur = 10
    if "--duration" in sys.argv:
        dur = int(sys.argv[sys.argv.index("--duration") + 1])
    if not args:
        raise SystemExit(__doc__)
    target = args[0]
    if not os.path.isdir(target):
        root = cfg["assets_root"]
        target = os.path.join(root, target)
    generate(cfg, target, duration=dur)


if __name__ == "__main__":
    main()
