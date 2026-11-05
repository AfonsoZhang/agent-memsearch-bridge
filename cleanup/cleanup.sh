#!/usr/bin/env bash
# memsearch 记忆清理主流程：蒸馏（可选，走 llm.env 配的模型）→ 归档 → 重建索引。
# 由 run-if-due.sh 在后台拉起，也可手动跑：bash cleanup.sh <project_dir>
#
# 保证：
# - 原始日志永不删除，只 mv 到 .memsearch/archive/（可 grep 回溯）
# - 蒸馏未配置 → 降级为只归档；配置了但单文件蒸馏失败 → 该文件留在原地下周重试
# - 重建索引靠 memsearch 自身的 stale-chunk 清理：文件移出 memory/ 后其 chunks 自动从 Milvus 剔除

set -uo pipefail

CLEANUP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="${1:?usage: cleanup.sh <project_dir>}"
MEM_DIR="$PROJECT_DIR/.memsearch/memory"
ARCHIVE_DIR="$PROJECT_DIR/.memsearch/archive"
DIGEST_DIR="$MEM_DIR/digest"
STATE_FILE="$PROJECT_DIR/.memsearch/.cleanup-state"
LOCK_DIR="$PROJECT_DIR/.memsearch/.cleanup-lock"
LLM_ENV="$CLEANUP_DIR/llm.env"
RETAIN_DAYS=14

log() { echo "[$(date '+%F %T')] [$PROJECT_DIR] $*"; }

[ -d "$MEM_DIR" ] || exit 0

# 并发锁（mkdir 原子）；陈旧锁（>2h）视为上次崩溃残留，清掉重来
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  if [ -n "$(find "$LOCK_DIR" -maxdepth 0 -mmin +120 2>/dev/null)" ]; then
    rmdir "$LOCK_DIR" 2>/dev/null && mkdir "$LOCK_DIR" 2>/dev/null || exit 0
  else
    log "另一个清理进程在跑，跳过"; exit 0
  fi
fi
trap 'rmdir "$LOCK_DIR" 2>/dev/null' EXIT

cutoff=$(date -d "-${RETAIN_DAYS} days" +%F)
log "开始清理，保留 ${RETAIN_DAYS} 天（cutoff=$cutoff）"

# 收集过期的日期命名日志（按文件名日期判断，不看 mtime）
expired=()
for f in "$MEM_DIR"/20[0-9][0-9]-[0-9][0-9]-[0-9][0-9].md; do
  [ -f "$f" ] || continue
  d=$(basename "$f" .md)
  [[ "$d" < "$cutoff" ]] && expired+=("$f")
done

if [ ${#expired[@]} -eq 0 ]; then
  log "无过期日志"; date +%s > "$STATE_FILE"; exit 0
fi

# 配了凭证才蒸馏（llm.env 提供 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL）
llm_ok=0
if [ -f "$LLM_ENV" ] && grep -q '^LLM_API_KEY=..*' "$LLM_ENV"; then
  llm_ok=1
fi

mkdir -p "$ARCHIVE_DIR"
archived=0; distilled=0; failed=0

for f in "${expired[@]}"; do
  base=$(basename "$f")
  if [ "$llm_ok" -eq 1 ]; then
    mkdir -p "$DIGEST_DIR"
    digest_file="$DIGEST_DIR/$(date -d "$(basename "$f" .md)" +%G-W%V).md"
    if python3 "$CLEANUP_DIR/distill.py" "$f" >> "$digest_file" 2>>"$CLEANUP_DIR/distill.err"; then
      distilled=$((distilled+1))
    else
      log "蒸馏失败，$base 留在原地下次重试"; failed=$((failed+1)); continue
    fi
  fi
  mv "$f" "$ARCHIVE_DIR/$base" && archived=$((archived+1))
done

log "归档 $archived 个（蒸馏 $distilled，失败跳过 $failed，distill=$([ $llm_ok -eq 1 ] && echo on || echo off)）"

# 重建索引：重试 3 次避开 Milvus Lite 瞬时写锁冲突
collection=$(bash "$HOME/.local/share/memsearch/codex-plugin/scripts/derive-collection.sh" "$PROJECT_DIR")
for i in 1 2 3; do
  if memsearch index "$MEM_DIR" -c "$collection" >/dev/null 2>&1; then
    log "索引已更新（collection=$collection）"; break
  fi
  [ "$i" -eq 3 ] && log "索引更新失败 3 次，下次会话由 session-start hook 兜底" || sleep 30
done

# 主目录项目额外同步 curated MEMORY.md 知识库（增量，未变更文件跳过；
# 删除/改名的文件靠该根的 stale-prune 自动剔出索引）
HOME_SLUG="$(printf '%s' "$HOME" | tr '/' '-')"
CURATED_DIR="$HOME/.claude/projects/${HOME_SLUG}/memory"
if [ "$PROJECT_DIR" = "$HOME" ] && [ -d "$CURATED_DIR" ]; then
  if memsearch index "$CURATED_DIR" -c "$collection" >/dev/null 2>&1; then
    log "curated 记忆库已同步"
  else
    log "curated 记忆库同步失败，下次重试"
  fi
fi

date +%s > "$STATE_FILE"
log "完成"
