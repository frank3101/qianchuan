# -*- coding: utf-8 -*-
"""今日数据统计：每个账号 今天发了几条特效视频、建了几个千川计划、
千川计划里上传了多少条素材视频（不含特效视频）。

数据来源（全部本地，不联网）：
  ledger.db  run_log   —— step1_publish 成功=已发作品；step2_*_plan 成功=千川计划
  accounts.json        —— 账号序号/昵称
  素材目录              —— 计划记录里没写条数时，按商品目录里 视频-x 的数量补算
  last_publish.json    —— 台账没写成功的兜底（旧数据）
"""
import json
import os
import re
import sqlite3
import time

try:
    import app_settings
    BASE = app_settings.app_dir()
except ImportError:
    BASE = os.path.dirname(os.path.abspath(__file__))

STEP_LABEL = {
    "step1_publish": "抖音发布",
    "step1_image_publish": "图文发布",
    "step1_card_publish": "知识卡发布",
    "step1_real_publish": "实拍发布",
    "step2_publish_plan": "千川建计划",
    "step2_plan": "千川建计划",
    "step2_qianchuan": "千川建计划",
    "step2_pause_plan": "暂停计划",
    "step3_hide_video": "设私密",
}

# 「素材10条」「素材视频=10」「素材视频=10条」都能认
_QC_VID_RE = re.compile(r"素材(?:视频)?\s*[=＝]?\s*(\d+)\s*条")

# 「已设私密 共1个」——隐藏（设私密）成功时记的条数
_HIDE_N_RE = re.compile(r"已设私密\s*共(\d+)个")


def _pid_of(cfg, detail):
    """从记录里找出商品编号：优先「商品=xxx」，否则取素材目录里真实存在的那个号"""
    m = re.search(r"商品\s*[=＝]\s*(\d{15,20})", detail or "")
    if m:
        return m.group(1)
    root = cfg.get("assets_root") or ""
    for cand in re.findall(r"\d{15,20}", detail or ""):
        if root and os.path.isdir(os.path.join(root, cand)):
            return cand
    return ""


def db_path(cfg):
    p = cfg.get("db_file") or "ledger.db"
    return p if os.path.isabs(p) else os.path.join(BASE, p)


def _accounts():
    try:
        with open(os.path.join(BASE, "accounts.json"), encoding="utf-8") as f:
            return [a for a in json.load(f) if isinstance(a, dict)]
    except Exception:
        return []


def _video_count(cfg, pid):
    """商品目录里 视频-x.mp4 的条数"""
    try:
        d = os.path.join(cfg.get("assets_root") or "", str(pid))
        return sum(1 for f in os.listdir(d)
                   if f.startswith("视频-") and f.lower().endswith(".mp4"))
    except Exception:
        return 0


def today(cfg, day=None):
    """返回 {'day','accounts':[...],'total':{...},'details':[...]}"""
    day = day or time.strftime("%Y-%m-%d")
    accs = _accounts()
    names = {a.get("seq"): (a.get("nickname") or a.get("name") or f"账号{a.get('seq')}")
             for a in accs}
    seqs = [a.get("seq") for a in accs] or [1]

    per = {s: {"seq": s, "name": names.get(s, f"账号{s}"),
               "fx_count": 0, "plan_count": 0, "qc_videos": 0, "hide_count": 0,
               "exists_count": 0,
               "last_ts": "", "vids": []} for s in seqs}
    details = []

    p = db_path(cfg)
    rows = []
    if os.path.exists(p):
        try:
            c = sqlite3.connect(p)
            c.row_factory = sqlite3.Row
            rows = [dict(r) for r in c.execute(
                "SELECT ts,seq,step,ok,detail FROM run_log "
                "WHERE ts LIKE ? ORDER BY id ASC", (day + "%",))]
            c.close()
        except Exception:
            rows = []

    for r in rows:
        seq = r.get("seq")
        st = (r.get("step") or "").strip()
        ok = int(r.get("ok") or 0)
        det = r.get("detail") or ""
        rec = per.setdefault(seq, {"seq": seq, "name": names.get(seq, f"账号{seq}"),
                                   "fx_count": 0, "plan_count": 0, "qc_videos": 0, "hide_count": 0,
                                   "exists_count": 0,
                                   "last_ts": "", "vids": []})
        rec["last_ts"] = max(rec["last_ts"], r.get("ts") or "")
        details.append({"ts": r.get("ts"), "seq": seq,
                        "name": rec["name"], "step": STEP_LABEL.get(st, st),
                        "ok": bool(ok), "detail": det})

        if not ok:
            continue
        if st in ("step1_publish", "step1_image_publish"):
            if "[演练]" in det or "未点发布" in det:   # 演练不算真发
                continue
            rec["fx_count"] += 1
            m = re.search(r"vid=(\d+)", det)
            if m:
                rec["vids"].append(m.group(1))
        elif st.startswith("step2") and ("publish_plan" in st or st in
                                         ("step2_plan", "step2_qianchuan")):
            rec["plan_count"] += 1
            # 计划已存在（添加商品时提示已存在、跳过创建）：单独计数
            if "已存在跳过创建" in det:
                rec["exists_count"] += 1
            m = _QC_VID_RE.search(det)
            if m:
                rec["qc_videos"] += int(m.group(1))
            else:                       # 旧记录没写条数：按商品目录里的素材视频数补
                pid = _pid_of(cfg, det)
                if pid:
                    rec["qc_videos"] += _video_count(cfg, pid)
        elif st == "step2_pause_plan":
            pass   # 暂停数统计已按用户要求移除（2026-11-10）
        elif st == "step3_hide_video":
            # 抖音作品隐藏数（隐藏的特效视频）：成功=已设私密；
            # 「作品tab未找到（可能已私密）」最终状态也是隐藏，一并计入
            m = _HIDE_N_RE.search(det)
            if m:
                rec["hide_count"] += int(m.group(1))
            elif "未找到" in det or "已私密" in det:
                rec["hide_count"] += 1

    # 台账没记到的：用 last_publish.json 兜底（同一天、同账号）
    try:
        lp = json.load(open(os.path.join(BASE, "last_publish.json"), encoding="utf-8"))
    except Exception:
        lp = []
    for x in lp if isinstance(lp, list) else []:
        ts = str(x.get("ts") or "")
        if not ts.startswith(day):
            continue
        seq = x.get("seq")
        rec = per.setdefault(seq, {"seq": seq, "name": names.get(seq, f"账号{seq}"),
                                   "fx_count": 0, "plan_count": 0, "qc_videos": 0, "hide_count": 0,
                                   "exists_count": 0,
                                   "last_ts": "", "vids": []})
        if x.get("vid") and x["vid"] not in rec["vids"]:
            rec["fx_count"] += 1
            rec["vids"].append(x["vid"])
            rec["last_ts"] = max(rec["last_ts"], ts)

    # 没有账号文件时，把台账里出现过的 seq 也列出来
    out_rows = [per[k] for k in sorted(per, key=lambda x: (x is None, x))]
    total = {
        "fx_count": sum(r["fx_count"] for r in out_rows),
        "plan_count": sum(r["plan_count"] for r in out_rows),
        "qc_videos": sum(r["qc_videos"] for r in out_rows),
        "hide_count": sum(r["hide_count"] for r in out_rows),
        "exists_count": sum(r["exists_count"] for r in out_rows),
    }
    for r in out_rows:
        r["vids"] = list(dict.fromkeys(r["vids"]))
        r["vid_count"] = len(r["vids"])
    return {"day": day, "accounts": out_rows, "total": total, "details": details}


def brief(cfg, day=None):
    """命令行用的一行摘要"""
    d = today(cfg, day)
    t = d["total"]
    return (f"{d['day']}  特效视频 {t['fx_count']} 条 · 千川计划 {t['plan_count']} 个 · "
            f"千川素材视频 {t['qc_videos']} 条（不含特效） · 隐藏作品 {t['hide_count']} 条")


def report(cfg, day=None):
    """命令行用：打印统计表"""
    d = today(cfg, day)
    print(brief(cfg, day))
    rows = [r for r in d["accounts"]
            if r["fx_count"] or r["plan_count"] or r["qc_videos"]
            or r.get("hide_count")]
    print(f"{'账号':<18}{'特效视频':>10}{'千川计划':>10}{'千川素材视频':>14}"
          f"{'隐藏作品':>10}{'最近动作':>20}")
    for r in (rows or []):
        print(f"{str(r['name'])[:16]:<18}{r['fx_count']:>10}{r['plan_count']:>10}"
              f"{r['qc_videos']:>14}{r.get('hide_count', 0):>10}"
              f"{(r['last_ts'] or '-')[-8:]:>20}")
    if not rows:
        print("  今天还没有任何账号发过作品/建过计划")
    if d["details"]:
        print("\n今日明细：")
        for x in d["details"][-20:]:
            flag = "OK " if x["ok"] else "FAIL"
            print(f"  {x['ts'][-8:]} {x['name'][:10]:<12}{flag} {x['step']:<8}"
                  f" {str(x['detail'])[:70]}")


if __name__ == "__main__":
    import app_settings
    import sys
    cfg = app_settings.load_config()
    report(cfg, sys.argv[1] if len(sys.argv) > 1 else None)
