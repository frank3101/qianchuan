#!/bin/sh
# 每天 00:00 自动检测所有发布账号的 抖音/千川 登录状态（由 supervisord 常驻拉起）。
# 检测结果写入 accounts.json 各账号的 daily_check 字段，账号管理页可见。
LOG=/data/logs/login_daily.log

echo "[$(date '+%F %T')] 登录检测定时任务启动，等待下一个 00:00..." >> "$LOG"
while true; do
    now=$(date +%s)
    target=$(date -d "tomorrow 00:00" +%s)
    wait_s=$(( target - now ))
    echo "[$(date '+%F %T')] 下次检测: $(date -d "@$target" '+%F %T') (等待 ${wait_s}s)" >> "$LOG"
    sleep "$wait_s"
    echo "[$(date '+%F %T')] ===== 定时检测 抖音/千川 登录状态 =====" >> "$LOG"
    curl -s -X POST http://127.0.0.1:8080/api/dymatrix/login-daily >> "$LOG" 2>&1
    echo "" >> "$LOG"
    echo "[$(date '+%F %T')] 本次检测结束" >> "$LOG"
done
