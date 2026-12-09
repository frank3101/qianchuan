# -*- coding: utf-8 -*-
"""统一的运行目录解析: 源码运行=脚本目录, 打包成 exe 后=exe 所在目录。
状态文件(cat_ids/quota_block/download_state/last_selected/fx_state)、
chrome-profile、截图等都放这里, 保证 exe 可整体拷贝给别的机器用。
"""
import os
import sys


def app_dir():
    # Docker/Linux 部署: XP_APP_DIR 只有在确实是代码目录(含 run_all.py)时才采用,
    # 否则回退到脚本所在目录(容器内 /app/xuanpin, 已挂载到 NAS, 状态文件同样持久化)
    env = os.environ.get("XP_APP_DIR", "").strip()
    if env and os.path.isfile(os.path.join(env, "run_all.py")):
        return env
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


APP_DIR = app_dir()
