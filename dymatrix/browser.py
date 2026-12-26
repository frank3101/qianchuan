# -*- coding: utf-8 -*-
"""浏览器会话：独立启动真实 Chrome + Playwright 通过 CDP 接管

2026-12-26 改：Chrome 由 subprocess 独立启动（带 --remote-debugging-port），
Playwright 用 connect_over_cdp 接管，而不是 launch_persistent_context。
目的：发布遇到手机验证码时，账号浏览器窗口可以「保留不关」给主人操作：
  - 切换下一个账号时只断开旧会话的 Playwright 连接（Chrome 进程/窗口保留）；
  - 任务进程退出也不会带走窗口（Chrome 是新会话的独立进程）；
  - 主人验证完/关掉窗口后，下次跑该账号时按占用检测自动清理重启。
找不到 Chrome 可执行文件时退回 Playwright 的 launch_persistent_context。
"""
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager

from playwright.sync_api import sync_playwright

BASE = os.path.dirname(os.path.abspath(__file__))
_NO_WIN = 0x08000000 if sys.platform == "win32" else 0

KEPT_WINDOW_TTL = 2 * 3600      # 「保留验证窗口」标记有效期（秒），过期当失效


def _data_root():
    """与 app_settings.data_dir 对齐的数据目录（保留窗口标记/截图/日志都放这）"""
    env = os.environ.get("DYM_DATA_DIR", "").strip()
    if env:
        return env
    for p in ("/data/dymatrix",):
        if os.path.isdir(p):
            return p
    return os.path.join(BASE, "data")


def _kept_dir():
    d = os.path.join(_data_root(), "kept_windows")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def mark_kept_window(seq, profile, pid):
    """写「保留窗口」标记：WebUI 空闲看门狗看到今日的保留标记就不自动关 Chrome"""
    d = _kept_dir()
    p = os.path.join(d, f"seq_{seq or 0}.json")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"seq": seq, "ts": time.time(), "profile": profile,
                   "pid": int(pid or 0)}, f, ensure_ascii=False)
    os.replace(tmp, p)
    return p


def clear_kept_windows(profile=None, seq=None):
    """删掉匹配的保留窗口标记（重新拉起该号浏览器/手动关闭后调用）"""
    d = _kept_dir()
    try:
        names = os.listdir(d)
    except Exception:
        return
    for n in names:
        if not n.endswith(".json"):
            continue
        p = os.path.join(d, n)
        try:
            info = json.load(open(p, encoding="utf-8"))
        except Exception:
            info = {}
        if seq is not None and str(info.get("seq")) == str(seq):
            pass
        elif profile and info.get("profile") == profile:
            pass
        else:
            continue
        try:
            os.remove(p)
        except OSError:
            pass


def kept_windows(max_age=KEPT_WINDOW_TTL):
    """当前仍有效的保留窗口标记列表（过期标记顺手删掉）"""
    d = _kept_dir()
    out = []
    try:
        names = os.listdir(d)
    except Exception:
        return out
    now = time.time()
    for n in names:
        if not n.endswith(".json"):
            continue
        p = os.path.join(d, n)
        try:
            info = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        ts = float(info.get("ts") or 0)
        if now - ts > max_age:
            try:
                os.remove(p)
            except OSError:
                pass
            continue
        out.append(info)
    return out


def _find_chrome(b=None):
    """定位本机 Chrome 可执行文件（找不到返回空串→退回 Playwright 启动）"""
    b = b or {}
    cands = [os.environ.get("DYM_CHROME"), b.get("executable_path"),
             b.get("chrome_path")]
    if sys.platform == "win32":
        for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if base:
                cands.append(os.path.join(
                    base, "Google", "Chrome", "Application", "chrome.exe"))
        cands.append("C:/Program Files/Google/Chrome/Application/chrome.exe")
    for n in ("google-chrome-stable", "google-chrome", "chrome",
              "chromium", "chromium-browser", "msedge", "microsoft-edge"):
        try:
            cands.append(shutil.which(n))
        except Exception:
            pass
    for c in cands:
        try:
            if c and os.path.isfile(c):
                return c
        except Exception:
            continue
    return ""


def _free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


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
    # Linux/Docker: pgrep 按完整命令行匹配（Chrome 命令行里带 --user-data-dir=<profile>）。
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
        self._browser = None      # CDP 模式：connect_over_cdp 得到的 Browser
        self._proc = None         # CDP 模式：独立启动的 Chrome 进程
        self._port = 0
        self._mode = ""           # "cdp"（独立启动） / "pw"（Playwright 内置启动）
        self._prof = ""
        self._pids_before = set()
        self._keep_current = False
        self._keep_account = None

    def stop(self):
        # 注意：只关「当前会话」的浏览器；已保留（detach）的验证窗口不受影响
        self._close_ctx()
        try:
            self._pw.stop()
        except Exception:
            pass

    def keep_current(self, account=None):
        """标记本次会话结束时保留浏览器窗口不关（发布弹验证码时给主人留时间操作）。
        仅 CDP 模式（独立启动的 Chrome）生效，返回是否可保留。"""
        ok = (self._mode == "cdp")
        if ok:
            self._keep_current = True
            self._keep_account = account
        else:
            print("    [保留窗口] 当前启动模式不支持保留窗口（将按原逻辑关闭）")
        return ok

    def _detach_for_owner(self, account):
        """保留窗口：断开 Playwright 连接但 Chrome 进程/页面原样留着，并写标记"""
        prof = self._prof
        proc = self._proc
        pid = proc.pid if proc is not None else 0
        if self._mode != "cdp":
            print("    [保留窗口] 非独立启动模式，无法保留窗口，按原逻辑关闭浏览器")
            self._close_ctx()
            return
        self._close_ctx(detach=True)
        seq = (account or {}).get("seq")
        try:
            mark_kept_window(seq, prof, pid)
        except Exception as e:
            print(f"    [保留窗口] 写保留标记失败: {str(e)[:100]}")
        print(f"    [保留窗口] 账号{seq} 浏览器窗口已保留不关（PID {pid}），"
              f"可在远程桌面操作验证")

    def _close_ctx(self, detach=False):
        prof = self._prof
        ctx = self._ctx
        br = self._browser
        proc = self._proc
        mode = self._mode
        self._ctx = None
        self._browser = None
        self._proc = None
        self._mode = ""
        self._port = 0
        if detach:
            # 只断开 Playwright 连接；不关 Chrome，不清进程
            if br is not None:
                try:
                    br.close()
                except Exception:
                    pass
            self._prof = ""
            self._pids_before = set()
            return
        # ---- 正常关闭 ----
        if mode == "pw" and ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        if br is not None:
            try:
                cdp = br.new_browser_cdp_session()
                cdp.send("Browser.close")
            except Exception:
                pass
        if proc is not None:
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        if br is not None:
            try:
                br.close()
            except Exception:
                pass
        # Playwright 的 close() 有时关不掉 Chrome 子进程（尤其窗口被挪到屏幕外时），
        # 残留进程会锁住登录环境，导致下一轮页面反复加载失败。这里补一刀：
        # 只杀「本次启动之后新出现的」进程，不动用户原本开着的窗口。
        if prof:
            time.sleep(0.6 if mode == "cdp" else 1.5)
            left = _profile_chrome_pids(prof) - self._pids_before
            if left:
                _kill_pids(left)
                print(f"    [浏览器] 清理了 {len(left)} 个残留 Chrome 进程")
                time.sleep(0.8)
            try:
                _clean_singleton(prof)
            except Exception:
                pass
        self._prof = ""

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
        self._tune_page(page)
        # Chrome 遇到「profile 已被占用」时不一定在 launch 阶段报错，
        # 可能进程秒退、到第一次操作才炸——用 about:blank 立刻探测
        try:
            page.goto("about:blank", timeout=15000)
        except Exception as e:
            try:
                self._close_ctx()
            except Exception:
                pass
            raise self._explain_launch(e, account)
        # 成功接管了这个号的 profile：旧的「保留窗口」标记作废（旧窗口已被清理重启）
        try:
            clear_kept_windows(profile=prof)
        except Exception:
            pass
        return ctx, page

    def _tune_page(self, page):
        """统一视口 1440x900（CDP 接管时 Playwright 不会自动加视口仿真）"""
        try:
            page.set_viewport_size({
                "width": int(self.cfg.get("viewport_width", 1440) or 1440),
                "height": int(self.cfg.get("viewport_height", 900) or 900)})
        except Exception:
            pass

    def _install_guide_killer(self, ctx):
        """常驻「新手引导自杀器」：换电脑/新 profile 后千川与创作者中心
        会弹首次引导遮罩，透明膜会把所有 click 吞掉（表现为页面卡死）。
        注入到上下文，每次导航自动生效，业务代码不用逐处调用。"""
        try:
            from steps import guide_killer
            guide_killer.install(ctx)
        except Exception as e:
            print(f"    [引导] 安装失败（不影响主流程）: {str(e)[:80]}")

    def _launch_ctx(self, account, args):
        b = self.cfg
        prof = account["user_data_dir"]
        chrome = _find_chrome(b)
        if chrome:
            return self._launch_ctx_cdp(account, prof, chrome, args)
        return self._launch_ctx_pw(account, args)

    def _launch_ctx_cdp(self, account, prof, chrome, args):
        """独立启动 Chrome（新会话进程 + 远程调试端口），Playwright 连 CDP 接管。
        这样断开 Playwright 连接不会关掉窗口，任务进程退出窗口也能留着。"""
        b = self.cfg
        seq = account.get("seq") or 0
        port = _free_port()
        vw = int(b.get("viewport_width", 1440) or 1440)
        vh = int(b.get("viewport_height", 900) or 900)
        loc = b.get("locale", "zh-CN") or "zh-CN"
        cmd = [chrome,
               f"--user-data-dir={prof}",
               f"--remote-debugging-port={port}",
               "--remote-allow-origins=*",
               "--no-sandbox", "--disable-dev-shm-usage",
               f"--window-size={vw},{vh}",
               f"--lang={loc}",
               # 补齐 Playwright 默认启动参数里有用的部分，保持行为一致
               "--disable-field-trial-config",
               "--disable-background-networking",
               "--disable-back-forward-cache",
               "--disable-breakpad",
               "--disable-client-side-phishing-detection",
               "--disable-component-extensions-with-background-pages",
               "--disable-default-apps", "--disable-extensions",
               "--disable-sync", "--metrics-recording-only",
               "--use-mock-keychain", "--disable-hang-monitor",
               "--disable-prompt-on-repost", "--force-color-profile=srgb",
               "--disable-search-engine-choice-screen",
               "--disable-edgeupdater", "--disable-updater-scheduler"]
        cmd += list(args or [])
        if b.get("headless"):
            cmd.insert(1, "--headless=new")
        cmd.append("about:blank")
        env = dict(os.environ)
        if sys.platform != "win32":
            env.setdefault("DISPLAY", ":99")
        logp = os.path.join(_data_root(), "logs", f"chrome_{seq}.log")
        try:
            os.makedirs(os.path.dirname(logp), exist_ok=True)
        except Exception:
            pass
        logf = open(logp, "wb")
        proc = None
        br = None
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=logf, env=env,
                start_new_session=(sys.platform != "win32"))
            cdp_url = f"http://127.0.0.1:{port}"
            ready = False
            t0 = time.time()
            while time.time() - t0 < 45:
                if proc.poll() is not None:
                    break
                try:
                    with urllib.request.urlopen(cdp_url + "/json/version",
                                                timeout=1) as r:
                        if r.status == 200:
                            ready = True
                            break
                except Exception:
                    time.sleep(0.4)
            if not ready:
                tail = ""
                try:
                    logf.flush()
                    tail = open(logp, "rb").read()[-500:].decode(
                        "utf-8", "replace")
                except Exception:
                    pass
                raise RuntimeError(f"Chrome 独立启动失败(port {port}): "
                                   f"{tail[-260:]}")
            br = self._pw.chromium.connect_over_cdp(cdp_url)
            if not br.contexts:
                raise RuntimeError("Chrome 已连上但没有默认上下文")
            ctx = br.contexts[0]
            self._mode = "cdp"
            self._browser = br
            self._proc = proc
            self._port = port
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            self._tune_page(page)
            self._install_guide_killer(ctx)
            return ctx
        except Exception:
            try:
                if br is not None:
                    br.close()
            except Exception:
                pass
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=4)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            self._browser = None
            self._proc = None
            self._mode = ""
            self._port = 0
            raise
        finally:
            try:
                logf.close()
            except Exception:
                pass

    def _launch_ctx_pw(self, account, args):
        """退回 Playwright 自带的 launch_persistent_context（找不到独立 Chrome 时）"""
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
        self._mode = "pw"
        self._browser = None
        self._proc = None
        self._install_guide_killer(ctx)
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
            self._tune_page(page)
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
            p = self._ctx.new_page()
            self._tune_page(p)
            return p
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
        """按账号打开独立浏览器会话（串行使用，同一时间只开一个）
        若会话内调用过 keep_current()，结束时保留窗口（detach）不关闭。"""
        ctx, page = self._launch(account)
        self._ctx = ctx
        self._keep_current = False
        try:
            yield page
        finally:
            if self._keep_current:
                self._keep_current = False
                acct = self._keep_account or account
                self._keep_account = None
                self._detach_for_owner(acct)
            else:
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
