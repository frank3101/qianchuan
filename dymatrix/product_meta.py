# -*- coding: utf-8 -*-
"""商品元数据：商品编号 -> (商品标题, 购物车链接)

来源优先级：
  1. config.product_overrides  手工注入（应急/演示）
  2. 选品表文件（xlsx/csv：标题列 + 链接列，链接里 id= 即商品编号）
"""
import json
import os
import re

BASE = os.path.dirname(os.path.abspath(__file__))
ID_RE = re.compile(r"[?&]id=(\d{15,25})")


def _load_overrides(cfg):
    return cfg.get("product_overrides") or {}


def _read_sheet(path):
    """返回 [(标题, 链接)]，支持 xlsx / csv"""
    ext = os.path.splitext(path)[1].lower()
    rows = []
    if ext in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook
        wb = load_workbook(path, data_only=True, read_only=True)
        for ws in wb.worksheets:
            for r in ws.iter_rows(values_only=True):
                if r and any(r):
                    rows.append(list(r))
    elif ext == ".csv":
        import csv
        for enc in ("utf-8-sig", "gbk", "utf-8"):
            try:
                with open(path, encoding=enc, newline="") as f:
                    rows = [list(r) for r in csv.reader(f)]
                break
            except UnicodeDecodeError:
                continue
    return rows


def _pick_columns(rows):
    """自动识别 标题列 / 链接列（只认这两列，其它列一概不读）"""
    head = rows[0] if rows else []
    tcol = lcol = None
    for i, c in enumerate(head):
        s = str(c or "").strip()
        if not s:
            continue
        low = s.lower()
        if tcol is None and ("标题" in s or "商品名" in s):
            tcol = i
            continue
        if lcol is None and ("链接" in s or "url" in low):
            lcol = i
    has_head = any(x is not None for x in (tcol, lcol))
    body = rows[1:] if has_head else rows
    if tcol is None:
        tcol = 0
    if lcol is None:
        lcol = next((i for i, c in enumerate(head)
                     if c and str(c).startswith("http")), 1)
    return tcol, lcol, body


def load_all(cfg):
    """返回 {商品ID: {"title":…, "cart":…}}"""
    out = {}
    for pid, v in _load_overrides(cfg).items():
        out[str(pid)] = {"title": v.get("title", ""), "cart": v.get("cart", "")}
    path = cfg.get("selection_sheet")
    if path and os.path.exists(path):
        try:
            rows = _read_sheet(path)
            tcol, lcol, body = _pick_columns(rows)
            for r in body:
                if len(r) <= max(tcol, lcol):
                    continue
                link = str(r[lcol] or "")
                m = ID_RE.search(link)
                if not m:
                    continue
                pid = m.group(1)
                title = str(r[tcol] or "").strip()
                if pid not in out:
                    out[pid] = {"title": title, "cart": link}
        except Exception as e:
            print(f"[warn] 选品表读取失败: {e}")
    return out


def get(cfg, pid):
    pid = str(pid)
    m = load_all(cfg).get(pid) or {"title": "", "cart": ""}
    if not m["cart"]:
        # 购物车链接可由商品编号直接拼出（账号1 实测可用，弹窗能正常拉到商品）
        m["cart"] = ("https://haohuo.jinritemai.com/ecommerce/trade/detail/"
                     f"index.html?id={pid}")
    return m
