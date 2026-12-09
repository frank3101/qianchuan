# -*- coding: utf-8 -*-
"""选品车 -> 选品表 同步 (手动选品入库)
==========================================
用户在浏览器里手动加到「百应选品车」的商品, 用本步骤按商品ID去重后
批量写入选品表(与程序自动选品同一张表), 便于后续其他操作(改价/筛选/对账等)。

用法:
  python cart_to_excel.py
  xuanpin.exe --step cart_to_excel.py        (GUI 里也有同名按钮)

行为:
  - 枚举选品车全部商品(自动翻页, 只读)
  - 已在选品表里的商品(按商品ID判重)跳过, 并【自动从选品车移除】
    (无论它当初是手动加的还是程序加的, 只要表里已有就清出选品车)
  - 加 --pool-filter (2026-11-25): 表里已有 且 商品池里素材已下载(素材目录
    有该商品的 视频*.mp4)才移出选品车; 在表但素材未下载的保留在车里待下载
  - 写入列与自动选品一致: 标题/商品链接/时间/流量助推类型/佣金率/一级~三级类目
    佣金率、类目尽力从车卡片数据提取, 拿不到留空
  - 「流量助推类型」列写 "手动选品", 和自动选品的 "自动投千川" 区分来源
  - 新商品只写表, 不动选品车(下载模式处理完后才会移出选品车)
  - 加 --keep 参数可保留重复商品不移出(默认移出)
"""
import sys
import os
import glob
import json
import datetime

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

import wcommon
import cart
import process_cards as pc


def _log(msg):
    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# 素材目录(商品池): 与 batch_download.py 同款环境变量约定
_OUT_ROOT = os.environ.get("XP_OUT_ROOT") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "素材")


def _in_pool(pid):
    """商品是否已在商品池(素材目录里有该商品且已下到视频)"""
    return bool(glob.glob(os.path.join(_OUT_ROOT, str(pid), "视频*.mp4")))


def _dfs_first(obj, pred, depth=0):
    """深度优先找第一个满足 pred(key, value) 的 value; 找不到返回 None"""
    if depth > 8 or obj is None:
        return None
    if isinstance(obj, dict):
        for k, v in obj.items():
            try:
                if pred(k, v):
                    return v
            except Exception:
                pass
        for v in obj.values():
            r = _dfs_first(v, pred, depth + 1)
            if r is not None:
                return r
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            r = _dfs_first(v, pred, depth + 1)
            if r is not None:
                return r
    return None


def extract_row(card):
    """从一张车卡片尽量提取
    (pid, title, url, cos_pct, boost, month_sale, cat1, cat2, cat3)
    实测卡片结构: product_card.business_operation_info 里有 cos_ratio(3000=30%)、
    monthly_sale; tag_info.text_product_tag 里有 "自动投千川" 等推广标签;
    类目字段车卡片里没有, 留空。"""
    card_data = card.get("product_card") or card
    pid = str(card_data.get("product_id") or "")
    if not pid:
        return None

    # 标题: base_product_info.title 优先
    title = ""
    bpi = card_data.get("base_product_info") or {}
    if isinstance(bpi, dict) and bpi.get("title"):
        title = str(bpi["title"]).strip()
    if not title:
        t = _dfs_first(card_data, lambda k, v: k == "title" and isinstance(v, str) and v.strip())
        title = str(t).strip() if t else ""

    # 商品链接: 卡片里带 detail_url 就用原链接, 否则按选品表同款格式拼
    url = _dfs_first(card_data, lambda k, v: "detail_url" in k.lower()
                     and isinstance(v, str) and v.startswith("http"))
    if not url:
        url = (f"https://haohuo.jinritemai.com/ecommerce/trade/detail/index.html"
               f"?id={pid}&origin_type=2631")

    # 佣金率: business_operation_info.cos_ratio (3000 = 30%), 与选品广场同单位
    boi = card_data.get("business_operation_info") or {}
    cos = boi.get("cos_ratio")
    if not isinstance(cos, (int, float)):
        cos = _dfs_first(card_data, lambda k, v: ("cos_ratio" in k or "commission" in k.lower())
                         and isinstance(v, (int, float)))
    cos_pct = int(round(float(cos) / 100)) if cos is not None else None

    # 月销: business_operation_info.monthly_sale (只用于日志, 表里没这列)
    msale = boi.get("monthly_sale")
    msale = int(msale) if isinstance(msale, (int, float)) else None

    # 流量助推: tag_info.text_product_tag 里的推广标签文本 (如 "自动投千川")
    boost = "手动选品"
    tags = ((card_data.get("tag_info") or {}).get("text_product_tag")) or []
    texts = []
    for t in tags:
        try:
            s = str(((t.get("text") or {}).get("text")) or "").strip()
            if s:
                texts.append(s)
        except Exception:
            pass
    if texts:
        boost = "/".join(texts)

    return {
        "pid": pid,
        "title": title,
        "url": url,
        "cos": cos_pct,
        "boost": boost,
        "month_sale": msale,
        "cat1": "", "cat2": "", "cat3": "",
    }


def _fetch_all_cards(page):
    """翻页枚举选品车全部卡片; 服务端每页最多 20 条, 按累计数判断是否翻完。
    冷启动直接查询可能报「当前环境存在风险」, 先预热再带重试。"""
    # 预热: 等页面/登录态就绪
    page.wait_for_timeout(4000)
    raw_cards, page_no = [], 1
    while page_no <= 40:
        d = None
        for attempt in range(3):
            try:
                d = json.loads(page.evaluate(cart.JS_LIST_CARD, page_no))
            except Exception as e:
                _log(f"读取选品车第 {page_no} 页失败({attempt + 1}/3): {e}")
                d = None
            if d and d.get("code") == 0:
                break
            if d and d.get("code") != 0:
                _log(f"第 {page_no} 页返回异常({attempt + 1}/3): {d.get('msg')} (等 6 秒重试)")
            page.wait_for_timeout(6000)
        if not d or d.get("code") != 0:
            _log("重试仍失败, 停止读取 (可稍后再点一次按钮)")
            break
        cards = list(cart._iter_cards(d.get("data") or {}))
        if not cards:
            break
        raw_cards.extend(cards)
        total = (d.get("data") or {}).get("total")
        try:
            if total and len(raw_cards) >= int(total):
                break
        except (TypeError, ValueError):
            pass
        page_no += 1
    # 按商品ID去重保序
    seen, out = set(), []
    for c in raw_cards:
        pid = str((c.get("product_card") or {}).get("product_id") or "")
        if not pid or pid in seen:
            continue
        seen.add(pid)
        out.append(c)
    return out


def _card_ident(card):
    """取车卡片的 (entity_id, entity_type), 供移出选品车用"""
    pc_ = card.get("product_card") or {}
    ent = str(pc_.get("promotion_id") or pc_.get("product_id") or "")
    if not ent:
        return None
    return {"entity_id": ent, "entity_type": card.get("entity_type", 1)}


def _del_from_cart(page, idents):
    """批量把商品移出选品车, 返回 (成功数, 失败明细列表)"""
    ok = fail = 0
    errs = []
    # 分批, 每批 20 个, 降低单次请求被拒的概率
    for i in range(0, len(idents), 20):
        batch = idents[i:i + 20]
        d = None
        for attempt in range(3):
            try:
                d = json.loads(page.evaluate(cart.JS_DEL_CARD, batch))
            except Exception as e:
                _log(f"移出选品车请求异常({attempt + 1}/3): {e}")
                d = None
            if d and d.get("code") == 0:
                break
            if d is not None:
                _log(f"移出返回异常({attempt + 1}/3): {d.get('msg')} (等 6 秒重试)")
            page.wait_for_timeout(6000)
        if d and d.get("code") == 0:
            ok += len(batch)
        else:
            fail += len(batch)
            errs.append(f"第{i + 1}~{i + len(batch)}个: {(d or {}).get('msg') or '请求失败'}")
        page.wait_for_timeout(1200)
    return ok, errs


def main(argv=None):
    keep_dups = False
    pool_filter = False
    if argv is None:
        argv = sys.argv[1:]
    if "--keep" in argv:
        keep_dups = True
    if "--pool-filter" in argv:
        pool_filter = True

    wcommon.ensure_chrome()
    from playwright.sync_api import sync_playwright

    new_added = skip_dup = 0
    dups = []          # [(title, ident)]  表里已有的 -> 待移出选品车

    with sync_playwright() as p:
        b = p.chromium.connect_over_cdp("http://127.0.0.1:9222")
        ctx = b.contexts[0]
        page = cart.ensure_page(ctx)
        raw_cards = _fetch_all_cards(page)

        if not raw_cards:
            _log("选品车是空的或读取失败, 没有可写入的商品。")
            return 0

        _log(f"选品车共 {len(raw_cards)} 个商品")

        pc.ensure_excel()
        seen_pids, seen_urls, _ = pc.load_selected()
        for c in raw_cards:
            row = extract_row(c)
            if not row:
                continue
            pid, title = row["pid"], row["title"]
            if pid in seen_pids or row["url"] in seen_urls:
                skip_dup += 1
                ident = _card_ident(c)
                if pool_filter:
                    # 2026-11-25 用户规则: 只清「选品表+商品池里都有」的;
                    # 在表但素材未下载的保留在选品车, 交给下载阶段处理
                    if _in_pool(pid):
                        if ident:
                            dups.append((title, ident))
                        _log(f"  = 已在选品表且素材已下载, 移出选品车: {pid} {title[:30]}")
                    else:
                        _log(f"  ≈ 已在选品表但素材未下载, 保留在选品车: {pid} {title[:30]}")
                else:
                    if ident:
                        dups.append((title, ident))
                    _log(f"  = 已在选品表, 跳过: {pid} {title[:30]}")
                continue
            ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            pc.append_row(title or f"(无标题 {pid})", row["url"], row["boost"],
                          round(row["cos"] / 100, 4) if row["cos"] is not None else None,
                          row["cat1"], row["cat2"], row["cat3"])
            seen_pids.add(pid)
            seen_urls.add(row["url"])
            new_added += 1
            _log(f"  + 已写入: {pid} {title[:30]}"
                 f"{' 佣金' + str(row['cos']) + '%' if row['cos'] is not None else ''}"
                 f"{' 月销' + str(row['month_sale']) if row['month_sale'] is not None else ''}"
                 f"{' [' + row['boost'] + ']' if row['boost'] != '手动选品' else ''}")

        # 表里已有的商品自动移出选品车 (默认行为, --keep 可保留)
        if dups and not keep_dups:
            _log(f"开始把 {len(dups)} 个已在选品表的商品移出选品车...")
            ok, errs = _del_from_cart(page, [x[1] for x in dups])
            _log(f"移出选品车: 成功 {ok} 个{(', 失败 ' + str(len(errs)) + ' 批: ' + '; '.join(errs)) if errs else ''}")
            for t in dups[:8]:
                _log(f"    - 已清出: {t[0][:32]}")
            if len(dups) > 8:
                _log(f"    - ...等共 {len(dups)} 个")

    _log(f"完成: 新写入 {new_added} 个, 表里已有跳过 {skip_dup} 个"
         f"{(' (其中 ' + str(len(dups)) + ' 个已自动移出选品车)') if (dups and not keep_dups) else ''}。")
    if new_added == 0 and skip_dup:
        _log("选品车里的商品都已经在了。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
