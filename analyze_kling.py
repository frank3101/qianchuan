# -*- coding: utf-8 -*-
"""分析可灵模板视频：规格 + 绿幕检测 + 导出样帧拼图"""
import os
import numpy as np
import cv2

SRC = r"C:\Users\H5 Flow\Downloads\kling_20261205_作品_画面主体__一只原创_2637_0.mp4"
OUT = r"E:\workbuddy\2026-11-18-11-42-24\output\kling_detect"
os.makedirs(OUT, exist_ok=True)


def imwrite(p, im):
    cv2.imencode('.jpg', im, [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tofile(p)


def green_bbox(frame):
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    m = cv2.inRange(hsv, (30, 40, 40), (95, 255, 255))
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    n, lab, stats, _ = cv2.connectedComponentsWithStats(m, 8)
    if n <= 1:
        return None, 0
    i = 1 + np.argmax(stats[1:, cv2.CC_STAT_AREA])
    area = int(stats[i, cv2.CC_STAT_AREA])
    x, y, w, h = stats[i, :4]
    return ([int(x), int(y), int(x + w), int(y + h)], area) if area > 800 else (None, area)


cap = cv2.VideoCapture(SRC)
fps = cap.get(cv2.CAP_PROP_FPS) or 30
nfr = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
dur = nfr / fps
print(f"SPEC: {w}x{h} fps={fps:.2f} frames={nfr} dur={dur:.2f}s")

times = np.linspace(0, max(0, dur - 0.05), 12)
thumbs = []
gx0 = gy0 = 10**9
gx1 = gy1 = -1
for t in times:
    cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
    ok, fr = cap.read()
    if not ok:
        continue
    bb, area = green_bbox(fr)
    if bb:
        gx0 = min(gx0, bb[0]); gy0 = min(gy0, bb[1])
        gx1 = max(gx1, bb[2]); gy1 = max(gy1, bb[3])
    sc = 240.0 / w
    sm = cv2.resize(fr, (240, int(h * sc)))
    cv2.putText(sm, f"{t:.1f}s g={area}", (6, 22), cv2.FONT_HERSHEY_SIMPLEX,
                0.55, (0, 0, 255), 2, cv2.LINE_AA)
    thumbs.append(sm)
cap.release()

union = [gx0, gy0, gx1, gy1] if gx1 > 0 else None
print("GREEN UNION ROI:", union)

if thumbs:
    mont = np.hstack(thumbs)
    imwrite(os.path.join(OUT, "kling_montage.jpg"), mont)
    print("montage saved", mont.shape)
