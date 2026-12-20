#!/bin/sh
# 每天 22:00：给账号管理里开启「夜间补发」的账号各自动发 1 条作品（由 supervisord 常驻拉起）。
# 规则：随机选 1 个商品 → 用该账号模板现拼 → 标题=当天日期 → 不挂购物车直接发布。
# 通过 Web 接口提交任务，任务期间不会触发「空闲 15 分钟自动关浏览器」。
LOG=/data/logs/night_post.log

echo "[$(date '+%F %T')] 夜间健康分账号发布任务启动，等待每天 22:00..." >> "$LOG"
while true; do
    now=$(date +%s)
    target=$(date -d "today 22:00" +%s)
    if [ "$target" -le "$now" ]; then
        target=$(date -d "tomorrow 22:00" +%s)
    fi
    wait_s=$(( target - now ))
    echo "[$(date '+%F %T')] 下次夜间发布: $(date -d "@$target" '+%F %T') (等待 ${wait_s}s)" >> "$LOG"
    sleep "$wait_s"
    echo "[$(date '+%F %T')] ===== 到点触发：开启夜间补发账号自动发布 =====" >> "$LOG"

    # 如果刚好有发布/采集任务在跑，最多等 30 分钟，避免同账号浏览器冲突
    n=0
    while [ "$n" -lt 30 ]; do
        busy=$(curl -s --max-time 5 http://127.0.0.1:8080/api/tasks 2>/dev/null | python3 -c "import sys,json; d=json.load(sys.stdin); print(1 if any(v.get('running') for v in d.values()) else 0)" 2>/dev/null || echo 0)
        [ "$busy" = "1" ] || break
        echo "[$(date '+%F %T')] 有其它任务正在运行，等待 60 秒后重试（${n}/30）..." >> "$LOG"
        sleep 60
        n=$((n + 1))
    done
    if [ "$n" -ge 30 ]; then
        echo "[$(date '+%F %T')] 等待超时，本次跳过（避免与发布任务抢浏览器），明天再说" >> "$LOG"
        sleep 60
        continue
    fi
    curl -sS --max-time 20 -X POST http://127.0.0.1:8080/api/dymatrix/run \
        -H "Content-Type: application/json" \
        -d '{"cmd":"night-health","account":"all"}' >> "$LOG" 2>&1
    echo "" >> "$LOG"
    echo "[$(date '+%F %T')] 夜间发布任务已提交（详见 /data/logs/dymatrix_night-health_*.log）" >> "$LOG"
    sleep 60
done
