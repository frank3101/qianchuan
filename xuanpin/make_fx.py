# -*- coding: utf-8 -*-
"""
特效视频生成器（选品侧）
========================
默认(常规)模式: 与发布侧 dymatrix/generate_fx.py 完全同一套生成器 ——
商品主图全屏 Ken Burns 背景(段内平滑缩放/平移, 段间硬切跳动, 亮度微调防雷同)
+ 1 张主卡片 + 3~5 张商品图随机切片(漂移/旋转/缩放脉冲), 全程只用商品图,
无风景视频背景、无风景音频(静音轨), 避免共用素材导致的相似违规。
原「风景视频铺满 + 主图跳动」模式已按需求删除。
可选备用: template(自建纯代码模板, XP_FX_MODE=template)。
输出: {商品ID}/特效视频/{pid}_fx1_*.mp4
用法:
  python make_fx.py 3583424218286701308            # 单个商品
  python make_fx.py --all                          # 扫描发布素材目录, 给缺特效视频的商品生成
"""
import argparse, glob, math, os, random, shutil, subprocess, sys, time
import cv2
import numpy as np
import imageio_ffmpeg

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass   # windowed exe 子进程里 stdout 可能为 None, 不能让它崩在导入阶段

OUT_ROOT = os.environ.get("XP_OUT_ROOT") or r"Z:\抖音\商家投流\发布素材"
SCENERY_DIR = os.environ.get("XP_SCENERY") or r"Z:\抖音\商家投流\风景素材"
W, H, FPS, DUR = 720, 1280, 30, 10.0
from paths import APP_DIR
FF = imageio_ffmpeg.get_ffmpeg_exe()          # 兜底: imageio 自带的 ffmpeg
# 候选 ffmpeg: 环境变量 > 程序目录下 ffmpeg71.exe (老显卡驱动也能用 NVENC) > imageio 自带
_FFS = []
if os.environ.get("XP_FFMPEG", "").strip():
    _FFS.append(os.environ["XP_FFMPEG"].strip())
import shutil as _sh
_sys_ff = _sh.which("ffmpeg")
if _sys_ff and _sys_ff not in _FFS:
    _FFS.append(_sys_ff)                     # Linux apt 安装的 ffmpeg
for _d in (APP_DIR, os.path.dirname(os.path.abspath(__file__))):
    _p = os.path.join(_d, "ffmpeg71.exe")
    if os.path.exists(_p) and _p not in _FFS:
        _FFS.append(_p)
if FF not in _FFS:
    _FFS.append(FF)


def log(m):
    print(m, flush=True)


TMP_TRASH = os.path.join(OUT_ROOT, "_tmp残片")


def discard_tmp(path):
    """废弃中间文件: 移入 OUT_ROOT/_tmp残片 (不直接删除, 避免被安全策略拦截卡死)"""
    try:
        os.makedirs(TMP_TRASH, exist_ok=True)
        shutil.move(path, os.path.join(
            TMP_TRASH, f"{int(time.time())}_{os.path.basename(path)}"))
    except Exception:
        pass   # 移不动就先留着, 不影响成品


def video_duration(path):
    r = subprocess.run([FF, "-i", path], capture_output=True, text=True,
                       encoding="utf-8", errors="ignore")
    import re
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    if not m:
        return 0.0
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def imread_unicode(path, flags=cv2.IMREAD_UNCHANGED):
    """cv2.imread 在 Windows 下不支持中文路径, 用 imdecode 绕开"""
    try:
        buf = np.fromfile(path, dtype=np.uint8)
        if buf.size == 0:
            return None
        return cv2.imdecode(buf, flags)
    except Exception:
        return None


def load_product_image(pid, out_dir):
    """商品主图(返回BGRA)"""
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        p = os.path.join(out_dir, f"{pid}{ext}")
        if os.path.exists(p):
            img = imread_unicode(p)
            if img is None:
                continue
            if img.ndim == 2:
                img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
            if img.shape[2] == 3:
                b, g, r = cv2.split(img)
                img = cv2.merge([b, g, r, np.full_like(b, 255)])
            # 限幅: 最长边不超过 1000
            h, w = img.shape[:2]
            s = min(1.0, 1000.0 / max(h, w))
            if s < 1.0:
                img = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
            return img
    return None


_NVENC_OK = None


def nvenc_available():
    """探测 NVIDIA 显卡硬编码(NVENC)是否可用, 结果缓存。
    依次尝试候选 ffmpeg, 用第一个支持 NVENC 的; 全都不行则回退 CPU。
    设 XP_FX_NO_GPU=1 可强制禁用。"""
    global _NVENC_OK, FF
    if _NVENC_OK is None:
        if os.environ.get("XP_FX_NO_GPU", "").strip() in ("1", "true", "yes"):
            _NVENC_OK = False
        else:
            for ff in _FFS:
                try:
                    r = subprocess.run(
                        [ff, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                         "-i", "color=c=black:s=256x256:d=0.2",
                         "-c:v", "h264_nvenc", "-f", "null", "-"],
                        capture_output=True, text=True, timeout=30)
                    if r.returncode == 0:
                        _NVENC_OK = True
                        if ff != FF:
                            log(f"启用显卡加速: {os.path.basename(ff)}")
                        FF = ff          # 后续合成/时长探测都用这个
                        break
                except Exception:
                    continue
            if _NVENC_OK is None:
                _NVENC_OK = False
        if not _NVENC_OK:
            log("编码器: CPU (libx264)")
    return _NVENC_OK


def encode_args():
    """视频编码参数: 有 NVIDIA 显卡用 NVENC, 否则 CPU libx264"""
    if nvenc_available():
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "23"]
    return ["-c:v", "libx264", "-preset", "medium", "-crf", "23"]


def fx_list(out_dir):
    """该商品特效视频目录里的全部视频（按修改时间升序）"""
    return sorted(glob.glob(os.path.join(out_dir, "特效视频", "*.mp4")),
                  key=os.path.getmtime)


def fx_count(out_dir):
    return len(fx_list(out_dir))


def fx_done(out_dir):
    return bool(glob.glob(os.path.join(out_dir, "特效视频", "*.mp4")))


# 每个商品预生成的特效视频个数（发布时轮换，同一特效不重复发布）。
# 环境变量 XP_FX_COUNT 可覆盖。
FX_TARGET = max(1, int(os.environ.get("XP_FX_COUNT", "3") or 3))


def ensure_count(out_dir, target=None, force=False):
    """把该商品的特效视频补齐到 target 个（默认 FX_TARGET）。
    force=True：无视已有数量，再多生成 target 条。
    返回本次成功生成的条数。"""
    target = target or FX_TARGET
    have = fx_count(out_dir)
    need = target if force else max(0, target - have)
    made = 0
    for _ in range(need):
        if not render_auto("", out_dir):
            break
        made += 1
    return made


# ==================== 自建模板模式 (防搬运) ====================
# 背景/光影全部由代码生成(全网唯一), 商品图做 Ken Burns 缓推 + 柔和转场;
# 每条视频随机配色/布局/取景, 条条不同, 不含任何第三方视频画面。
# 只复用风景音频(音乐本身极少被判搬运), 无音频可用时输出无声视频。

PALETTES = [
    ((238, 232, 218), (176, 156, 118), (86, 140, 200)),   # 米白+浅金+蓝
    ((228, 238, 242), (142, 188, 205), (188, 120, 90)),   # 浅青+青蓝+橙
    ((242, 228, 234), (206, 148, 172), (110, 150, 110)),  # 粉白+粉+绿
    ((230, 232, 240), (150, 165, 200), (200, 170, 90)),   # 浅灰蓝+灰蓝+金
    ((236, 240, 226), (168, 190, 150), (170, 110, 130)),  # 浅绿白+豆绿+玫红
]
SEG_DUR = 3.5          # 每段时长(秒)
FADE = 0.5             # 段间交叉淡化(秒)


def _round_mask(w, h, r):
    m = np.zeros((h, w), np.uint8)
    cv2.rectangle(m, (r, 0), (w - r - 1, h - 1), 255, -1)
    cv2.rectangle(m, (0, r), (w - 1, h - r - 1), 255, -1)
    for cx, cy in ((r, r), (w - r - 1, r), (r, h - r - 1), (w - r - 1, h - r - 1)):
        cv2.circle(m, (cx, cy), r, 255, -1)
    return m


def _cover(img, w, h, zoom=1.0, fx=0.5, fy=0.5):
    """等比缩放图像并按焦点(fx,fy)裁出 w x h 区域(保留4通道)"""
    ih, iw = img.shape[:2]
    s = max(w / iw, h / ih) * zoom
    nw, nh = max(w, int(iw * s)), max(h, int(ih * s))
    im = cv2.resize(img, (nw, nh),
                    interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_LINEAR)
    x0 = min(max(0, int((nw - w) * fx)), nw - w)
    y0 = min(max(0, int((nh - h) * fy)), nh - h)
    return im[y0:y0 + h, x0:x0 + w]


def _blend(canvas, im4, x0, y0):
    """把 BGRA 图贴到 BGR 画布(允许部分出界)"""
    h, w = im4.shape[:2]
    xs, xe = max(0, x0), min(W, x0 + w)
    ys, ye = max(0, y0), min(H, y0 + h)
    if xs >= xe or ys >= ye:
        return canvas
    sub = im4[ys - y0:ye - y0, xs - x0:xe - x0]
    roi = canvas[ys:ye, xs:xe]
    a = sub[:, :, 3:4].astype(np.float32) / 255.0
    roi[:] = (sub[:, :, :3].astype(np.float32) * a +
              roi.astype(np.float32) * (1 - a)).astype(np.uint8)
    return canvas


class _Template:
    """一条视频的模板实例: 配色/布光/三段布局, 每次实例化随机"""

    def __init__(self, img4):
        self.img = img4
        c1, c2, accent = random.choice(PALETTES)
        if random.random() < 0.5:
            c1, c2 = c2, c1
        self.c1 = np.array(c1, np.float32)
        self.c2 = np.array(c2, np.float32)
        self.accent = accent
        self.ang = random.uniform(0.5, 1.1) * random.choice((1, -1))
        # 背景/光斑按 1/4 分辨率计算再放大(平滑内容视觉无损, 提速 ~8 倍)
        self._lw, self._lh = max(1, W // 4), max(1, H // 4)
        ys, xs = np.mgrid[0:self._lh, 0:self._lw].astype(np.float32)
        self._xs, self._ys = xs, ys
        self._ux, self._uy = math.cos(self.ang), math.sin(self.ang)
        # 光斑(柔焦圆点) 慢漂移 (低分辨率坐标系)
        self.bokeh = [(random.uniform(-40, self._lw + 40),
                       random.uniform(-40, self._lh + 40),
                       random.uniform(6, 24),
                       random.randint(14, 40),
                       random.uniform(-3.5, 3.5), random.uniform(-5, 5))
                      for _ in range(random.randint(9, 15))]
        # 暗角
        self._vig = self._make_vignette()
        # 三段取景参数
        self.seg0_fx = random.uniform(0.35, 0.65)
        self.seg0_fy = random.uniform(0.4, 0.6)
        self.seg1_cx = random.randint(int(W * 0.40), int(W * 0.60))
        self.seg1_w = random.randint(500, 580)
        self.seg2_cx = random.randint(int(W * 0.52), int(W * 0.66))
        self.seg2_cy = random.randint(int(H * 0.5), int(H * 0.62))
        self.seg2_w = random.randint(430, 500)

    def _make_vignette(self):
        kx = cv2.getGaussianKernel(W, W * 0.55)
        ky = cv2.getGaussianKernel(H, H * 0.55)
        m = (ky @ kx.T)
        m = m / m.max()
        return (0.72 + 0.28 * (1 - m))[..., None].astype(np.float32)

    def background(self, t):
        g = (self._xs * self._ux + self._ys * self._uy) / (self._lw + self._lh)
        g = np.clip(g + 0.07 * math.sin(t * 0.6 + self.ang), 0, 1)[..., None]
        bg = (self.c1 * g + self.c2 * (1 - g))
        # 光斑
        acc = np.array(self.accent, np.float32)
        for (x0, y0, r, a, vx, vy) in self.bokeh:
            x = (x0 + vx * t) % (self._lw + 2 * r) - r
            y = (y0 + vy * t) % (self._lh + 2 * r) - r
            d2 = (self._xs - x) ** 2 + (self._ys - y) ** 2
            m = np.clip(1.0 - d2 / (r * r), 0, 1)[..., None]
            w = m * (a / 255.0)
            bg = bg * (1 - w) + acc * w
        # 放大到全分辨率(渐变/光斑都是平滑内容, 线性插值无损失感)
        bg = cv2.resize(bg.astype(np.uint8), (W, H), interpolation=cv2.INTER_LINEAR)
        return bg

    def segment(self, i, tl):
        """第 i 段在本地时间 tl(0~SEG_DUR) 的完整帧"""
        p = tl / SEG_DUR
        frame = self.background(tl + i * SEG_DUR)
        if i == 0:
            # 全幅取景: 商品图缓慢推近
            z = 1.04 + 0.16 * p
            crop = _cover(self.img, W, H, zoom=z, fx=self.seg0_fx, fy=self.seg0_fy)
            _blend(frame, crop, 0, 0)
            # 上下渐变遮带(压住图片直出感)
            band = int(H * 0.16)
            for k, yy in enumerate((0, H - band)):
                alpha = np.linspace(150 if k == 0 else 0, 0 if k == 0 else 150,
                                    band, dtype=np.float32)[..., None, None]
                roi = frame[yy:yy + band].astype(np.float32)
                frame[yy:yy + band] = (roi * (1 - alpha / 255.0)
                                       + np.array([255, 250, 242], np.float32)
                                       * (alpha / 255.0)).astype(np.uint8)
        else:
            # 卡片取景: 白框圆角卡 + 缓推/缓拉
            if i == 1:
                cw, cx, cy = self.seg1_w, self.seg1_cx, int(H * 0.42)
                z0, z1, ang = 1.0, 1.08, random.uniform(-3, -1.2)
            else:
                cw, cx, cy = self.seg2_w, self.seg2_cx, self.seg2_cy
                z0, z1, ang = 1.12, 1.0, random.uniform(1.2, 3)
            z = z0 + (z1 - z0) * p
            inner = int(cw * 0.86)
            pad = (cw - inner) // 2
            crop = _cover(self.img, inner, inner, zoom=z)
            # 卡片底板(白色圆角) + 柔影
            card = np.zeros((cw, cw, 4), np.uint8)
            card[:, :, 0:3] = 252
            card[:, :, 3] = 255
            mk = _round_mask(cw, cw, int(cw * 0.09))
            card[:, :, 3] = mk
            sh = cv2.GaussianBlur(card, (0, 0), 9)
            sh[:, :, 0:3] = 40
            sh[:, :, 3] = (sh[:, :, 3].astype(np.float32) * 0.55).astype(np.uint8)
            _blend(frame, sh, cx - cw // 2 + 8, cy - cw // 2 + 14)
            _blend(frame, card, cx - cw // 2, cy - cw // 2)
            _blend(frame, crop, cx - cw // 2 + pad, cy - cw // 2 + pad)
        return frame

    def frame(self, t):
        """整体时间 t 的帧(含段间交叉淡化)"""
        n = int(DUR // SEG_DUR)   # 3 段
        f0 = self.segment(0, min(t, SEG_DUR - 0.01))
        for i in range(1, n):
            start = i * SEG_DUR - FADE / 2
            if t >= start:
                a = min(1.0, (t - start) / FADE)
                a = a * a * (3 - 2 * a)   # smoothstep
                if a <= 0:
                    continue
                f1 = self.segment(i, min(max(0.0, t - i * SEG_DUR + FADE / 2),
                                         SEG_DUR - 0.01))
                f0 = cv2.addWeighted(f0, 1 - a, f1, a, 0)
        f0 = (f0.astype(np.float32) * self._vig).astype(np.uint8)
        noise = np.random.randint(-5, 6, (H, W, 1), np.int16)
        f0 = np.clip(f0.astype(np.int16) + noise, 0, 255).astype(np.uint8)
        return f0


def pick_audio():
    """随机挑一个风景视频只取其音频(不占用风景画面池)"""
    files = glob.glob(os.path.join(SCENERY_DIR, "*.mp4"))
    return random.choice(files) if files else None


def render_template(pid, out_dir):
    """自建模板特效视频, 返回输出路径或 None"""
    img = load_product_image(pid, out_dir)
    if img is None:
        log(f"  x {pid} 无商品主图")
        return None
    tpl = _Template(img)
    ts = int(time.time())
    fx_dir = os.path.join(out_dir, "特效视频")
    os.makedirs(fx_dir, exist_ok=True)
    out_path = os.path.join(fx_dir, f"自建模板_fx1_{ts}.mp4")
    tmp_video = out_path + ".tmp.mp4"
    log(f"  模板: 配色{tpl.c1.astype(int).tolist()}/{tpl.c2.astype(int).tolist()} "
        f"| 3段布局 | 全程代码生成")

    vw = cv2.VideoWriter(tmp_video, cv2.VideoWriter_fourcc(*"mp4v"), FPS, (W, H))
    for fi in range(int(FPS * DUR)):
        vw.write(tpl.frame(fi / FPS))
    vw.release()

    # 合成 h264 + 随机风景音频(截取位置随机, 避免音频指纹雷同)
    # 注意: 必须先调 encode_args() 让其选定可用的 FF, 再拼命令
    enc = encode_args()
    audio = pick_audio()
    cmd = [FF, "-y", "-i", tmp_video]
    ss = 0.0
    if audio:
        dur = video_duration(audio)
        if dur > DUR + 1:
            ss = random.uniform(0, min(5.0, dur - DUR - 0.5))
        cmd += ["-ss", f"{ss:.2f}", "-i", audio]
    cmd += ["-map", "0:v:0", *enc]
    if audio:
        cmd += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "96k", "-ar", "44100"]
    else:
        cmd += ["-an"]
    cmd += ["-pix_fmt", "yuv420p", "-r", str(FPS),
            "-t", str(DUR), "-movflags", "+faststart", out_path]
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="ignore")
    discard_tmp(tmp_video)
    if r.returncode != 0 or not os.path.exists(out_path):
        log(f"  x ffmpeg 合成失败: {r.stderr[-300:]}")
        return None
    log(f"  v 模板视频: {os.path.basename(out_path)} "
        f"({os.path.getsize(out_path)/1048576:.1f}MB, 音频偏移{ss:.1f}s)")
    return out_path


def render_product(pid, out_dir):
    """直接调用发布侧 dymatrix/generate_fx.py 的生成器(两套共用同一实现):
    商品图全屏 Ken Burns 背景 + 1 张主卡片 + 3~5 张随机切片漂浮,
    无风景视频背景、无风景音频(静音轨), 返回输出路径或 None"""
    import importlib
    _dym = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "dymatrix")
    if not os.path.isfile(os.path.join(_dym, "generate_fx.py")):
        log("  x 找不到发布侧生成器 dymatrix/generate_fx.py")
        return None
    if _dym not in sys.path:
        sys.path.insert(0, _dym)
    try:
        gfx = importlib.import_module("generate_fx")
    except Exception as e:
        log(f"  x 加载发布侧生成器失败: {e}")
        return None
    try:
        p = gfx.generate({}, out_dir, duration=DUR, quiet=True)
    except SystemExit as e:
        log(f"  x {pid} 特效生成失败: {e}")
        return None
    except Exception as e:
        log(f"  x {pid} 特效生成异常: {e}")
        return None
    if p and os.path.exists(p):
        log(f"  v 特效视频: {os.path.basename(p)} "
            f"({os.path.getsize(p)/1048576:.1f}MB, 发布侧生成器)")
        return p
    log("  x 特效生成失败(无输出文件)")
    return None


def render_auto(pid, out_dir):
    """按 XP_FX_MODE 选择特效视频模式:
    product(默认, 发布侧生成器: 商品图全屏 Ken Burns + 切片漂浮, 无风景背景) /
    template(自建纯代码模板)。「风景视频铺满+主图跳动」已删除。"""
    mode = os.environ.get("XP_FX_MODE", "product").strip().lower()
    if mode in ("template", "模板", "tpl"):
        return render_template(pid, out_dir)
    return render_product(pid, out_dir)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pids", nargs="*", help="商品ID(可多个); 不传且无 --all 时忽略")
    ap.add_argument("--all", action="store_true", help="扫描发布素材目录, 给缺特效视频的商品生成")
    ap.add_argument("--force", action="store_true", help="已有特效视频也重新生成")
    ap.add_argument("--mode", choices=["product", "template"], default=None,
                    help="product=发布侧生成器(默认, 商品图全屏+切片漂浮, 无风景背景); "
                         "template=自建纯代码模板, 也可用环境变量 XP_FX_MODE")
    args = ap.parse_args()
    if args.mode:
        os.environ["XP_FX_MODE"] = args.mode

    if args.all:
        pids = sorted(d for d in os.listdir(OUT_ROOT)
                      if d.isdigit() and os.path.isdir(os.path.join(OUT_ROOT, d)))
    else:
        pids = args.pids
    if not pids:
        log("未指定商品ID")
        return

    done = skip = fail = 0
    for k, pid in enumerate(pids, 1):
        out_dir = os.path.join(OUT_ROOT, pid)
        if not os.path.isdir(out_dir):
            log(f"[{k}/{len(pids)}] {pid} 目录不存在, 跳过")
            fail += 1
            continue
        have = fx_count(out_dir)
        need = FX_TARGET if args.force else max(0, FX_TARGET - have)
        if need <= 0:
            log(f"[{k}/{len(pids)}] {pid} 已有 {have} 条特效视频, 跳过")
            skip += 1
            continue
        log(f"[{k}/{len(pids)}] {pid} 补齐特效视频（已有{have}，生成{need}）...")
        made = 0
        for _ in range(need):
            if render_auto(pid, out_dir):
                made += 1
            else:
                break
        if made:
            done += 1
        else:
            fail += 1
    log(f"\n完成: 补齐 {done}, 跳过 {skip}, 失败 {fail}")


if __name__ == "__main__":
    main()
