# -*- coding: utf-8 -*-
"""文案批量补货：复制提示词 → 豆包/DeepSeek 生成 → 粘贴回复 → 一键入文案库。

文案入库后，发布/补建流程会优先从文案库取（不再现场调 AI），
用过的自动标记，不会重复发同一条。

命令行用法（在本文件所在目录，即 DyMatrix.exe / copies.db 所在目录）：
    python copy_batch.py export                     # 生成 文案待填表.xlsx + DeepSeek提示词.txt
    python copy_batch.py export --all               # 已有库存文案的商品也列出来
    python copy_batch.py import 文案待填表.xlsx      # 把填好的 Excel 导入文案库
    python copy_batch.py import deepseek回复.txt    # 直接把 DeepSeek 的回复存成 txt 导入
    python copy_batch.py list                       # 看文案库存（各商品备用条数）

界面用法：主界面 → 文案库 → 「复制补货提示词」「粘贴AI回复导入」
（全程剪贴板，不落地文件；命令行导出仍保留备用）。
"""
import json
import os
import re
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ID_RE = re.compile(r"(\d{8,25})")


def _base_dir():
    """程序数据所在目录：打包运行时取 exe 目录；脚本方式跑取本文件目录。"""
    try:
        import app_settings
        return app_settings.app_dir()
    except ImportError:
        return HERE


# ---------------------------------------------------------------- 配置/路径
def load_cfg(cfg_file=None):
    p = cfg_file or os.path.join(_base_dir(), "config.json")
    cfg = {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        pass
    return cfg


def copies_db(cfg):
    d = cfg.get("output_dir") or _base_dir()
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "copies.db")


def _conn(cfg):
    c = sqlite3.connect(copies_db(cfg))
    c.executescript("""
    CREATE TABLE IF NOT EXISTS copies (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        pid        TEXT NOT NULL,
        title      TEXT NOT NULL,
        body       TEXT,
        tag_seeds  TEXT,
        engine     TEXT,
        model      TEXT,
        created_at TEXT,
        used_seq   INTEGER,
        used_vid   TEXT,
        used_at    TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_pid ON copies(pid);
    """)
    return c


# ---------------------------------------------------------------- 商品清单
def _sheet_products(cfg):
    """从选品表读 {pid: 标题}（只读，不改表）。"""
    out = {}
    path = cfg.get("selection_sheet") or ""
    if not path or not os.path.exists(path):
        return out
    try:
        from openpyxl import load_workbook
        wb = load_workbook(path, read_only=True, data_only=True)
        ws = wb.active
        rows = [[("" if v is None else str(v).strip())
                 for v in (r or [])] for r in ws.iter_rows(values_only=True)]
        wb.close()
    except Exception as e:
        print(f"[warn] 选品表读取失败: {e}")
        return out
    if not rows:
        return out
    head = rows[0]
    tcol = next((i for i, c in enumerate(head) if c), 0)
    # 链接列：表头里有 http 就用表头；没有就看前几行数据；再没有按第 2 列
    lcol = next((i for i, c in enumerate(head) if c.startswith("http")), None)
    if lcol is None:
        for r in rows[1:4]:
            lcol = next((i for i, c in enumerate(r) if c.startswith("http")),
                        None)
            if lcol is not None:
                break
    if lcol is None:
        lcol = 1
    for r in rows[1:]:
        if len(r) <= max(tcol, lcol):
            continue
        m = ID_RE.search(r[lcol])
        if m and m.group(1) not in out:
            out[m.group(1)] = r[tcol]
    return out


def _asset_pids(cfg):
    """素材目录里有 视频-x.mp4 的商品编号（这是接下来真正会发布的）。"""
    root = cfg.get("assets_root") or ""
    out = []
    if root and os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            d = os.path.join(root, name)
            if os.path.isdir(d) and ID_RE.fullmatch(name.strip()) and any(
                    f.startswith("视频-") and f.lower().endswith(".mp4")
                    for f in os.listdir(d)):
                out.append(name.strip())
    return out


def stock(cfg):
    """{pid: 未使用条数}"""
    with _conn(cfg) as c:
        return {r[0]: r[1] for r in c.execute(
            "SELECT pid, COUNT(*) FROM copies WHERE used_at IS NULL "
            "GROUP BY pid")}


# ---------------------------------------------------------------- 导出
PROMPT_TMPL = """你是抖音带货文案写手。下面每个商品需要一条抖音视频文案（口播/标题风格）和话题。

【硬性格式要求——逐条检查，错一行程序就认不出来】
1. 每个商品输出一行，一共 {n} 行，格式严格为：
   商品编号|文案标题|话题1 话题2 话题3 话题4 话题5
2. 三段之间用英文竖线 | 分隔；话题之间只用空格；话题不要带 # 号；每个话题 2~6 个字，给 4~8 个。
3. 文案标题 12~28 个字，口语化、有钩子、突出商品卖点；不要写"标题："之类前缀，不要加引号书名号，一行内不要换行。
4. 只输出上面格式的行。不要 markdown 表格边框、不要加序号、不要任何解释或总结。

【商品清单（编号|商品标题）】
{list}
"""


def need_rows(cfg, include_all=False):
    """返回待补文案的 [(pid, 商品标题)]（库存够的不列，--all 强制全列）。"""
    sheet = _sheet_products(cfg)
    have = stock(cfg)
    pids = _asset_pids(cfg) or sorted(sheet)
    rows = []
    for pid in pids:
        if not include_all and have.get(pid):
            continue          # 库里还有备用文案，不用补
        rows.append((pid, sheet.get(pid, "")))
    return rows


def build_prompt(cfg, include_all=False):
    """生成可直接粘给豆包/DeepSeek 的提示词文字。
    返回 (提示词文本, 商品数)；不用补时返回 ("", 0)。"""
    rows = need_rows(cfg, include_all)
    if not rows:
        return "", 0
    listing = "\n".join(f"{pid}|{title}" for pid, title in rows)
    return PROMPT_TMPL.format(n=len(rows), list=listing), len(rows)


def export_sheet(cfg, out_xlsx, include_all=False):
    """生成待填 Excel + DeepSeek 提示词 txt。返回 (xlsx路径, txt路径, 行数)。"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    rows = need_rows(cfg, include_all)
    if not rows:
        return out_xlsx, "", 0

    out_xlsx = os.path.abspath(out_xlsx)
    wb = Workbook()
    ws = wb.active
    ws.title = "文案待填"
    heads = ["商品编号", "商品标题", "文案标题(抖音用,12~28字)", "简介(可空)",
             "话题(4~8个,空格分隔,不带#)"]
    fill = PatternFill("solid", fgColor="DDEBF7")
    for j, h in enumerate(heads, 1):
        c = ws.cell(row=1, column=j, value=h)
        c.font = Font(bold=True)
        c.fill = fill
        c.alignment = Alignment(wrap_text=True, vertical="center")
    for i, (pid, title) in enumerate(rows, 2):
        ws.cell(row=i, column=1, value=pid)
        ws.cell(row=i, column=2, value=title)
        for j in (3, 4, 5):
            ws.cell(row=i, column=j).alignment = Alignment(wrap_text=True)
    ws.column_dimensions["A"].width = 24
    ws.column_dimensions["B"].width = 40
    ws.column_dimensions["C"].width = 36
    ws.column_dimensions["D"].width = 24
    ws.column_dimensions["E"].width = 30
    ws.freeze_panes = "A2"
    wb.save(out_xlsx)

    txt = os.path.join(os.path.dirname(out_xlsx), "DeepSeek提示词.txt")
    listing = "\n".join(f"{pid}|{title}" for pid, title in rows)
    with open(txt, "w", encoding="utf-8") as f:
        f.write(PROMPT_TMPL.format(n=len(rows), list=listing))
    return out_xlsx, txt, len(rows)


# ---------------------------------------------------------------- 解析
_TAG_SPLIT = re.compile(r"[\s,，、/]+")


def _clean_tags(s):
    out = []
    for t in _TAG_SPLIT.split(s or ""):
        t = t.strip().lstrip("#＃").strip()
        if t and t not in out:
            out.append(t)
    return out


def _clean_title(s):
    s = re.sub(r"[*`\"“”「」『』【】\[\]]", "", (s or "")).strip()
    s = re.sub(r"^(标题|文案标题|文案)[：:]\s*", "", s)
    return s.strip(" |｜，。；")


def parse_text(text):
    """从一段文字里解析出 [(pid, 标题, 话题list)]。

    兼容：竖线分隔行、Tab/多空格分隔行、markdown 表格行（| a | b | c |）、
    前后多余的说明文字全部忽略。
    """
    rows, seen = [], set()
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if re.fullmatch(r"[|:\-\s｜]+", line):
            continue                       # markdown 分隔行 |---|---|
        cells = None
        if "|" in line or "｜" in line:
            parts = [p.strip() for p in re.split(r"\||｜", line)]
            parts = [p for p in parts if p != ""]
            if len(parts) >= 2:
                cells = parts
        elif "\t" in line:
            cells = [p.strip() for p in line.split("\t") if p.strip()]
        if cells is None:
            m = re.match(r"^(\d{8,25})\s+(.+)$", line)
            if m:
                cells = [m.group(1), m.group(2)]
        if not cells:
            continue
        pid = ID_RE.search(cells[0])
        if not pid:
            continue                       # 表头或说明行
        pid = pid.group(1)
        title = _clean_title(cells[1]) if len(cells) > 1 else ""
        tags = _clean_tags(cells[2]) if len(cells) > 2 else []
        if not title or pid in seen:
            continue
        seen.add(pid)
        rows.append((pid, title, tags))
    return rows


def _decode_bytes(data):
    """把文件字节流解码成文字，自动识别编码。

    按顺序尝试：BOM → UTF-8 → GB18030（兼容 ANSI/GBK）→ Latin-1，
    取「乱码符 U+FFFD 最少」的结果。这样记事本/WPS 用 ANSI、UTF-8、
    UTF-16 存的 DeepSeek 回复都能正确读出。
    """
    if not data:
        return ""
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", errors="replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    # 无 BOM 的 UTF-16：字节里大量 \x00（英数被拆成 X+00）
    if data.count(0) > len(data) * 0.25:
        cands = []
        nul_odd = sum(1 for i in range(1, len(data), 2) if data[i] == 0)
        nul_even = sum(1 for i in range(0, len(data), 2) if data[i] == 0)
        order = (["utf-16-le", "utf-16-be"] if nul_odd >= nul_even
                 else ["utf-16-be", "utf-16-le"])
        for enc in order:
            cands.append(data.decode(enc, errors="replace"))
        return min(cands, key=lambda t: t.count("\ufffd"))
    # 合法 UTF-8 / 合法 GB18030 直接采用（严格解码成功优先）
    for enc in ("utf-8", "gb18030"):
        try:
            return data.decode(enc, errors="strict")
        except (UnicodeDecodeError, ValueError):
            pass
    # 都不合法才用替换解码，取乱码符最少的
    cands = [data.decode(e, errors="replace")
             for e in ("utf-8", "gb18030", "latin-1")]
    return min(cands, key=lambda t: t.count("\ufffd"))


def read_table(path):
    """读 .xlsx（按表头找列）或 .txt/.md（按行解析）。返回 [(pid,标题,话题)]"""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".txt", ".md", ".log"):
        with open(path, "rb") as f:
            text = _decode_bytes(f.read())
        rows = parse_text(text)
        bad = sum(1 for _, t, _ in rows if "\ufffd" in t)
        if rows and bad == len(rows):
            raise ValueError(
                "文件解码后全是乱码，编码不支持。\n"
                "请用记事本打开这个 txt，「另存为」时把编码选成 "
                "「UTF-8」再重新导入。")
        return rows
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    data = [[("" if v is None else str(v).strip())
             for v in (r or [])] for r in ws.iter_rows(values_only=True)]
    wb.close()
    head_i, col = None, {}
    for i, r in enumerate(data[:5]):
        joined = "|".join(r)
        if "编号" in joined or "标题" in joined:
            head_i = i
            for j, c in enumerate(r):
                c = c or ""
                if ("编号" in c or c.lower() == "pid") and "p" not in col:
                    col["pid"] = j
                elif ("文案标题" in c or c == "标题") and "title" not in col:
                    col["title"] = j
                elif "话题" in c and "tags" not in col:
                    col["tags"] = j
            break
    if head_i is None:
        head_i = -1
        col = {"pid": 0, "title": 1, "tags": 2}     # 没表头就按默认列序
    rows = []
    for r in data[head_i + 1:]:
        if len(r) <= max(col.values()):
            continue
        m = ID_RE.search(r[col["pid"]])
        if not m:
            continue
        rows.append((m.group(1), _clean_title(r[col["title"]]),
                     _clean_tags(r[col["tags"]])
                     if "tags" in col else []))
    return rows


# ---------------------------------------------------------------- 导入
def import_rows(cfg, rows, dry=False):
    """把 [(pid, 标题, 话题)] 写入文案库。返回 (成功, 空标题跳过, 明细)"""
    ok, skip, detail = 0, 0, []
    c = _conn(cfg)
    try:
        for pid, title, tags in rows:
            if "\ufffd" in title or any("\ufffd" in t for t in tags):
                skip += 1
                detail.append(f"  跳过 {pid}：标题/话题是乱码"
                              "（导入文件编码不对，已拒收）")
                continue
            if not title:
                skip += 1
                detail.append(f"  跳过 {pid}：文案标题为空")
                continue
            detail.append(f"  {pid}  {title[:30]}"
                          + (f"  #{' #'.join(tags[:4])}" if tags else ""))
            if not dry:
                c.execute(
                    "INSERT INTO copies(pid,title,body,tag_seeds,engine,"
                    "model,created_at) VALUES(?,?,?,?,?,?,?)",
                    (str(pid), title, "",
                     json.dumps(tags, ensure_ascii=False),
                     "deepseek", "手动导入",
                     time.strftime("%Y-%m-%d %H:%M:%S")))
            ok += 1
        if not dry:
            c.commit()
    finally:
        c.close()
    return ok, skip, detail


# ---------------------------------------------------------------- 库存查看
def garbled_rows(cfg):
    """找出库里带乱码（U+FFFD）的文案，返回 [(id, pid, title)]。"""
    with _conn(cfg) as c:
        return [(r[0], r[1], r[2]) for r in c.execute(
            "SELECT id, pid, title FROM copies ORDER BY id")
            if "\ufffd" in (r[2] or "")]


def purge_garbled(cfg):
    """删除库里所有乱码文案，返回删除条数。"""
    rows = garbled_rows(cfg)
    if not rows:
        return 0
    c = _conn(cfg)
    try:
        c.executemany("DELETE FROM copies WHERE id=?",
                      [(r[0],) for r in rows])
        c.commit()
    finally:
        c.close()
    return len(rows)


def cmd_list(cfg):
    with _conn(cfg) as c:
        unused = {r[0]: r[1] for r in c.execute(
            "SELECT pid, COUNT(*) FROM copies WHERE used_at IS NULL "
            "GROUP BY pid")}
        total = c.execute("SELECT COUNT(*) FROM copies").fetchone()[0]
        used = c.execute(
            "SELECT COUNT(*) FROM copies WHERE used_at IS NOT NULL"
        ).fetchone()[0]
    print(f"文案库: {copies_db(cfg)}")
    print(f"共 {total} 条（备用 {sum(unused.values())} / 已用 {used}）")
    pids = _asset_pids(cfg)
    if pids:
        print("素材目录里的商品（备用条数）：")
        for p in pids:
            mark = "" if unused.get(p) else "   ← 没库存，发布时会现场调 AI"
            print(f"  {p}  {unused.get(p, 0)} 条{mark}")
    no_stock = [p for p in unused if p not in pids]
    if no_stock:
        print(f"不在素材目录的商品也有库存：{len(no_stock)} 个"
              f"（共 {sum(unused[p] for p in no_stock)} 条备用）")


# ---------------------------------------------------------------- 命令行
def main():
    import argparse
    ap = argparse.ArgumentParser(description="文案批量补货（DeepSeek 流水线）")
    ap.add_argument("cmd", choices=["export", "import", "list"])
    ap.add_argument("file", nargs="?", help="import: 待导入的 xlsx/txt 文件")
    ap.add_argument("-o", "--out", default="文案待填表.xlsx",
                    help="export: 输出的 Excel 路径")
    ap.add_argument("--all", action="store_true",
                    help="export: 已有库存的商品也列出来")
    ap.add_argument("--dry", action="store_true",
                    help="import: 只解析预览，不写库")
    a = ap.parse_args()
    cfg = load_cfg()
    if a.cmd == "list":
        cmd_list(cfg)
    elif a.cmd == "export":
        xlsx, txt, n = export_sheet(cfg, a.out, include_all=a.all)
        if not n:
            print("没有需要补文案的商品（库存都够），--all 可强制全部列出")
            return
        print(f"已生成 {n} 个商品的待填表：\n  {xlsx}\n  {txt}")
        print("下一步：打开提示词 txt 全选复制 → 粘给 DeepSeek → "
              "把回复整段存成 txt 或粘进 Excel → python copy_batch.py import <文件>")
    else:
        if not a.file:
            sys.exit("用法：python copy_batch.py import <xlsx/txt文件>")
        rows = read_table(a.file)
        ok, skip, detail = import_rows(cfg, rows, dry=a.dry)
        print(f"解析到 {len(rows)} 条：")
        for d in detail[:40]:
            print(d)
        if len(detail) > 40:
            print(f"  … 还有 {len(detail) - 40} 条")
        if a.dry:
            print("（dry 预览，未写库）")
        else:
            print(f"已导入 {ok} 条，跳过 {skip} 条 → {copies_db(cfg)}")


if __name__ == "__main__":
    main()
