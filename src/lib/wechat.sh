#!/bin/bash
# =============================================================================
# src/lib/wechat.sh - 微信（iLink）平台实现
# =============================================================================
#
# 功能说明:
#   im.sh 统一接口的微信实现：模板渲染 + 通知文本构建 + 经网关端点发送。
#   分片、message_id 锚点落盘、context_token 管理都在网关端点
#   （/gw/wechat/send，adapter 层实现），本文件只构造请求体。
#
# 依赖（callback.sh，所有平台共用）:
#   send_via_gw_endpoint()   - 网关端点发送（auth_token 双向认证）
#   agent_display_name()     - Agent 展示名
#   agent_resume_command()   - 会话恢复命令
#
# 依赖（src/shared/ask_question.py）:
#   render-wechat            - AskUserQuestion 渲染为编号文本（公共解析层）
#   parse                    - 输出中立结构，随请求上送作题目数据（D1：
#                              分离部署下网关据此做 编号→value 映射）
# =============================================================================

if ! type get_config &> /dev/null; then
    echo "[wechat.sh] ERROR: core.sh must be sourced before wechat.sh" >&2
    return 1
fi

WECHAT_TEMPLATE_DIR="${TEMPLATES_DIR}/wechat"
WECHAT_SEND_ENDPOINT="/gw/wechat/send"

# 各段文本截断上限（控制单条通知的段级观感）。单位是字符（${#text}），
# 平台限长是 UTF-8 字节（汉字 3、emoji 4 字节/字符），调大这三个
# 上限时须按内容最坏折算，确保单段不超分片阈值——stop 答复段除外，
# 其读 STOP_MESSAGE_MAX_LENGTH，超限由分片层拆多条（设计内）
WECHAT_MAX_COMMAND=2000
WECHAT_MAX_DESCRIPTION=200
WECHAT_MAX_THINKING=500

# render_wechat_template - 加载文本模板并替换 {{变量}}
# 参数:
#   $1 - template_name 模板名（不含 .txt）
#   $...- key=value 变量对
# 输出: 渲染后的文本（stdout）
# 返回: 0 成功, 1 模板缺失或渲染失败（awk 出错）
render_wechat_template() {
    local template_name="$1"
    shift
    # 档位目录级联：{目录}/{档位}/{文件} 存在则用档位版，否则默认
    # ——档位套件按消息类型增量覆盖（simple/ 下放想改的模板即可）
    local variant template_file
    variant=$(get_template_variant)
    template_file="${WECHAT_TEMPLATE_DIR}/${variant}/${template_name}.txt"
    if [ ! -f "$template_file" ]; then
        template_file="${WECHAT_TEMPLATE_DIR}/${template_name}.txt"
    fi

    if [ ! -f "$template_file" ]; then
        log_error "[wechat] Template not found: $template_file"
        return 1
    fi

    local content
    content=$(cat "$template_file")

    # 逐个变量替换（awk index+substr 字面替换，通过 ENVIRON 避免特殊字符问题）；
    # 键值经 env 只注入 awk 进程，不进当前 shell（失败早退也无残留）
    local var_assign key value safe_key
    for var_assign in "$@"; do
        key="${var_assign%%=*}"
        value="${var_assign#*=}"

        safe_key=$(echo "$key" | tr -c 'a-zA-Z0-9_' '_')
        content=$(env "WCT_KEY_${safe_key}={{${key}}}" "WCT_VAL_${safe_key}=$value" awk '
        {
            k = ENVIRON["WCT_KEY_'"$safe_key"'"]
            v = ENVIRON["WCT_VAL_'"$safe_key"'"]
            out = ""
            while ((i = index($0, k)) > 0) {
                out = out substr($0, 1, i-1) v
                $0 = substr($0, i + length(k))
            }
            print out $0
        }' <<< "$content") || return 1
    done

    # 后处理：压缩 3+ 连续空行为 2 个、去尾部空行。纯 awk（sed 的 `ba}` 写法
    # busybox / BSD sed 不认）；两处 awk 失败即返回，不被末尾 printf 覆盖
    content=$(printf '%s\n' "$content" | awk '{ if ($0 == "") { bl++; next } for (i = 1; i <= (bl > 2 ? 2 : bl); i++) print ""; bl = 0; print }') || return 1

    printf '%s' "$content"
}

# _truncate_wechat_text - 截断文本到最大长度（超出部分截到 max_len-3 并追加 ...；提示行另起不计入）
# 参数:
#   $1 - text     文本
#   $2 - max_len  最大长度
# 截断提示与飞书 command_hint 同文案（⚠️ 内容过长，已截断）——裸省略号
# 无法区分「被截断」与「原文如此」。注意：提示行（换行+文案）不计入
# max_len——截断输出总长会超出 max_len 约 12 字符
WECHAT_TRUNCATE_HINT="⚠️ 内容过长，已截断"

_truncate_wechat_text() {
    local text="$1"
    local max_len="$2"
    if [ ${#text} -le "$max_len" ]; then
        printf '%s' "$text"
    else
        printf '%s...\n%s' "${text:0:$((max_len - 3))}" "$WECHAT_TRUNCATE_HINT"
    fi
}


# =============================================================================
# 文本构建（各通知类型）
# =============================================================================

# _build_wechat_permission_text - 构建权限审批通知文本
# 参数:
#   $1 - footer_hint (可选，自定义提示；空则用默认审批指引)
# 输出: 完整通知文本（stdout）
# 返回: 0 成功, 1 主模板渲染失败（段模板失败只缺段）
_build_wechat_permission_text() {
    local footer_hint="${1:-引用此消息回复 y 允许 | n 拒绝 | a 始终允许 | s 中断}"

    local sections=""
    local section

    # command 段
    if [ -n "$COMMAND_CONTENT" ]; then
        section=$(render_wechat_template "command-element" \
            "command=$(_truncate_wechat_text "$COMMAND_CONTENT" "$WECHAT_MAX_COMMAND")")
        sections="$section"
    fi

    # description 段
    if [ -n "$DESCRIPTION" ]; then
        section=$(render_wechat_template "description-element" \
            "description=$(_truncate_wechat_text "$DESCRIPTION" "$WECHAT_MAX_DESCRIPTION")")
        if [ -n "$sections" ]; then
            sections="${sections}

${section}"
        else
            sections="$section"
        fi
    fi

    # footer_hint 段
    if [ -n "$footer_hint" ]; then
        if [ -n "$sections" ]; then
            sections="${sections}

${footer_hint}"
        else
            sections="$footer_hint"
        fi
    fi

    # 渲染主模板
    render_wechat_template "permission" \
        "tool_name=${TOOL_NAME:-unknown}" \
        "project_name=${PROJECT_NAME:-}" \
        "session_id=${SESSION_ID:0:8}" \
        "timestamp=${TIMESTAMP:-}" \
        "agent_display_name=$(agent_display_name)" \
        "resume_command=$(agent_resume_command "${SESSION_ID:-unknown}")" \
        "body=${sections}"
}

# _build_wechat_ask_question_text - 构建 AskUserQuestion 通知文本
# 参数:
#   $1 - questions_json (AskUserQuestion 的 questions 数组 JSON)
# 输出: 完整通知文本（stdout）
# 返回: 0 成功, 1 渲染失败
_build_wechat_ask_question_text() {
    local questions_json="${1:-}"

    # 题目正文与作答指引由公共解析层按题型生成（模板不含协议知识）
    local body_text
    body_text=$(QUESTIONS_JSON="$questions_json" "$PYTHON3" "${SHARED_DIR}/ask_question.py" render-wechat)
    if [ $? -ne 0 ] || [ -z "$body_text" ]; then
        return 1
    fi

    # 套主模板补齐头部/尾行（随档位而异，simple 档仅标题+正文）——
    # 作答指引（含「引用此消息回复作答」前缀）由 render_wechat_text
    # 在正文尾部生成：D1 要求答案引用问卷锚点才能路由，裸正文会让
    # 用户直接回复而落到续聊路径
    render_wechat_template "ask_question" \
        "project_name=${PROJECT_NAME:-}" \
        "session_id=${SESSION_ID:0:8}" \
        "timestamp=${TIMESTAMP:-}" \
        "agent_display_name=$(agent_display_name)" \
        "resume_command=$(agent_resume_command "${SESSION_ID:-unknown}")" \
        "body=${body_text}"
}

# _build_wechat_stop_text - 构建任务完成通知文本
# 参数:
#   $1 - response_json (Agent 响应 JSON)
#   $2 - thinking (思考过程文本，可选)
# 输出: 完整通知文本（stdout）
# 返回: 0 成功, 1 主模板渲染失败（响应解析失败落默认文案、段模板失败只缺段）
_build_wechat_stop_text() {
    local response_json="${1:-}"
    local thinking="${2:-}"
    # 与 stop.sh 的 build_response_content 同源读取（.env > 环境变量 >
    # 默认）——直调本函数（绕过 stop.sh）时也能拿到用户的配置值
    local max_len
    max_len="$(get_config "STOP_MESSAGE_MAX_LENGTH" "10000")"

    # thinking 段（可选，对齐飞书 thinking_element 条件注入）
    local thinking_section=""
    if [ -n "$thinking" ]; then
        thinking_section=$(render_wechat_template "thinking-element" \
            "thinking=$(_truncate_wechat_text "$thinking" "$WECHAT_MAX_THINKING")")
        # 末尾加空行，与主模板里的答复正文分隔
        thinking_section="${thinking_section}

"
    fi

    # response 段（从 JSON 提取 texts，对齐飞书 response_elements——
    # 段间 --- 分隔，模板同款分隔符，hr 的文本等价物）
    local response_text
    response_text=$(RESPONSE_JSON="$response_json" "$PYTHON3" << 'PYEOF'
import json, os, sys
try:
    data = json.loads(os.environ.get('RESPONSE_JSON', ''))
except Exception:
    sys.exit(0)
texts = data.get('texts') or []
parts = []
for t in texts:
    if isinstance(t, dict):
        parts.append(t.get('text', ''))
    else:
        parts.append(str(t))
print(('\n\n---\n\n').join(p for p in parts if p))
PYEOF
    )

    if [ -n "$response_text" ]; then
        response_text=$(_truncate_wechat_text "$response_text" "$max_len")
    else
        response_text='任务已完成，请返回终端查看详细信息'
    fi

    render_wechat_template "stop" \
        "project_name=${PROJECT_NAME:-}" \
        "session_id=${SESSION_ID:0:8}" \
        "timestamp=${TIMESTAMP:-}" \
        "agent_display_name=$(agent_display_name)" \
        "resume_command=$(agent_resume_command "${SESSION_ID:-unknown}")" \
        "thinking_section=${thinking_section}" \
        "response=${response_text}"
}


# =============================================================================
# 发送（经网关端点 /gw/wechat/send；分片与锚点落盘在网关侧）
# =============================================================================

# send_wechat_text - 构造请求体并发送到网关端点（通用发送函数）
# 参数:
#   $1 - msg_type   消息类型 (permission / ask_question / stop / user_prompt)
#   $2 - text       已渲染的完整文本
#   $3 - request_id (可选，permission/ask_question 才有)
#   $4 - extra_json (可选，附加字段的 JSON 对象字符串，如 questions 题目数据)
# 返回:
#   0 - 发送成功
#   1 - 构建或发送失败（permission.sh 据此回退终端）
send_wechat_text() {
    local msg_type="$1"
    local text="$2"
    local request_id="${3:-${REQUEST_ID:-}}"
    local extra_json="${4:-}"

    local owner_id
    owner_id=$(get_config "WECHAT_OWNER_ID" "")

    # extra_json 已是 JSON 对象字符串时需内联进请求体：分两次构建再合并
    local request_body
    if [ -n "$extra_json" ]; then
        request_body=$("$PYTHON3" - "$extra_json" "$msg_type" "$owner_id" "$text" \
            "${SESSION_ID:-}" "${PROJECT_DIR:-}" "$request_id" << 'PYEOF'
import json, sys
extra, msg_type, owner_id, content, session_id, project_dir, request_id = sys.argv[1:8]
body = {
    'type': msg_type,
    'owner_id': owner_id,
    'content': content,
    'session_id': session_id,
    'project_dir': project_dir,
    'request_id': request_id,
}
try:
    body.update(json.loads(extra) or {})
except (ValueError, TypeError):
    pass
print(json.dumps(body, ensure_ascii=False))
PYEOF
    )
    else
        request_body=$(json_build_object \
            "type" "$msg_type" \
            "owner_id" "$owner_id" \
            "content" "$text" \
            "session_id" "${SESSION_ID:-}" \
            "project_dir" "${PROJECT_DIR:-}" \
            "request_id" "$request_id")
    fi

    if [ -z "$request_body" ]; then
        log_error "[wechat] Failed to build request body"
        return 1
    fi

    # target_url 由 get_gateway_url 解析（部署拓扑决定，.env 中的网关地址
    # 经 get_config 缓存读取、不导出为 Shell 变量）；单机返回本地
    # CALLBACK_SERVER_URL
    local target_url
    target_url=$(get_gateway_url)
    send_via_gw_endpoint "$WECHAT_SEND_ENDPOINT" "$request_body" \
        "$target_url" "[wechat/${msg_type}]"
}


# =============================================================================
# 对外接口（im.sh case 分发调用）
# =============================================================================

# _wechat_channel_ready - 发送渠道是否就绪
# 说明:
#   配置级检查：微信需要 WECHAT_OWNER_ID（发送请求体必需）。
#   context_token 的运行时预检（单机部署）随网关端点（adapter 批）落地后
#   接入；分离部署不预检、依赖发送返回值（D5b）。
_wechat_channel_ready() {
    local owner_id
    owner_id=$(get_config "WECHAT_OWNER_ID" "")
    [ -n "$owner_id" ]
}

# _wechat_send_user_prompt - 同步用户 prompt 到微信
# 参数:
#   $1 - message_text (prompt 文本)
_wechat_send_user_prompt() {
    local message_text="${1:-}"
    send_wechat_text "user_prompt" "🗣️ ${message_text}"
}

# _wechat_send_permission_notification - 发送权限审批通知
# 参数:
#   $1 - custom_footer_hint (可选，自定义底部提示)
# 返回:
#   0 - 发送成功
#   1 - 渲染失败或发送失败（permission.sh 据此回退终端）
_wechat_send_permission_notification() {
    local custom_footer_hint="${1:-}"

    local text
    text=$(_build_wechat_permission_text "$custom_footer_hint")
    # 渲染失败不一定返回非零退出码——读模板失败、模板为空时后续步骤照常
    # 跑完，输出空串且退出码为 0；空文本会被网关拒掉，故退出码与空文本都查
    if [ $? -ne 0 ] || [ -z "$text" ]; then
        log_error "[wechat] Failed to build permission text (session=${SESSION_ID:-})"
        return 1
    fi

    send_wechat_text "permission" "$text"
}

# _wechat_send_ask_question - 发送 AskUserQuestion 通知
# 参数:
#   $1 - questions_json (AskUserQuestion 的 questions 数组 JSON)
# 返回:
#   0 - 发送成功
#   1 - 渲染或发送失败（permission.sh 据此回退终端）
_wechat_send_ask_question() {
    local questions_json="${1:-}"

    if [ -z "$questions_json" ]; then
        log_error "[wechat] questions_json is empty"
        return 1
    fi

    local text
    text=$(_build_wechat_ask_question_text "$questions_json")
    if [ $? -ne 0 ] || [ -z "$text" ]; then
        log_error "[wechat] Failed to build ask_question text (session=${SESSION_ID:-})"
        return 1
    fi

    # 中立结构随请求上送，网关按 request_id 持久化做 编号→value 映射（D1）
    local parsed_json
    parsed_json=$(QUESTIONS_JSON="$questions_json" "$PYTHON3" "${SHARED_DIR}/ask_question.py" parse)
    if [ $? -ne 0 ] || [ -z "$parsed_json" ]; then
        log_error "[wechat] Failed to parse questions"
        return 1
    fi

    local extra_json
    extra_json=$("$PYTHON3" -c "import json,sys; print(json.dumps({'questions': json.loads(sys.argv[1])}, ensure_ascii=False))" "$parsed_json")

    send_wechat_text "ask_question" "$text" "${REQUEST_ID:-}" "$extra_json"
}

# _wechat_send_stop_notification - 发送任务完成通知
# 参数:
#   $1 - response_json (Agent 响应内容 JSON)
#   $2 - thinking (思考过程文本，可选)
# 返回:
#   0 - 发送成功
#   1 - 渲染失败或发送失败（stop.sh 后台发送，不消费返回值，只留日志）
_wechat_send_stop_notification() {
    local response_json="${1:-}"
    local thinking="${2:-}"

    local text
    text=$(_build_wechat_stop_text "$response_json" "$thinking")
    if [ $? -ne 0 ] || [ -z "$text" ]; then
        log_error "[wechat] Failed to build stop text (session=${SESSION_ID:-})"
        return 1
    fi

    send_wechat_text "stop" "$text"
}
