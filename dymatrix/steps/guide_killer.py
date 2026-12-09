# -*- coding: utf-8 -*-
"""首次引导窗（新手教程 / 引导气泡 / 引导遮罩）自动清理

换电脑、换浏览器登录目录、或账号第一次进千川和创作者中心时，平台会弹
「新手引导」：一层半透明全屏遮罩 + 一个气泡指到某个按钮上。

这类窗口对自动化的伤害是隐形的：元素确实在 DOM 里、也确实 visible，
但 click 会被遮罩吞掉 —— 表现成 click 超时 30s/40s、或者点了没反应，
日志看起来像「页面卡住 / 按钮没出现」，实际上是被一层透明膜挡住了。

两层防线
--------
1. install(ctx)：给整个浏览器上下文注入常驻脚本。每次导航自动装一个
   MutationObserver，页面里一冒出引导就点掉 / 让遮罩穿透。新开页签、
   SPA 内部跳转都覆盖，业务流程代码不用改。
2. kill(page, aggressive=True)：手动立刻清一次，给「重试前清障」用。

尺度（很重要）
-------------
- 只在「带引导特征类名」的容器内部点按钮，绝不整页点「下一步」——
  那会把流程推进到更复杂的配置页，比卡住更难收拾。
- 遮罩默认只设 pointer-events:none（视觉保留、点击穿透）；带引导特征的
  才额外隐藏。带输入框/表格/role=dialog 的一律当业务弹窗，绝不碰。
- 常驻脚本走保守模式（只动带特征的）；只有已经卡住、走清障重试时
  才 upgraded 到激进模式（无特征的全屏透明遮罩也穿透）。
"""
import time

# 引导特征：覆盖主流引导库 + 字节自家组件
#   driver.js / intro.js / shepherd / joyride / antd Tour / arco Tour /
#   Semi Design Tour(字节) / ovui(千川) / 各类自研 novice·newbie·onboard
GRE = (r"(guide|introjs|intro-|tour|novice|newbie|onboard|coach|"
       r"driver-popover|joyride|shepherd|walkthrough|hint-?mask|"
       r"feature-?tip|bubble-?tip|newcomer|new-user|beginner)")
GRE_IN_JS = "/" + GRE + "/i"

# 只点这些文案：全部是「关掉引导」的语义
# 刻意不含「下一步 / 完成 / 开始 / 立即创建」，那会推进流程
SKIP_TEXTS = ["跳过引导", "跳过教程", "跳过这一步", "跳过",
              "我知道了", "知道了", "明白了", "收到",
              "不再提示", "不再显示", "下次不再提示",
              "开始体验", "开始使用", "先随便看看"]

_BOOT = r"""
(function () {
  if (window.__gkOn) return;
  window.__gkOn = true;
  var GRE = __GRE__;
  var SKIP = __SKIP__;
  var done = new WeakSet();
  var lastT = 0;

  function vis(e) {
    if (!e || !e.getBoundingClientRect) return false;
    var r = e.getBoundingClientRect();
    if (r.width <= 1 || r.height <= 1) return false;
    var s = getComputedStyle(e);
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    if (parseFloat(s.opacity) < 0.05) return false;
    return true;
  }

  function sig(e) {
    var c = (typeof e.className === 'string') ? e.className : '';
    return (c + ' ' + (e.id || '')).toLowerCase();
  }

  // ---- 1) 点掉引导气泡里的「跳过/我知道了」 ----
  function tapSkip() {
    var boxes = [].slice.call(document.querySelectorAll('div,section,aside'))
      .filter(function (e) { return vis(e) && GRE.test(sig(e)); });
    for (var i = 0; i < boxes.length; i++) {
      var nodes = boxes[i].querySelectorAll('button,span,div,a');
      for (var j = 0; j < nodes.length; j++) {
        var b = nodes[j];
        if (b.childElementCount > 0 || done.has(b)) continue;
        var t = (b.textContent || '').replace(/\s+/g, '');
        if (!t || t.length > 10 || SKIP.indexOf(t) < 0) continue;
        if (!vis(b)) continue;
        done.add(b);
        try { b.click(); } catch (err) {}
        return 1;
      }
    }
    return 0;
  }

  // ---- 1a) 兜底：类名没有引导特征的引导气泡 ----
  // 实测（2026-11-13）：千川「商品池升级为全域推广」蓝色引导弹窗，
  // 类名完全不带 guide/onboard 等特征，带「知道了」「下一步」两个按钮，
  // 新账号第一次建计划必弹，挡住商品勾选导致卡死。
  // 只点「纯关闭语义」的按钮（跳过/知道了/不再提示…），且向上 8 层
  // 祖先内不能有表单——业务弹窗里即使恰好有「知道了」也绝不代点。
  function tapSkipAny() {
    var nodes = document.querySelectorAll('button,span,div,a');
    for (var i = 0; i < nodes.length; i++) {
      var b = nodes[i];
      if (b.childElementCount > 0 || done.has(b)) continue;
      var t = (b.textContent || '').replace(/\s+/g, '');
      if (!t || t.length > 10 || SKIP.indexOf(t) < 0) continue;
      if (!vis(b)) continue;
      // 只查「按钮 → 最近定位容器」这一段的表单。不能一路查到 body：
      // 商品抽屉和引导气泡同属一个 body，查到 body 层必然撞见
      // 抽屉里的搜索框，兜底就永远失效（2026-11-13 回归测出）。
      var node = b.parentElement, guarded = false;
      while (node && node !== document.body
             && node !== document.documentElement) {
        var ps = getComputedStyle(node).position;
        if (ps === 'fixed' || ps === 'absolute') {
          // 真输入框 = 业务弹窗铁证，绝不代点。表格单独判：
          // 千川「推商品全域推广」教程卡里带示意 <table>（商品/成交/佣金），
          // 若表格一律拦，教程卡就点不掉了。豁免条件苛刻：
          // 容器小（<60% 视口宽高，业务抽屉不可能这么小）+ 文字同时含
          // 「知道了」和「下一步」（教程卡特征组合）+ 没有真输入框。
          var hasInput = node.querySelector(
              'input:not([type=checkbox]):not([type=radio]),textarea,'
              + 'select,[contenteditable=true]');
          if (hasInput) { guarded = true; break; }
          if (node.querySelector('table')) {
            var gr = node.getBoundingClientRect();
            var ct = node.textContent || '';
            var guideCard = gr.width < innerWidth * 0.6
              && gr.height < innerHeight * 0.6
              && ct.indexOf('知道了') >= 0 && ct.indexOf('下一步') >= 0;
            if (!guideCard) { guarded = true; break; }
          }
          break;
        }
        node = node.parentElement;
      }
      if (guarded) continue;
      done.add(b);
      try { b.click(); } catch (err) {}
      return 1;
    }
    return 0;
  }

  // ---- 1b) 点不掉的气泡：只让它别挡路，绝不点「下一步」 ----
  // 有些引导只有「下一步/继续」，点了会推进到更深的配置页（比卡住更难收），
  // 所以不点，只把气泡设成点击穿透——按钮位置能点就行。
  function relaxBubbles() {    var n = 0;
    var boxes = [].slice.call(document.querySelectorAll('div,section,aside'))
      .filter(function (e) { return vis(e) && GRE.test(sig(e)); });
    for (var i = 0; i < boxes.length; i++) {
      var e = boxes[i];
      var r = e.getBoundingClientRect();
      if (r.width > innerWidth * 0.85 && r.height > innerHeight * 0.7) continue;
      var pos = getComputedStyle(e).position;
      if (pos !== 'fixed' && pos !== 'absolute') continue;
      if (e.querySelector('input,textarea,select,table,[contenteditable=true]'))
        continue;
      e.style.pointerEvents = 'none';
      n++;
    }
    return n;
  }

  // ---- 2) 让全屏遮罩不再吞点击 ----
  // 业务弹窗在场时一律不动：千川/抖音的弹窗是「遮罩 + 抽屉」两个兄弟节点，
  // 遮罩本身是空 div（抓不到表单），只靠"内部有 input"判断会误杀，所以
  // 改成全页扫一遍"有没有可见的、带表单的业务弹窗"。
  function bizModalOpen() {
    var sel = '[role=dialog],[class*=modal],[class*=drawer],[class*=dialog]';
    var list = document.querySelectorAll(sel);
    for (var i = 0; i < list.length; i++) {
      var e = list[i];
      if (!vis(e)) continue;
      var r = e.getBoundingClientRect();
      if (r.width < 240 || r.height < 120) continue;
      if (e.querySelector('input:not([type=checkbox]):not([type=radio]),'
          + 'textarea,select,table,[contenteditable=true]')) return true;
    }
    return false;
  }

  function untrap(aggressive) {
    if (bizModalOpen()) return 0;     // 正在填业务表单，绝不插手
    // 业务遮罩自己的类名就是最可靠的判据：.ovui-modal-mask / .arco-overlay /
    // .ant-modal-mask —— 这类遮罩永远不许碰。但引导遮罩 class 也常带
    // overlay（introjs-overlay），所以「引导特征」优先级更高。
    var BIZ = /(modal|drawer|dialog|overlay|popup|confirm|toast|loading|spin|mask)/i;
    var n = 0;
    var all = document.querySelectorAll('div,section');
    for (var i = 0; i < all.length; i++) {
      var e = all[i];
      var r = e.getBoundingClientRect();
      if (r.width < innerWidth * 0.85 || r.height < innerHeight * 0.7) continue;
      var s = getComputedStyle(e);
      if (s.position !== 'fixed') continue;
      var z = parseInt(s.zIndex, 10) || 0;
      if (z < 500) continue;
      var tagged = GRE.test(sig(e));
      if (!tagged && BIZ.test(sig(e))) continue;   // 业务遮罩，永不碰
      // 业务弹窗保护：内部有表单/表格/dialog 的，无论有没有特征都不动
      var form = e.querySelector(
        'input:not([type=checkbox]):not([type=radio]),textarea,select,'
        + 'table,[role=dialog],[contenteditable=true]');
      if (form) continue;
      if (!tagged && !aggressive) continue;
      e.style.pointerEvents = 'none';
      if (tagged) e.style.visibility = 'hidden';
      n++;
    }
    if (n) {
      // 引导常顺手把整页滚动/点击锁死，一并还原
      document.documentElement.style.overflow = '';
      if (document.body) {
        document.body.style.overflow = '';
        if (document.body.style.pointerEvents === 'none')
          document.body.style.pointerEvents = '';
      }
    }
    return n;
  }

  // force=true：手动调用（清障重试）不节流——卡住时要立刻生效；
  // MutationObserver 的自动扫描才节流，防止重 SPA 被拖慢。
  function scan(aggressive, force) {
    var now = Date.now();
    if (!force && now - lastT < 500) return 0;
    lastT = now;
    var a = 0, b = 0;
    try { a = tapSkip(); } catch (e) {}
    if (!a) { try { a = tapSkipAny(); } catch (e) {} }   // 类名无特征时按文案兜底
    if (!a) { try { a = relaxBubbles(); } catch (e) {} }
    try { b = untrap(!!aggressive); } catch (e) {}
    return a + b;
  }

  function boot() {
    scan(false);
    try {
      new MutationObserver(function () { scan(false); })
        .observe(document.documentElement,
                 { childList: true, subtree: true, attributes: true,
                   attributeFilter: ['class', 'style'] });
    } catch (e) {}
    try { setInterval(function () { scan(false); }, 1500); } catch (e) {}
  }

  if (document.readyState === 'loading')
    document.addEventListener('DOMContentLoaded', boot);
  else
    boot();

  window.__gkKill = function (aggressive) { return scan(!!aggressive, true); };
})();
"""


def _script():
    import json
    return (_BOOT.replace("__GRE__", GRE_IN_JS)
            .replace("__SKIP__", json.dumps(SKIP_TEXTS, ensure_ascii=False)))


INSTALL_JS = _script()


def install(ctx):
    """给浏览器上下文装常驻清理脚本（每次导航自动生效）。

    add_init_script 只对「之后」的导航生效，所以对已经打开的 page
    再手动 evaluate 一次，当前页也覆盖。"""
    try:
        ctx.add_init_script(INSTALL_JS)
    except Exception as e:
        print(f"    [引导] 注入脚本失败: {str(e)[:80]}")
        return
    for pg in list(getattr(ctx, "pages", []) or []):
        try:
            pg.evaluate(INSTALL_JS)
        except Exception:
            pass


def kill(page, aggressive=False, quiet=True):
    """立刻在当前页清一次。返回清理掉的元素数（0 = 没东西挡着）。

    aggressive=True：连「无引导特征的全屏透明遮罩」也穿透。
    只在已经卡住、走清障重试时用——正常流程用保守模式，避免误伤
    我们自己刚打开的业务弹窗（添加商品抽屉等）。"""
    try:
        n = page.evaluate(
            """(ag) => {
                if (typeof window.__gkKill === 'function')
                    return window.__gkKill(ag);
                return -1;      // 脚本还没装上（导航途中被清掉了）
            }""", bool(aggressive))
    except Exception:
        return 0
    if n is None:
        return 0
    if n == -1:
        # 常驻脚本没在（比如页面刚换过上下文）：补装一次再清
        try:
            page.evaluate(INSTALL_JS)
            n = page.evaluate("(ag) => window.__gkKill(ag)",
                              bool(aggressive)) or 0
        except Exception:
            return 0
    if n and not quiet:
        print(f"    [引导] 清掉 {n} 个新手引导浮层")
    if n:
        try:
            page.wait_for_timeout(300)
        except Exception:
            pass
    return n


def watch(page, seconds=8, aggressive=False):
    """在 seconds 秒内反复清（引导常分几步接连弹出，点掉一个又冒一个）。
    用于「马上要提交/马上要点关键按钮」之前兜一遍。

    第一次就没事可清时只再确认一轮（0.4s）就返回——正常商品不该为这
    多等 seconds 秒。"""
    n = kill(page, aggressive=aggressive)
    if not n:
        try:
            page.wait_for_timeout(400)
        except Exception:
            return 0
        if not kill(page, aggressive=aggressive):
            return 0
    end = time.time() + seconds
    total = n
    while time.time() < end:
        total += kill(page, aggressive=aggressive)
        try:
            page.wait_for_timeout(500)
        except Exception:
            break
    return total
