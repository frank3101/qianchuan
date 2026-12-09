# -*- coding: utf-8 -*-
"""浏览器会话：Playwright 持久化上下文接管真实 Chrome profile"""
import os
import random
import subprocess
import sys
import time
from contextlib import contextmanager

from playwright.sync_api import sync_playwright

BASE = os.path.dirname(os.path.abspath(__file__))
_NO_WIN = 0x08000000 if sys.platform == "win32" else 0


def _profile_chrome_pids(profile_dir):
    """正在使用某个 Chrome 登录环境的浏览器进程 PID（Windows/Linux 双平台）。
    用途：跑完自动清理残留进程，避免下一轮浏览器拿到被占用的 profile
    （症状就是页面反复 chrome-error / 加载失败）。"""
    if not profile_dir:
        return set()
    if sys.platform == "win32":
        p = profile_dir.replace("'", "")
        cmd = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
               "Where-Object { $_.CommandLine -like '*" + p + "*' } | "
               "ForEach-Object { $_.ProcessId }")
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                capture_output=True, text=True, timeout=30,
                creationflags=_NO_WIN)
            return {int(x) for x in out.stdout.split() if x.strip().isdigit()}
        except Exception:
            return set()
    # Linux/Docker: pgrep 按完整命令行匹配（Chrome 由 Playwright 拉起,
    # 命令行里带 --user-data-dir=<profile>）。
    # 注意：模式不能以 -- 开头，否则 pgrep 会当成自己的选项报错
    # (unrecognized option → 永远匹配不到 → 占用检测形同虚设)，
    # 所以用「user-data-dir=...」而不是「--user-data-dir=...」。
    try:
        out = subprocess.run(
            ["pgrep", "-f", f"user-data-dir={profile_dir}"],
            capture_output=True, text=True, timeout=15)
        return {int(x) for x in out.stdout.split() if x.strip().isdigit()}
    except Exception:
        return set()


def _clean_singleton(profile_dir):
    """清掉 profile 目录里的 Chrome 单实例锁（杀进程后残留会导致
    下一轮 launch 报 profile 已被占用）。只删 Singleton* 符号链接。"""
    if not profile_dir or not os.path.isdir(profile_dir):
        return
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        p = os.path.join(profile_dir, name)
        try:
            if os.path.lexists(p):
                os.remove(p)
        except OSError:
            pass


def _kill_pids(pids):
    for pid in pids:
        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"],
                               capture_output=True, timeout=15,
                               creationflags=_NO_WIN)
            else:
                import signal
                os.kill(pid, signal.SIGKILL)
        except Exception:
            pass


class BrowserPool:
    def __init__(self, cfg):
        self.cfg = cfg["browser"]
        self._pw = sync_playwright().start()
        self._ctx = None
        self._prof = ""
        self._pids_before = set()

    def stop(self):
        self._close_ctx()
        self._pw.stop()

    def _close_ctx(self):
        if self._ctx is not None:
            try:
                self._ctx.close()
            except Exception:
                pass
            self._ctx = None
        # Playwright 的 close() 有时关不掉 Chrome 子进程（尤其窗口被挪到屏幕外时），
        # 残留进程会锁住登录环境，导致下一轮页面反复加载失败。这里补一刀：
        # 只杀「本次启动之后新出现的」进程，不动用户原本开着的窗口。
        if self._prof:
            time.sleep(1.5)
            left = _profile_chrome_pids(self._prof) - self._pids_before
            if left:
                _kill_pids(left)
                print(f"    [浏览器] 清理了 {len(left)} 个残留 Chrome 进程")
                time.sleep(1.0)

    def _launch(self, account):
        """启动持久化上下文并返回可用 page（占用检测 + 报错翻译）"""
        b = self.cfg
        prof = account["user_data_dir"]
        self._prof = prof
        # 先记下「启动前已经存在的」进程，跑完只清理本次新增的
        self._pids_before = _profile_chrome_pids(prof)
        args = ["--disable-blink-features=AutomationControlled",
                "--no-first-run", "--no-default-browser-check",
                # 窗口被挪到屏幕外/最小化时，Chrome 会当成「被遮挡」：
                # 后台标签页节流 + 渲染进程降级，千川这种重 SPA 会加载超时、
                # 甚至渲染进程被回收（之后所有导航都变 chrome-error）。
                # 这几个开关必须显式关掉，否则跑几条就必崩。
                "--disable-background-timer-throttling",
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
                "--disable-ipc-flooding-protection",
                # 禁用 QUIC/HTTP3(UDP 443)：虚拟机 NAT/防火墙常拦不住 UDP，
                # Chrome 首次走 TCP 成功后记住站点可走 h3，第二次起改用 UDP
                # 就会 ERR_FAILED（典型症状：首次能开、第二次必挂）。
                # 关掉强制纯 TCP，零副作用。
                "--disable-quic",
                # ---- 换电脑/新 profile 后 Chrome 自己弹的 UI ----
                # 这些是浏览器原生窗口，不在 DOM 里，Playwright 点不到，
                # 只能靠启动参数屏蔽；它们会抢焦点、盖住页面、甚至让
                # 首次点击落到浏览器 UI 上，表现为「点了没反应」。
                "--disable-notifications",        # 允许通知？授权气泡
                "--disable-popup-blocking",
                "--disable-infobars",
                "--disable-session-crashed-bubble",   # 崩溃恢复气泡
                "--hide-crash-restore-bubble",
                "--disable-component-update",
                "--no-service-autorun",
                "--suppress-message-center-popups",   # 右上角消息中心气泡
                # 密码保存/泄露检测/自动填充的引导气泡（首次用 profile 必弹）
                "--password-store=basic",
                "--disable-features=CalculateNativeWinOcclusion,"
                "PasswordManagerOnboarding,PasswordLeakDetection,"
                "AutofillServerCommunication,MediaRouter,"
                "TranslateUI,ChromeWhatsNewUI"]
        if b.get("offscreen"):
            args.append("--window-position=-32000,-32000")
        try:
            ctx = self._launch_ctx(account, args)
        except Exception as e:
            # 登录环境被占用（手动登录窗口没关 / 上一轮没清干净 / 残留锁）：
            # 自动清理该号的所有 Chrome 进程 + Singleton 锁，然后重试一次。
            # 不再要求用户手动关窗口（2026-11-23：自动清理环境）。
            if self._pids_before:
                print(f"    [浏览器] 该号的登录环境被 {len(self._pids_before)} "
                      f"个 Chrome 进程占用，自动清理后重试…")
                _kill_pids(self._pids_before)
            else:
                print(f"    [浏览器] 该号登录环境疑似被占用/有残留锁，自动清理后重试…")
            self._pids_before = set()
            time.sleep(2)
            _clean_singleton(prof)
            time.sleep(1)
            try:
                ctx = self._launch_ctx(account, args)
            except Exception as e2:
                # 再来一轮更彻底的兜底：按 profile 重新抓进程杀掉 + 清锁
                _kill_pids(_profile_chrome_pids(prof))
                time.sleep(2)
                _clean_singleton(prof)
                try:
                    ctx = self._launch_ctx(account, args)
                except Exception as e3:
                    raise self._explain_launch(e3, account)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        # Chrome 遇到「profile 已被占用」时不一定在 launch 阶段报错，
        # 可能进程秒退、到第一次操作才炸——用 about:blank 立刻探测
        try:
            page.goto("about:blank", timeout=15000)
        except Exception as e:
            try:
                ctx.close()
            except Exception:
                pass
            raise self._explain_launch(e, account)
        return ctx, page

    def _launch_ctx(self, account, args):
        b = self.cfg
        ctx = self._pw.chromium.launch_persistent_context(
            user_data_dir=account["user_data_dir"],
            channel=b.get("channel", "chrome"),
            headless=bool(b.get("headless", False)),
            args=args,
            viewport={"width": b.get("viewport_width", 1440),
                      "height": b.get("viewport_height", 900)},
            locale=b.get("locale", "zh-CN"),
        )
        # 常驻「新手引导自杀器」：换电脑/新 profile 后千川与创作者中心
        # 会弹首次引导遮罩，透明膜会把所有 click 吞掉（表现为页面卡死）。
        # 注入到上下文，每次导航自动生效，业务代码不用逐处调用。
        try:
            from steps import guide_killer
            guide_killer.install(ctx)
        except Exception as e:
            print(f"    [引导] 安装失败（不影响主流程）: {str(e)[:80]}")
        return ctx

    def restart(self, account):
        """关掉当前浏览器重新启动（导航反复失败时的自愈手段）"""
        self._close_ctx()
        time.sleep(3)
        self._ctx, page = self._launch(account)
        return page

    def fresh_page(self, account, old_page=None):
        """在同一个浏览器里换一个全新标签页（轻量自救）。
        原因：同一个标签页反复导航几十次后，渲染进程可能崩掉，
        之后所有 goto 都是 chrome-error；换标签页比重启整个浏览器快得多，
        也不容易触发风控。失败返回 None（调用方再考虑重启浏览器）。"""
        try:
            if self._ctx is None:
                self._ctx, page = self._launch(account)
                return page
            page = self._ctx.new_page()
            try:
                page.goto("about:blank", timeout=15000)
            except Exception:
                pass
            try:
                if old_page is not None and old_page is not page:
                    old_page.close()
            except Exception:
                pass
            return page
        except Exception:
            return None

    def new_page(self, account):
        """同一个浏览器里再开一个标签页，不动现有页面。
        用于「设私密/改公开」的抖音主页独立标签页——绝不能关掉千川
        正在用的页面（2026-11-17 教训：fresh_page 会关旧页，导致每次
        设私密后千川页面死亡 → 重启重试 → 重新传素材死循环）。
        浏览器未启动时先启动。失败返回 None。"""
        try:
            if self._ctx is None:
                self._ctx, page = self._launch(account)
                return page
            return self._ctx.new_page()
        except Exception:
            return None

    def current_page(self, account):
        """当前会话的可用页面。中途 restart 过的话旧 page 已失效，
        后续环节（如 step3 设私密）必须用这个重新拿页面。"""
        if self._ctx is None:
            self._ctx, page = self._launch(account)
            return page
        return self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()

    @contextmanager
    def session(self, account):
        """按账号打开独立浏览器会话（串行使用，同一时间只开一个）"""
        ctx, page = self._launch(account)
        self._ctx = ctx
        try:
            yield page
        finally:
            self._close_ctx()

    @staticmethod
    def _explain_launch(e, account):
        """把「profile 被手动窗口占用」的混乱报错翻译成人话"""
        if isinstance(e, RuntimeError) and str(e).startswith("账号"):
            return e
        msg = str(e)
        low = msg.lower()
        if ("closed" in low or "existing" in low or "launching" in low
                or "现有浏览器" in msg or "已在现有" in msg):
            return RuntimeError(
                f"账号{account.get('seq')} 的浏览器起不来："
                f"已自动清理该号的 Chrome 进程和残留锁仍失败（可能系统资源不足或 "
                f"Chrome 进程无法被终止）。可在「账号管理」点「关闭浏览器」后再试，"
                f"或重启容器。原始错误: {msg[:160]}")
        return e if isinstance(e, Exception) else RuntimeError(str(e))


def human_pause(cfg, kind="action"):
    t = cfg.get("throttle", {})
    lo, hi = t.get(f"{kind}_delay_min_sec", 5), t.get(f"{kind}_delay_max_sec", 15)
    time.sleep(random.uniform(lo, hi))
