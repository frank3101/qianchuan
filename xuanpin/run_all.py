# -*- coding: utf-8 -*-
"""一键全程跑: 选品 -> 素材下载 -> 特效视频 -> 从选品车移除
==========================================
三种用法:
  1) 一键全程:   python run_all.py -n 30
                 先选 30 件新品, 再给这 30 件的商品下素材(视频+主图)并生成特效视频,
                 下载完的商品自动从选品车移除(选品车=还没下素材的待办列表)
  2) 只跑选品:   python process_cards.py -n 30
  3) 只跑素材:   python batch_download.py --from-last      (跑上次选品新增的商品)
                 python batch_download.py                  (跑整张选品表)
                 python batch_download.py --only 3728...    (跑指定商品)
                 python batch_download.py --cart-sync       (只清理选品车: 已下完素材的移出)
"""
import argparse, os, subprocess, sys, time

from paths import APP_DIR
HERE = APP_DIR
sys.path.insert(0, HERE)
import wcommon

PY = sys.executable
XLSX_PATH = os.environ.get("XP_XLSX") or os.path.join(os.path.dirname(HERE), "data", "选品结果.xlsx")
OUT_ROOT = os.environ.get("XP_OUT_ROOT") or os.path.join(os.path.dirname(HERE), "data", "素材")


def step_argv(script, args):
    """源码运行=python xxx.py; 打包成 exe=同一 exe --step xxx.py (exe 内部 dispatch)"""
    if getattr(sys, "frozen", False):
        return [PY, "--step", script] + list(args)
    return [PY, script] + list(args)


def run_step(title, script, args):
    print("\n" + "=" * 72)
    print(f"▶  {title}")
    print("=" * 72, flush=True)
    t0 = time.time()
    # 显式把自己的 stdout(可能是 GUI 的管道)传给子进程, 防止 windowed exe 句柄继承失效
    kw = {}
    try:
        sys.stdout.fileno()
        kw["stdout"] = sys.stdout
        kw["stderr"] = subprocess.STDOUT
    except Exception:
        pass
    rc = subprocess.run(step_argv(script, args), cwd=HERE, **kw).returncode
    print("-" * 72)
    print(f"{'✓' if rc == 0 else '✗'}  {title} 结束  (用时 {time.time() - t0:.0f}s, 退出码 {rc})",
          flush=True)
    return rc


def main():
    ap = argparse.ArgumentParser(
        description="一键全程: 选品 -> 素材下载(+主图) -> 特效视频",
        formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("-n", "--limit", type=int, default=0, help="选品数量: 本次最多新增 N 件 (0=不限)")
    ap.add_argument("-t", "--max-total", type=int, default=0, help="选品表总数达到 N 件就停止 (0=不限)")
    ap.add_argument("--only", default="", help="直接指定商品ID(逗号分隔), 跳过选品只下素材")
    ap.add_argument("--all-excel", action="store_true", help="素材阶段处理整张选品表(默认只处理本次新增)")
    ap.add_argument("--skip-select", action="store_true", help="跳过选品, 只下素材(默认处理本次新增/整表)")
    ap.add_argument("--from-cart", action="store_true",
                    help="配合 --skip-select: 商品来源=百应选品车, 逐个给车里的商品下素材")
    ap.add_argument("--skip-download", action="store_true", help="只选品, 不下素材")
    ap.add_argument("--no-fx", action="store_true", help="下素材时不生成特效视频")
    ap.add_argument("--no-cart-del", action="store_true", help="下载完成后不从选品车移除商品")
    ap.add_argument("--ignore-filters", action="store_true", help="选品时不自动设置/检查筛选条件")
    ap.add_argument("--min-sale", type=int, default=10000, help="月销门槛 (10000=月销≥1w)")
    ap.add_argument("--min-commission", type=int, default=30, help="佣金门槛百分比 (30=≥30%%)")
    ap.add_argument("--source", choices=["auto", "compass", "chanxuan"], default="auto",
                    help="素材下载方式:\n"
                         "  auto     罗盘优先, 配额用尽自动切蝉选 (默认)\n"
                         "  compass  只用罗盘, 配额用尽暂停\n"
                         "  chanxuan 只用蝉选")
    args = ap.parse_args()

    t_all = time.time()
    ids = [x.strip() for x in args.only.split(",") if x.strip()] if args.only else []

    # ---------- 第 1 步: 选品 ----------
    select_executed = False
    if not ids and not args.skip_select:
        sel_cmd = []
        if args.limit:
            sel_cmd += ["-n", str(args.limit)]
        if args.max_total:
            sel_cmd += ["-t", str(args.max_total)]
        if args.ignore_filters:
            sel_cmd += ["--ignore-filters"]
        sel_cmd += ["--min-sale", str(args.min_sale),
                    "--min-commission", str(args.min_commission)]
        rc = run_step(f"第 1 步  选品 (数量 {'不限' if not args.limit else args.limit})",
                      "process_cards.py", sel_cmd)
        if rc == 3:
            print("\n⚠️  选品未执行: 页面上没有检测到筛选条件。")
            print("   请先在选品广场设置好: 月销≥1w、佣金≥30%、流量助推=自动投千川, 再重跑。")
            return 3
        if rc != 0:
            print("\n⚠️  选品步骤失败, 已停止后续步骤。")
            return rc
        select_executed = True
        ids = wcommon.read_last_selected()
    elif args.skip_select and not ids:
        if args.from_cart:
            print("[仅下载素材] 商品来源: 百应选品车 (素材下完自动移出选品车)")
        else:
            ids = wcommon.read_last_selected()
            print(f"[跳过选品] 使用上次选品记录: {len(ids)} 个商品")

    # ---------- 第 2 步: 素材下载 + 特效视频 ----------
    if args.skip_download:
        print(f"\n[跳过素材下载] 本次新增选品 {len(ids)} 个, 已写入选品表与 last_selected.json")
        return 0

    if select_executed and not ids and not args.all_excel:
        print("\n[提示] 本次选品没有新增商品(都已加车/命中违规词), 素材阶段跳过。")
        print("      如需处理整张选品表, 加 --all-excel; 或指定商品 --only 商品ID。")
        return 0

    dl_cmd = []
    if ids and not args.all_excel:
        dl_cmd += ["--only", ",".join(ids), "--from-cart"]   # 先下载本次选品新增, 再自动清空选品车
    elif args.from_cart:
        dl_cmd += ["--from-cart"]
    elif not ids:
        print("\n[提示] 没有本次新增商品, 素材阶段改为处理整张选品表")
    if args.no_fx:
        dl_cmd += ["--no-fx"]
    if args.no_cart_del:
        dl_cmd += ["--no-cart-del"]
    dl_cmd += ["--source", args.source]

    src_label = ("选品车" if "--from-cart" in dl_cmd and "--only" not in dl_cmd else
                 ("整表" if "--only" not in dl_cmd else f"{len(ids)} 个商品+选品车清空"))
    rc = run_step(f"第 2 步  素材下载 + 特效视频 ({src_label}, 来源={args.source})",
                  "batch_download.py", dl_cmd)
    if rc == 4:
        print("\n⏸  罗盘今日视频配额已用完 (每日 200 条), 素材来源=仅罗盘, 已暂停。")
        print("   想用蝉选继续: 把素材下载来源改成「自动」重跑; 明天 0 点配额刷新后也会恢复。")
    elif rc == 5:
        print("\n⏸  第三方原画解析接口额度用尽或卡密失效, 素材下载已暂停。")
        print("   更换/充值卡密后重跑同一条命令即可, 已完成的商品会自动跳过。")
    elif rc != 0:
        print("\n⚠️  素材下载步骤异常退出, 请查看上面的日志。")

    print("\n" + "=" * 72)
    print(f"全部流程结束, 总用时 {time.time() - t_all:.0f}s")
    print("  选品表: " + XLSX_PATH)
    print("  素材目录: " + OUT_ROOT)
    print("=" * 72, flush=True)
    return rc


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已中断")
        sys.exit(130)
