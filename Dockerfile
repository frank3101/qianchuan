# 飞牛 fnOS / 通用 Docker 部署：抖音选品-发布流水线
# 单容器集成: xuanpin(选品下载) + dymatrix(发布千川) + Chrome + Xvfb/noVNC + Web控制台
FROM python:3.11-slim

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 LC_ALL=C.UTF-8 \
    PYTHONUNBUFFERED=1

# ---- 系统依赖: Chrome 仓库 + 桌面/字体/ffmpeg + supervisor ----
RUN apt-get update && apt-get install -y --no-install-recommends \
        wget gnupg ca-certificates curl \
    && wget -qO- https://dl.google.com/linux/linux_signing_key.pub \
        | gpg --dearmor -o /usr/share/keyrings/google-chrome.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/google-chrome.gpg] http://dl.google.com/linux/chrome/deb/ stable main" \
        > /etc/apt/sources.list.d/google-chrome.list \
    && apt-get update && apt-get install -y --no-install-recommends \
        google-chrome-stable \
        xvfb x11vnc novnc websockify fluxbox \
        fonts-noto-cjk fonts-noto-color-emoji fonts-liberation \
        ffmpeg procps psmisc supervisor tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# ---- Python 依赖（不含 PySide6 GUI，已换成 Web 控制台）----
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# ---- 代码 ----
COPY xuanpin/ /app/xuanpin/
COPY dymatrix/ /app/dymatrix/
COPY webui/ /app/webui/
# 账号模板 fx_templates/ 属私人资产，不进镜像也不进 GitHub。
# 部署时通过 docker-compose 挂载 ./fx_templates:/app/fx_templates 提供。
COPY supervisord.conf /app/supervisord.conf
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh \
    && ln -sf /usr/share/novnc/vnc.html /usr/share/novnc/index.html

# ---- 彻底屏蔽「Open xdg-open?」外部协议确认框（移植自 douyin-studio-web 实测方案）----
# 抖音系页面会调起外部协议(想唤起抖音App/电商工作台客户端), 容器里没有关联应用,
# Chrome 会弹原生确认框挡住自动化, 且每个账号 profile 各弹各的。
# 实测结论(参考项目 2026-11-21 容器内验证):
#   - AutoLaunchProtocolsFromOrigins 放行无效; URLBlocklist 按 scheme 拉黑修补不完;
#   - 有效方案: URLBlocklist ["*"] 全局拦截 + URLAllowlist 只放行 http/https/chrome/
#     devtools/about —— 任何外部协议一律静默拦截, 正常网页浏览不受影响。
# 另把 xdg-open 换成空操作兜底: 万一调起也无任何窗口。
# 注意: Google Chrome 的策略目录是 /etc/opt/chrome/policies/managed/ (Chromium 才是 /etc/chromium/...)
RUN mkdir -p /etc/opt/chrome/policies/managed /usr/local/bin && \
    printf '%s' '{\
"URLBlocklist":["*"],\
"URLAllowlist":[\
"http://*",\
"https://*",\
"chrome://*",\
"devtools://*",\
"chrome-extension://*",\
"about:*"],\
"ExternalProtocolDialogShowAlwaysOpenCheckbox":true}' \
    > /etc/opt/chrome/policies/managed/zz-external-protocol.json && \
    printf '#!/bin/sh\nexit 0\n' > /usr/local/bin/xdg-open && \
    chmod +x /usr/local/bin/xdg-open

ENV DISPLAY=:99 \
    XP_APP_DIR=/data/xuanpin \
    XP_CHROME=/usr/bin/google-chrome-stable \
    DYM_CHROME=/usr/bin/google-chrome-stable \
    DYM_DATA_DIR=/data/dymatrix \
    PIPE_DATA_DIR=/data

VOLUME ["/data"]
EXPOSE 8080 6080

ENTRYPOINT ["/usr/bin/tini", "--", "/app/entrypoint.sh"]
