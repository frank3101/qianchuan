# -*- coding: utf-8 -*-
"""采样绿幕/围裙/黄瓜/蔬菜的HSV值，找区分阈值"""
import cv2, numpy as np
SRC = r"C:\Users\H5 Flow\Downloads\kling_20261205_作品_画面主体__一只原创_2637_0.mp4"
cap = cv2.VideoCapture(SRC)
cap.set(cv2.CAP_PROP_POS_MSEC, 500)
ok, fr = cap.read()
cap.release()
hsv = cv2.cvtColor(fr, cv2.COLOR_BGR2HSV)
# (name, x, y) — 基于720x1280帧
pts = [
    ("绿幕中心", 350, 600),
    ("绿幕左上", 200, 500),
    ("绿幕右上", 600, 480),
    ("老鼠围裙", 150, 1000),
    ("黄瓜1", 380, 330),
    ("黄瓜2", 480, 300),
    ("白菜", 400, 1120),
    ("红色番茄", 80, 330),
]
for name, x, y in pts:
    b, g, r = fr[y, x]
    h, s, v = hsv[y, x]
    print(f"{name:8s} BGR=({b:3d},{g:3d},{r:3d}) HSV=({h:3d},{s:3d},{v:3d})")

# 绿幕区域整体HSV分布（ROI 200:600 x 480:750）
roi = hsv[480:750, 200:600]
mask_green = (roi[:,:,0] >= 30) & (roi[:,:,0] <= 95)
if mask_green.sum():
    print("\n绿幕ROI内绿色像素 HSV 分位:")
    for ch, nm in [(0,'H'),(1,'S'),(2,'V')]:
        vals = roi[:,:,ch][mask_green]
        print(f"  {nm}: min={vals.min()} p10={np.percentile(vals,10):.0f} "
              f"p50={np.percentile(vals,50):.0f} p90={np.percentile(vals,90):.0f} max={vals.max()}")
