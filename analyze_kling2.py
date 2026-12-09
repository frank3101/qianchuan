# -*- coding: utf-8 -*-
"""精细分析可灵背景绿幕：连通域列表 + 原尺寸关键帧"""
import os
import numpy as np
import cv2

SRC = r"C:\Users\H5 Flow\Downloads\kling_20261205_作品_画面主体__一只原创_2637_0.mp4"
OUT = r"E:\workbuddy\2026-11-18-11-42-24\output\kling_detect"
os.makedirs(OUT, exist_ok=True)


def imwrite(p, im):
    cv2.imencode('.jpg', im, [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tofile(p)


cap = cv2.VideoCapture(SRC)
for t in [0.5, 2.0, 3.5, 5.0]:
    cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
    ok, fr = cap.read()
    if not ok:
        continue
    imwrite(os.path.join(OUT, f"frame_{t:.1f}s.jpg"), fr)
    hsv = cv2.cvtColor(fr, cv2.COLOR_BGR2HSV)
    m = cv2.inRange(hsv, (30, 40, 40), (95, 255, 255))
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    # 可视化掩膜
    vis = fr.copy()
    vis[m > 0] = (0, 255, 255)
    imwrite(os.path.join(OUT, f"mask_{t:.1f}s.jpg"), vis)
    n, lab, stats, _ = cv2.connectedComponentsWithStats(m, 8)
    comps = []
    for i in range(1, n):
        area = int(stats[i, cv2.CC_STAT_AREA])
        if area > 2000:
            x, y, w, h = stats[i, :4]
            comps.append((area, [int(x), int(y), int(x+w), int(y+h)]))
    comps.sort(reverse=True)
    print(f"t={t}s top components (area, bbox):")
    for area, bb in comps[:6]:
        print(f"    {area:7d}  {bb}")
cap.release()
