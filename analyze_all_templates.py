# -*- coding: utf-8 -*-
"""分析全部13个模板：帧率/绿幕ROI(宽松+严格)/时长，导出样帧拼图。
自动判断用宽松阈值还是严格阈值：若宽松掩膜里混入大量非绿幕绿色(面积远大于严格或形状不符)，
则推荐严格阈值。
"""
import os
import numpy as np
import cv2

SRC = r"E:\桌面\模板视频\去水印\模板"
OUT = r"E:\workbuddy\2026-11-18-11-42-24\output\tpl_all_detect"
os.makedirs(OUT, exist_ok=True)


def imwrite(p, im):
    cv2.imencode('.jpg', im, [cv2.IMWRITE_JPEG_QUALITY, 86])[1].tofile(p)


def big_bbox(mask, min_area=2000):
    m = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    n, lab, stats, _ = cv2.connectedComponentsWithStats(m, 8)
    if n <= 1:
        return None, 0
    i = 1 + np.argmax(stats[1:, cv2.CC_STAT_AREA])
    area = int(stats[i, cv2.CC_STAT_AREA])
    if area < min_area:
        return None, area
    x, y, w, h = stats[i, :4]
    return [int(x), int(y), int(x + w), int(y + h)], area


report = {}
for name in [f'B{i:02d}' for i in range(1, 14)]:
    path = os.path.join(SRC, name + '.mp4')
    if not os.path.isfile(path):
        print(name, 'MISSING'); continue
    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    dur = n / fps
    times = np.linspace(0, max(0, dur - 0.05), 10)
    boxes_loose, boxes_strict = [], []
    union_loose = [10**9, 10**9, -1, -1]
    union_strict = [10**9, 10**9, -1, -1]
    thumbs = []
    for t in times:
        cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
        ok, fr = cap.read()
        if not ok:
            continue
        hsv = cv2.cvtColor(fr, cv2.COLOR_BGR2HSV)
        loose = cv2.inRange(hsv, (34, 45, 30), (95, 255, 255))
        strict = cv2.inRange(hsv, (46, 150, 90), (63, 255, 255))
        bl, al = big_bbox(loose)
        bs, ast = big_bbox(strict)
        if bl:
            boxes_loose.append((t, bl, al))
            union_loose = [min(union_loose[0], bl[0]), min(union_loose[1], bl[1]),
                           max(union_loose[2], bl[2]), max(union_loose[3], bl[3])]
        if bs:
            boxes_strict.append((t, bs, ast))
            union_strict = [min(union_strict[0], bs[0]), min(union_strict[1], bs[1]),
                            max(union_strict[2], bs[2]), max(union_strict[3], bs[3])]
        # 拼图：画严格框
        sc = 220.0 / w
        sm = cv2.resize(fr, (220, int(h * sc)))
        if bs:
            cv2.rectangle(sm, (int(bs[0]*sc), int(bs[1]*sc)),
                          (int(bs[2]*sc), int(bs[3]*sc)), (0, 255, 0), 2)
        cv2.putText(sm, f'{name} {t:.1f}s', (4, 18), cv2.FONT_HERSHEY_SIMPLEX,
                    0.5, (0, 0, 255), 2, cv2.LINE_AA)
        thumbs.append(sm)
    cap.release()
    if union_loose[2] < 0: union_loose = None
    if union_strict[2] < 0: union_strict = None
    # 判断：宽松面积显著大于严格 → 宽松混入了别的绿色 → 用严格
    use_strict = False
    if boxes_loose and boxes_strict:
        avg_l = np.mean([a for _, _, a in boxes_loose])
        avg_s = np.mean([a for _, _, a in boxes_strict])
        if avg_l > avg_s * 1.25:
            use_strict = True
    report[name] = {
        'w': w, 'h': h, 'fps': round(fps, 2), 'frames': n, 'dur': round(dur, 2),
        'roi_loose': union_loose, 'roi_strict': union_strict,
        'use_strict': use_strict,
        'avg_area_loose': int(np.mean([a for _, _, a in boxes_loose])) if boxes_loose else 0,
        'avg_area_strict': int(np.mean([a for _, _, a in boxes_strict])) if boxes_strict else 0,
    }
    if thumbs:
        imwrite(os.path.join(OUT, name + '_mont.jpg'), np.hstack(thumbs))
    print(f"{name}: {w}x{h} {fps:.0f}fps {n}帧 {dur:.2f}s "
          f"宽松ROI={union_loose} 严格ROI={union_strict} "
          f"宽松面积={report[name]['avg_area_loose']} 严格面积={report[name]['avg_area_strict']} "
          f"-> {'严格' if use_strict else '宽松'}")

import json
json.dump(report, open(os.path.join(OUT, 'report.json'), 'w', encoding='utf-8'),
          ensure_ascii=False, indent=2)
print('DONE')
