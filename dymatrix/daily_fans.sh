#!/bin/sh
# 每天 00:00 自动采集各账号粉丝数（由 supervisord 常驻拉起）。
# 采集后 step0 会把 fans + publish_count(应发布条数=每日上限) 写入台账，
# 今日统计的配额即随之更新。手动设置的每日上限(manual_count)优先级更高，
# 不受此任务影响。
LOG=/data/logs/fans_daily.log

echo "[$(date '+%F %T')] 定时任务启动，等待下一个 00:00..." >> "$LOG"
while true; do
    now=$(date +%s)
    # 距下一个 00:00 的秒数（兼容 GNU/BSD date，容器内为 GNU）
    target=$(date -d "tomorrow 00:00" +%s)
    wait_s=$(( target - now ))
    echo "[$(date '+%F %T')] 下次采集: $(date -d "@$target" '+%F %T') (等待 ${wait_s}s)" >> "$LOG"
    sleep "$wait_s"
    echo "[$(date '+%F %T')] ===== 定时采集粉丝数(更新每日发布上限) =====" >> "$LOG"
    cd /app/dymatrix || { echo "cd 失败" >> "$LOG"; continue; }
    python3 run.py fans --all >> "$LOG" 2>&1
    echo "[$(date '+%F %T')] 本次采集结束" >> "$LOG"
done
