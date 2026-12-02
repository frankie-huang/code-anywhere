#!/bin/bash
# =============================================================================
# codex-review.sh - codex 独立评审会话（固定 id + 每次全新上下文）
# =============================================================================
#
# 功能说明:
#   评审纪律要求每轮评审都是无上下文的独立会话（终审不带此前结论），
#   但 codex exec 每次新建会话会在 IM 侧新建一个群聊。本脚本固定一个
#   session id 复用同一个群：用户开一个干净的 codex 会话后提供其 id
#   （该会话的 rollout 文件由 codex 亲自写入，格式天然可靠）；每次调用
#   前把 rollout 截断回只剩首行 session_meta（同 id、零上下文），再经
#   resume 发起本轮评审。
#
#   实测依据（2026-10-01）：截断后 resume 模型对先前内容失忆、id 不变、
#   续写回同一文件；resume 会带上下文，截断是清除它的必要步骤。
#
# 失败行为:
#   rollout 缺失 / 首行非 session_meta（codex 升级改格式）/ resume 重试
#   仍失败（active writer 锁）→ 明确报错退出。不静默降级换新会话——那
#   会悄悄换群、违背指定 id 的意图。
#
#   锁的典型来源：提供 id 的那个 codex 会话仍在运行（交互式 TUI 开着
#   就持续持锁）。退出该会话即可释放，脚本重跑即恢复。
#
# 用法:
#   CODEX_REVIEW_SESSION_ID=<id> ./codex-review.sh <<'EOF'
#   <评审 prompt，EOF 独占一行>
#   EOF
#
# 依赖:
#   codex 为 ~/.bashrc 中的 shell 函数（注入 API key 与 model_provider），
#   因此经 bash -ic 调用；prompt 始终走 stdin（heredoc 传参防注入）
# =============================================================================

set -u

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# 评审会话 id：环境变量 > runtime/codex-review-session（gitignored，每机
# 各自维护；换评审群 = 换一个干净会话后更新该文件）。真实会话的 rollout
# 由 codex 亲自写入，截断+resume 稳定；手工构造 meta 文件实测会被判 empty
REVIEW_SESSION_ID="${CODEX_REVIEW_SESSION_ID:-$(cat "$PROJECT_ROOT/runtime/codex-review-session" 2>/dev/null | tr -d '[:space:]')}"
CODEX_SESSIONS_DIR="${CODEX_HOME:-$HOME/.codex}/sessions"

log() { echo "[codex-review] $*" >&2; }

if [ -z "$REVIEW_SESSION_ID" ]; then
    log "未提供评审会话 id——开一个干净的 codex 会话，把 id 写入 runtime/codex-review-session 或经 CODEX_REVIEW_SESSION_ID 传入"
    exit 1
fi

# 先整体读入 prompt（后续 stdin 用于传给 codex）
PROMPT=$(cat)

# find_rollout - 按会话 id 定位 rollout 文件（跨日期目录，无则空）
find_rollout() {
    find "$CODEX_SESSIONS_DIR" -name "rollout-*-$1.jsonl" 2>/dev/null | head -1
}

REVIEW_ROLLOUT=$(find_rollout "$REVIEW_SESSION_ID")
if [ -z "$REVIEW_ROLLOUT" ]; then
    log "找不到会话 $REVIEW_SESSION_ID 的 rollout 文件——请确认 id 是否正确"
    exit 1
fi

# 首行须是 session_meta 且 id 匹配（防 codex 格式变更后截断坏文件）
if ! head -1 "$REVIEW_ROLLOUT" | "${PYTHON3:-python3}" -c '
import json, sys
try:
    d = json.loads(sys.stdin.read())
except ValueError:
    sys.exit(1)
# session_id 与 id 在当前 codex 并存且同值；兼容任一缺失，防未来版本去掉冗余字段
ok = (d.get("type") == "session_meta"
      and (d.get("payload", {}).get("session_id")
           or d.get("payload", {}).get("id")) == sys.argv[1])
sys.exit(0 if ok else 1)
' "$REVIEW_SESSION_ID" 2>/dev/null; then
    log "rollout 首行非 session_meta（codex 格式变更？），为避免截断坏文件而退出"
    exit 1
fi

# 截断回只剩 session_meta：同 id、零上下文。失败必须退出——否则 resume 会
# 带着完整历史启动（本轮评审非零上下文），而 resume 成功脚本仍返回 0，
# 调用方无从察觉
if ! { head -1 "$REVIEW_ROLLOUT" > "$REVIEW_ROLLOUT.trunc" \
       && mv "$REVIEW_ROLLOUT.trunc" "$REVIEW_ROLLOUT"; }; then
    rm -f "$REVIEW_ROLLOUT.trunc"
    log "rollout 截断失败，退出（避免带完整历史评审）"
    exit 1
fi
attempt=0
while [ $attempt -lt 2 ]; do
    if bash -ic 'codex exec --sandbox read-only resume "$1" -' _ "$REVIEW_SESSION_ID" <<< "$PROMPT"; then
        exit 0
    fi
    attempt=$((attempt + 1))
    log "resume 失败（attempt $attempt，锁或格式变更），3 秒后重试"
    sleep 3
done
log "resume 重试仍失败——不降级换会话（会换群违背指定 id 的意图），请重跑"
exit 1
