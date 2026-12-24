# -*- coding: utf-8 -*-
"""知识卡图文生成器（养号素材库）。

每个主题生成 4 张 1080x1920 的排版卡：封面 + 3 页干货。
纯程序排版（文字 + 几何图形），不依赖外部图片素材。

防同质化：6 套配色 × 封面 3 种构图 × 内容页 3 种版式（共 54 种组合），
由 choose_variant() 按 seed 选一个、并尽量避开最近用过的组合。
"""
from __future__ import annotations

import hashlib
import json
import os
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 1080, 1920
MARGIN = 88

FONT_CANDIDATES = {
    "bold": [
        "C:/Windows/Fonts/msyhbd.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    ],
    "regular": [
        "C:/Windows/Fonts/msyh.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    ],
    "serif": [
        "C:/Windows/Fonts/STZHONGS.TTF",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
        "C:/Windows/Fonts/msyhbd.ttc",
    ],
}

_font_cache: dict = {}


def _font(kind: str, size: int) -> ImageFont.FreeTypeFont:
    key = (kind, size)
    if key in _font_cache:
        return _font_cache[key]
    for p in FONT_CANDIDATES.get(kind, []):
        if os.path.exists(p):
            try:
                f = ImageFont.truetype(p, size)
                _font_cache[key] = f
                return f
            except Exception:
                continue
    raise RuntimeError(f"找不到可用字体: {kind}")


def _rgb(hex_color: str):
    h = hex_color.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _rgba(hex_color: str, alpha: int):
    r, g, b = _rgb(hex_color)
    return (r, g, b, max(0, min(255, int(alpha))))


PALETTES = {
    # 冬日夜晚：深蓝 + 暖金
    "winter": {
        "bg_top": "#0E1A2B", "bg_bottom": "#1B324F",
        "ink": "#F3EEE3", "sub": "#B9C6D6", "muted": "#8FA2B8",
        "accent": "#E6C384", "accent2": "#D9A441",
        "is_dark": True, "motif": "ring", "title_kind": "serif",
    },
    # 厨房暖调：米杏 + 陶土橙
    "kitchen": {
        "bg_top": "#FBF4E9", "bg_bottom": "#F4DCC2",
        "ink": "#35261C", "sub": "#6E5240", "muted": "#9A7D66",
        "accent": "#C2532B", "accent2": "#E07A3F",
        "is_dark": False, "motif": "dot", "title_kind": "bold",
    },
    # 家居整理：雾绿 + 米白
    "home": {
        "bg_top": "#F2F4EE", "bg_bottom": "#D9E3D5",
        "ink": "#1F2B22", "sub": "#4C5F50", "muted": "#7D8E80",
        "accent": "#44654C", "accent2": "#7A9B7E",
        "is_dark": False, "motif": "arch", "title_kind": "serif",
    },
    # 暮色：暖橘粉
    "dusk": {
        "bg_top": "#FDF1E8", "bg_bottom": "#F6C9B6",
        "ink": "#40241F", "sub": "#7A4E40", "muted": "#B08576",
        "accent": "#C75B43", "accent2": "#E79A7B",
        "is_dark": False, "motif": "arch", "title_kind": "serif",
    },
    # 海盐：浅蓝
    "ocean": {
        "bg_top": "#EAF2F7", "bg_bottom": "#C8DCE9",
        "ink": "#152B3A", "sub": "#3F5B6E", "muted": "#7B93A3",
        "accent": "#2F6B8F", "accent2": "#78A9C4",
        "is_dark": False, "motif": "ring", "title_kind": "bold",
    },
    # 墨色：黑金
    "ink": {
        "bg_top": "#1B1B1A", "bg_bottom": "#2E2C29",
        "ink": "#F1EAD9", "sub": "#BDB49F", "muted": "#8C8470",
        "accent": "#C9A227", "accent2": "#E3C766",
        "is_dark": True, "motif": "arch", "title_kind": "serif",
    },
}


def _all_combos():
    return [(p, cv, tv) for p in PALETTES for cv in range(3) for tv in range(3)]


def choose_variant(seed_text: str, avoid_keys=()) -> dict:
    """按 seed 选一个 配色/封面构图/内容版式 组合，尽量避开 avoid_keys。"""
    combos = _all_combos()
    start = int(hashlib.sha1(str(seed_text).encode("utf-8")).hexdigest()[:8], 16) % len(combos)
    avoid = set(avoid_keys or ())
    pick = None
    for i in range(len(combos)):
        p, cv, tv = combos[(start + i) % len(combos)]
        key = f"{p}:{cv}:{tv}"
        if key not in avoid:
            pick = (p, cv, tv, key)
            break
    if pick is None:
        p, cv, tv = combos[start]
        pick = (p, cv, tv, f"{p}:{cv}:{tv}")
    p, cv, tv, key = pick
    return {"palette": p, "cover": cv, "content": tv, "key": key}


def _gradient(top: str, bottom: str, flip: bool = False) -> Image.Image:
    if flip:
        top, bottom = bottom, top
    c1, c2 = _rgb(top), _rgb(bottom)
    row = Image.new("RGB", (1, H))
    px = row.load()
    for y in range(H):
        t = y / (H - 1)
        px[0, y] = tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))
    return row.resize((W, H), Image.BILINEAR)


def _add_glow(img: Image.Image, cx: int, cy: int, r: int, color: str, alpha: int = 60):
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=_rgba(color, alpha))
    layer = layer.filter(ImageFilter.GaussianBlur(r * 0.55))
    img.alpha_composite(layer)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_w: int):
    """按像素宽度折行；行首不放收尾标点。"""
    no_start = "，。、；：！？）》」』”’%.,;:!?)"
    lines, cur = [], ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        trial = cur + ch
        if draw.textlength(trial, font=font) <= max_w or not cur:
            cur = trial
        else:
            if ch in no_start:
                cur = trial
            else:
                lines.append(cur)
                cur = ch
    if cur:
        lines.append(cur)
    return lines


def _draw_lines(draw, x, y, lines, font, fill, line_h):
    for i, ln in enumerate(lines):
        draw.text((x, y + i * line_h), ln, font=font, fill=fill)
    return y + len(lines) * line_h


def _fit_font(draw, text, kind, max_size, min_size, max_w):
    for s in range(max_size, min_size - 1, -2):
        f = _font(kind, s)
        if draw.textlength(text, font=f) <= max_w:
            return f
    return _font(kind, min_size)


def _dots(draw, x, y, total, active, color, accent, nonactive_alpha=70):
    cx = x
    for i in range(total):
        if i == active:
            draw.rounded_rectangle([cx, y - 6, cx + 46, y + 6], radius=6, fill=_rgb(accent))
            cx += 46 + 14
        else:
            draw.ellipse([cx, y - 6, cx + 12, y + 6], fill=_rgba(color, nonactive_alpha))
            cx += 12 + 14


def _motif(img: Image.Image, theme: dict, cover: bool, cv: int = 0):
    """主题几何装饰（按封面版式调整位置和大小）。"""
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    acc, acc2 = theme["accent"], theme["accent2"]
    kind = theme["motif"]
    if cover:
        if cv == 0:
            cx, cy, r = 850, 470, 300
        elif cv == 1:
            cx, cy, r = 540, 480, 330
        else:
            cx, cy, r = 790, 1400, 250
        if kind == "ring":
            d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=_rgba(acc, 150), width=3)
            d.ellipse([cx - r - 70, cy - r - 70, cx + r + 70, cy + r + 70],
                      outline=_rgba(acc, 55), width=2)
            d.ellipse([cx - 14, cy - r - 82, cx + 14, cy - r - 54], fill=_rgba(acc, 200))
        elif kind == "dot":
            dot_a = 30 if cv == 1 else (70 if cv == 2 else 46)
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=_rgba(acc2, dot_a))
            d.ellipse([cx - r + 70, cy - r + 70, cx + r - 70, cy + r - 70],
                      outline=_rgba(acc, 90), width=3)
            d.ellipse([cx + r - 40, cy + r - 120, cx + r + 20, cy + r - 60], fill=_rgba(acc, 150))
        else:  # arch
            box = Image.new("RGBA", (520, 760), (0, 0, 0, 0))
            bd = ImageDraw.Draw(box)
            bd.rounded_rectangle([10, 10, 510, 750], radius=255,
                                 outline=_rgba(acc, 110), width=3)
            box = box.rotate(18 if cv != 2 else -22, expand=True, resample=Image.BICUBIC)
            px, py = (620, 170) if cv == 0 else ((430, 280) if cv == 1 else (680, 1180))
            layer.alpha_composite(box, (px, py))
            d.ellipse([820, 250, 890, 320], fill=_rgba(acc2, 120))
    else:
        cx, cy, r = 960, 1500, 250
        if kind == "ring":
            d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=_rgba(acc, 26), width=3)
            d.ellipse([cx - r - 80, cy - r - 80, cx + r + 80, cy + r + 80],
                      outline=_rgba(acc, 14), width=2)
        elif kind == "dot":
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=_rgba(acc2, 26))
        else:
            d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=_rgba(acc, 24), width=3)
    img.alpha_composite(layer)


def render_cover(theme: dict, topic: dict, cv: int = 0) -> Image.Image:
    img = _gradient(theme["bg_top"], theme["bg_bottom"], flip=(cv == 1)).convert("RGBA")
    glow_pos = [(820, 420), (540, 700), (220, 360)][cv % 3]
    _add_glow(img, glow_pos[0], glow_pos[1], 520, theme["accent"],
              34 if theme["is_dark"] else 40)
    _motif(img, theme, cover=True, cv=cv)

    ov = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)

    # ---- 顶部标签胶囊 ----
    tag_font = _font("bold", 30)
    tag_text = topic.get("tag") or topic.get("domain") or "生活小常识"
    tw = d.textlength(tag_text, font=tag_font)
    pill_w = tw + 64
    th = 66
    if cv == 1:
        tx, ty = int((W - pill_w) // 2), 124
    else:
        tx, ty = MARGIN, 124
    pill = _rgba(theme["accent"], 55) if theme["is_dark"] else _rgba(theme["accent"], 30)
    d.rounded_rectangle([tx, ty, tx + pill_w, ty + th], radius=th // 2, fill=pill)
    d.ellipse([tx + 14, ty + th // 2 - 5, tx + 24, ty + th // 2 + 5],
              fill=_rgba(theme["accent"], 230))
    tag_fill = _rgb(theme["accent"] if theme["is_dark"] else theme["ink"])
    d.text((tx + 36, ty + (th - 38) // 2), tag_text, font=tag_font, fill=tag_fill)

    # ---- 封面大标题（自动收缩适配宽度）----
    title_kind = theme["title_kind"]
    lines = topic.get("cover") or [topic.get("title") or "生活小知识"]
    max_w = W - MARGIN * 2 - 20
    size = min(_fit_font(d, ln, title_kind, 150, 96, max_w).size for ln in lines)
    if len(lines) >= 2:
        size = min(size, 132)
    tf = _font(title_kind, size)
    line_h = int(size * 1.22)
    y0 = [760, 690, 470][cv % 3]
    for i, ln in enumerate(lines):
        if cv == 1:
            wln = d.textlength(ln, font=tf)
            d.text(((W - wln) / 2, y0 + i * line_h), ln, font=tf, fill=_rgb(theme["ink"]))
        else:
            d.text((MARGIN, y0 + i * line_h), ln, font=tf, fill=_rgb(theme["ink"]))
    y2 = y0 + len(lines) * line_h + 40

    # ---- 短横线 + 副标题 ----
    sub_font = _font("regular", 46)
    sub_lines = _wrap(d, topic.get("sub") or "", sub_font, W - MARGIN * 2 - 60)
    if cv == 1:
        d.rounded_rectangle([(W - 96) // 2, y2, (W + 96) // 2, y2 + 6], radius=3,
                            fill=_rgb(theme["accent"]))
        yy = y2 + 54
        for i, ln in enumerate(sub_lines):
            wln = d.textlength(ln, font=sub_font)
            d.text(((W - wln) / 2, yy + i * 74), ln, font=sub_font, fill=_rgb(theme["sub"]))
    else:
        d.rounded_rectangle([MARGIN, y2, MARGIN + 96, y2 + 6], radius=3,
                            fill=_rgb(theme["accent"]))
        _draw_lines(d, MARGIN, y2 + 54, sub_lines, sub_font, _rgb(theme["sub"]), 74)

    # ---- 底部信息 ----
    d.line([MARGIN, 1668, W - MARGIN, 1668],
           fill=_rgba(theme["muted"], 50 if theme["is_dark"] else 60), width=2)
    foot_font = _font("regular", 30)
    d.text((MARGIN, 1712), topic.get("footer", "共 4 页 · 左滑翻页"),
           font=foot_font, fill=_rgb(theme["muted"]))
    _dots(d, W - MARGIN - 4 * 12 - 3 * 14 - 34, 1726, 4, 0,
          theme["muted"], theme["accent"], 70 if theme["is_dark"] else 60)

    img.alpha_composite(ov)
    return img.convert("RGB")


def render_page(theme: dict, topic: dict, page: dict, idx: int, total: int = 4,
                tv: int = 0) -> Image.Image:
    """idx: 1..total-1（第 2~4 张内容页），page 序号 no 为 "01".."""
    img = _gradient(theme["bg_top"], theme["bg_bottom"], flip=(tv == 1)).convert("RGBA")
    _add_glow(img, 880, 1420, 460, theme["accent"], 22 if theme["is_dark"] else 28)
    _motif(img, theme, cover=False)

    ov = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)

    # ---- 页眉 ----
    head_font = _font("bold", 30)
    head_text = topic.get("header") or topic.get("domain") or "生活小常识"
    d.text((MARGIN, 112), head_text, font=head_font,
           fill=_rgb(theme["accent"] if theme["is_dark"] else theme["sub"]))
    num_font = _font("regular", 30)
    pno = f"{idx + 1:02d} / {total:02d}"
    d.text((W - MARGIN - d.textlength(pno, font=num_font), 112), pno,
           font=num_font, fill=_rgb(theme["muted"]))
    d.line([MARGIN, 176, W - MARGIN, 176],
           fill=_rgba(theme["muted"], 55 if theme["is_dark"] else 70), width=2)

    ink = _rgb(theme["ink"])
    no = page.get("no") or f"{idx:02d}"

    # ---- 版式 A：超大序号居左 ----
    if tv == 0:
        big_font = _font(theme["title_kind"], 132)
        d.text((MARGIN - 6, 258), no, font=big_font,
               fill=_rgba(theme["accent"], 235 if theme["is_dark"] else 215))
        y_title = 470
    # ---- 版式 B：序号小胶囊 + 右下淡色大号和印 ----
    elif tv == 1:
        pill_font = _font("bold", 34)
        pw = d.textlength(no, font=pill_font) + 44
        d.rounded_rectangle([MARGIN, 246, MARGIN + pw, 246 + 56], radius=28,
                            fill=_rgba(theme["accent"], 48 if theme["is_dark"] else 34))
        d.text((MARGIN + 22, 246 + 9), no, font=pill_font,
               fill=_rgb(theme["accent"] if theme["is_dark"] else theme["ink"]))
        wm_font = _font(theme["title_kind"], 340)
        wm = d.textlength(no, font=wm_font)
        d.text((W - MARGIN - wm, 1228), no, font=wm_font,
               fill=_rgba(theme["accent"], 30 if theme["is_dark"] else 26))
        y_title = 356
    # ---- 版式 C：序号色块徽章 ----
    else:
        bx, by, bs = MARGIN, 238, 128
        d.rounded_rectangle([bx, by, bx + bs, by + bs], radius=30,
                            fill=_rgba(theme["accent"], 245))
        bf = _font(theme["title_kind"], 66)
        tw = d.textlength(no, font=bf)
        tcol = _rgb(theme["bg_top"]) if theme["is_dark"] else _rgb("#FFFFFF")
        d.text((bx + (bs - tw) / 2, by + (bs - 76) / 2 - 2), no, font=bf, fill=tcol)
        y_title = 432

    # ---- 小标题 ----
    title_font = _fit_font(d, page.get("title") or "", "bold", 76, 56,
                           W - MARGIN * 2)
    title_lines = _wrap(d, page.get("title") or "", title_font, W - MARGIN * 2)
    y = _draw_lines(d, MARGIN, y_title, title_lines, title_font, ink,
                    int(title_font.size * 1.4))

    # ---- 正文 ----
    body_font = _font("regular", 48)
    body_lines = _wrap(d, page.get("body") or "", body_font, W - MARGIN * 2 - 30)
    body_fill = _rgba("#EDE7DA", 235) if theme["is_dark"] else _rgba(theme["ink"], 235)
    _draw_lines(d, MARGIN, y + 46, body_lines, body_font, body_fill, 90)

    # ---- 底部 ----
    d.line([MARGIN, 1668, W - MARGIN, 1668],
           fill=_rgba(theme["muted"], 50 if theme["is_dark"] else 60), width=2)
    foot_font = _font("regular", 30)
    d.text((MARGIN, 1712), topic.get("footer_foot", "每日一点小知识"),
           font=foot_font, fill=_rgb(theme["muted"]))
    _dots(d, W - MARGIN - 26 - 3 * 12 - 3 * 14, 1726, total, idx,
          theme["muted"], theme["accent"], 70 if theme["is_dark"] else 60)

    img.alpha_composite(ov)
    return img.convert("RGB")


def render_topic(topic: dict, out_dir: str, variant: dict | None = None,
                 seed_text: str = "") -> dict:
    """按 variant（缺省按 seed 选）把一个主题渲染成 4 张 png + meta.json。

    返回 {"files": [...4 个绝对路径], "out_dir": ..., "variant": {...}, "key": ...}
    """
    if variant is None:
        variant = choose_variant(seed_text or topic.get("id", "x"))
    theme = PALETTES[variant["palette"]]
    cv, tv = int(variant["cover"]), int(variant["content"])
    os.makedirs(out_dir, exist_ok=True)
    files = []
    cover = render_cover(theme, topic, cv)
    p1 = os.path.join(out_dir, "01_cover.png")
    cover.save(p1, "PNG")
    files.append(p1)
    pages = topic.get("pages") or []
    total = len(pages) + 1
    for i, pg in enumerate(pages, start=1):
        pg = dict(pg)
        pg.setdefault("no", f"{i:02d}")
        im = render_page(theme, topic, pg, i, total, tv)
        p = os.path.join(out_dir, f"{i + 1:02d}_p{i}.png")
        im.save(p, "PNG")
        files.append(p)
    meta = {
        "topic_id": topic.get("id"), "domain": topic.get("domain"),
        "title": topic.get("title"), "tag": topic.get("tag"),
        "variant_key": variant["key"], "variant": variant,
        "files": [os.path.basename(f) for f in files],
    }
    with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    return {"files": files, "out_dir": out_dir, "variant": variant,
            "key": variant["key"], "meta": meta}


def main():
    """本地预览：用主题池前 3 个主题各出一组（自动选不同版式）。"""
    import knowledge_topics
    here = os.path.dirname(os.path.abspath(__file__))
    out_root = os.path.abspath(os.path.join(here, "..", "..", "output", "养号样卡v2"))
    seen = []
    for t in knowledge_topics.TOPICS[:3]:
        v = choose_variant(f"preview:{t['id']}", avoid_keys=seen)
        seen.append(v["key"])
        r = render_topic(t, os.path.join(out_root, t["id"]), variant=v)
        print(t["id"], r["key"], len(r["files"]))


if __name__ == "__main__":
    main()
