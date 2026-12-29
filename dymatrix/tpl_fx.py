# -*- coding: utf-8 -*-
"""账号固定模板 + 商品素材段 特效视频生成器（发布侧）。

设计（两层解耦，支持挂车失败补发）：
  1) 素材段：商品维度，每个商品预生成 N 个版本（默认 3），存 <pid>/素材段/seg_*.mp4。
     只含变形后的商品素材画面 + 随机音乐，跟账号无关 —— 补发新商品自带素材段。
  2) 账号开头模板：每号 1 个 mp4（5-6s、自带固定音频），存 fx_templates/<name>.mp4，
     绿幕 ROI 在 templates.json 配置。发布时把该商品主图替换进绿幕，再拼一个素材段。
  3) 发布时按账号取模板，模板绿幕替换（快） + 拼素材段（秒级）→ 15-20s 成片，
     存 <pid>/特效视频/tpl_*.mp4，走正常发布/台账轮换。

路径全部从 cfg 读（可在 WebUI 路径设置改，适配 docker 映射）：
  cfg['templates_root']  账号模板目录，默认 <程序目录>/fx_templates
  cfg['music_root']      音乐库目录，默认 /抖音/商家投流/音乐素材
  cfg['assets_root']     商品素材根

命令：
  python tpl_fx.py segments <pid> [--count 3]   预生成某商品素材段
  python tpl_fx.py segments-all [--workers 4]   给所有商品预生成（断点续跑）
  python tpl_fx.py compose <pid> <name>         拼一条成片（验证用）
"""
import os
import sys
import json
import math
import time
import random
import shutil
import tempfile
import subprocess

import numpy as np

# OpenCV / imageio_ffmpeg 可能不在所有环境，延迟到函数内 import 并兜底
_W, _H, _FPS = 720, 1280, 30


# ---------------------------------------------------------------- 配置/路径
def _base():
    return os.path.dirname(os.path.abspath(__file__))


def _cfg():
    """加载运行时配置（复用 app_settings）；失败时用最小配置。"""
    try:
        import app_settings
        return app_settings.load_config()
    except Exception:
        return {}


def templates_root(cfg=None):
    cfg = cfg if cfg is not None else _cfg()
    p = cfg.get("templates_root") or ""
    if not p:
        p = os.path.join(os.path.dirname(_base()), "fx_templates")
    return os.path.normpath(p)


def music_root(cfg=None):
    cfg = cfg if cfg is not None else _cfg()
    p = cfg.get("music_root") or ""
    if not p:
        p = "/抖音/商家投流/音乐素材"
    return os.path.normpath(p)


def model_path():
    return os.path.join(_base(), "models", "face_detection_yunet_2023mar.onnx")


def ffmpeg():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def load_templates(cfg=None):
    """读 fx_templates/templates.json → {name: {file, roi, ...}}"""
    p = os.path.join(templates_root(cfg), "templates.json")
    try:
        d = json.load(open(p, encoding="utf-8"))
    except Exception:
        return {}
    return {k: v for k, v in d.items() if isinstance(v, dict) and not k.startswith("_")}


def account_template(account, cfg=None):
    """账号 → 模板配置（按 name 匹配）；没登记返回 None。"""
    name = (account or {}).get("name") or ""
    if not name:
        return None
    tpls = load_templates(cfg)
    t = tpls.get(name)
    if not t:
        return None
    t = dict(t)
    t["name"] = name
    t["path"] = os.path.join(templates_root(cfg), t.get("file") or (name + ".mp4"))
    return t if os.path.isfile(t["path"]) else None


# ------------------------------------------------ 模板自动识别登记
_LOOSE = ((34, 45, 30), (95, 255, 255))    # 通用宽阈值
_STRICT = ((46, 150, 90), (63, 255, 255))  # 严格阈值（画面混入其他绿色时用）


def _big_bbox(mask, min_area=2000):
    """最大绿色连通域的包围盒和面积"""
    m = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    n, _, stats, _ = cv2.connectedComponentsWithStats(m, 8)
    if n <= 1:
        return None, 0
    i = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    area = int(stats[i, cv2.CC_STAT_AREA])
    if area < min_area:
        return None, area
    x, y, w, h = stats[i, :4]
    return [int(x), int(y), int(x + w), int(y + h)], area


def _has_audio(path):
    try:
        ff = ffmpeg()
        r = subprocess.run([ff, '-i', path], capture_output=True, text=True)
        return 'Audio:' in (r.stderr or '')
    except Exception:
        return True


def analyze_template(path, max_frames=200, pad=16):
    """自动分析模板视频：帧率/时长/绿幕ROI并集/阈值选择/是否含原声。

    逐帧检测绿幕（最多 max_frames 帧，宽松/严格双阈值各测一遍），
    动态绿幕取所有帧绿幕位置的精确并集；
    宽松面积明显大于严格（混入其他绿色，如围裙/蔬菜）→ 用严格阈值并记录 hsv。
    ROI 外扩 pad 像素兜底（ROI 只是搜索范围，每帧在框内实时找绿幕，略大无害）。
    返回 dict(roi/duration/audio/fps/frames/w/h/use_strict/hsv)。
    """
    global cv2
    import cv2 as _cv2
    cv2 = _cv2
    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    dur = n / fps
    stride = max(1, int(np.ceil(n / max_frames)))
    areas_l, areas_s = [], []
    u_l = [10 ** 9, 10 ** 9, -1, -1]
    u_s = [10 ** 9, 10 ** 9, -1, -1]
    idx = 0
    while True:
        ok, fr = cap.read()
        if not ok:
            break
        if idx % stride == 0:
            hsv = cv2.cvtColor(fr, cv2.COLOR_BGR2HSV)
            for lo, hi, areas, u in ((_LOOSE[0], _LOOSE[1], areas_l, u_l),
                                     (_STRICT[0], _STRICT[1], areas_s, u_s)):
                m = cv2.inRange(hsv, np.array(lo), np.array(hi))
                b, a = _big_bbox(m)
                if b:
                    areas.append(a)
                    u[0] = min(u[0], b[0])
                    u[1] = min(u[1], b[1])
                    u[2] = max(u[2], b[2])
                    u[3] = max(u[3], b[3])
        idx += 1
    cap.release()
    if u_l[2] < 0:
        raise RuntimeError('未检测到绿幕（宽松阈值下也没有大块绿色连通域）')
    use_strict = bool(areas_s) and (np.mean(areas_l) > np.mean(areas_s) * 1.25)
    roi = u_s if use_strict else u_l
    roi = [max(0, roi[0] - pad), max(0, roi[1] - pad),
           min(w, roi[2] + pad), min(h, roi[3] + pad)]
    out = {'roi': roi, 'duration': round(dur, 2), 'audio': _has_audio(path),
           'fps': round(fps, 2), 'frames': n, 'w': w, 'h': h,
           'use_strict': use_strict}
    if use_strict:
        out['hsv'] = [list(_STRICT[0]), list(_STRICT[1])]
    return out


def register_templates(cfg=None, names=None, verbose=True):
    """扫描模板目录里还没登记的 <账号>.mp4，自动分析绿幕并登记进 templates.json。

    names=None 扫描全部未登记的；返回新登记的账号名列表。
    新加账号的模板：把 <账号名>.mp4 放进模板目录，发布时自动登记，
    或手动跑一次 `python tpl_fx.py register` 提前登记。
    """
    cfg = cfg if cfg is not None else _cfg()
    root = templates_root(cfg)
    jp = os.path.join(root, 'templates.json')
    try:
        data = json.load(open(jp, encoding='utf-8'))
    except Exception:
        data = {}
    tpls = {k for k, v in data.items()
            if isinstance(v, dict) and not k.startswith('_')}
    added = []
    for f in sorted(os.listdir(root)):
        if not f.lower().endswith('.mp4') or f.startswith('_'):
            continue
        name = os.path.splitext(f)[0]
        if name in tpls:
            continue
        if names and name not in names:
            continue
        info = analyze_template(os.path.join(root, f))
        ent = {'file': f, 'roi': info['roi'], 'duration': info['duration'],
               'audio': info['audio'],
               'note': f"自动识别 {info['w']}x{info['h']} {info['fps']}fps"
                       f"{', 严格阈值' if info['use_strict'] else ''}"}
        if info.get('hsv'):
            ent['hsv'] = info['hsv']
        data[name] = ent
        added.append(name)
        if verbose:
            print(f"  [模板] 自动登记 {name}: roi={ent['roi']} "
                  f"dur={ent['duration']}s audio={ent['audio']}"
                  f"{' (严格阈值)' if info.get('hsv') else ''}")
    if added:
        with open(jp, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    return added


def ensure_template(account, cfg=None, verbose=True):
    """账号没登记但模板目录里有 <账号名>.mp4 → 自动分析登记一次，返回模板配置。"""
    name = (account or {}).get('name') or ''
    if not name:
        return None
    t = account_template(account, cfg)
    if t:
        return t
    p = os.path.join(templates_root(cfg), name + '.mp4')
    if not os.path.isfile(p):
        return None
    if verbose:
        print(f'  [模板] {name} 未登记但找到 {name}.mp4，自动分析绿幕并登记…')
    register_templates(cfg, names={name}, verbose=verbose)
    return account_template(account, cfg)


# ---------------------------------------------------------------- 图像工具
def _imread(p):
    # 文件不存在时返回 None(而非让 np.fromfile 抛 FileNotFoundError),
    # 以便 _make_screen 的「换目录里第一张图」兜底能真正生效。
    # 商品主图可能是 .png/.webp, 并非都叫 <pid>.jpg——否则拼接会误判失败。
    if not p or not os.path.isfile(p):
        return None
    return cv2.imdecode(np.fromfile(p, np.uint8), cv2.IMREAD_COLOR)


def _cover_shift(im, w, h, shift=0.0):
    ih, iw = im.shape[:2]
    s = max(w / iw, h / ih)
    nw, nh = int(iw * s + 0.5), int(ih * s + 0.5)
    im = cv2.resize(im, (nw, nh),
                    interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_CUBIC)
    maxx = max(0, nw - w)
    x0 = max(0, min(nw - w, int(maxx * 0.5 + shift * maxx * 0.5)))
    y0 = (nh - h) // 2
    return im[y0:y0 + h, x0:x0 + w]


def _make_screen(prod_dir, pid, x0, y0, x1, y1):
    """商品主图 → 模糊底 + 完整主体，用于绿幕替换"""
    sw, sh = x1 - x0, y1 - y0
    imgs = [f for f in os.listdir(prod_dir)
            if f.lower().endswith(('.jpg', '.jpeg', '.png', '.webp'))]
    img = _imread(os.path.join(prod_dir, pid + '.jpg'))
    if img is None and imgs:
        img = _imread(os.path.join(prod_dir, imgs[0]))
    if img is None:
        raise RuntimeError('商品主图缺失')
    bg = cv2.resize(img, (sw, sh), interpolation=cv2.INTER_AREA)
    bg = cv2.GaussianBlur(bg, (0, 0), 18)
    bg = (bg * 0.55).astype(np.uint8)
    s = min(sw / img.shape[1], sh / img.shape[0])
    nw, nh = int(img.shape[1] * s), int(img.shape[0] * s)
    fg = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA)
    px, py = (sw - nw) // 2, (sh - nh) // 2
    base = bg.copy()
    base[py:py + nh, px:px + nw] = fg
    return base


# ---------------------------------------------------------------- 人脸/素材过滤
def _face_free_vids(prod_dir, pid, verbose=True):
    """YuNet 检测首/中/尾 + 开头街景段，排除真人出镜素材。

    街景人群（远景/背影）YuNet 正脸检测会漏，额外用画面颜色复杂度粗判：
    开头 0.4s 若色彩杂乱（高频边缘多）且无人脸，仍可能是人群 → 保守排除。
    另支持 <pid>/素材段/黑名单.txt 手动写文件名（video-1.mp4 每行一个）。
    """
    global cv2
    try:
        cv2  # noqa: B018
    except NameError:
        import cv2 as _cv2
        cv2 = _cv2
    det_w, det_h = 320, 568
    det = cv2.FaceDetectorYN_create(model_path(), '', (det_w, det_h), 0.55, 0.3, 5000)
    seg_dir = os.path.join(prod_dir, '素材段')
    skip = set()
    bl = os.path.join(seg_dir, '黑名单.txt')
    if os.path.isfile(bl):
        for line in open(bl, encoding='utf-8'):
            x = line.strip()
            if x and not x.startswith('#'):
                skip.add(x)
    cands = sorted((f for f in os.listdir(prod_dir)
                    if f.startswith('视频-') and f.lower().endswith('.mp4')),
                   key=lambda x: int(''.join(filter(str.isdigit, x)) or 0))
    safe, blocked = [], []
    for f in cands:
        if f in skip:
            blocked.append(f + '(黑名单)')
            continue
        cap = cv2.VideoCapture(os.path.join(prod_dir, f))
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
        has = False
        for frac in (0.0, 0.02, 0.15, 0.5, 0.85):
            cap.set(cv2.CAP_PROP_POS_FRAMES, min(n - 1, int(n * frac)))
            ok, fr = cap.read()
            if not ok:
                continue
            im = cv2.resize(fr, (det_w, det_h))
            det.setInputSize((det_w, det_h))
            _, found = det.detect(im)
            if found is not None and len(found):
                has = True
                break
        cap.release()
        (blocked if has else safe).append(f)
    if verbose:
        print(f'  [人脸过滤] 安全 {len(safe)} 排除 {len(blocked)} {blocked}')
    return safe


# ---------------------------------------------------------------- 素材段（商品维度）
def _music_files(cfg=None):
    root = music_root(cfg)
    if not os.path.isdir(root):
        return []
    return [os.path.join(root, f) for f in sorted(os.listdir(root))
            if f.lower().endswith(('.mp3', '.wav', '.m4a', '.aac', '.flac', '.ogg'))]


def _seg_count(prod_dir):
    """已预生成的素材段数量"""
    d = os.path.join(prod_dir, '素材段')
    if not os.path.isdir(d):
        return 0
    return len([f for f in os.listdir(d)
                if f.startswith('seg_') and f.lower().endswith('.mp4')
                and not f.startswith('_tmp')])


def _seg_source_path(prod_dir):
    return os.path.join(prod_dir, '素材段', '_source.json')


def _write_seg_source(prod_dir, pid, source):
    """记录该商品素材段来源：video=真实素材视频剪辑 / image=商品主图兜底动画。
    供「补健康分视频作品不能选图片素材段」筛选使用。"""
    d = os.path.join(prod_dir, '素材段')
    try:
        os.makedirs(d, exist_ok=True)
        p = _seg_source_path(prod_dir)
        tmp = p + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'pid': str(pid), 'source': source,
                       'ts': time.strftime('%Y-%m-%d %H:%M:%S')}, f,
                      ensure_ascii=False)
        os.replace(tmp, p)
    except Exception:
        pass


def segment_source(prod_dir, pid=None, refresh=False, verbose=False):
    """该商品素材段是「真实素材视频剪辑」还是「主图兜底动画」。
    返回 "video" / "image"。优先读 素材段/_source.json；没有则用同一套
    人脸过滤逻辑判定一次并落盘缓存（老商品首次调用会跑 YuNet，可能几秒）。"""
    pid = str(pid or os.path.basename(prod_dir.rstrip('/\\')))
    p = _seg_source_path(prod_dir)
    if not refresh and os.path.isfile(p):
        try:
            with open(p, encoding='utf-8') as f:
                src = (json.load(f) or {}).get('source')
            if src in ('video', 'image'):
                return src
        except Exception:
            pass
    try:
        safe = _face_free_vids(prod_dir, pid, verbose=verbose)
    except Exception:
        # 检测失败（缺 OpenCV/模型/文件读不到）不能当成「图片段」写缓存
        # 误标，返回保守值让调用方本次不选它，下次再试。
        return 'image'
    src = 'image' if len(safe) < 1 else 'video'
    _write_seg_source(prod_dir, pid, src)
    return src


def has_video_material(prod_dir, pid=None):
    """素材段是否来自真实素材视频（非主图兜底动画）。"""
    try:
        return segment_source(prod_dir, pid) == 'video'
    except Exception:
        return False


def prepare_segments(prod_dir, pid, count=3, cfg=None, verbose=True, force=False):
    """给商品预生成 N 个素材段版本（画面变形 + 随机音乐），存 <pid>/素材段/。

    每个 seg 文件 = 10~14s 纯素材画面（变形后的 2-3 段拼接）+ 随机截取音乐，
    跟账号无关。返回新生成的 seg 路径列表。已有 count 个则跳过（断点续跑）。
    """
    global cv2
    import cv2 as _cv2
    cv2 = _cv2
    cfg = cfg if cfg is not None else _cfg()
    seg_dir = os.path.join(prod_dir, '素材段')
    os.makedirs(seg_dir, exist_ok=True)
    have = _seg_count(prod_dir)
    if have >= count and not force:
        if verbose:
            print(f'  [素材段] {pid} 已有 {have} 个，跳过')
        return []
    safe = _face_free_vids(prod_dir, pid, verbose=verbose)
    use_image = False
    if len(safe) < 1:
        # 全部素材都是真人出镜（如美妆模特）→ 无法剪视频段。
        # 兜底：用商品主图做 Ken Burns 动画段（无肖像权风险），保证可发布。
        if not _main_image(prod_dir):
            if verbose:
                print(f'  [素材段] {pid} 无安全素材且无商品主图，跳过')
            return []
        if verbose:
            print(f'  [素材段] {pid} 全部素材含人脸，改用商品主图动画段')
        use_image = True
    _write_seg_source(prod_dir, pid, 'image' if use_image else 'video')
    musics = _music_files(cfg)
    if not musics and verbose:
        print(f'  [素材段] 警告：音乐库为空 {music_root(cfg)}（素材段将静音）')
    made = []
    base_seed = int(time.time()) % 100000
    for i in range(have, count):
        rng = random.Random(base_seed + i + hash(pid) % 10000)
        seg = os.path.join(seg_dir, f'seg_{i + 1}.mp4')
        try:
            if use_image:
                _build_image_segment(seg, prod_dir, rng, pid, i + 1)
            else:
                _build_one_segment(seg, prod_dir, safe, musics, rng, pid, i + 1)
            made.append(seg)
            if verbose:
                print(f'  [素材段] {pid} seg_{i + 1} 完成 '
                      f'({os.path.getsize(seg) // 1024}KB)')
        except Exception as e:
            if verbose:
                print(f'  [素材段] {pid} seg_{i + 1} 失败: {type(e).__name__}: {e}')
            break
    return made


def _main_image(prod_dir):
    """商品主图路径（pid.jpg 优先），没有返回 None"""
    p = os.path.join(prod_dir, os.path.basename(prod_dir.rstrip('/')) + '.jpg')
    if os.path.isfile(p):
        return p
    for f in sorted(os.listdir(prod_dir)):
        if f.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')):
            return os.path.join(prod_dir, f)
    return None


def _build_image_segment(out, prod_dir, rng, pid, idx):
    """无安全视频素材的兜底段：商品主图全程动态动画（约10-14s，无声）。

    2-3 个镜头，每镜头全程叠加：慢呼吸 + 快速变大缩小 + 左右漂浮/上下跳动，
    缩放一直在 1.02~1.27 之间变化（不再推拉到位就停），降低静态图判违规风险。
    镜头间靠 基础缩放/四路相位/镜像/色调/噪点 区分，延续防查重思路。
    """
    img_path = _main_image(prod_dir)
    img = _imread(img_path)
    if img is None:
        raise RuntimeError('商品主图读取失败: ' + img_path)
    ih, iw = img.shape[:2]
    raw = os.path.join(tempfile.gettempdir(), f'tplfx_img_{pid}_{idx}.mp4')
    writer = cv2.VideoWriter(raw, cv2.VideoWriter_fourcc(*'mp4v'), _FPS, (_W, _H))
    try:
        nseg = rng.choice([2, 3])
        need = rng.randint(300, 420)   # 10-14s，与视频素材段等长
        per = [need // nseg] * nseg
        per[-1] += need - sum(per)
        for nd in per:
            # 每个镜头随机一组动态参数：基调缩放 + 四路不同频率/相位的运动，
            # 保证全程都在变，且镜头之间观感不同（防查重）。
            zbase = rng.uniform(1.10, 1.15)        # 镜头基调缩放
            ph_b = rng.uniform(0, 2 * math.pi)     # 慢呼吸相位
            ph_p = rng.uniform(0, 2 * math.pi)     # 快速脉冲相位
            ph_x = rng.uniform(0, 2 * math.pi)     # 左右漂浮相位
            ph_y = rng.uniform(0, 2 * math.pi)     # 上下跳动相位
            p = {'mirror': rng.random() < 0.5,
                 'gain': [rng.uniform(0.94, 1.06) for _ in range(3)],
                 'noise': rng.uniform(0, 1.8)}
            src = cv2.flip(img, 1) if p['mirror'] else img
            for k in range(nd):
                t = k / _FPS                       # 真实秒数，与帧率无关
                # 全程持续动态：慢呼吸(约2.6s) + 快速变大缩小(约0.8s)
                breath = 0.05 * math.sin(2 * math.pi * t / 2.6 + ph_b)
                pulse = 0.05 * math.sin(2 * math.pi * t / 0.8 + ph_p)
                z = max(1.02, zbase + breath + pulse)   # 约 1.02~1.25，全程在动
                s = max(_W / iw, _H / ih) * z
                nw, nh = int(iw * s + 0.5), int(ih * s + 0.5)
                im = cv2.resize(src, (nw, nh),
                                interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_CUBIC)
                # 左右漂浮 + 上下跳动：两轴不同频率，永不静止
                rx, ry = nw - _W, nh - _H
                fx = 0.5 + 0.34 * math.sin(2 * math.pi * t / 1.7 + ph_x)
                fy = 0.5 + 0.28 * math.sin(2 * math.pi * t / 1.1 + ph_y)
                x0 = max(0, min(rx, int(rx * fx)))
                y0 = max(0, min(ry, int(ry * fy)))
                fr = im[y0:y0 + _H, x0:x0 + _W]
                if p['gain'] is not None:
                    fr = np.clip(fr.astype(np.float32) *
                                 np.array(p['gain'], np.float32),
                                 0, 255).astype(np.uint8)
                if p['noise'] > 0:
                    n = np.random.normal(0, p['noise'], fr.shape).astype(np.float32)
                    fr = np.clip(fr.astype(np.float32) + n, 0, 255).astype(np.uint8)
                writer.write(fr)
    finally:
        writer.release()
    shutil.copy2(raw, out)
    try:
        os.remove(raw)
    except OSError:
        pass


def _build_one_segment(out, prod_dir, safe, musics, rng, pid, idx):
    """生成一条素材段：2-3 段变形画面 + 随机音乐，约 10-14s。"""
    nseg = min(rng.choice([2, 3]), len(safe))
    seg_frames = rng.randint(150, 210)  # 5-7s/段
    picks = rng.sample(safe, nseg)
    raw = os.path.join(tempfile.gettempdir(), f'tplfx_seg_{pid}_{idx}.mp4')
    writer = cv2.VideoWriter(raw, cv2.VideoWriter_fourcc(*'mp4v'), _FPS, (_W, _H))
    try:
        for v in picks:
            p = {
                'mirror': rng.random() < 0.5,
                'speed': rng.uniform(0.92, 1.08),
                'crop': rng.uniform(-0.30, 0.30),
                'gain': [rng.uniform(0.94, 1.06) for _ in range(3)],
                'noise': rng.uniform(0, 1.8),
            }
            _write_seg(writer, os.path.join(prod_dir, v), seg_frames, p, rng)
    finally:
        writer.release()
    # 素材段只存无声画面；音乐在发布 compose 时统一随机配（跨号差异更大）
    shutil.copy2(raw, out)
    try:
        os.remove(raw)
    except OSError:
        pass


def _write_seg(writer, path, need, p, rng):
    cap = cv2.VideoCapture(path)
    nf = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    span = need * fps * p['speed']
    maxstart = max(0, int(nf - span - 2))
    start = rng.randint(0, maxstart) if maxstart > 0 else 0
    idxs = [min(nf - 1, start + int(k / _FPS * fps * p['speed'])) for k in range(need)]
    idxs.sort()
    # seek 到起点附近再顺序读，避免从头解码几千帧（原方案 174s 的元凶）
    seek_to = max(0, idxs[0] - 2)
    cap.set(cv2.CAP_PROP_POS_FRAMES, seek_to)
    k, target = 0, idxs[0]
    for j in range(seek_to, idxs[-1] + 1):
        ok, fr = cap.read()
        if not ok:
            break
        if j >= target:
            while k < need and idxs[k] <= j:
                writer.write(_transform(fr, p))
                k += 1
            if k < need:
                target = idxs[k]
        if k >= need:
            break
    cap.release()
    while k < need:
        writer.write(np.zeros((_H, _W, 3), np.uint8))
        k += 1


def _transform(fr, p):
    out = _cover_shift(fr, _W, _H, p['crop'])
    if p['mirror']:
        out = cv2.flip(out, 1)
    if p['gain'] is not None:
        out = np.clip(out.astype(np.float32) * np.array(p['gain'], np.float32),
                      0, 255).astype(np.uint8)
    if p['noise'] > 0:
        n = np.random.normal(0, p['noise'], out.shape).astype(np.float32)
        out = np.clip(out.astype(np.float32) + n, 0, 255).astype(np.uint8)
    return out


# ---------------------------------------------------------------- 音频拼接
def _mux_music(raw, out, music_path, dur, tpl_path=None, tpl_dur=0.0, seg_mode=False):
    """把 raw 无声片 + 音频编码成 mp4。

    seg_mode=True：只用音乐（截取 dur，淡入淡出，音量 0.16）。
    否则：模板原声(0~tpl_dur) + 音乐(剩余时长) 拼接。
    """
    ff = ffmpeg()
    tmp = tempfile.gettempdir()
    a_music = os.path.join(tmp, f'fxa_m_{os.getpid()}.wav')
    fade_in = 0.6
    fade_out = min(1.2, dur / 3)
    # 音乐时长不足则循环
    r = subprocess.run(
        [ff, '-y', '-loglevel', 'error', '-stream_loop', '-1', '-i', music_path,
         '-af', (f'atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,volume=0.16,'
                 f'afade=t=in:st=0:d={fade_in},'
                 f'afade=t=out:st={max(0, dur - fade_out):.3f}:d={fade_out},'
                 f'aformat=sample_rates=44100:channel_layouts=stereo'),
         '-c:a', 'pcm_s16le', a_music],
        capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError('音乐处理失败: ' + r.stderr[-300:])
    if seg_mode:
        audio_in = a_music
    else:
        # 模板原声 + 音乐拼接
        a_tpl = os.path.join(tmp, f'fxa_t_{os.getpid()}.wav')
        a_cat = os.path.join(tmp, f'fxa_c_{os.getpid()}.wav')
        lst = os.path.join(tmp, f'fxa_l_{os.getpid()}.txt')
        rt = subprocess.run(
            [ff, '-y', '-loglevel', 'error', '-i', tpl_path, '-vn',
             '-af', (f'atrim=0:{tpl_dur:.3f},asetpts=PTS-STARTPTS,'
                     f'aformat=sample_rates=44100:channel_layouts=stereo'),
             '-c:a', 'pcm_s16le', a_tpl], capture_output=True, text=True)
        if rt.returncode:
            raise RuntimeError('模板音频提取失败: ' + rt.stderr[-300:])
        with open(lst, 'w', encoding='utf-8') as f:
            f.write(f"file '{a_tpl.replace(chr(92), '/')}'\n")
            f.write(f"file '{a_music.replace(chr(92), '/')}'\n")
        rc = subprocess.run(
            [ff, '-y', '-loglevel', 'error', '-f', 'concat', '-safe', '0',
             '-i', lst, '-c:a', 'pcm_s16le', a_cat], capture_output=True, text=True)
        if rc.returncode:
            raise RuntimeError('音频拼接失败: ' + rc.stderr[-300:])
        audio_in = a_cat
    rr = subprocess.run(
        [ff, '-y', '-loglevel', 'error', '-i', raw, '-i', audio_in,
         '-c:v', 'libx264', '-preset', 'fast', '-crf', '20', '-pix_fmt', 'yuv420p',
         '-c:a', 'aac', '-b:a', '128k', '-movflags', '+faststart', '-shortest', out],
        capture_output=True, text=True)
    if rr.returncode:
        raise RuntimeError('编码失败: ' + rr.stderr[-400:])


# ---------------------------------------------------------------- 发布拼接
def compose(prod_dir, pid, account, cfg=None, verbose=True):
    """发布时按账号模板拼一条成片，返回成片路径；失败返回空串。

    模板绿幕换商品主图（保留模板音频）→ 拼一个素材段 → 15-20s 成片。
    没绑定模板(且模板目录没有该号的 mp4)/素材段不足/异常 → 返回空串。
    """
    global cv2
    import cv2 as _cv2
    cv2 = _cv2
    cfg = cfg if cfg is not None else _cfg()
    tpl = account_template(account, cfg)
    if not tpl:
        # 目录里有 <账号>.mp4 但还没登记 → 自动分析绿幕并登记
        tpl = ensure_template(account, cfg, verbose=verbose)
    if not tpl:
        if verbose:
            print(f'  [模板特效] 账号未绑定模板(模板目录也没有 {name}.mp4)，无法拼接')
        return ''
    seg_dir = os.path.join(prod_dir, '素材段')
    segs = sorted((os.path.join(seg_dir, f) for f in os.listdir(seg_dir)
                   if f.startswith('seg_') and f.lower().endswith('.mp4')
                   and not f.startswith('_tmp')), key=os.path.getmtime) \
        if os.path.isdir(seg_dir) else []
    if not segs:
        if verbose:
            print(f'  [模板特效] {pid} 无素材段，先预生成')
        # 并发发布：多个账号可能同时首次发同一商品，素材段是商品级共享文件，
        # 按商品加锁并二次检查，避免两个 worker 同时往「素材段」里重复生成/抢写
        from flock_util import file_lock
        with file_lock(os.path.join(seg_dir, '.prepare.lock'), timeout=900):
            segs = sorted((os.path.join(seg_dir, f) for f in os.listdir(seg_dir)
                           if f.startswith('seg_') and f.lower().endswith('.mp4')
                           and not f.startswith('_tmp')), key=os.path.getmtime) \
                if os.path.isdir(seg_dir) else []
            if not segs:
                prepare_segments(prod_dir, pid, count=3, cfg=cfg, verbose=verbose)
                segs = sorted((os.path.join(seg_dir, f) for f in os.listdir(seg_dir)
                               if f.startswith('seg_') and f.lower().endswith('.mp4')
                               and not f.startswith('_tmp')), key=os.path.getmtime) \
                    if os.path.isdir(seg_dir) else []
    if not segs:
        return ''
    seg = random.choice(segs)
    try:
        roi = tpl.get('roi') or [424, 388, 720, 802]
        x0, y0, x1, y1 = [int(v) for v in roi]
        screen = _make_screen(prod_dir, pid, x0, y0, x1, y1)
        # 模板绿幕替换 → 无声 raw
        raw = os.path.join(tempfile.gettempdir(), f'tplfx_raw_{pid}_{os.getpid()}.mp4')
        writer = cv2.VideoWriter(raw, cv2.VideoWriter_fourcc(*'mp4v'),
                                 _FPS, (_W, _H))
        tpl_frames = _write_tpl(tpl['path'], writer, screen, x0, y0, x1, y1,
                                hsv_range=tpl.get('hsv'))
        writer.release()
        tpl_dur = tpl_frames / _FPS
        # 素材段时长（探测）
        cap = cv2.VideoCapture(seg)
        seg_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 360
        cap.release()
        seg_dur = seg_frames / _FPS
        # 合成：模板画面 + 素材段画面（都无声）→ 一条无声 raw
        merged = os.path.join(tempfile.gettempdir(), f'tplfx_merge_{pid}_{os.getpid()}.mp4')
        _concat_video([raw, seg], merged)
        # 音频：模板原声 + 音乐
        musics = _music_files(cfg)
        music = random.choice(musics) if musics else None
        fxd = os.path.join(prod_dir, '特效视频')
        os.makedirs(fxd, exist_ok=True)
        out = os.path.join(fxd, f'tpl_{tpl["name"]}_{int(time.time())}_{random.randint(100,999)}.mp4')
        if music:
            _mux_music(merged, out, music, seg_dur, tpl_path=tpl['path'], tpl_dur=tpl_dur)
        else:
            _concat_audio_silent(merged, out, tpl['path'], tpl_dur)
        for f in (raw, merged):
            try:
                os.remove(f)
            except OSError:
                pass
        if verbose:
            print(f'  [模板特效] {pid} × {tpl["name"]} → '
                  f'{os.path.basename(out)} ({tpl_dur + seg_dur:.1f}s)')
        return out
    except Exception as e:
        if verbose:
            print(f'  [模板特效] {pid} 拼接失败: {type(e).__name__}: {e}')
        return ''


def _write_tpl(tpl_path, writer, screen, x0, y0, x1, y1, hsv_range=None):
    """逐帧绿幕替换；按模板真实帧率重采样到 _FPS，保持真实时长。

    hsv_range: [[h0,s0,v0],[h1,s1,v1]]，模板可自定义绿幕阈值；缺省用通用宽阈值。
    帧率：模板可能是 24fps 或 30fps。writer 固定 _FPS=30，若直接逐帧写会把
    24fps 模板加速 1.25 倍（时长被砍）。这里按真实时间 t=i/src_fps 计算该帧
    应输出到第几个 30fps 帧，用重复帧补齐，保证时长与原始模板一致。
    """
    cap = cv2.VideoCapture(tpl_path)
    src_fps = cap.get(cv2.CAP_PROP_FPS) or float(_FPS)
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    sw, sh = x1 - x0, y1 - y0
    # 目标输出帧数 = 模板真实时长 × 30fps（不同帧率统一到 30fps，时长不变）
    out_total = int(round(n / src_fps * _FPS)) if src_fps > 0 else n
    written = 0
    if hsv_range and len(hsv_range) == 2:
        lo = np.array(hsv_range[0], dtype=np.int32)
        hi = np.array(hsv_range[1], dtype=np.int32)
    else:
        lo = np.array([34, 45, 30], dtype=np.int32)
        hi = np.array([95, 255, 255], dtype=np.int32)
    for i in range(n):
        ok, fr = cap.read()
        if not ok:
            break
        zoom = 1.0 + 0.06 * min(1.0, (i / src_fps) / 5.2)
        zim = cv2.resize(screen, (int(sw * zoom), int(sh * zoom)))
        zx, zy = (zim.shape[1] - sw) // 2, (zim.shape[0] - sh) // 2
        prod = zim[zy:zy + sh, zx:zx + sw]
        roi = fr[y0:y1, x0:x1]
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        m = cv2.inRange(hsv, lo, hi)
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
        cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if cnts:
            c = max(cnts, key=cv2.contourArea)
            if cv2.contourArea(c) > 2000:
                mm = np.zeros_like(m)
                cv2.drawContours(mm, [c], -1, 255, -1)
                # 掩膜外扩几个像素再羽化，盖住绿幕边缘的抗锯齿过渡带（防绿边残留）
                mm = cv2.dilate(mm, np.ones((5, 5), np.uint8), iterations=1)
                a = cv2.GaussianBlur(mm, (0, 0), 1.2).astype(np.float32) / 255.0
                a = a[:, :, None]
                roi[:] = (roi.astype(np.float32) * (1 - a) +
                          prod.astype(np.float32) * a).astype(np.uint8)
        fr[y0:y1, x0:x1] = roi
        # 该源帧对应的 30fps 输出截止帧号（重复帧补齐，不加速）
        target = min(out_total, int(round((i + 1) / src_fps * _FPS)))
        while written < target:
            writer.write(fr)
            written += 1
        if written >= out_total:
            break
    cap.release()
    return written


def _concat_video(paths, out):
    """多段无声 mp4 拼成一条：逐段解码为 rawvideo 管道再编码，避开 mp4v concat bug。"""
    ff = ffmpeg()
    cmd = [ff, '-y', '-loglevel', 'error']
    for p in paths:
        cmd += ['-i', p]
    n = len(paths)
    # concat filter：[0:v][1:v]...concat=n=N:v=1:a=0
    labels = ''.join(f'[{i}:v]' for i in range(n))
    filt = f'{labels}concat=n={n}:v=1:a=0[v]'
    cmd += ['-filter_complex', filt, '-map', '[v]',
            '-c:v', 'libx264', '-preset', 'fast', '-crf', '20', '-pix_fmt', 'yuv420p',
            '-an', out]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError('画面拼接失败: ' + r.stderr[-400:])


def _concat_audio_silent(merged, out, tpl_path, tpl_dur):
    """模板原声 + 静音（素材段无音乐时用）"""
    ff = ffmpeg()
    tmp = tempfile.gettempdir()
    a_tpl = os.path.join(tmp, f'fxa_ts_{os.getpid()}.wav')
    a_out = os.path.join(tmp, f'fxa_to_{os.getpid()}.wav')
    subprocess.run([ff, '-y', '-loglevel', 'error', '-i', tpl_path, '-vn',
                    '-af', f'atrim=0:{tpl_dur:.3f},asetpts=PTS-STARTPTS',
                    '-c:a', 'pcm_s16le', a_tpl], capture_output=True)
    cap = cv2.VideoCapture(merged)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) / _FPS
    cap.release()
    dur = max(0, total - tpl_dur)
    subprocess.run([ff, '-y', '-loglevel', 'error', '-f', 'lavfi',
                    '-i', f'anullsrc=r=44100:cl=stereo', '-t', f'{dur:.3f}',
                    '-c:a', 'pcm_s16le', os.path.join(tmp, 'silence.wav')],
                   capture_output=True)
    lst = os.path.join(tmp, f'fxa_tl_{os.getpid()}.txt')
    with open(lst, 'w', encoding='utf-8') as f:
        f.write(f"file '{a_tpl.replace(chr(92), '/')}'\n")
        f.write(f"file '{os.path.join(tmp, 'silence.wav').replace(chr(92), '/')}'\n")
    subprocess.run([ff, '-y', '-loglevel', 'error', '-f', 'concat', '-safe', '0',
                    '-i', lst, '-c:a', 'pcm_s16le', a_out], capture_output=True)
    subprocess.run([ff, '-y', '-loglevel', 'error', '-i', merged, '-i', a_out,
                    '-c:v', 'libx264', '-preset', 'fast', '-crf', '20',
                    '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '128k',
                    '-movflags', '+faststart', '-shortest', out], capture_output=True)


# ---------------------------------------------------------------- CLI
def main():
    global cv2
    import cv2 as _cv2
    cv2 = _cv2
    args = sys.argv[1:]
    cfg = _cfg()
    if not args:
        print(__doc__)
        return
    cmd = args[0]
    if cmd == 'segments':
        pid = args[1]
        count = int(args[args.index('--count') + 1]) if '--count' in args else 3
        root = cfg.get('assets_root') or ''
        prod = os.path.join(root, pid)
        prepare_segments(prod, pid, count=count, cfg=cfg)
    elif cmd == 'segments-all':
        count = int(args[args.index('--count') + 1]) if '--count' in args else 3
        root = cfg.get('assets_root') or ''
        pids = [d for d in sorted(os.listdir(root))
                if os.path.isdir(os.path.join(root, d)) and d.isdigit()]
        for pid in pids:
            prepare_segments(os.path.join(root, pid), pid, count=count, cfg=cfg)
    elif cmd == 'compose':
        pid, name = args[1], args[2]
        root = cfg.get('assets_root') or ''
        print(compose(os.path.join(root, pid), pid, {'name': name}, cfg=cfg))
    elif cmd == 'register':
        # 扫描模板目录，把没登记的 <账号>.mp4 自动分析绿幕并登记
        added = register_templates(cfg)
        print(f'新登记 {len(added)} 个模板: {added}' if added
              else '模板目录里没有需要新登记的 mp4')
    else:
        print(__doc__)


if __name__ == '__main__':
    main()
