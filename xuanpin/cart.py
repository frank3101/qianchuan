# -*- coding: utf-8 -*-
"""百应选品车操作: 按商品ID查询 / 从选品车删除

用途: 素材下载完成后, 把该商品从选品车移除。
这样选品车里的商品 = "还没下素材" 的待办列表, 不会越堆越多。

接口(页面内 fetch, 免签名):
  POST /selection_cart_pc_api/card/m_get_card   {"page":1,"page_size":20,"key_word":商品ID,...}
  POST /selection_cart_pc_api/card/m_del_card   {"identifiers":[{"entity_id":推广ID,"entity_type":1}]}
"""
import json
import wcommon

CART_API = "/selection_cart_pc_api/card"

JS_GET_CARD = """async (kw) => {
  const r = await fetch('/selection_cart_pc_api/card/m_get_card', {
    method: 'POST', credentials: 'include',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({page: 1, page_size: 20, key_word: kw, view_type: 0,
                          common_filter: {}, version: 2})});
  return await r.text();
}"""

JS_DEL_CARD = """async (ids) => {
  const r = await fetch('/selection_cart_pc_api/card/m_del_card', {
    method: 'POST', credentials: 'include',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({identifiers: ids})});
  return await r.text();
}"""

JS_LIST_CARD = """async (pageNo) => {
  const r = await fetch('/selection_cart_pc_api/card/m_get_card', {
    method: 'POST', credentials: 'include',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({page: pageNo, page_size: 50, key_word: '', view_type: 0,
                          common_filter: {}, version: 2})});
  return await r.text();
}"""

JS_CART_SUM = """async () => {
  const r = await fetch('/selection_cart_pc_api/comm/m_get_cart_sum', {
    method: 'POST', credentials: 'include',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({sum_scene: [0]})});
  return await r.text();
}"""


def ensure_page(ctx, page=None):
    """返回一个 buyin 域下的标签页(选品车接口同域, 不必跳转到选品车页面)"""
    if page is not None:
        return page
    pg = wcommon.find_page(ctx, "buyin.jinritemai.com", url=wcommon.SELECT_URL)
    if pg is None:
        pg = ctx.new_page()
        pg.goto(wcommon.SELECT_URL, wait_until="domcontentloaded", timeout=60000)
        pg.wait_for_timeout(3000)
    if "login" in (pg.url or "") or "douyinec.com" in (pg.url or "") or "buyin.jinritemai.com" not in (pg.url or ""):
        wcommon.log("! 百应未登录（自动登录未成功），选品车接口可能返回未登录，请先自动/扫码登录")
    return pg


def _iter_cards(data):
    """cart_view_card 是分组列表, 每组的 cards 才是商品卡片"""
    groups = data.get("cart_view_card") or []
    if isinstance(groups, dict):
        groups = [groups]
    for g in groups:
        for c in (g.get("cards") or []):
            yield c


def list_items(page, max_pages=40):
    """枚举选品车全部商品(自动翻页), 返回 [{product_id, title, entity_id, entity_type}]
    只做只读查询, 不改选品车。"""
    items = []
    for pg_no in range(1, max_pages + 1):
        try:
            d = json.loads(page.evaluate(JS_LIST_CARD, pg_no))
        except Exception:
            break
        if d.get("code") != 0:
            break
        cards = list(_iter_cards(d.get("data") or {}))
        if not cards:
            break
        for c in cards:
            pc = c.get("product_card") or {}
            pid = str(pc.get("product_id") or "")
            if not pid:
                continue
            items.append({
                "product_id": pid,
                "title": ((pc.get("base_product_info") or {}).get("title") or "").strip(),
                "entity_id": str(pc.get("promotion_id") or pid),
                "entity_type": c.get("entity_type", 1),
            })
        total = (d.get("data") or {}).get("total")
        try:
            # 服务端每页可能少于 page_size(实测压到 20), 按累计数判断翻完
            if total and len(items) >= int(total):
                break
        except (TypeError, ValueError):
            pass
    seen, out = set(), []
    for it in items:                      # 去重保序
        if it["product_id"] in seen:
            continue
        seen.add(it["product_id"])
        out.append(it)
    return out


def find(page, pid):
    """按商品ID在选品车里精确查找, 返回 {entity_id, entity_type, product_id, title} 或 None"""
    try:
        raw = page.evaluate(JS_GET_CARD, str(pid))
        d = json.loads(raw)
    except Exception as e:
        return {"error": f"查询异常: {e}"}
    if d.get("code") != 0:
        return {"error": f"查询失败: {d.get('msg')}"}
    for c in _iter_cards(d.get("data") or {}):
        pc = c.get("product_card") or {}
        if str(pc.get("product_id")) != str(pid):
            continue
        return {
            "entity_id": str(pc.get("promotion_id") or pc.get("product_id")),
            "entity_type": c.get("entity_type", 1),
            "product_id": str(pc.get("product_id")),
            "title": ((pc.get("base_product_info") or {}).get("title") or "").strip(),
        }
    return None


def delete(page, pid):
    """从选品车删除指定商品。返回 (ok: bool, msg: str)"""
    hit = find(page, pid)
    if hit is None:
        return True, "不在选品车(已删除或未加车)"
    if hit.get("error"):
        return False, hit["error"]
    try:
        raw = page.evaluate(JS_DEL_CARD,
                            [{"entity_id": hit["entity_id"], "entity_type": hit["entity_type"]}])
        d = json.loads(raw)
    except Exception as e:
        return False, f"删除异常: {e}"
    if d.get("code") == 0:
        return True, "已从选品车移除"
    return False, f"删除失败: {d.get('msg') or raw[:120]}"


def total(page):
    """选品车商品总数(全部商品), 拿不到返回 None"""
    try:
        d = json.loads(page.evaluate(JS_CART_SUM))
        for s in ((d.get("data") or {}).get("cart_sums") or []):
            if s.get("sum_type") == 1:
                return int(str(s.get("count")))
    except Exception:
        pass
    return None
