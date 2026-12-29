# -*- coding: utf-8 -*-
"""Agnes 密钥池图生图（AI 重绘商品图）—— 用于图文作品发布。

来源：影刀脚本 agnes_keypool_img2img 移植（去掉 xbot 依赖）。
- 输入：商品原主图（保留原图不动）
- 输出：<商品目录>/ai_images/ 下的 AI 重绘变体（不同场景/角度/光线/道具）
- 密钥池：多密钥轮询，429 冷却、401/403 或额度不足禁用、5xx/网络异常换 key 重试
- 复用：生成后写 _manifest.json，原图/参数没变且文件齐全时直接复用，不重复扣费
"""
import ast
import base64
import hashlib
import io
import json
import os
import random
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Dict, List, Tuple

import requests

AI_DIR_NAME = "ai_images"
MANIFEST_NAME = "_manifest.json"
IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp")


# ---------------------------------------------------------------- 原图定位
def find_main_image(prod_dir, pid):
    """商品原主图路径（pid.jpg 优先），找不到返回 None。只在商品根目录找，
    不会把 ai_images/ 里生成图当原图。"""
    if not prod_dir or not os.path.isdir(prod_dir):
        return None
    stem = str(pid or os.path.basename(prod_dir.rstrip("/\\")))
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        p = os.path.join(prod_dir, stem + ext)
        if os.path.isfile(p) and os.path.getsize(p) > 0:
            return p
    for f in sorted(os.listdir(prod_dir)):
        p = os.path.join(prod_dir, f)
        if os.path.isfile(p) and f.lower().endswith(IMG_EXTS):
            return p
    return None


def ai_image_dir(prod_dir):
    return os.path.join(prod_dir, AI_DIR_NAME)


def _manifest_path(prod_dir):
    return os.path.join(ai_image_dir(prod_dir), MANIFEST_NAME)


def _load_manifest(prod_dir):
    try:
        with open(_manifest_path(prod_dir), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _abs_image_paths(prod_dir, names):
    d = ai_image_dir(prod_dir)
    out = []
    for n in names or []:
        p = n if os.path.isabs(str(n)) else os.path.join(d, str(n))
        if os.path.isfile(p) and os.path.getsize(p) > 0:
            out.append(os.path.normpath(p))
    return out


def _img_fingerprint(path):
    try:
        st = os.stat(path)
        return {"name": os.path.basename(path), "mtime": int(st.st_mtime),
                "size": int(st.st_size)}
    except OSError:
        return {}


def _params_of(ia, count, prompt):
    return {
        "api_base": (str(ia.get("api_base") or "").strip().rstrip("/")
                     or "https://api.agnes-ai.cn/v1"),
        "model": str(ia.get("model") or "").strip() or "agnes-image-2.5-flash",
        "size": str(ia.get("size") or "").strip() or "1080x1920",
        "prompt": str(prompt if prompt is not None else (ia.get("prompt") or "")).strip(),
        "gen_count": int(count),
    }


def _load_batches(prod_dir):
    """读取 {sig, batches} 结构；旧版清单（只有一套 images）转成 legacy 批次，
    不再分配给任何账号（不知道当年是哪个号用过，避免重复图）。"""
    man = _load_manifest(prod_dir)
    batches = man.get("batches")
    if not isinstance(batches, list):
        batches = []
        imgs = man.get("images") or []
        if imgs:
            batches = [{
                "id": "legacy",
                "images": list(imgs),
                "seqs": ["legacy"],
                "sig": man.get("sig") or {},
                "created_at": man.get("updated_at") or "",
            }]
    return man, batches


def _batch_paths(prod_dir, batch):
    return _abs_image_paths(prod_dir, batch.get("images") or [])


def _next_batch_id(prod_dir, batches):
    used = {str(b.get("id")) for b in batches}
    i = 1
    while True:
        bid = "b%d" % i
        if bid not in used and not os.path.exists(
                os.path.join(ai_image_dir(prod_dir), bid)):
            return bid
        i += 1


def _save_manifest(prod_dir, man, verbose=True):
    try:
        os.makedirs(ai_image_dir(prod_dir), exist_ok=True)
        tmp = _manifest_path(prod_dir) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(man, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _manifest_path(prod_dir))
        return True
    except Exception as e:
        if verbose:
            print(f"    [AI图] 清单写入失败（不影响发布）: {e}")
        return False


def _file_sha256(path):
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except Exception:
        return ""


def _all_image_hashes(ai_dir, exclude_dir=None):
    """ai_images/ 下所有已有 AI 图文件的 sha256 集合（夜间新图去重校验用）。
    exclude_dir：本次新生成的批次目录，不参与比对。"""
    out = set()
    if not os.path.isdir(ai_dir):
        return out
    ex = (os.path.normcase(os.path.abspath(exclude_dir))
          if exclude_dir else None)
    for root, dirs, files in os.walk(ai_dir):
        if ex:
            dirs[:] = [d for d in dirs
                       if os.path.normcase(os.path.abspath(
                           os.path.join(root, d))) != ex]
        for f in files:
            if not f.lower().endswith(IMG_EXTS):
                continue
            h = _file_sha256(os.path.join(root, f))
            if h:
                out.add(h)
    return out


def ensure_ai_images(cfg, prod_dir, pid, count=None, prompt=None,
                     regenerate=False, verbose=True, seq=None,
                     night=False, dedupe_retries=2):
    """确保该商品有可用的 AI 重绘图片，返回图片绝对路径列表（并发安全）。

    并发发布时多个账号可能同时给同一个商品生图：按商品目录加跨进程文件锁，
    让「读清单 → 选/分配批次号 → 生成 → 写清单」串行，避免抢同一个批次号
    互相覆盖；不同商品互不阻塞。其余参数含义见 _ensure_ai_images_impl。
    """
    from flock_util import file_lock
    adir = ai_image_dir(os.path.abspath(prod_dir))
    with file_lock(os.path.join(adir, ".ensure.lock"), timeout=900):
        return _ensure_ai_images_impl(
            cfg, prod_dir, pid, count=count, prompt=prompt,
            regenerate=regenerate, verbose=verbose, seq=seq,
            night=night, dedupe_retries=dedupe_retries)


def _ensure_ai_images_impl(cfg, prod_dir, pid, count=None, prompt=None,
                           regenerate=False, verbose=True, seq=None,
                           night=False, dedupe_retries=2):
    """确保该商品有可用的 AI 重绘图片，返回图片绝对路径列表。

    - 原主图不动；AI 图存 <prod_dir>/ai_images/<批次>/，一套图一个子目录
    - seq 给了时按账号隔离批次：每个账号首次发某商品生成自己的一套；
      同账号再次发布复用自己那套（不重复扣费）；不同账号不共用同一批图
    - night=True（夜间补健康分图文）：强制生成全新批次、永不复用已有批次，
      批次标 night（白天也不会复用）；新图做 sha256 去重校验——与 ai_images/
      下所有历史图、以及批次内彼此都不能字节相同，重复就重试，重试仍重复
      直接报错不发布，确保夜间图文绝不重复。
    - seq=None（旧调用/测试）时沿用最近一套可用图
    - 原图/提示词/模型/尺寸/张数任一变 → 参数指纹变化，旧批次不再匹配
    - cfg["image_ai"] 提供密钥池与参数；未配置密钥时报错（让上层跳过/记录失败）
    """
    ia = dict((cfg or {}).get("image_ai") or {})
    if ia.get("enabled") is False:
        raise RuntimeError("商品图 AI 未启用（设置 → 商品图 AI）")
    try:
        n = int(count if count is not None else ia.get("gen_count", 4))
    except Exception:
        n = 3
    n = max(1, min(9, n))
    prod_dir = os.path.abspath(prod_dir)
    orig = find_main_image(prod_dir, pid)
    if not orig:
        raise RuntimeError(f"商品主图缺失，无法 AI 生成商品图: {prod_dir}")

    # 人物出镜模式：off=纯商品静物；hand=手部试用；person=真人侧身/背影试用
    person_mode = "person"
    try:
        import image_prompt_gen
        person_mode = image_prompt_gen.normalize_person_mode(ia.get("person_mode") or "person")
    except Exception:
        person_mode = "person"

    params = _params_of(ia, n, prompt)
    if person_mode != "off":
        # 只有开启人物出镜才写进参数指纹：切换模式自动换批次，切回 off 仍能复用旧的纯商品批次
        params["person_mode"] = person_mode
    sig = {"source": _img_fingerprint(orig), "params": params}
    ai_dir = ai_image_dir(prod_dir)
    man, batches = _load_batches(prod_dir)

    def _usable(b):
        # 夜间批次（night=True）永不复用；night 模式也不复用任何已有批次
        if night or b.get("night"):
            return False
        # 旧版批次（没有 prompt_source：用老固定模板出的图，变动性低）不再复用，
        # 下次发布自动按新逻辑（每张独立自动提示词）重新生成一套
        if not b.get("prompt_source"):
            return False
        return (b.get("sig") or {}) == sig and len(_batch_paths(prod_dir, b)) >= n

    chosen = None
    dirty = False
    if not regenerate and not night:
        usable = [b for b in batches if _usable(b)]
        if seq is not None:
            sseq = str(seq)
            for b in reversed(usable):
                if any(str(x) == sseq for x in (b.get("seqs") or [])):
                    chosen = b
                    break
            if chosen is None:
                for b in usable:
                    if not (b.get("seqs") or []):
                        chosen = b
                        b["seqs"] = [seq]
                        dirty = True
                        break
        elif usable:
            chosen = usable[-1]
        if chosen is not None:
            picked = _batch_paths(prod_dir, chosen)[:n]
            if verbose:
                who = f"（账号{seq}）" if seq is not None else ""
                print(f"    [AI图] 复用批次 {chosen.get('id', '?')}{who}："
                      f"{len(picked)} 张 {[os.path.basename(p) for p in picked]}")
            if dirty:
                man["batches"] = batches
                _save_manifest(prod_dir, man, verbose)
            return picked

    keys = ia.get("api_keys")
    if isinstance(keys, (list, tuple)):
        keys = "\n".join(str(x) for x in keys)
    if not str(keys or "").strip():
        raise RuntimeError("未配置 Agnes 商品图 AI 密钥（设置 → 商品图 AI → API Key）")

    custom_prompt = params["prompt"]
    auto_prompt = ia.get("auto_prompt", True)
    if isinstance(auto_prompt, str):
        auto_prompt = auto_prompt.strip().lower() not in ("0", "false", "no", "off", "")
    # 这个商品历史上用过的画面描述（新批次自动避开，越用越不重复）
    hist = [str(x) for x in (man.get("prompt_history") or []) if str(x or "").strip()]
    say = print if verbose else (lambda *a, **k: None)

    attempts_total = (max(0, int(dedupe_retries)) + 1) if night else 1
    last_dup = ""
    prompt_items = []
    prompt_source = "custom" if custom_prompt else "builtin"
    for attempt in range(1, attempts_total + 1):
        bid = _next_batch_id(prod_dir, batches)
        out_dir = os.path.join(ai_dir, bid)
        os.makedirs(out_dir, exist_ok=True)
        if verbose:
            who = f"（账号{seq}）" if seq is not None else ""
            extra = (f" 去重重试第{attempt}/{attempts_total}次"
                     if night and attempt > 1 else "")
            print(f"    [AI图] 生成新批次 {bid}{who}{extra}：{n} 张变体"
                  f"（{params['model']} / {params['size']}）"
                  f" 原图={os.path.basename(orig)}…")

        # ---- 每次生成自动出 n 条互不相同的提示词（文本模型现写场景，失败用内置模板）----
        prompt_items = []
        prompt_source = "custom" if custom_prompt else "builtin"
        if not custom_prompt:
            if auto_prompt:
                try:
                    import image_prompt_gen
                    prompt_items = image_prompt_gen.build_prompts(
                        cfg, prod_dir, pid, n, avoid=hist, log=say,
                        person=person_mode)
                    prompt_source = ("ai" if any(x.get("source") == "ai"
                                                 for x in prompt_items)
                                     else "builtin")
                except Exception as e:
                    say(f"    [AI提示词] 自动生成失败（{str(e)[:140]}），改用内置模板")
                    prompt_items = []
            if not prompt_items:
                try:
                    import image_prompt_gen
                    prompt_items = image_prompt_gen.builtin_prompts(
                        n, avoid=hist, person_mode=person_mode)
                except Exception as e:
                    say(f"    [AI提示词] 内置模板不可用（{e}）")
                    prompt_items = []
            # 重试/后续批次都避开这次用过的画面
            hist = hist + [x["desc"] for x in prompt_items if x.get("desc")]
            if prompt_items:
                nperson = sum(1 for x in prompt_items if x.get("person"))
                say(f"    [AI提示词] 本批 {len(prompt_items)} 条互不相同"
                    f"（来源：{'文本模型' if prompt_source == 'ai' else '内置模板'}"
                    + (f"；人物出镜 {nperson} 张" if nperson else "") + "）：")
                for i, x in enumerate(prompt_items, 1):
                    tag = " [人物出镜]" if x.get("person") else ""
                    say(f"      {i}. {x['desc'][:72]}{tag}")
        prompts_arg = [x["prompt"] for x in prompt_items] if prompt_items else None

        t0 = time.time()
        result, raw_paths = agnes_keypool_img2img(
            api_keys=keys,
            image_list=[orig],
            output_dir=out_dir,
            prompt=custom_prompt,
            prompts=prompts_arg,
            model=params["model"],
            size=params["size"],
            gen_count=n,
            api_base=params["api_base"],
            max_retries=int(ia.get("max_retries", 4) or 4),
            concurrency=int(ia.get("concurrency", 2) or 1),
            timeout=int(ia.get("timeout", 180) or 180),
        )
        paths = []
        for p in (raw_paths or []):
            p2 = os.path.join(out_dir, os.path.basename(p))
            if os.path.isfile(p2) and os.path.getsize(p2) > 0:
                paths.append(p2)
        if not paths:  # 兜底：按批次内实际文件找
            paths = [os.path.join(out_dir, f) for f in sorted(os.listdir(out_dir))
                     if f.lower().endswith(IMG_EXTS)
                     and os.path.getsize(os.path.join(out_dir, f)) > 0]
        if not paths:
            err = (result or {}).get("error") or "未知错误"
            raise RuntimeError(f"Agnes 生成商品图失败: {str(err)[:300]}")
        if len(paths) < n:
            # 429 限流/部分失败时绝不发布少图作品：要求图文固定 n 张，缺一张就整批作废
            err = (result or {}).get("error") or ""
            raise RuntimeError(
                f"Agnes 生成商品图不足：仅成功 {len(paths)}/{n} 张"
                + (f"（{str(err)[:160]}）" if err else "")
                + "，已放弃该批次，稍后重试（不会发布缺图作品）")
        if night:
            # 硬校验：新图不能与任何历史 AI 图字节相同，批次内部也不能有重复图
            old_hashes = _all_image_hashes(ai_dir, exclude_dir=out_dir)
            hashes = [_file_sha256(p) for p in paths]
            good = [h for h in hashes if h]
            dup_inner = len(set(good)) < len(paths)
            dup_old = bool(set(good) & old_hashes)
            if dup_inner or dup_old:
                reasons = []
                if dup_inner:
                    reasons.append("批次内有重复图")
                if dup_old:
                    reasons.append("与已有 AI 图完全相同")
                last_dup = "、".join(reasons)
                shutil.rmtree(out_dir, ignore_errors=True)
                if verbose:
                    print(f"    [AI图] 夜间去重校验未通过（{last_dup}），"
                          + (f"将重新生成（第{attempt}/{attempts_total}次）…"
                             if attempt < attempts_total
                             else f"已重试{attempts_total}次仍重复，拒绝使用重复图"))
                if attempt < attempts_total:
                    continue
                raise RuntimeError(
                    f"夜间 AI 图去重校验失败（重试{attempts_total}次仍重复："
                    f"{last_dup}），为防重复发布已中止")
        break

    rel_names = [os.path.relpath(p, ai_dir).replace("\\", "/") for p in paths]
    elapsed = round(time.time() - t0, 1)
    # 每张成品图用了哪条提示词（按文件名对应，失败图不记）
    prompt_map = {}
    if prompt_items:
        by_base = {}
        for r in ((result or {}).get("results") or []):
            if r.get("status") == "成功" and r.get("output_path") and r.get("prompt"):
                by_base[os.path.basename(r["output_path"])] = r["prompt"]
        for p in paths:
            pr = by_base.get(os.path.basename(p), "")
            if pr:
                prompt_map[os.path.basename(p)] = pr
    batch = {
        "id": bid,
        "images": rel_names,
        "seqs": ([seq] if seq is not None else []),
        "sig": sig,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed": elapsed,
        "ok": len(paths), "fail": max(0, n - len(paths)),
        "prompt_source": prompt_source,
        "person_mode": person_mode,
        "prompts": prompt_map,
    }
    if night:
        batch["night"] = True
    batches.append(batch)
    man = dict(man or {})
    hist_all = list(man.get("prompt_history") or [])
    for x in prompt_items:
        d = str(x.get("desc") or "").strip()
        if d and d not in hist_all:
            hist_all.append(d)
    man.update({
        "pid": str(pid),
        "sig": sig,
        "images": rel_names,          # 兼容旧字段 = 最近生成的批次
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed": elapsed,
        "ok": len(paths), "fail": max(0, n - len(paths)),
        "batches": batches,
        "prompt_history": hist_all[-400:],
    })
    _save_manifest(prod_dir, man, verbose)
    if verbose:
        print(f"    [AI图] 批次 {bid} 完成 {len(paths)}/{n} 张，耗时 {elapsed}s："
              f"{[os.path.basename(p) for p in paths]}")
    return paths


# ---------------------------------------------------------------- 密钥池图生图
def agnes_keypool_img2img(api_keys, image_list, output_dir, prompt: str = "",
                          model: str = "agnes-image-2.5-flash", size: str = "1024x1024",
                          gen_count: int = 1,
                          api_base: str = "https://api.agnes-ai.cn/v1",
                          max_retries: int = 4, concurrency: int = 1,
                          timeout: int = 180, prompts=None) -> Tuple[Dict, List[str]]:
    """Agnes 密钥池批量图生图（原影刀函数核心逻辑）。

    提示词优先级：
      1. prompts 列表（每张变体一条独立提示词，带货图文自动生成用这个，差异最大）；
      2. prompt 自定义提示词（所有变体共用）；
      3. 都没有 → 内置多样化模板（场景/视角/光线/道具/色调 独立随机组合）。
    返回 (result, image_paths)：result 含 ok/status/total/input_count/gen_count/
    success_count/fail_count/results/key_stats/error；image_paths 为成功保存的图片路径。
    """
    result = {
        "ok": False, "status": "失败", "total": 0, "input_count": 0,
        "gen_count": 1, "success_count": 0, "fail_count": 0,
        "results": [], "key_stats": [], "error": "",
    }
    try:
        # ---------- 【0】环境准备：清理系统代理 ----------
        for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                   "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
            os.environ.pop(_k, None)
        os.environ["NO_PROXY"] = "*"
        os.environ["no_proxy"] = "*"
        _tls = threading.local()

        def _get_session():
            s = getattr(_tls, "sess", None)
            if s is None:
                s = requests.Session()
                s.trust_env = False
                _tls.sess = s
            return s

        # ---------- 【1】参数解析与密钥池 ----------
        def _as_items(raw):
            if isinstance(raw, (list, tuple, set)):
                return [str(x) for x in raw]
            if raw is None:
                return []
            text = str(raw).strip()
            if not text:
                return []
            if text[0] in "[(" and text[-1] in "])":
                quoted = re.findall(r'"([^"]*)"|\'([^\']*)\'', text)
                if quoted:
                    vals = [(a or b) for a, b in quoted]
                    if vals:
                        return vals
                try:
                    val = ast.literal_eval(text)
                    if isinstance(val, (list, tuple, set)):
                        return [str(x) for x in val]
                except Exception:
                    pass
            return [text]

        def _split_lines(raw):
            items = []
            for chunk in _as_items(raw):
                for line in chunk.replace("\r", "\n").split("\n"):
                    line = line.strip()
                    if line and not line.startswith("#"):
                        items.append(line)
            return items

        def _parse_keys(raw):
            keys = []
            for line in _split_lines(raw):
                for part in re.split(r"[,，;；\s]+", line):
                    p = part.strip().strip('"').strip("'")
                    if p:
                        keys.append(p)
            uniq = []
            seen = set()
            for k in keys:
                if k not in seen:
                    seen.add(k)
                    uniq.append(k)
            return uniq

        def _parse_images(raw):
            out = []
            for line in _split_lines(raw):
                p = line.strip().strip('"').strip("'").strip()
                if p:
                    out.append(p)
            return out

        def _mask_key(k):
            if len(k) <= 10:
                return k[:2] + "***"
            return k[:6] + "..." + k[-4:]

        keys = _parse_keys(api_keys)
        images = _parse_images(image_list)
        output_dir = str(output_dir or "").strip().strip('"').strip("'")
        if not keys:
            result["error"] = "未提供有效的Agnes密钥，请在api_keys中填写至少一个密钥"
            print("错误: " + result["error"])
            return result, []
        if not images:
            result["error"] = "未提供有效的产品图片，请在image_list中填写图片路径或网址"
            print("错误: " + result["error"])
            return result, []
        if not output_dir:
            result["error"] = "未指定输出文件夹output_dir"
            print("错误: " + result["error"])
            return result, []
        try:
            os.makedirs(output_dir, exist_ok=True)
        except Exception as e:
            result["error"] = f"创建输出文件夹失败: {e}"
            print("错误: " + result["error"])
            return result, []

        api_base = (str(api_base or "").strip()
                    or "https://api.agnes-ai.cn/v1").rstrip("/")
        api_url = api_base + "/images/generations"
        model = str(model or "").strip() or "agnes-image-2.5-flash"
        size = str(size or "").strip() or "1024x1024"
        try:
            max_retries = max(1, int(max_retries))
        except Exception:
            max_retries = 4
        try:
            gen_count = max(1, min(10, int(gen_count)))
        except Exception:
            gen_count = 1
        try:
            concurrency = max(1, min(8, int(concurrency)))
        except Exception:
            concurrency = 1
        try:
            timeout = max(15, int(timeout))
        except Exception:
            timeout = 180
        custom_prompt = str(prompt or "").strip()

        pool = []
        for i, k in enumerate(keys):
            pool.append({
                "idx": i + 1, "key": k, "mask": _mask_key(k),
                "uses": 0, "ok": 0, "fail": 0, "disabled": False,
                "cooldown_until": 0.0, "rate_hits": 0, "reason": "",
            })
        pool_lock = threading.Lock()
        cursor = [0]
        fatal = {"msg": ""}
        save_lock = threading.Lock()
        print("Agnes密钥池就绪: 共%d个密钥(%s)，待处理图片%d张" % (
            len(pool), ", ".join(e["mask"] for e in pool), len(images)))

        # ---------- 【2】图片输入与提示词 ----------
        prompt_list = [str(x).strip() for x in (prompts or [])
                       if str(x or "").strip()]
        fallback_prompts = []
        if not custom_prompt and not prompt_list:
            # 没传提示词也没配自定义：用内置多样化模板，保证每张变体提示词都不同
            try:
                import image_prompt_gen
                fallback_prompts = [x["prompt"] for x in
                                    image_prompt_gen.builtin_prompts(gen_count)]
            except Exception as e:
                print(f"[提示词] 内置模板加载失败({e})，使用极简默认提示词")
                fallback_prompts = [
                    "基于输入的产品参考图重新拍摄生成一张电商产品图，严格保留产品本体外观不变，"
                    "彻底更换背景场景、拍摄角度、光线和色调，画面干净真实，不要出现任何文字、水印。"
                ]

        def _build_prompt(idx, variant=1):
            if prompt_list:
                return prompt_list[(variant - 1) % len(prompt_list)]
            if custom_prompt:
                return custom_prompt
            return fallback_prompts[(variant - 1) % len(fallback_prompts)]

        def _encode_local_image(path):
            if not os.path.isfile(path):
                raise FileNotFoundError(f"图片文件不存在: {path}")
            with open(path, "rb") as f:
                raw = f.read()
            if not raw:
                raise ValueError(f"图片文件为空: {path}")
            ext = os.path.splitext(path)[1].lower().lstrip(".")
            mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                    "webp": "image/webp", "bmp": "image/bmp",
                    "gif": "image/gif"}.get(ext, "image/jpeg")
            try:
                from PIL import Image
            except Exception:
                Image = None
            if Image is not None:
                try:
                    im = Image.open(io.BytesIO(raw))
                    w, h = im.size
                    fmt = (im.format or "").upper()
                    need_convert = (max(w, h) > 1536) or (fmt not in ("JPEG", "PNG"))
                    if need_convert:
                        if getattr(im, "mode", "") in ("RGBA", "LA", "P"):
                            im = im.convert("RGBA")
                            bg = Image.new("RGB", im.size, (255, 255, 255))
                            bg.paste(im, mask=im.split()[-1])
                            im2 = bg
                        else:
                            im2 = im.convert("RGB")
                        if max(w, h) > 1536:
                            ratio = 1536.0 / float(max(w, h))
                            im2 = im2.resize((max(1, int(w * ratio)),
                                              max(1, int(h * ratio))), Image.LANCZOS)
                        buf = io.BytesIO()
                        im2.save(buf, "JPEG", quality=90)
                        b = buf.getvalue()
                        return "data:image/jpeg;base64," + base64.b64encode(b).decode("ascii")
                except Exception as e:
                    print(f"警告: 本地图片预处理失败({e})，改用原图直传: "
                          f"{os.path.basename(path)}")
            if len(raw) > 6 * 1024 * 1024:
                print(f"警告: 图片较大({len(raw) // 1024}KB)，base64传输可能较慢: "
                      f"{os.path.basename(path)}")
            return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode("ascii"))

        def _stem_of(src, idx):
            s = src.split("?")[0].split("#")[0]
            base = os.path.basename(s.replace("\\", "/"))
            stem = os.path.splitext(base)[0]
            return stem or ("img_%d" % idx)

        def _ext_from_bytes(data):
            if data[:8] == b"\x89PNG\r\n\x1a\n":
                return ".png"
            if data[:3] == b"\xff\xd8\xff":
                return ".jpg"
            if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                return ".webp"
            return ".png"

        def _save_result_image(url, b64data, stem, name_tag=""):
            if b64data:
                try:
                    data = base64.b64decode(b64data)
                except Exception as e:
                    return "", f"解析返回的base64图片失败: {e}"
            else:
                last = ""
                data = b""
                for attempt in range(3):
                    try:
                        rr = _get_session().get(url, timeout=min(120, timeout))
                        if rr.status_code == 200 and rr.content:
                            data = rr.content
                            break
                        last = f"HTTP {rr.status_code}"
                    except Exception as e:
                        last = f"{type(e).__name__}: {e}"
                    time.sleep(0.8 + attempt * 0.8)
                if not data:
                    return "", f"下载生成图失败: {last}"
            ext = _ext_from_bytes(data)
            safe_stem = re.sub(r'[\\/:*?"<>|\s]+', "_", stem).strip("_")[:60] or "image"
            base_name = safe_stem + name_tag
            with save_lock:
                path = os.path.join(output_dir, base_name + ext)
                n = 2
                while os.path.exists(path):
                    path = os.path.join(output_dir, "%s_%d%s" % (base_name, n, ext))
                    n += 1
                try:
                    with open(path, "wb") as f:
                        f.write(data)
                except Exception as e:
                    return "", f"保存生成图失败: {e}"
            return path, ""

        # ---------- 【3】错误分类与密钥池调度 ----------
        def _extract_err(payload):
            code = msg = ""
            if isinstance(payload, dict):
                err = payload.get("error")
                if isinstance(err, dict):
                    code = str(err.get("code") or "")
                    msg = str(err.get("message") or "")
                elif err:
                    msg = str(err)
                else:
                    code = str(payload.get("code") or "")
                    msg = str(payload.get("message") or payload.get("msg")
                              or payload.get("_raw") or "")
            else:
                msg = str(payload or "")[:500]
            code = re.sub(r"\s+", " ", code).strip()
            msg = re.sub(r"\s+", " ", msg).strip()
            return code, msg

        def _kind_of(status, code, msg):
            text = ("%s %s" % (code, msg)).lower()
            if status == 429 or "rate_limit" in text or "rate limit" in text \
                    or "ratelimit" in text or "too many requests" in text \
                    or "rpm" in text or "tpm" in text or "qps" in text:
                return "rate_limit"
            if status == 402 or "insufficient" in text or "balance" in text \
                    or "quota" in text or "billing" in text or "余额" in text \
                    or "欠费" in text or "额度" in text:
                return "quota"
            if status in (401, 403) or "invalid token" in text \
                    or "invalid_api_key" in text or "unauthorized" in text \
                    or "forbidden" in text:
                return "auth"
            if status == 404 or "model_not_found" in text \
                    or "not available for your current group" in text:
                return "fatal_model"
            if status in (400, 422) or "invalid_request" in text \
                    or "content_policy" in text or "moderation" in text \
                    or "sensitive" in text:
                return "bad_request"
            if status >= 500 or status in (408, 409, 425):
                return "server"
            return "unknown"

        def _retry_after(headers, default):
            try:
                v = headers.get("Retry-After") if headers else None
                if v:
                    return max(0.5, min(120.0, float(str(v).strip())))
            except Exception:
                pass
            return default

        def _pick_key(avoid):
            with pool_lock:
                now = time.time()
                n = len(pool)
                for p in (0, 1):
                    for off in range(n):
                        i = (cursor[0] + off) % n
                        e = pool[i]
                        if e["disabled"] or e["cooldown_until"] > now:
                            continue
                        if p == 0 and i in avoid:
                            continue
                        cursor[0] = (i + 1) % n
                        return e, None
                live = [e for e in pool if not e["disabled"]]
                if not live:
                    return None, None
                wait = min(e["cooldown_until"] for e in live) - now
                return None, max(0.5, wait)

        # ---------- 【4】单张图片处理：轮询、失败切换、限流重试 ----------
        def _process_one(idx, raw_src, src_index=1, variant=1):
            src = str(raw_src).strip()
            t_start = time.time()
            item = {
                "index": idx, "source_index": src_index, "variant": variant,
                "source": src, "output_path": "", "status": "失败",
                "key_index": "", "key_mask": "", "attempts": 0,
                "elapsed": 0.0, "error": "", "output_url": "",
            }
            if fatal["msg"]:
                item["error"] = "批次已中止: " + fatal["msg"]
                item["elapsed"] = round(time.time() - t_start, 2)
                return item
            try:
                if src.lower().startswith("http://") or src.lower().startswith("https://"):
                    image_ref = src
                else:
                    local_path = os.path.abspath(src)
                    image_ref = _encode_local_image(local_path)
            except Exception as e:
                item["error"] = f"图片读取失败: {e}"
                item["elapsed"] = round(time.time() - t_start, 2)
                print(f"[跳过] 第{idx}张 {os.path.basename(src)}: {item['error']}")
                return item

            final_prompt = _build_prompt(idx, variant)
            item["prompt"] = final_prompt
            body = {"model": model, "prompt": final_prompt, "n": 1,
                    "size": size, "image": image_ref}
            stem = _stem_of(src, idx)
            name_tag = ("_重绘_%d" % variant) if gen_count > 1 else "_重绘"
            max_attempts = max(1, min(30, max_retries * len(pool)))
            tried = set()
            attempts = 0
            wait_rounds = 0
            last_err = "未知错误"

            while attempts < max_attempts:
                if fatal["msg"]:
                    last_err = "批次已中止: " + fatal["msg"]
                    break
                entry, wait_s = _pick_key(tried)
                if entry is None:
                    if wait_s is None:
                        last_err = "所有密钥均已失效或被禁用"
                        break
                    wait_rounds += 1
                    if wait_rounds > max(2, max_retries) + 1:
                        last_err = "所有密钥持续处于限流冷却中，已达最大等待次数"
                        break
                    sleep_s = min(float(wait_s) + random.uniform(0.2, 0.8), 30.0)
                    print(f"[等待] 第{idx}张: 全部密钥冷却中，等待 {sleep_s:.1f}s 后重试")
                    time.sleep(sleep_s)
                    tried = set()
                    continue

                attempts += 1
                tried.add(entry["idx"] - 1)
                with pool_lock:
                    entry["uses"] += 1
                t0 = time.time()
                status = None
                payload = {}
                resp_headers = {}
                try:
                    resp = _get_session().post(
                        api_url,
                        headers={
                            "Authorization": "Bearer " + entry["key"],
                            "Content-Type": "application/json",
                            "Accept": "application/json",
                        },
                        json=body,
                        timeout=timeout,
                    )
                    status = resp.status_code
                    resp_headers = resp.headers
                    try:
                        payload = resp.json()
                    except Exception:
                        payload = {"_raw": (resp.text or "")[:500]}
                except Exception as e:
                    status = 0
                    payload = {"_raw": "%s: %s" % (type(e).__name__, str(e)[:300])}
                elapsed_ms = int((time.time() - t0) * 1000)

                out_url = ""
                b64data = ""
                if status == 200 and isinstance(payload, dict):
                    arr = payload.get("data")
                    if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                        out_url = str(arr[0].get("url") or "")
                        b64data = str(arr[0].get("b64_json") or "")
                if out_url or b64data:
                    with pool_lock:
                        entry["ok"] += 1
                        entry["rate_hits"] = 0
                    out_path, save_err = _save_result_image(out_url, b64data,
                                                            stem, name_tag)
                    if out_path:
                        item["status"] = "成功"
                        item["output_path"] = out_path
                        item["key_index"] = entry["idx"]
                        item["key_mask"] = entry["mask"]
                        item["attempts"] = attempts
                        item["output_url"] = out_url
                        item["elapsed"] = round(time.time() - t_start, 2)
                        print(f"[成功] 第{idx}张 使用密钥#{entry['idx']}"
                              f"({entry['mask']}) 第{attempts}次尝试 "
                              f"接口{elapsed_ms}ms 总耗时{item['elapsed']}s -> "
                              f"{os.path.basename(out_path)}")
                        return item
                    last_err = save_err
                    break

                code, emsg = _extract_err(payload)
                if status == 0:
                    kind = "network"
                elif status == 200 and not out_url and not b64data:
                    kind = "server"
                    emsg = emsg or "接口返回200但缺少图片地址"
                else:
                    kind = _kind_of(status, code, emsg)
                if status:
                    err_text = ("HTTP %s %s: %s" % (status, code, emsg)).strip()
                else:
                    err_text = "网络异常: " + emsg
                err_text = re.sub(r"\s+", " ", err_text)[:500]
                last_err = err_text

                if kind == "rate_limit":
                    with pool_lock:
                        entry["rate_hits"] += 1
                        entry["fail"] += 1
                        hits = entry["rate_hits"]
                    default_cool = min(60.0, 2.0 * (2 ** min(hits - 1, 4))
                                       + random.uniform(0.0, 1.5))
                    cool = _retry_after(resp_headers, default_cool)
                    with pool_lock:
                        entry["cooldown_until"] = time.time() + cool
                    print(f"[限流] 第{idx}张 密钥#{entry['idx']}({entry['mask']}) "
                          f"第{attempts}次触发限流，冷却 {cool:.1f}s 后切换密钥重试")
                    continue
                if kind == "auth":
                    with pool_lock:
                        entry["disabled"] = True
                        entry["fail"] += 1
                        entry["reason"] = ("密钥无效或无权限: " + err_text)[:120]
                    print(f"[密钥失效] 密钥#{entry['idx']}({entry['mask']}) "
                          f"已禁用并切换下一密钥: {err_text[:120]}")
                    continue
                if kind == "quota":
                    with pool_lock:
                        entry["disabled"] = True
                        entry["fail"] += 1
                        entry["reason"] = ("额度不足或欠费: " + err_text)[:120]
                    print(f"[额度不足] 密钥#{entry['idx']}({entry['mask']}) "
                          f"已禁用并切换下一密钥: {err_text[:120]}")
                    continue
                if kind == "fatal_model":
                    with pool_lock:
                        entry["fail"] += 1
                    if not fatal["msg"]:
                        fatal["msg"] = ("模型不可用: " + err_text)[:200]
                    print(f"[致命] {fatal['msg']}")
                    break
                if kind == "bad_request":
                    with pool_lock:
                        entry["fail"] += 1
                    print(f"[请求被拒] 第{idx}张 第{attempts}次: {err_text[:200]}"
                          f"（参数或内容问题，不重试）")
                    break
                with pool_lock:
                    entry["fail"] += 1
                    cool = random.uniform(1.0, 3.0)
                    entry["cooldown_until"] = time.time() + cool
                outcome = "网络异常" if kind == "network" else "服务异常"
                print(f"[重试] 第{idx}张 密钥#{entry['idx']}({entry['mask']}) "
                      f"第{attempts}次失败({outcome})，{cool:.1f}s 后切换密钥重试: "
                      f"{err_text[:150]}")
                continue

            item["status"] = "失败"
            item["error"] = last_err[:500]
            item["attempts"] = attempts
            item["elapsed"] = round(time.time() - t_start, 2)
            print(f"[失败] 第{idx}张 {os.path.basename(src)}: {item['error'][:200]}")
            return item

        # ---------- 【5】主循环与并发编排 ----------
        input_count = len(images)
        tasks = []
        for si, src in enumerate(images):
            for v in range(1, gen_count + 1):
                tasks.append((src, si + 1, v))
        total = len(tasks)
        result["total"] = total
        result["input_count"] = input_count
        result["gen_count"] = gen_count
        results = [None] * total
        print(f"任务展开: {input_count}张输入图 × 每张{gen_count}张 = 共{total}张输出，"
              f"同时并发{concurrency}个请求")
        if concurrency <= 1 or total == 1:
            for i, (src, si, v) in enumerate(tasks):
                results[i] = _process_one(i + 1, src, si, v)
        else:
            with ThreadPoolExecutor(max_workers=min(concurrency, total)) as ex:
                futs = {ex.submit(_process_one, i + 1, src, si, v): i
                        for i, (src, si, v) in enumerate(tasks)}
                for fut in as_completed(futs):
                    i = futs[fut]
                    try:
                        results[i] = fut.result()
                    except Exception as e:
                        src, si, v = tasks[i]
                        results[i] = {
                            "index": i + 1, "source_index": si, "variant": v,
                            "source": src, "output_path": "", "status": "失败",
                            "key_index": "", "key_mask": "", "attempts": 0,
                            "elapsed": 0.0, "error": f"处理异常: {e}",
                            "output_url": "",
                        }

        for i in range(total):
            if results[i] is None:
                src, si, v = tasks[i]
                results[i] = {
                    "index": i + 1, "source_index": si, "variant": v,
                    "source": src, "output_path": "", "status": "失败",
                    "key_index": "", "key_mask": "", "attempts": 0,
                    "elapsed": 0.0, "error": "未执行", "output_url": "",
                }

        # ---------- 【6】汇总 ----------
        success_count = sum(1 for r in results
                            if r and r.get("status") == "成功")
        fail_count = total - success_count
        errors = [r.get("error", "") for r in results
                  if r and r.get("status") != "成功" and r.get("error")]
        result["ok"] = (total > 0 and success_count == total)
        result["status"] = "成功" if result["ok"] else (
            "部分成功" if success_count > 0 else "失败")
        result["success_count"] = success_count
        result["fail_count"] = fail_count
        result["results"] = results
        if result["ok"]:
            result["error"] = ""
        else:
            msg = fatal["msg"] or (errors[0] if errors else "")
            result["error"] = msg[:500]
        result["key_stats"] = [
            {"index": e["idx"], "key_mask": e["mask"], "uses": e["uses"],
             "ok": e["ok"], "fail": e["fail"], "disabled": e["disabled"],
             "reason": e["reason"]}
            for e in pool
        ]
        print("=" * 18 + " Agnes图生图汇总 " + "=" * 18)
        print(f"总计{total}张输出（{input_count}张输入图 × 每张{gen_count}张），"
              f"成功{success_count}张，失败{fail_count}张，状态: {result['status']}")
        for e in pool:
            extra = ("  [已禁用: %s]" % e["reason"]) if e["disabled"] else ""
            print(f"密钥#{e['idx']}({e['mask']}) 发起调用{e['uses']}次 "
                  f"成功{e['ok']}次 失败{e['fail']}次{extra}")
        image_paths = [r["output_path"] for r in results
                       if r.get("status") == "成功" and r.get("output_path")]
        print(f"下载的图片路径共{len(image_paths)}个")
        for p in image_paths:
            print("  " + p)
        return result, image_paths
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        result["status"] = "失败"
        print(f"错误: {e}")
        return result, []
