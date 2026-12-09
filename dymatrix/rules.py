# -*- coding: utf-8 -*-
"""业务规则：粉丝数 -> 发布条数"""
import re


def fans_to_int(text):
    """'1.05万' -> 10500；'873' -> 873"""
    t = (text or "").strip().replace(",", "")
    m = re.match(r"^([\d.]+)\s*万$", t)
    if m:
        return int(round(float(m.group(1)) * 10000))
    m = re.match(r"^([\d.]+)\s*亿$", t)
    if m:
        return int(round(float(m.group(1)) * 100000000))
    m = re.search(r"\d+", t)
    return int(m.group()) if m else None


def publish_count(fans, rule):
    """按 config.publish_rule 从高到低匹配"""
    for r in sorted(rule, key=lambda x: -x["min_fans"]):
        if fans >= r["min_fans"]:
            return r["publish_count"]
    return 1


def in_precision_zone(fans, zones):
    """粉丝数落在阈值附近时需要精确复核"""
    return any(lo <= fans <= hi for lo, hi in zones)
