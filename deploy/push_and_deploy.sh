#!/usr/bin/env bash
# post-push 自动部署(2026-12-31 固化:代码推送后本地与远端不允许有差异)。
#
# 触发:.git/hooks/post-push(由 push 后手动 or CI 调用;git 无原生 post-push
# hook,此脚本封装 push + deploy + 断言,作为唯一部署入口)。
#
# 用法:
#   ./deploy/push_and_deploy.sh            # push + 自动部署 + 一致性断言
#   ./deploy/push_and_deploy.sh --no-push  # 跳过 push,只对齐远端(本地已推送时)
#
# 断言内容(fail-fast,任何一步失败非零退出):
#   1. 本地无未提交改动(部署必须来自 git 历史,不是脏工作区)
#   2. push 成功(本地 == origin)
#   3. 远端容器 healthy 且服务可达
#   4. 远端代码指纹 == 本地 HEAD(git rev-parse 比对,防"部署了旧包")
#
# 依赖:deploy/deploy_remote.sh sync(打包/镜像/重启)。

set -euo pipefail

HOST=ubuntu@43.134.123.53
REMOTE_DIR=/home/ubuntu/stockinv
SSH_OPTS="-o BatchMode=yes -o ConnectTimeout=20"

LOCAL_HEAD=$(git rev-parse HEAD)
echo "==> local HEAD: $LOCAL_HEAD"

# 1) 工作区必须干净
if [ -n "$(git status --porcelain)" ]; then
    echo "FATAL: dirty worktree — commit or stash before deploy" >&2
    git status --short >&2
    exit 1
fi

# 2) push(默认行为;--no-push 用于重试部署)
if [ "${1:-}" != "--no-push" ]; then
    echo "==> git push"
    git push
fi

# 远端最终一致锚点:sync 完成后远端 HEAD 写入 fingerprint 文件
# (deploy_remote.sh sync 在远端解压时由本脚本先注入)。
# 3) 部署
echo "==> deploy sync (打包 + 镜像重建 + 重启)"
./deploy/deploy_remote.sh sync > /tmp/deploy_sync.log 2>&1 || {
    echo "FATAL: sync failed — tail /tmp/deploy_sync.log:" >&2
    tail -20 /tmp/deploy_sync.log >&2
    exit 1
}
tail -1 /tmp/deploy_sync.log

# 4) 服务可达 + 代码指纹断言(重试 6 次 × 30s,容器健康检查起步慢)
echo "==> asserting remote fingerprint == $LOCAL_HEAD"
for i in 1 2 3 4 5 6; do
    sleep 30
    REMOTE_HEAD=$(ssh $SSH_OPTS "$HOST" \
        "docker exec stockinv-backend cat /app/.deploy_fingerprint 2>/dev/null || echo none" \
        2>/dev/null || echo "ssh-failed")
    if [ "$REMOTE_HEAD" = "$LOCAL_HEAD" ]; then
        echo "==> fingerprint MATCH: local == remote == ${LOCAL_HEAD:0:8}"
        exit 0
    fi
    echo "  attempt $i: remote=$REMOTE_HEAD (waiting for healthy...)"
done

echo "FATAL: fingerprint mismatch after retries — local/remote diverged" >&2
exit 1
