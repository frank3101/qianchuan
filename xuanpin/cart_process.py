# -*- coding: utf-8 -*-
"""处理选品车: 先同步/清理, 再下载剩余商品的素材 (2026-11-25 用户需求)
================================================================
流程:
  1) cart_to_excel.py --pool-filter
     - 车内商品已在选品表 且 商品池里素材已下载 -> 移出选品车 (重复, 不用再处理)
     - 不在选品表 -> 写入选品表 (保留在车里)
     - 在选品表但素材未下载 -> 保留在车里
  2) batch_download.py --from-cart
     - 选品车里剩下的商品逐个下载素材, 下载完成自动移出选品车,
       并自动循环清空直至选品车没商品 (XP_DRAIN 机制)

用法:
  python cart_process.py        (控制台「处理选品车」按钮调用)
"""
import subprocess
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

r1 = subprocess.call([sys.executable, "cart_to_excel.py", "--pool-filter"])
print("\n" + "=" * 66)
print("选品车同步/清理完成, 开始下载选品车剩余商品的素材...")
print("=" * 66 + "\n", flush=True)
r2 = subprocess.call([sys.executable, "batch_download.py", "--from-cart"])
sys.exit(r2 or r1)
