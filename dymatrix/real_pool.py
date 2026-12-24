# -*- coding: utf-8 -*-
"""自拍素材池：实拍原片 → 自动剪辑 → 去重 → 入库 → 台账。

目录（root 默认 /千川_免投流/养号素材，容器内挂载自 NAS）：
  实拍/视频/            用户丢原始自拍视频（mp4/mov/m4v/mkv/avi/webm/3gp）
  实拍/已生成/<date>_<topic>_s<seq>/video.mp4 + meta.json
  实拍/演练/            dry-run 输出，不消耗素材、不写台账
  实拍/_pool.json      素材/成品台账

防重复 / 防同质化（与知识卡同一套思路）：
  1) 原片按 sha256 入库，同一画面（同哈希）只算一段；每段默认全库只用一次
     （real.max_use_per_clip 可调），用完不再选；
  2) 每条成品从池里挑 3 段（可配）：随机顺序 + 随机起止区间 + 随机镜像/轻微调色 +
     主题文字贴片（封面大标题 + 每段一句要点，版式配色 18 组合轮换）；
  3) 成品 sha256 与历史成品比对，撞了换方案重做，重试耗尽报错不发；
  4) 组合签名（源片段+区间+顺序+镜像）近 N 条不重复；
  5) 主题与知识卡共用 health_assets 台账：同一主题全库只发一次，文案 4-gram 查重。
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import time

from PIL import Image, ImageDraw

import health_assets
import knowledge_cards as kc

DEFAULTS = {
    "declaration": "无需标注",      # 实拍作品自主声明（非 AI 生成画面）
    "clips_per_video": 3,          # 每条成品拼几段原片
    "min_clips": 2,                # 池里至少要有几段可用才发
    "min_sec": 4.0,                # 每段最短截取秒数
    "max_sec": 7.0,                # 每段最长截取秒数
    "max_use_per_clip": 1,         # 每段原片全库最多被用几次（默认 1 次）
    "tags_need": 2,                # 最多挂几个主题相关话题
    "width": 1080,
    "height": 1920,
    "fps": 30,
    "crf": 23,
    "keep_variants": 30,
    "keep_signatures": 200,
}

RAW_DIRNAME = os.path.join("实拍", "视频")
GEN_DIRNAME = os.path.join("实拍", "已生成")
DRY_DIRNAME = os.path.join("实拍", "演练")
POOL_NAME = "_pool.json"
VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".3gp", ".ts")

_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):([\d.]+)")
_RES_RE = re.compile(r"Video:.*?(\d{2,5})x(\d{2,5})")


# ---------------------------------------------------------------- 基础
def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def real_cfg(cfg=None):
    """取实拍配置（cfg.real 覆盖默认值）。"""
    r = dict(DEFAULTS)
    if isinstance(cfg, dict):
        r.update({k: v for k, v in (cfg.get("real") or {}).items() if v is not None})
    return r


def ffmpeg_bin():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return os.environ.get("FFMPEG_BIN") or "ffmpeg"


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pool_path(root_dir):
    return os.path.join(root_dir, "实拍", POOL_NAME)


def load_pool(root_dir):
    p = pool_path(root_dir)
    d = {}
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f) or {}
        except Exception:
            d = {}
    d.setdefault("sources", {})      # sha -> {rel, duration, used_count, ...}
    d.setdefault("files", {})        # rel -> {sha, size, mtime}（避免每次重算哈希）
    d.setdefault("outputs", {})      # out_sha -> {file, topic, seq, date, ...}
    d.setdefault("variants", [])     # 最近用过的贴片版式 key（新→旧）
    d.setdefault("signatures", [])   # 最近成品的组合签名（新→旧）
    d.setdefault("history", [])      # 发布记录
    return d


def save_pool(root_dir, data):
    p = pool_path(root_dir)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def probe(path):
    """用 ffmpeg -i 读时长/分辨率/有无音频。返回 {ok, duration, width, height, has_audio, err}。"""
    ff = ffmpeg_bin()
    try:
        r = subprocess.run([ff, "-hide_banner", "-i", path],
                           capture_output=True, text=True, timeout=60)
        err = r.stderr or ""
    except Exception as e:
        return {"ok": False, "err": f"{type(e).__name__}: {str(e)[:100]}"}
    m = _DUR_RE.search(err)
    if not m:
        return {"ok": False, "err": "无法读取时长"}
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    vm = _RES_RE.search(err)
    return {
        "ok": True, "duration": round(dur, 2),
        "width": int(vm.group(1)) if vm else 0,
        "height": int(vm.group(2)) if vm else 0,
        "has_video": "Video:" in err,
        "has_audio": "Audio:" in err,
    }


# ---------------------------------------------------------------- 素材入库
def _scan_raw(root_dir, d, verbose=True):
    """扫描 实拍/视频/ 下新文件：按内容哈希入库（同内容只记一段）。返回 (新增数, 无效数, 文件数)。"""
    raw_dir = os.path.join(root_dir, RAW_DIRNAME)
    if not os.path.isdir(raw_dir):
        return 0, 0, 0
    files = d.setdefault("files", {})
    sources = d.setdefault("sources", {})
    new_n = invalid = seen = 0
    present = set()
    for dirpath, dirnames, filenames in os.walk(raw_dir):
        dirnames[:] = [x for x in sorted(dirnames) if not x.startswith(".")]
        for name in sorted(filenames):
            if name.startswith(".") or name.lower().endswith((".tmp", ".part", ".crdownload")):
                continue
            if not name.lower().endswith(VIDEO_EXTS):
                continue
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, raw_dir).replace("\\", "/")
            try:
                st = os.stat(p)
            except OSError:
                continue
            seen += 1
            present.add(rel)
            rec = files.get(rel)
            if rec and rec.get("size") == st.st_size and abs(float(rec.get("mtime") or 0) - st.st_mtime) < 1.0:
                sha = rec.get("sha") or ""
            else:
                sha = sha256_file(p)
                files[rel] = {"sha": sha, "size": st.st_size, "mtime": st.st_mtime}
                new_n += 1
            if not sha:
                continue
            src = sources.get(sha)
            if src is not None:
                src["rel"] = rel          # 同内容换名/移动：沿用原记录，不重复计段
                continue
            info = probe(p)
            if (not info.get("ok")) or (not info.get("has_video")) or float(info.get("duration") or 0) < 1.5:
                sources[sha] = {"sha": sha, "rel": rel, "invalid": True,
                                "err": info.get("err") or "无视频流或时长不足 1.5 秒",
                                "added_at": _now()}
                invalid += 1
                if verbose:
                    print(f"    [实拍池] 忽略无效素材 {rel}：{sources[sha]['err']}")
                continue
            sources[sha] = {
                "sha": sha, "rel": rel, "invalid": False,
                "duration": info["duration"], "width": info.get("width", 0),
                "height": info.get("height", 0), "has_audio": bool(info.get("has_audio")),
                "size": st.st_size, "used_count": 0, "last_date": "",
                "added_at": _now(),
            }
            if verbose:
                print(f"    [实拍池] 入库 {rel}（{info['duration']}s，"
                      f"{'有' if info['has_audio'] else '无'}声音）")
    # 清掉已删除文件的索引（重新放回时会重新探测）
    for rel in [k for k in files if k not in present]:
        files.pop(rel, None)
    return new_n, invalid, seen


def ingest(root_dir=None, cfg=None):
    """把 实拍/视频/ 里新丢进去的原片入库，返回素材池概况。"""
    root_dir = root_dir or health_assets.root(cfg)
    d = load_pool(root_dir)
    raw_dir = os.path.join(root_dir, RAW_DIRNAME)
    if not os.path.isdir(raw_dir):
        try:
            os.makedirs(raw_dir, exist_ok=True)
        except Exception:
            pass
    _scan_raw(root_dir, d, verbose=True)
    save_pool(root_dir, d)
    return summary(root_dir=root_dir, cfg=cfg)


def _avail_sources(d, max_use):
    out = []
    for s in (d.get("sources") or {}).values():
        if s.get("invalid"):
            continue
        if int(s.get("used_count") or 0) >= int(max_use):
            continue
        if float(s.get("duration") or 0) < 2.0:
            continue
        out.append(s)
    out.sort(key=lambda s: (int(s.get("used_count") or 0), s.get("sha") or ""))
    return out


def _pick_sources(avail, n, rng, date_str=""):
    """随机挑 n 段：优先没用过的，其次是今天没用过的（用于 max_use_per_clip>1）。"""
    pool = list(avail)
    rng.shuffle(pool)
    pool.sort(key=lambda s: (int(s.get("used_count") or 0),
                             1 if (s.get("last_date") and s.get("last_date") == date_str) else 0))
    return pool[:n]


# ---------------------------------------------------------------- 文字贴片
def _choose_style(seed, d):
    """选贴片版式：6 配色 × 3 位置 = 18 种，避开最近用过的。"""
    pals = list(kc.PALETTES.keys())
    combos = [(p, v) for p in pals for v in range(3)]
    avoid = set((d.get("variants") or [])[-12:])
    start = int(hashlib.sha1(str(seed).encode("utf-8")).hexdigest()[:8], 16) % len(combos)
    for k in range(len(combos)):
        p, v = combos[(start + k) % len(combos)]
        key = f"vid:{p}:{v}"
        if key not in avoid:
            return {"palette": p, "layout": v, "key": key}
    p, v = combos[start]
    return {"palette": p, "layout": v, "key": f"vid:{p}:{v}"}


def _overlay_cover(topic, pal_key, layout, W, H, out_png):
    """封面贴片：胶囊标签 + 封面大标题 + 副标题（半透明深色圆角卡，任何画面都能看清）。"""
    pal = kc.PALETTES.get(pal_key) or kc.PALETTES["winter"]
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = int(W * 0.07)
    card_max_w = W - 2 * pad
    inner = 46
    text_max_w = card_max_w - 2 * inner

    tag = str(topic.get("tag") or "").strip()
    cover = [str(x).strip() for x in (topic.get("cover") or []) if str(x).strip()]
    if not cover:
        cover = [str(topic.get("title") or "生活小常识").strip()]
    cover = cover[:2]
    sub = str(topic.get("sub") or "").strip()

    f_title = kc._font("bold", 64)
    for sz in range(112, 56, -4):
        f = kc._font("bold", sz)
        if all(d.textlength(ln, font=f) <= text_max_w for ln in cover):
            f_title = f
            break
    line_h = int(f_title.size * 1.24)
    f_tag = kc._font("bold", 34)
    f_sub = kc._font("regular", 42)
    tag_w = int(d.textlength(tag, font=f_tag)) + 48 if tag else 0
    tag_h = 62 if tag else 0
    sub_lines = kc._wrap(d, sub, f_sub, text_max_w) if sub else []
    sub_lh = int(f_sub.size * 1.45)
    gap = 22
    total_h = (inner * 2 + tag_h + (gap if tag else 0)
               + len(cover) * line_h
               + ((gap + len(sub_lines) * sub_lh) if sub_lines else 0))
    y0 = int(H * (0.085, 0.27, 0.47)[layout % 3])
    d.rounded_rectangle([pad, y0, pad + card_max_w, y0 + total_h], radius=40,
                        fill=(10, 14, 20, 138),
                        outline=kc._rgba(pal["accent"], 215), width=3)

    cx = pad + inner
    cy = y0 + inner
    if tag:
        d.rounded_rectangle([cx, cy, cx + tag_w, cy + tag_h], radius=tag_h // 2,
                            fill=kc._rgba(pal["accent"], 235))
        d.text((cx + 24, cy + (tag_h - f_tag.size) // 2 - 4), tag, font=f_tag,
               fill=(28, 22, 16, 255))
        cy += tag_h + gap
    for ln in cover:
        d.text((cx, cy), ln, font=f_title, fill=(255, 255, 255, 246))
        cy += line_h
    if sub_lines:
        cy += gap
        for ln in sub_lines:
            d.text((cx, cy), ln, font=f_sub, fill=(232, 236, 242, 238))
            cy += sub_lh
    img.save(out_png, "PNG")


def _overlay_caption(page, idx, total, pal_key, layout, W, H, out_png):
    """内容页贴片：编号胶囊 + 小标题 + 第一句摘要。"""
    pal = kc.PALETTES.get(pal_key) or kc.PALETTES["winter"]
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = int(W * 0.07)
    card_max_w = W - 2 * pad
    inner = 42
    text_max_w = card_max_w - 2 * inner

    title = str(page.get("title") or "").strip()
    body = str(page.get("body") or "").strip()
    brief = re.split(r"[。！？!?]", body)[0].strip() if body else ""
    if len(brief) > 26:
        brief = brief[:25] + "…"
    num = f"{idx:02d} / {total:02d}"

    f_num = kc._font("bold", 32)
    f_title = kc._fit_font(d, title, "bold", 64, 44, text_max_w) if title else kc._font("bold", 48)
    f_brief = kc._font("regular", 40)
    brief_lines = kc._wrap(d, brief, f_brief, text_max_w) if brief else []
    num_w = int(d.textlength(num, font=f_num)) + 40
    num_h = 52
    title_lh = int(f_title.size * 1.28)
    brief_lh = int(f_brief.size * 1.45)
    gap = 18
    widest = max([num_w, int(d.textlength(title, font=f_title)) if title else 0]
                 + [int(d.textlength(x, font=f_brief)) for x in brief_lines])
    box_w = min(card_max_w, max(widest + 2 * inner, 620))
    total_h = (inner * 2 + num_h + (gap if title else 0)
               + (title_lh if title else 0)
               + ((gap + len(brief_lines) * brief_lh) if brief_lines else 0))
    y0 = int(H * (0.10, 0.30, 0.46)[layout % 3])
    d.rounded_rectangle([pad, y0, pad + box_w, y0 + total_h], radius=36,
                        fill=(10, 14, 20, 136),
                        outline=kc._rgba(pal["accent"], 205), width=3)
    cx = pad + inner
    cy = y0 + inner
    d.rounded_rectangle([cx, cy, cx + num_w, cy + num_h], radius=num_h // 2,
                        fill=kc._rgba(pal["accent"], 235))
    d.text((cx + 20, cy + (num_h - f_num.size) // 2 - 4), num, font=f_num,
           fill=(28, 22, 16, 255))
    cy += num_h + gap
    if title:
        d.text((cx, cy), title, font=f_title, fill=(255, 255, 255, 246))
        cy += title_lh
    if brief_lines:
        cy += gap
        for ln in brief_lines:
            d.text((cx, cy), ln, font=f_brief, fill=(232, 236, 242, 238))
            cy += brief_lh
    img.save(out_png, "PNG")


def _render_overlays(topic, plan, style, tmp_dir, W, H):
    """为一条成片生成全部贴片 PNG 与显示时间窗。"""
    os.makedirs(tmp_dir, exist_ok=True)
    pal_key = style["palette"]
    layout = int(style["layout"])
    pages = topic.get("pages") or []
    ovs = []
    t = 0.0
    for i, c in enumerate(plan):
        dur = float(c["dur"])
        if i == 0:
            png = os.path.join(tmp_dir, "ov_cover.png")
            _overlay_cover(topic, pal_key, layout, W, H, png)
            start, end = 0.15, max(1.2, dur - 0.25)
            texts = {"kind": "cover",
                     "title": " / ".join(str(x) for x in (topic.get("cover") or [topic.get("title") or ""])),
                     "sub": str(topic.get("sub") or "")}
        else:
            page = pages[min(i - 1, len(pages) - 1)] if pages else {"title": "", "body": ""}
            png = os.path.join(tmp_dir, f"ov_cap_{i}.png")
            _overlay_caption(page, i, len(plan), pal_key, layout, W, H, png)
            start = t + 0.25
            end = max(start + 1.0, t + dur - 0.30)
            body = str(page.get("body") or "")
            texts = {"kind": "caption", "title": str(page.get("title") or ""),
                     "brief": (re.split(r"[。！？!?]", body)[0].strip()[:26] if body else "")}
        if end <= start + 0.4:
            end = start + 0.8
        ovs.append({"png": png, "start": round(start, 2), "end": round(end, 2), "text": texts})
        t += dur
    return ovs


# ---------------------------------------------------------------- 剪辑
def _plan_clips(root_dir, chosen, rng, rc):
    plan = []
    min_sec = float(rc.get("min_sec") or 4.0)
    max_sec = float(rc.get("max_sec") or 7.0)
    for s in chosen:
        dur_total = float(s.get("duration") or 0)
        hi = min(max_sec, max(1.8, dur_total - 0.15))
        lo = min(min_sec, hi)
        seg = round(rng.uniform(lo, hi), 2)
        start = round(rng.uniform(0.0, max(0.0, dur_total - seg)), 2)
        rel = s.get("rel") or ""
        plan.append({
            "sha": s["sha"], "name": rel or s["sha"][:10],
            "path": os.path.join(root_dir, RAW_DIRNAME, *rel.split("/")),
            "start": start, "dur": seg,
            "mirror": rng.random() < 0.35,
            "crop_x": round(rng.uniform(0.32, 0.68), 3),
            "crop_y": round(rng.uniform(0.30, 0.70), 3),
            "bright": round(rng.uniform(-0.025, 0.035), 3),
            "contrast": round(rng.uniform(0.98, 1.06), 3),
            "sat": round(rng.uniform(0.94, 1.08), 3),
            "vol": round(rng.uniform(0.85, 1.0), 3),
            "has_audio": bool(s.get("has_audio")),
        })
    return plan


def _render_video(plan, out_path, overlays, W, H, fps, crf):
    """ffmpeg 一步成片：分段缩放裁切 → 调色/镜像 → 拼接 → 叠文字贴片 → 淡入淡出。"""
    ff = ffmpeg_bin()
    inputs, filters = [], []
    idx = 0
    for i, c in enumerate(plan):
        vi = idx
        inputs += ["-ss", f"{c['start']:.2f}", "-t", f"{c['dur']:.2f}", "-i", c["path"]]
        idx += 1
        vf = (f"[{vi}:v]fps={fps},"
              f"scale={W}:{H}:force_original_aspect_ratio=increase,"
              f"crop={W}:{H}:(iw-{W})*{c['crop_x']:.3f}:(ih-{H})*{c['crop_y']:.3f},"
              f"setsar=1," + ("hflip," if c["mirror"] else "")
              + f"eq=brightness={c['bright']:.3f}:contrast={c['contrast']:.3f}:saturation={c['sat']:.3f},"
              f"trim=duration={c['dur']:.2f},setpts=PTS-STARTPTS,format=yuv420p[v{i}]")
        filters.append(vf)
        if c["has_audio"]:
            filters.append(
                f"[{vi}:a]atrim=0:{c['dur']:.2f},asetpts=PTS-STARTPTS,"
                f"aresample=48000:async=1,aformat=channel_layouts=stereo,"
                f"apad,atrim=0:{c['dur']:.2f},volume={c['vol']:.3f}[a{i}]")
        else:
            inputs += ["-f", "lavfi", "-t", f"{c['dur']:.2f}",
                       "-i", "anullsrc=r=48000:cl=stereo"]
            ai = idx
            idx += 1
            filters.append(f"[{ai}:a]atrim=0:{c['dur']:.2f},asetpts=PTS-STARTPTS[a{i}]")
    concat_in = "".join(f"[v{i}][a{i}]" for i in range(len(plan)))
    filters.append(f"{concat_in}concat=n={len(plan)}:v=1:a=1[cv][ca]")

    cur = "cv"
    for j, ov in enumerate(overlays):
        inputs += ["-loop", "1", "-framerate", "15", "-t", f"{ov['end'] + 0.6:.2f}",
                   "-i", ov["png"]]
        oi = idx
        idx += 1
        filters.append(f"[{oi}:v]format=rgba[ovs{j}]")
        filters.append(
            f"[{cur}][ovs{j}]overlay=0:0:enable='between(t,{ov['start']:.2f},{ov['end']:.2f})'"
            f":eof_action=pass[vo{j}]")
        cur = f"vo{j}"

    total = sum(float(c["dur"]) for c in plan)
    filters.append(f"[{cur}]fade=t=in:st=0:d=0.35,"
                   f"fade=t=out:st={max(0.0, total - 0.6):.2f}:d=0.6,format=yuv420p[vout]")
    filters.append(f"[ca]afade=t=in:st=0:d=0.3,"
                   f"afade=t=out:st={max(0.0, total - 0.7):.2f}:d=0.7[aout]")

    cmd = ([ff, "-y", "-hide_banner", "-loglevel", "error"] + inputs + [
        "-filter_complex", ";".join(filters),
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(int(crf)),
        "-pix_fmt", "yuv420p", "-r", str(int(fps)),
        "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
        "-movflags", "+faststart", "-t", f"{total:.2f}", out_path,
    ])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    except Exception as e:
        raise RuntimeError(f"ffmpeg 执行失败：{type(e).__name__}: {str(e)[:160]}")
    if r.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) < 20000:
        raise RuntimeError(f"ffmpeg 失败：{(r.stderr or '').strip()[-400:]}")
    return total


def generate_video(root_dir, topic, seq, date_str, cfg=None, dry=False, max_retries=3,
                   base_dir=None):
    """按主题从实拍池剪一条成片（含文字贴片 + sha256 去重 + 主题登记）。

    dry=True：输出到 实拍/演练/，不消耗素材、不写台账。
    返回 {"video","files","out_dir","variant","hashes","plan","duration","sig"}。
    """
    rc = real_cfg(cfg)
    root_dir = root_dir or health_assets.root(cfg)
    d = load_pool(root_dir)
    _scan_raw(root_dir, d, verbose=True)
    ledger = health_assets.load_ledger(root_dir)
    if not dry and topic.get("id") in (ledger.get("topics") or {}):
        raise RuntimeError(f"主题已用过: {topic.get('id')}（知识卡/实拍共用主题池，全库不重复使用）")

    gen_root = base_dir or os.path.join(root_dir, DRY_DIRNAME if dry else GEN_DIRNAME)
    out_dir = os.path.join(gen_root, f"{date_str}_{topic['id']}_s{seq}")
    if os.path.exists(out_dir):
        out_dir += "_" + time.strftime("%H%M%S")
    W, H = int(rc["width"]), int(rc["height"])
    fps, crf = int(rc["fps"]), int(rc["crf"])
    max_use = max(1, int(rc["max_use_per_clip"]))
    k = max(1, int(rc["clips_per_video"]))
    min_k = max(1, int(rc["min_clips"]))
    last_err = None

    for attempt in range(max(1, int(max_retries))):
        avail = _avail_sources(d, max_use)
        if len(avail) < min_k:
            raise RuntimeError(
                f"实拍素材池可用素材不足：至少需要 {min_k} 段未超用素材，当前 {len(avail)} 段"
                f"（把自拍原片放进 养号素材/实拍/视频/ 后重试）")
        n = min(k, len(avail))
        rng = random.Random(f"{date_str}:{topic.get('id')}:{seq}:{attempt}:{time.time()}")
        chosen = _pick_sources(avail, n, rng, date_str)
        plan = _plan_clips(root_dir, chosen, rng, rc)
        style = _choose_style(f"{date_str}:{topic.get('id')}:{seq}:{attempt}", d)
        try:
            if os.path.isdir(out_dir):
                shutil.rmtree(out_dir, ignore_errors=True)
            os.makedirs(out_dir, exist_ok=True)
            ov_dir = os.path.join(out_dir, "_overlays")
            ovs = _render_overlays(topic, plan, style, ov_dir, W, H)
            out_path = os.path.join(out_dir, "video.mp4")
            total = _render_video(plan, out_path, ovs, W, H, fps, crf)
            shutil.rmtree(ov_dir, ignore_errors=True)
            sha = sha256_file(out_path)
            sig = json.dumps([[c["sha"], c["start"], c["dur"], c["mirror"]] for c in plan],
                             sort_keys=True)
            if sha in (d.get("outputs") or {}):
                last_err = f"成品与历史重复({sha[:12]}…)"
                print(f"    [实拍池] {last_err}，换方案重剪（第{attempt + 1}/{max_retries}次）")
                shutil.rmtree(out_dir, ignore_errors=True)
                continue
            if sig in (d.get("signatures") or []):
                last_err = "片段组合与近期成品重复"
                print(f"    [实拍池] {last_err}，换方案重剪（第{attempt + 1}/{max_retries}次）")
                shutil.rmtree(out_dir, ignore_errors=True)
                continue
            meta = {
                "topic": topic.get("id"), "title": topic.get("title"),
                "domain": topic.get("domain"), "seq": int(seq), "date": date_str,
                "duration": round(total, 2), "sha256": sha,
                "variant": style, "sources": [
                    {"sha": c["sha"], "name": c["name"], "start": c["start"],
                     "dur": c["dur"], "mirror": c["mirror"]} for c in plan],
                "overlays": [{"start": o["start"], "end": o["end"], "text": o["text"]}
                             for o in ovs],
                "ts": _now(),
            }
            with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
            res = {"video": out_path, "files": [out_path], "out_dir": out_dir,
                   "variant": style, "hashes": [sha], "plan": plan,
                   "duration": round(total, 2), "sig": sig}
            if dry:
                return res
            # ---- 写台账：素材用量 + 成品哈希 + 组合签名 + 主题登记（与知识卡共用） ----
            for c in plan:
                s = d["sources"].get(c["sha"])
                if s is not None:
                    s["used_count"] = int(s.get("used_count") or 0) + 1
                    s["last_used"] = _now()
                    s["last_seq"] = int(seq)
                    s["last_date"] = date_str
                    s.setdefault("outs", []).append(sha)
            d.setdefault("outputs", {})[sha] = {
                "file": os.path.relpath(out_path, root_dir).replace("\\", "/"),
                "topic": topic.get("id"), "seq": int(seq), "date": date_str,
                "ts": _now(), "duration": round(total, 2),
                "sources": [c["sha"] for c in plan], "variant": style["key"],
            }
            d["signatures"] = ([sig] + [x for x in (d.get("signatures") or []) if x != sig]
                               )[:int(rc["keep_signatures"])]
            d["variants"] = ([style["key"]] + [x for x in (d.get("variants") or [])
                                                if x != style["key"]]
                             )[:int(rc["keep_variants"])]
            save_pool(root_dir, d)

            led = health_assets.load_ledger(root_dir)
            rel_dir = os.path.relpath(out_dir, root_dir).replace("\\", "/")
            led.setdefault("topics", {})[topic["id"]] = {
                "topic_id": topic["id"], "domain": topic.get("domain", ""),
                "title": topic.get("title", ""), "seq": int(seq), "date": date_str,
                "variant": style["key"], "dir": rel_dir, "files": ["video.mp4"],
                "hashes": [sha], "status": "generated", "kind": "real_video",
                "ts": _now(),
            }
            led.setdefault("videos", {})[sha] = {"topic": topic["id"], "seq": int(seq),
                                                 "date": date_str}
            health_assets.save_ledger(root_dir, led)
            return res
        except Exception as e:  # noqa: BLE001
            last_err = str(e)[:300]
            print(f"    [实拍池] 生成失败（第{attempt + 1}/{max_retries}次）：{last_err}")
            if os.path.isdir(out_dir):
                shutil.rmtree(out_dir, ignore_errors=True)
    raise RuntimeError(f"实拍视频生成/去重失败: {last_err}")


def record_published(root_dir, topic_id, seq, title="", vid="", tags=None, video_sha=""):
    """发布成功后补记：主题状态/视频 vid（养号台账）+ 素材池发布记录。"""
    try:
        health_assets.record_published(root_dir, topic_id, seq, title, vid, tags)
    except Exception as e:
        print(f"    [实拍池] 养号台账回写失败: {str(e)[:100]}")
    d = load_pool(root_dir)
    rec = (d.get("outputs") or {}).get(video_sha)
    if rec is not None:
        rec["status"] = "published"
        rec["vid"] = vid
        rec["post_title"] = title
        rec["post_tags"] = list(tags or [])
        rec["published_ts"] = _now()
    d.setdefault("history", []).append({
        "topic": topic_id, "seq": int(seq), "title": title, "vid": vid,
        "tags": list(tags or []), "sha": video_sha, "ts": _now(),
    })
    d["history"] = d["history"][-500:]
    save_pool(root_dir, d)


def summary(root_dir=None, cfg=None):
    """素材池概况（给 WebUI / 日志看）。"""
    root_dir = root_dir or health_assets.root(cfg)
    rc = real_cfg(cfg)
    d = load_pool(root_dir) if os.path.isdir(root_dir) else {
        "sources": {}, "outputs": {}}
    max_use = max(1, int(rc["max_use_per_clip"]))
    src_all = list((d.get("sources") or {}).values())
    src = [s for s in src_all if not s.get("invalid")]
    idle = [s for s in src if int(s.get("used_count") or 0) == 0]
    avail = [s for s in src if int(s.get("used_count") or 0) < max_use]
    outs = d.get("outputs") or {}
    k = max(1, int(rc["clips_per_video"]))
    raw_dir = os.path.join(root_dir, RAW_DIRNAME)
    raw_files = 0
    try:
        for dp, dns, fns in os.walk(raw_dir):
            raw_files += sum(1 for f in fns
                             if not f.startswith(".") and f.lower().endswith(VIDEO_EXTS))
    except Exception:
        pass
    return {
        "root": root_dir, "raw_dir": raw_dir, "raw_files": raw_files,
        "sources_total": len(src),
        "sources_invalid": len(src_all) - len(src),
        "sources_unused": len(idle),
        "sources_available": len(avail),
        "max_use_per_clip": max_use,
        "clips_per_video": k,
        "videos_possible": len(avail) // k,
        "outputs": len(outs),
        "published": sum(1 for v in outs.values() if v.get("status") == "published"),
    }
