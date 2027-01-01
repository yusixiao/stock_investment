#!/usr/bin/env bash
# 远端部署一键化(43.134.123.53,2C/3.6G)—— 2026-12-31 固化手工流程。
#
# 用法:
#   ./deploy/deploy_remote.sh sync     # 同步代码 → 重建镜像 → 重启服务
#   ./deploy/deploy_remote.sh data     # 分批重建 weekly/valuation 物化(限内存容器)
#   ./deploy/deploy_remote.sh verify   # 触发回测验证(trades/ann 对齐本地基线)
#   ./deploy/deploy_remote.sh all      # sync + verify
#
# 前置:ssh ubuntu@43.134.123.53 免密可连;本地分支已含最新代码。

set -euo pipefail

HOST=ubuntu@43.134.123.53
REMOTE_DIR=/home/ubuntu/stockinv
COMPOSE="docker compose -f ${REMOTE_DIR}/deploy/docker-compose.yml -p stockinv"
TAR=/tmp/stockinv_deploy.tar.gz

# 与本地基线一致的验证窗口(lynch_slow_growers,monthly)
VERIFY_START=${VERIFY_START:-2022-06-01}
VERIFY_END=${VERIFY_END:-2023-06-30}
VERIFY_ANN_EXPECT=${VERIFY_ANN_EXPECT:-0.101808}

sync_code() {
    echo "==> 打包代码(排除 data/logs/node_modules/.git)"
    # 代码指纹:写入 git HEAD,远端 cat 断言本地/远端一致(push_and_deploy.sh)
    git rev-parse HEAD > .deploy_fingerprint
    tar -czf "$TAR" \
        --exclude "data" --exclude "logs" --exclude "node_modules" \
        --exclude "__pycache__" --exclude ".git" --exclude "report" \
        --exclude "frontend/src_vue_backup" --exclude "claude-mem-backup.tar.gz" \
        --exclude ".venv" --exclude "*.pyc" \
        .
    echo "==> scp(3.1M,慢链路 ~6 分钟)"
    scp -o BatchMode=yes "$TAR" "$HOST:$REMOTE_DIR/"
    echo "==> 远端解压 + 重建镜像 + 重启"
    ssh -o BatchMode=yes "$HOST" "cd $REMOTE_DIR && \
        tar xzf stockinv_deploy.tar.gz && rm stockinv_deploy.tar.gz && \
        docker build -f deploy/Dockerfile.backend -t stockinv-backend . 2>&1 | tail -1 && \
        $COMPOSE up -d --force-recreate 2>&1 | tail -1 && sleep 20 && \
        curl -s -m 10 127.0.0.1:8100/api/health | head -1 && \
        docker stats --no-stream --format 'IDLE MEM={{.MemUsage}}' stockinv-backend"
}

rebuild_data() {
    echo "==> 分批重建 weekly + valuation(限内存 2G 容器)"
    ssh -o BatchMode=yes "$HOST" "docker run --rm \
        --memory 2g --memory-swap 2.5g \
        -v $REMOTE_DIR/data:/app/data -w /app/backend \
        stockinv-backend python /app/scripts/fetch_step.py weekly > /tmp/step_weekly.log 2>&1; \
        grep -E 'RESULT|MEM' /tmp/step_weekly.log | tail -2; \
        docker run --rm --memory 2g --memory-swap 2.5g \
        -v $REMOTE_DIR/data:/app/data -w /app/backend \
        stockinv-backend python /app/scripts/fetch_step.py valuation > /tmp/step_valuation.log 2>&1; \
        grep -E 'RESULT|MEM' /tmp/step_valuation.log | tail -2"
}

verify_backtest() {
    echo "==> 触发回测验证($VERIFY_START ~ $VERIFY_END,期望 ann≈$VERIFY_ANN_EXPECT)"
    ssh -o BatchMode=yes "$HOST" "
        TASK=\$(curl -s -m 10 -X POST 127.0.0.1:8100/api/backtest/run \
            -H 'Content-Type: application/json' \
            -d '{\"strategy_class\":\"LynchSlowGrowersStrategy\",\"filepath\":\"/app/backend/services/backtest/strategies/deployed/lynch_slow_growers_strategy.py\",\"params\":{},\"market\":\"A\",\"start_date\":\"$VERIFY_START\",\"end_date\":\"$VERIFY_END\"}' \
            | python3 -c 'import json,sys; print(json.load(sys.stdin)[\"task_id\"])') && \
        echo TASK=\$TASK && sleep 420 && \
        curl -s -m 10 127.0.0.1:8100/api/backtest/result/\$TASK | \
        python3 -c 'import json,sys; d=json.load(sys.stdin); r=d.get(\"result\") or {}; \
            m=r.get(\"metrics\",{}); ann=m.get(\"annualized_return\"); \
            print(\"status:\", d.get(\"status\"), \"| ann:\", ann, \
                  \"| trades:\", len(r.get(\"raw_trades\",[])), \
                  \"| mode:\", (r.get(\"data_context\") or {}).get(\"mode\"))' && \
        docker stats --no-stream --format 'FINAL MEM={{.MemUsage}}' stockinv-backend"
}

case "${1:-all}" in
    sync)    sync_code ;;
    data)    rebuild_data ;;
    verify)  verify_backtest ;;
    all)     sync_code && verify_backtest ;;
    *)       echo "usage: $0 {sync|data|verify|all}"; exit 2 ;;
esac
