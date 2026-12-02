#!/bin/bash
# =============================================================================
# src/hooks/stop.sh - Agent Stop 事件处理脚本
#
# 此脚本由 hook-router.sh 通过 source 调用，不直接执行
#
# 前置条件（由 hook-router.sh 完成）:
#   - $INPUT 变量包含从 stdin 读取的 JSON 数据
#   - 核心库、JSON 解析器、日志系统已初始化
#   - $PROJECT_ROOT, $SRC_DIR, $LIB_DIR 等路径变量已设置
#
# 适用场景:
#   - 主 Agent 完成响应
#   - 发送任务完成通知，包含 Agent 的最终响应内容
#
# 设计原则:
#   - 快速返回，不阻塞 Agent
#   - 通知发送在后台异步执行
#   - 任何错误不影响 Claude 正常退出
# =============================================================================

# 检查 stop_hook_active 标志，防止无限循环
STOP_HOOK_ACTIVE=$(json_get "$INPUT" "stop_hook_active") || STOP_HOOK_ACTIVE=false
if [ "$STOP_HOOK_ACTIVE" = "true" ]; then
    log "Stop hook already active, skipping"
    exit 0
fi

# transcript 提取与补全函数（extract_response / supplement_last_message）
# 位于共享库 lib/transcript.sh
source "$LIB_DIR/transcript.sh"

# =============================================================================
# 后台异步发送通知函数
#
# 调用链：
#   send_stop_notification_async()
#     ├─ extract_response(transcript_path)
#     │    └─ extract_response_from_file(transcript, 5 retries)
#     │         └─ (fallback) extract_response_from_file(subagent_file, 3 retries)
#     ├─ supplement_last_message(response_json, last_msg, session_id)
#     ├─ build_response_content(response_json, max_length)
#     └─ send_stop_notification(response_content, thinking)  —— 卡片构建与发送由平台承担
# =============================================================================
send_stop_notification_async() {
    # 捕获当前环境变量供后台使用
    local STOP_MESSAGE_MAX_LENGTH=$(get_config "STOP_MESSAGE_MAX_LENGTH" "10000")
    local STOP_THINKING_MAX_LENGTH=$(get_config "STOP_THINKING_MAX_LENGTH" "10000")
    local SESSION_ID INPUT_TURN_ID TRANSCRIPT_PATH LAST_ASSISTANT_MSG PROJECT_DIR
    SESSION_ID=$(json_get "$INPUT" "session_id") || SESSION_ID=''
    INPUT_TURN_ID=$(json_get "$INPUT" "turn_id") || INPUT_TURN_ID=''
    TRANSCRIPT_PATH=$(json_get "$INPUT" "transcript_path") || TRANSCRIPT_PATH=''
    LAST_ASSISTANT_MSG=$(json_get "$INPUT" "last_assistant_message") || LAST_ASSISTANT_MSG=''
    PROJECT_DIR="${CLAUDE_PROJECT_DIR:-$(json_get "$INPUT" "cwd")}" || PROJECT_DIR=''
    local PROJECT_NAME=$(basename "${PROJECT_DIR:-$(pwd)}")
    local TIMESTAMP=$(date "+%Y-%m-%d %H:%M:%S")

    # 检查是否有可用的发送渠道
    if ! im_channel_ready; then
        return 0
    fi

    # 前置解析 chat_id 并检查 mute 状态，muted 时直接跳过，避免白跑 transcript 提取
    local RESOLVED_CHAT_ID
    RESOLVED_CHAT_ID=$(get_chat_id "$SESSION_ID" "$PROJECT_DIR")
    if [ "$RESOLVED_CHAT_ID" = "$MUTED_SENTINEL" ]; then
        log "Session muted, skipping stop notification: $SESSION_ID"
        return 0
    fi

    log "Stop notification: extracting response from transcript"

    # 提取响应内容（texts 数组 + thinking）
    local THINKING=""
    local response_json=""
    # 无响应时的默认正文：渲染时落「任务已完成」默认元素
    # （与 build_response_content 对空输入的产出等价）
    local RESPONSE_CONTENT='{"texts":[],"truncated":false}'

    # 使用 extract_response 函数（支持子代理回退）
    response_json=$(extract_response "$TRANSCRIPT_PATH" "$INPUT_TURN_ID")

    # 用 Stop 事件提供的 last_assistant_message 补全竞态缺失的最终答复
    response_json=$(supplement_last_message "$response_json" "$LAST_ASSISTANT_MSG" "$SESSION_ID")

    # 有响应时：提取 thinking 与正文
    if [ -n "$response_json" ] && [ "$response_json" != "null" ]; then
        THINKING=$(json_get "$response_json" "thinking") || THINKING=''
        RESPONSE_CONTENT=$(build_response_content "$response_json" "$STOP_MESSAGE_MAX_LENGTH")
    fi

    # 处理 thinking：STOP_THINKING_MAX_LENGTH=0 时跳过
    if [ "$STOP_THINKING_MAX_LENGTH" = "0" ]; then
        THINKING=""
        log "Thinking display disabled (STOP_THINKING_MAX_LENGTH=0)"
    elif [ -n "$THINKING" ] && [ ${#THINKING} -gt "$STOP_THINKING_MAX_LENGTH" ]; then
        THINKING="${THINKING:0:$STOP_THINKING_MAX_LENGTH}..."
        log "Thinking truncated to ${#THINKING} chars"
    fi

    # 发送完成通知
    send_stop_notification "$RESPONSE_CONTENT" "$THINKING" >/dev/null 2>&1
}

# 后台发送；单独 & 不够——宿主以 pipe 关闭（非 PID 退出）判断 hook 结束，
# 子进程继承 stdout/stderr 会导致 pipe 未关闭，需要 >/dev/null 2>&1 切断
# 注意: Stop hook 配置不要加 async: true，否则双层 async 可能导致此后台进程被提前终止
send_stop_notification_async >/dev/null 2>&1 &

# 立即返回，不阻塞 Agent
exit 0
