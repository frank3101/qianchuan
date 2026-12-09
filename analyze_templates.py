# -*- coding: utf-8 -*-
"""分析模板视频：分辨率/fps/时长 + 绿幕ROI自动检测 + 导出样帧拼图"""
import os, sys, json
import numpy as np
import cv2

SRC = r"E:\桌面\模板视频\去水印\模板"
OUT = r"E:\workbuddy\2026-11-18-11-42-24\output\tpl_detect"
os.makedirs(OUT, exist_ok=True)


def imwrite(p, im):
    cv2.imencode('.jpg', im, [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tofile(p)


def green_mask(frame):
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    # OpenCV H: 0-179, 绿色约 35-90
    m = cv2.inRange(hsv, (35, 45, 45), (90, 255, 255))
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    return m


def bbox_of(mask, min_area=1500):
    n, labels, stats, cent = cv2.connectedComponentsWithStats(mask, 8)
    if n <= 1:
        return None, 0
    idx = 1 + np.argmax(stats[1:, cv2.CC_STAT_AREA])
    area = int(stats[idx, cv2.CC_STAT_AREA])
    if area < min_area:
        return None, area
    x, y, w, h = stats[idx, :4]
    return [int(x), int(y), int(x + w), int(y + h)], area


results = {}
for fn in sorted(os.listdir(SRC)):
    if not fn.lower().endswith('.mp4'):
        continue
    path = os.path.join(SRC, fn)
    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    nfr = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    dur = nfr / fps if fps else 0
    # 采样时间点
    times = [0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, max(0, dur - 0.5)]
    frames, boxes = [], []
    gx0 = gy0 = 10 ** 9
    gx1 = gy1 = -1
    for t in times:
        cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
        ok, fr = cap.read()
        if not ok:
            continue
        frames.append((t, fr.copy()))
        m = green_mask(fr)
        bb, area = bbox_of(m)
        boxes.append((t, bb, area))
        if bb:
            gx0 = min(gx0, bb[0]); gy0 = min(gy0, bb[1])
            gx1 = max(gx1, bb[2]); gy1 = max(gy1, bb[3])
    cap.release()

    union = [gx0, gy0, gx1, gy1] if gx1 > 0 else None
    results[fn] = dict(w=w, h=h, fps=round(fps, 3), frames=nfr,
                       dur=round(dur, 2), union_roi=union, boxes=boxes)

    # 导出拼图（缩放到宽320）
    thumbs = []
    for t, fr in frames:
        sc = 320.0 / fr.shape[1]
        small = cv2.resize(fr, (320, int(fr.shape[0] * sc)))
        cv2.putText(small, f"t={t:.1f}s", (8, 24), cv2.FONT_HERSHEY_SIMPLEX,
                    0.7, (0, 0, 255), 2, cv2.LINE_AA)
        # 画并集ROI框
        if union:
            x0, y0, x1, y1 = [int(v * sc) for v in union]
            cv2.rectangle(small, (x0, y0), (x1, y1), (0, 255, 0), 2)
        thumbs.append(small)
    if thumbs:
        montage = np.hstack(thumbs)
        imwrite(os.path.join(OUT, fn.replace('.mp4', '_montage.jpg')), montage)

    print(f"{fn}: {w}x{h} fps={fps:.2f} frames={nfr} dur={dur:.2f}s ROI={union}")
    for t, bb, area in boxes:
        print(f"    t={t:4.1f}s  box={bb}  area={area}")

json.dump(results, open(os.path.join(OUT, 'report.json'), 'w', encoding='utf-8'),
          ensure_ascii=False, indent=2)
print("DONE")
