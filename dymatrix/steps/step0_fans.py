# -*- coding: utf-8 -*-
"""Step0：打开创作者中心，采集粉丝数，按规则换算应发布条数"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import rules  # noqa: E402

HOME = "https://creator.douyin.com/creator-micro/home"


def _read_statics(page):
    """读取首页 账号信息区：昵称 / 抖音号 / 关注 / 粉丝指数 / 获赞"""
    return page.evaluate("""() => {
      const res = {nickname:'', douyin_id:'', follow:null, fans:null, likes:null};
      const blocks = document.querySelectorAll('div[class*="statics-item"]');
      for (const b of blocks) {
        const num = b.querySelector('span[class*="number"]');
        const v = num ? num.textContent.trim() : '';
        if (b.textContent.includes('关注')) res.follow = v;
        else if (b.textContent.includes('粉丝')) res.fans = v;
        else if (b.textContent.includes('获赞')) res.likes = v;
      }
      const body = document.body.innerText || '';
      const mId = body.match(/抖音号[：:]\\s*([A-Za-z0-9_.-]+)/);
      if (mId) res.douyin_id = mId[1];
      return res;
    }""")


def run(page, account, ledger, cfg):
    page.goto(HOME, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(4500)

    if "creator" not in page.url and "douyin" not in page.url:
        raise RuntimeError(f"疑似未登录或被重定向: {page.url}")

    s = _read_statics(page)
    if not s.get("fans"):
        raise RuntimeError("首页未取到粉丝数（页面结构可能改版）")

    fans = rules.fans_to_int(s["fans"])
    if fans is None:
        raise RuntimeError(f"粉丝数无法解析: {s['fans']}")

    zone = cfg.get("fans_precision_zone", [])
    if rules.in_precision_zone(fans, zone):
        fans, s["fans_precise"] = _read_precise(page, fans)

    count = rules.publish_count(fans, cfg.get("publish_rule", []))

    ledger.update(account["seq"],
                  douyin_id=s.get("douyin_id", ""),
                  nickname=s.get("nickname", ""),
                  fans=fans,
                  fans_source="首页粉丝指数",
                  publish_count=count,
                  status="待发布",
                  current_step="step0完成",
                  error="")
    ledger.log(account["seq"], "step0_fans", True,
               f"粉丝={fans} 应发布={count} 昵称={s.get('nickname','')}")
    return {"fans": fans, "publish_count": count, "info": s}


def _read_precise(page, rough):
    """阈值边缘时，打开个人主页取精确粉丝数（选择器待演示后校准）"""
    try:
        # 创作者中心头像昵称 -> 个人主页新标签
        with page.context.expect_page(timeout=8000) as pop:
            page.locator("text=主页").first.click(timeout=5000)
        p = pop.value
        p.wait_for_load_state("domcontentloaded", timeout=30000)
        p.wait_for_timeout(4000)
        txt = p.inner_text("body")
        import re
        m = re.search(r"粉丝\s*\n?\s*([\d,.]+\s*万?)", txt)
        v = rules.fans_to_int(m.group(1)) if m else None
        p.close()
        if v:
            return v, "个人主页精确值"
    except Exception:
        pass
    return rough, "首页粉丝指数(边缘值未复核)"
