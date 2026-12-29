#!/usr/bin/env bash
# 远端无人值守引导:等首建拉取结束 → 重建镜像(含修复)→ 增量重跑(修复
# 失败股)→ 起正式服务 → 健康检查。
# 用法(远端):nohup bash ~/stockinv/deploy/remote_bootstrap.sh > ~/stockinv/logs/bootstrap.log 2>&1 &

set -u
cd ~/stockinv
LOG=~/stockinv/logs/bootstrap.log

echo "[$(date +%H:%M:%S)] waiting for fetch container to exit..."
while docker ps --format '{{.Names}}' | grep -q '^stockinv-fetch$'; do
    sleep 60
done
echo "[$(date +%H:%M:%S)] fetch exited."

# 若 fetch_initial_data 失败(代码同步由运维 scp;此处假定 ~/stockinv 代码已是最新)
echo "[$(date +%H:%M:%S)] rebuilding image (adapter fixes)..."
docker build -f deploy/Dockerfile.backend -t stockinv-backend . >>"$LOG" 2>&1 || {
    echo "BUILD-FAIL"; exit 1
}

echo "[$(date +%H:%M:%S)] rerun fetch (incremental: failed stocks only)..."
docker run --rm --name stockinv-fetch \
    -v /home/ubuntu/stockinv/data:/app/data \
    -v /home/ubuntu/stockinv/logs:/app/logs \
    -w /app/backend stockinv-backend \
    python /app/scripts/fetch_initial_data.py \
    >>~/stockinv/logs/fetch_initial.log 2>&1
echo "[$(date +%H:%M:%S)] rerun done."

echo "[$(date +%H:%M:%S)] starting compose stack..."
docker compose -f deploy/docker-compose.yml -p stockinv up -d >>"$LOG" 2>&1

for i in $(seq 1 30); do
    sleep 20
    health=$(curl -s 127.0.0.1:8100/api/health || true)
    if echo "$health" | grep -q '"status"'; then
        echo "[$(date +%H:%M:%S)] HEALTH: $health"
        echo "[$(date +%H:%M:%S)] bootstrap done."
        exit 0
    fi
    echo "[$(date +%H:%M:%S)] waiting health ($i/30)..."
done
echo "HEALTH-TIMEOUT"
exit 1
