#!/bin/bash
# 容器入口: 准备 /data 目录结构 + 默认资源文件 + settings 种子, 然后拉起 supervisor
set -e

export DISPLAY=:99
export XP_APP_DIR=/data/xuanpin
export XP_DATA_DIR=/data/xuanpin
export XP_PROFILE=/data/xuanpin/chrome-profile
export XP_XLSX=/data/选品结果.xlsx
export XP_OUT_ROOT=/data/素材
export XP_CHROME=/usr/bin/google-chrome-stable
export DYM_CHROME=/usr/bin/google-chrome-stable
export DYM_DATA_DIR=/data/dymatrix
export PIPE_DATA_DIR=/data
# 违规词以持久化目录为唯一权威来源，避免重新拉镜像后回到旧词表
export XP_BANNED_JSON=/data/xuanpin/下载违规词.json
export XP_VIOLATION_JSON=/data/xuanpin/选品违规词.json

mkdir -p /data/xuanpin /data/xuanpin/compass-accounts /data/dymatrix /data/素材 /data/logs

# 首次启动: 把违规词表/类目映射等默认资源复制到持久化目录(已存在则不覆盖, 保留用户编辑)
for f in cat_ids.json 下载违规词.json 选品违规词.json; do
  if [ -f "/app/xuanpin/$f" ] && [ ! -f "/data/xuanpin/$f" ]; then
    cp "/app/xuanpin/$f" "/data/xuanpin/$f"
    echo "[init] 已复制默认资源: $f"
  fi
done

# 罗盘多账号配置/配额种子(持久化到 /data/xuanpin, 容器重建不丢；已存在则不覆盖)
for f in compass_accounts.json compass_quota.json; do
  if [ -f "/app/xuanpin/$f" ] && [ ! -f "/data/xuanpin/$f" ]; then
    cp "/app/xuanpin/$f" "/data/xuanpin/$f"
    echo "[init] 已复制罗盘账号配置: $f"
  fi
done

# dymatrix settings.json 种子(首次启动): 路径全部指向 /data 共享卷
if [ ! -f /data/dymatrix/settings.json ]; then
  cat > /data/dymatrix/settings.json <<'EOF'
{
  "version": 1,
  "paths": {
    "selection_sheet": "/data/选品结果.xlsx",
    "assets_root": "/data/素材",
    "output_dir": "/data/dymatrix",
    "browser_profile": "/data/dymatrix/browser_profiles"
  },
  "ai": {
    "enabled": true,
    "provider": "zhipu",
    "api_base": "https://open.bigmodel.cn/api/paas/v4",
    "api_key": "",
    "model": "glm-4.7-flash",
    "fallback_models": ["glm-4.7-flash", "glm-4-flash"],
    "temperature": 1.0,
    "timeout": 45
  },
  "content": {"auto_fx": false}
}
EOF
  echo "[init] 已生成 dymatrix settings.json"
fi

echo "[init] 目录就绪, 启动服务(Xvfb/noVNC/Web控制台)..."
exec supervisord -c /app/supervisord.conf
