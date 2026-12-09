# -*- coding: utf-8 -*-
"""素材目录扫描。

一个商品一个文件夹：<pid>.jpg（商品图）、视频-1.mp4…（素材）、素材段/（发布拼接用）。

特效成片在「抖音发布之前」现拼：账号模板绿幕换商品图 + 素材段，见 tpl_fx.py。
"""
import os

# 每个商品预生成的特效视频个数（发布时轮换，同一特效不重复发布）。
# 环境变量 DY_FX_COUNT 可覆盖。
FX_TARGET = max(1, int(os.environ.get("DY_FX_COUNT", "3") or 3))

# 下载/写盘中的临时后缀（Chrome 下载、断点续传、ffmpeg 临时文件都覆盖）
_TMP_SUFFIXES = (".part", ".tmp", ".crdownload", ".download", ".partial", ".!ut")


def _open_file_set():
    """Linux: 当前被任何进程打开着的文件绝对路径集合（判断「正在写入」用）。
    非 Linux / 读不到 /proc 时返回空集合（退化为只查临时后缀）。"""
    s = set()
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return s
    for pid in pids:
        fdd = "/proc/%s/fd" % pid
        try:
            fds = os.listdir(fdd)
        except OSError:
            continue
        for fd in fds:
            try:
                t = os.readlink(os.path.join(fdd, fd))
            except OSError:
                continue
            if t.startswith("/"):
                s.add(t)
    return s


def in_progress(dirpath, busy=None):
    """该商品文件夹是否还在下载/写盘。

    判定：①有临时后缀文件（.part/.crdownload/…）；
          ②文件或特效视频正被某个进程打开着（说明正在写入）。
    返回原因字符串（空串 = 已稳定，可以发布）。
    """
    busy = busy if busy is not None else _open_file_set()
    try:
        names = os.listdir(dirpath)
    except OSError:
        return "目录读不了"
    for n in names:
        p = os.path.join(dirpath, n)
        if os.path.isdir(p):
            try:
                sub = os.listdir(p)
            except OSError:
                continue
            for sn in sub:
                if sn.lower().endswith(_TMP_SUFFIXES):
                    return f"{n}/{sn} 未下载完"
                if os.path.join(p, sn) in busy:
                    return f"{n}/{sn} 正在写入"
        else:
            if n.lower().endswith(_TMP_SUFFIXES):
                return f"{n} 未下载完"
            if p in busy:
                return f"{n} 正在写入"
    return ""


def all_fx(fxd):
    """该商品特效视频目录里的全部特效视频（按修改时间升序，稳定顺序）"""
    if not os.path.isdir(fxd):
        return []
    files = [os.path.join(fxd, f) for f in os.listdir(fxd)
             if f.lower().endswith((".mp4", ".mov")) and not f.startswith("_tmp")]
    return sorted(files, key=os.path.getmtime)


def gen_fx(cfg, prod_dir, verbose=True):
    """【已下线 2026-12-05】旧特效视频生成器入口。
    现在统一走「账号固定模板 + 商品素材段」：采集侧生成素材段
    （tpl_fx.prepare_segments），发布侧拼接（tpl_fx.compose）。
    保留占位以防旧脚本引用，调用会直接报错。"""
    raise RuntimeError("旧特效视频生成器已下线：请用 tpl_fx.prepare_segments"
                       "（素材段）+ tpl_fx.compose（发布拼接）")


def scan(cfg, verbose=True, make_fx=False):
    """扫描素材目录。

    2026-12-05 起特效视频不再预生成（改为素材段 + 发布时模板拼接），
    这里只扫描商品素材：没有 视频-x 素材的商品跳过；特效视频字段仅
    保留兼容读取（旧商品目录里可能还有历史文件），不再参与可用性判断。
    """
    root = cfg.get("assets_root") or ""
    out = []
    skipped = []
    busy_dl = []
    busy = _open_file_set()      # 一次性抓「正在被进程打开的文件」，避免逐目录扫描 /proc
    if not root or not os.path.isdir(root):
        if verbose:
            print(f"[素材] 目录不存在: {root or '未设置'}（去设置里配一下）")
        return out
    for name in sorted(os.listdir(root)):
        d = os.path.join(root, name)
        if not os.path.isdir(d):
            continue
        if name.startswith("_") or name.startswith("."):
            continue
        vids = sorted(
            (os.path.join(d, f) for f in os.listdir(d)
             if f.startswith("视频-") and f.lower().endswith(".mp4")),
            key=lambda p: int("".join(filter(str.isdigit,
                                              os.path.basename(p))) or 0))
        if not vids:                      # 没有素材视频，整个跳过
            skipped.append(name)
            continue
        # 保护：素材还在下载/写盘（采集与发布同时跑时）→ 本次不发布，避免传半截视频
        why = in_progress(d, busy)
        if why:
            busy_dl.append((name, why))
            continue
        fx_list = all_fx(os.path.join(d, "特效视频"))
        fx = fx_list[-1] if fx_list else ""
        out.append({"pid": name, "fx_video": fx, "fx_videos": fx_list,
                    "videos": vids,
                    "video_count": len(vids), "dir": d,
                    "need_fx": not bool(fx)})
    if skipped and verbose:
        # 只打一行汇总，不再逐个刷屏（几十个空壳会把日志刷满）
        print(f"[跳过] {len(skipped)} 个文件夹里没有 视频-x 素材，已跳过"
              f"（只剩商品图的空壳，可在主界面点「清理空壳」移入回收站）")
    if busy_dl and verbose:
        print(f"[跳过] {len(busy_dl)} 个商品的素材还在下载/写盘中，本次不发布"
              f"（等采集跑完再发，避免上传半截视频）：")
        for n, why in busy_dl[:8]:
            print(f"        - {n}: {why}")
    return out


def empty_dirs(cfg):
    """素材根目录下没有 视频-x 素材的「空壳」文件夹（多半是删过视频只剩图）。
    返回完整路径列表。"""
    root = cfg.get("assets_root") or ""
    out = []
    if root and os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            d = os.path.join(root, name)
            if not os.path.isdir(d):
                continue
            if not any(f.startswith("视频-") and f.lower().endswith(".mp4")
                       for f in os.listdir(d)):
                out.append(d)
    return out


def pids(cfg, verbose=False):
    return [p["pid"] for p in scan(cfg, verbose=verbose)]
