#!/usr/bin/env bash
# memsearch 记忆定期清理 —— SessionStart hook 入口（闸门 + 自脱离）。
# 只做两件事：判断当前项目是否到期，到期则 setsid 拉起 cleanup.sh 后立即退出。
# 永远秒退，不阻塞会话启动；真正的清理在脱离的后台进程里跑。

set -euo pipefail

CLEANUP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(pwd)"
STATE_FILE="$PROJECT_DIR/.memsearch/.cleanup-state"
INTERVAL_DAYS=7

# 项目没在用 memsearch 就不掺和
[ -d "$PROJECT_DIR/.memsearch/memory" ] || exit 0

now=$(date +%s)
last=$(cat "$STATE_FILE" 2>/dev/null || echo 0)
[[ "$last" =~ ^[0-9]+$ ]] || last=0
(( now - last < INTERVAL_DAYS * 86400 )) && exit 0

# 延迟 60s 再干活，避开 session-start hook 自己的 memsearch index（Milvus Lite 单写锁）
setsid nohup bash -c "sleep 60; bash '$CLEANUP_DIR/cleanup.sh' '$PROJECT_DIR'" \
  >> "$CLEANUP_DIR/cleanup.log" 2>&1 < /dev/null &

exit 0
