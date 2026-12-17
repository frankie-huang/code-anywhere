#!/bin/bash
# =============================================================================
# src/hook-router.sh - Agent Hook 统一路由入口
#
# 这是所有 Agent Hook 的唯一入口脚本
# 根据事件类型（UserPromptSubmit, PermissionRequest, Stop）分发到对应处理脚本
#
# 用法: 配置到 Agent CLI 的 hooks 中
#
# 工作流程:
#   1. 初始化核心库（路径、环境、日志）
#   2. 初始化 JSON 解析器
#   3. 从 stdin 读取 JSON 数据
#   4. 解析事件类型
#   5. 会话归属过滤（非本服务发起：权限请求回退终端，其余跳过）
#   6. 分发到对应处理脚本
#
# 注意: stdin 只能读取一次，读取后保存到 $INPUT 变量
#       子脚本通过 $INPUT 变量获取数据，不再从 stdin 读取
# =============================================================================

# =============================================================================
# 初始化
# =============================================================================

# 获取脚本所在目录（支持软链接；macOS 12.3 前无 readlink -f，依次回退 realpath / python3，
# 都没有时按调用路径——非软链调用仍能定位）
SCRIPT_DIR="$(dirname "$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || realpath "${BASH_SOURCE[0]}" 2>/dev/null || python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "${BASH_SOURCE[0]}" 2>/dev/null || printf '%s' "${BASH_SOURCE[0]}")")"

# 初始化核心库（路径、环境、日志）
source "$SCRIPT_DIR/lib/core.sh"

# 初始化 JSON 解析器（自动选择 jq > python3 > grep/sed）
source "$LIB_DIR/json.sh"
json_init

# 初始化日志（先于 im.sh：平台库加载失败时的日志才能落到正确文件）
log_init

# 引入 IM 平台函数库（子脚本共享，不需要重复 source）
# im.sh 按 IM_PLATFORM 加载 callback.sh + 对应平台实现
source "$LIB_DIR/im.sh"

# =============================================================================
# 读取输入
# =============================================================================

# 从 stdin 读取 JSON 数据（只能读取一次，子脚本共享此变量）
INPUT=$(cat)

# 记录输入
log_input "$INPUT"

# =============================================================================
# 解析事件类型
# =============================================================================

# 使用 json_get 解析事件类型（自动降级，不强依赖 jq）
HOOK_EVENT=$(json_get "$INPUT" "hook_event_name") || HOOK_EVENT=''
HOOK_EVENT="${HOOK_EVENT:-unknown}"

# Hook 由 CLI 直接启动，进程环境中没有 AGENT_TYPE。
# 从 transcript 路径推断 agent 类型；无法识别时回退到 DEFAULT_AGENT 配置。
TRANSCRIPT_PATH_FOR_AGENT=$(json_get "$INPUT" "transcript_path") || TRANSCRIPT_PATH_FOR_AGENT=''
case "$TRANSCRIPT_PATH_FOR_AGENT" in
    */.codex/sessions/*)
        AGENT_TYPE="codex"
        ;;
    */.claude/*)
        AGENT_TYPE="claude"
        ;;
    *)
        AGENT_TYPE="$(get_config "DEFAULT_AGENT" "claude")"
        ;;
esac
export AGENT_TYPE

log "Hook router received event: $HOOK_EVENT, agent: $AGENT_TYPE"

# =============================================================================
# 会话归属过滤（多服务并存防串台）
# =============================================================================
# 服务发起会话时经 launch_agent 注入 CODE_ANYWHERE_SERVER_ID（= 发起
# 服务的部署根，与本地 PROJECT_ROOT 同形态）。标记存在且 ≠ 本地项目根
# → 会话属于另一个服务实例（目录拷贝后物理路径天然不同）：
# PermissionRequest 回退终端交互（exit 1，对齐下方 disabled 分支），
# 其余事件静默跳过；无标记（手动终端会话等）保持原有行为不拦截。
# 置于会话元数据上报之前：他人会话不写入本服务 session 记录
if [ -n "$CODE_ANYWHERE_SERVER_ID" ] && [ "$CODE_ANYWHERE_SERVER_ID" != "$PROJECT_ROOT" ]; then
    log_debug "skip: session belongs to another server instance ($CODE_ANYWHERE_SERVER_ID)"
    if [ "$HOOK_EVENT" = "PermissionRequest" ]; then
        exit 1
    fi
    exit 0
fi

# =============================================================================
# per-prompt 回复基准 message_id
# =============================================================================
# callback 的 launch_agent 把 message_id 注入到子进程环境（CODE_ANYWHERE_MESSAGE_ID），
# 此处统一捕获并导出为 REPLY_TO_MSG_ID，供 stop/permission 等 hook 作为卡片 reply_to。
# 终端发起（无 IM 消息）时为空，下游平台实现自动 fallback 到查 last_message_id。
REPLY_TO_MSG_ID="${CODE_ANYWHERE_MESSAGE_ID:-}"
export REPLY_TO_MSG_ID
log "Reply target message_id: ${REPLY_TO_MSG_ID:-<none, will fallback to last_message_id>}"

# =============================================================================
# per-prompt 发送者 user_id
# =============================================================================
# callback 的 launch_agent 把发送者 user_id 注入到子进程环境（CODE_ANYWHERE_SENDER_ID），
# 此处统一捕获并导出为 SENDER_USER_ID，供 stop 卡片优先 at 这个用户（协作模式下定位提问者）。
# 终端发起（无飞书消息）时为空，_build_at_user_tag 自动 fallback 到 /notify at 配置或默认 owner。
SENDER_USER_ID="${CODE_ANYWHERE_SENDER_ID:-}"
export SENDER_USER_ID
log "Sender user_id: ${SENDER_USER_ID:-<none>}"

# =============================================================================
# 会话元数据上报
# =============================================================================
# hook 继承了用户 shell 实际生效的 env，路由前上报一次白名单快照（续聊注入）
# 与 transcript_path（事后提取答复），连同 cwd/agent_type（供建档）写入 session 记录
if [ "${MCP_MODE:-}" != "1" ]; then
    # 仅非 MCP 模式：MCP 下 env 来自 server 进程而非用户 shell，捕获无意义；
    # 且 MCP 构造的 hook 事件不含 transcript_path（claude_permission_mcp.py），上报必为空
    _session_id=$(json_get "$INPUT" "session_id") || _session_id=''
    if [ -n "$_session_id" ] && [ "$_session_id" != "null" ]; then
        _project_dir=$(json_get "$INPUT" "cwd") || _project_dir=''
        report_session_meta "$_session_id" "$_project_dir" "$AGENT_TYPE" "$TRANSCRIPT_PATH_FOR_AGENT" >/dev/null 2>&1 &  # 后台执行，不阻塞 hook 主流程
    fi
    unset _session_id _project_dir
fi

# =============================================================================
# 路由分发
# =============================================================================

# 读取失败或缺少对应开关时默认开启。
_hook_disabled() {
    local config enabled
    config=$(get_notify_config)
    enabled=$(json_get "$config" "hook_${1}_enabled") || enabled=true
    [ "$enabled" = "false" ]
}

# 根据事件类型分发到对应处理脚本
# 子脚本通过 $INPUT 变量获取输入数据（不再从 stdin 读取）
case "$HOOK_EVENT" in
    UserPromptSubmit)
        if _hook_disabled prompt; then
            log "UserPromptSubmit hook disabled, skipping"
            exit 0
        fi
        log "Routing to user prompt handler"
        source "$SRC_DIR/hooks/user_prompt.sh"
        ;;
    PermissionRequest)
        if _hook_disabled permission; then
            log "PermissionRequest hook disabled, falling back to terminal"
            exit 1
        fi
        log "Routing to permission handler"
        source "$SRC_DIR/hooks/permission.sh"
        ;;
    Stop)
        if _hook_disabled stop; then
            log "Stop hook disabled, skipping"
            exit 0
        fi
        log "Routing to stop handler"
        source "$SRC_DIR/hooks/stop.sh"
        ;;
    *)
        log_error "Unknown hook event: $HOOK_EVENT, falling back to terminal"
        # 未知事件类型，回退到终端交互
        exit 1
        ;;
esac
