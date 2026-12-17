#!/bin/bash
# =============================================================================
# src/lib/core.sh - 核心函数库
#
# 整合项目路径、环境配置、日志功能的核心库
# 这是所有脚本的基础依赖，提供统一的初始化逻辑
#
# 功能模块:
#   1. 路径解析 - 获取项目根目录和各子目录路径
#   2. 环境配置 - 从 .env 文件读取配置
#   3. 日志记录 - 统一的日志接口
#
# 提供变量（source 后进程内可用）:
#   PROJECT_ROOT    - 项目根目录（一律按脚本自身位置推导，不进环境：
#                     防服务启动链注入值劫持其他部署拷贝的脚本）
# 导出变量（进环境，供 exec 的子进程读取）:
#   SRC_DIR         - 源代码目录 (src/)
#   LIB_DIR         - Shell 库目录 (src/lib/)
#   CONFIG_DIR      - 配置目录 (src/config/)
#   TEMPLATES_DIR   - 模板目录 (src/templates/)
#   SHARED_DIR      - 共享资源目录 (src/shared/)
#   LOG_DIR         - 日志目录 (log/)
#   RUNTIME_DIR     - 运行时目录 (runtime/)
#   AUTH_TOKEN_FILE - 认证令牌文件 (runtime/auth_token_<platform>.json)
#   PYTHON3         - Python 3 解释器路径 (自动检测)
#
# 函数:
#   get_project_root()    - 获取项目根目录
#   _init_python3()       - 初始化 Python 3 解释器路径（运行时）
#   get_config()          - 获取配置值
#   log()                 - 记录日志
#   log_init()            - 初始化日志
#   log_error()           - 记录错误日志
#   log_debug()           - 记录调试日志
#   log_input()           - 记录输入数据
#   log_command()         - 记录命令日志
#
# 使用示例:
#   source "$SCRIPT_DIR/lib/core.sh"
#   log "Starting process"
#   WEBHOOK_URL=$(get_config "FEISHU_WEBHOOK_URL" "")
# =============================================================================

# =============================================================================
# 第一部分：路径解析
# =============================================================================

# -----------------------------------------------------------------------------
# 获取项目根目录
# -----------------------------------------------------------------------------
# 功能：获取当前项目的根目录路径
# 用法：get_project_root
# 输出：项目根目录的绝对路径
#
# 实现原理：
#   1. 解析脚本真实路径（readlink -f，macOS 12.3 前回退 realpath / python3，
#      都没有时原样返回调用路径——非软链调用仍能解析）
#   2. 从 src/lib/core.sh 向上两级到达项目根目录
# -----------------------------------------------------------------------------
get_project_root() {
    local real_lib_dir
    real_lib_dir="$(dirname "$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || realpath "${BASH_SOURCE[0]}" 2>/dev/null || python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "${BASH_SOURCE[0]}" 2>/dev/null || printf '%s' "${BASH_SOURCE[0]}")")"
    # 从 src/lib/ 向上两级到项目根目录
    printf '%s' "$(cd "${real_lib_dir}/../.." && pwd)"
}

# 初始化路径变量：一律按脚本自身位置推导、不沿用环境值——
# 沿用 + export 会让服务启动的 agent/hook 子进程里其他部署拷贝的脚本
# 捡到注入值，写错日志目录、误判会话归属（多部署串台的根源之一）
PROJECT_ROOT="$(get_project_root)"

# 定义各目录路径
SRC_DIR="$PROJECT_ROOT/src"
LIB_DIR="$SRC_DIR/lib"
CONFIG_DIR="$SRC_DIR/config"
TEMPLATES_DIR="$SRC_DIR/templates"
SHARED_DIR="$SRC_DIR/shared"
LOG_DIR="$PROJECT_ROOT/log"
RUNTIME_DIR="$PROJECT_ROOT/runtime"

export SRC_DIR LIB_DIR CONFIG_DIR TEMPLATES_DIR SHARED_DIR LOG_DIR RUNTIME_DIR

# =============================================================================
# 第二部分：Python 环境初始化（运行时）
# =============================================================================
# 自动检测 Python 3 解释器，source 时自动执行
# 优先级：.env PYTHON_PATH > 项目 .venv > 激活 venv > 激活 conda > pyenv > PATH python3 > PATH python
# 完整检测（含 _PYTHON_PATH_INVALID 标志）在 install.sh 的 find_python3() 中
# =============================================================================

: "${PYTHON3:=}"
: "${_PYTHON3_VALIDATED:=}"

# 内部函数：验证路径是否为可用的 Python 3
# 参数：$1 - 候选 Python 路径
# 返回：0=是 Python 3, 1=不是/不可执行
_validate_python3() {
    local candidate="$1"
    [ -z "$candidate" ] && return 1
    [ ! -x "$candidate" ] && return 1
    # 验证主版本号是否为 3（排除 Python 2）
    "$candidate" -c "import sys; exit(0 if sys.version_info[0] == 3 else 1)" 2>/dev/null
}

# 初始化 Python 3 解释器路径（运行时使用）
# 优先级：.env PYTHON_PATH > 项目 .venv > 激活 venv > 激活 conda > pyenv > PATH python3 > PATH python
# 导出：$PYTHON3 - 找到的 Python 3 绝对路径，未找到时为空
_init_python3() {
    # 已经验证过，跳过子进程调用（避免每次 source 时重复验证）
    if [ -n "$PYTHON3" ] && [ "$_PYTHON3_VALIDATED" = "1" ]; then
        return 0
    fi

    # 已设置但未缓存验证结果，执行一次验证
    if [ -n "$PYTHON3" ] && _validate_python3 "$PYTHON3"; then
        _PYTHON3_VALIDATED="1"
        export PYTHON3 _PYTHON3_VALIDATED
        return 0
    fi

    local candidate=""

    # 1. .env 中 setup 持久化的路径（最可靠，已包含 venv/conda 信息）
    #    去除可能存在的引号（单引号或双引号）
    local env_file="${PROJECT_ROOT}/.env"
    if [ -f "$env_file" ]; then
        candidate=$(sed -n 's/^PYTHON_PATH=//p' "$env_file" 2>/dev/null | head -1)
        candidate="${candidate#\"}" ; candidate="${candidate%\"}"
        candidate="${candidate#\'}" ; candidate="${candidate%\'}"
        if _validate_python3 "$candidate"; then
            PYTHON3="$candidate"
            _PYTHON3_VALIDATED="1"
            export PYTHON3 _PYTHON3_VALIDATED
            return 0
        fi
    fi

    # 2. 项目根目录下的 .venv（未激活时也能检测）
    local project_venv="${PROJECT_ROOT}/.venv"
    if [ -d "$project_venv" ]; then
        for bin in "$project_venv/bin/python3" "$project_venv/bin/python"; do
            if _validate_python3 "$bin"; then
                PYTHON3="$bin"
                _PYTHON3_VALIDATED="1"
                export PYTHON3 _PYTHON3_VALIDATED
                return 0
            fi
        done
    fi

    # 3. 当前激活的 venv（VIRTUAL_ENV 环境变量）
    if [ -n "$VIRTUAL_ENV" ]; then
        for bin in "$VIRTUAL_ENV/bin/python3" "$VIRTUAL_ENV/bin/python"; do
            if _validate_python3 "$bin"; then
                PYTHON3="$bin"
                _PYTHON3_VALIDATED="1"
                export PYTHON3 _PYTHON3_VALIDATED
                return 0
            fi
        done
    fi

    # 4. 当前激活的 conda 环境（CONDA_PREFIX 环境变量）
    if [ -n "$CONDA_PREFIX" ]; then
        for bin in "$CONDA_PREFIX/bin/python3" "$CONDA_PREFIX/bin/python"; do
            if _validate_python3 "$bin"; then
                PYTHON3="$bin"
                _PYTHON3_VALIDATED="1"
                export PYTHON3 _PYTHON3_VALIDATED
                return 0
            fi
        done
    fi

    # 5. pyenv 管理的 Python（未通过 PATH 配置时的兜底检测）
    local pyenv_version=""
    local pyenv_root="${PYENV_ROOT:-$HOME/.pyenv}"

    # 项目级别：.python-version
    if [ -f "${PROJECT_ROOT}/.python-version" ]; then
        pyenv_version=$(cat "${PROJECT_ROOT}/.python-version" 2>/dev/null | head -1)
        [ "$pyenv_version" = "system" ] && pyenv_version=""
    fi

    # 全局级别：~/.pyenv/version
    if [ -z "$pyenv_version" ] && [ -f "$pyenv_root/version" ]; then
        pyenv_version=$(cat "$pyenv_root/version" 2>/dev/null | head -1)
        [ "$pyenv_version" = "system" ] && pyenv_version=""
    fi

    # 构造 pyenv Python 路径并验证
    if [ -n "$pyenv_version" ]; then
        for bin in "$pyenv_root/versions/$pyenv_version/bin/python3" "$pyenv_root/versions/$pyenv_version/bin/python"; do
            if _validate_python3 "$bin"; then
                PYTHON3="$bin"
                _PYTHON3_VALIDATED="1"
                export PYTHON3 _PYTHON3_VALIDATED
                return 0
            fi
        done
    fi

    # 6. PATH 中的 python3
    candidate=$(command -v python3 2>/dev/null)
    if _validate_python3 "$candidate"; then
        PYTHON3="$candidate"
        _PYTHON3_VALIDATED="1"
        export PYTHON3 _PYTHON3_VALIDATED
        return 0
    fi

    # 7. PATH 中的 python（某些系统只有 python 命令，需验证是否为 Python 3）
    candidate=$(command -v python 2>/dev/null)
    if _validate_python3 "$candidate"; then
        PYTHON3="$candidate"
        _PYTHON3_VALIDATED="1"
        export PYTHON3 _PYTHON3_VALIDATED
        return 0
    fi

    # 未找到
    PYTHON3=""
    _PYTHON3_VALIDATED=""
    export PYTHON3 _PYTHON3_VALIDATED
    return 1
}

# 自动初始化（静默）
_init_python3 2>/dev/null || true

# =============================================================================
# 第三部分：环境配置（.env）
# =============================================================================

# 内部变量
_ENV_FILE_CACHE=""
_ENV_FILE_LOADED="false"

# -----------------------------------------------------------------------------
# 加载 .env 文件到缓存
# -----------------------------------------------------------------------------
_load_env_cache() {
    [ "$_ENV_FILE_LOADED" = "true" ] && return

    local env_file="${CODE_ANYWHERE_ENV_FILE:-${PROJECT_ROOT}/.env}"
    if [ -f "$env_file" ]; then
        _ENV_FILE_CACHE=$(cat "$env_file")
    fi
    _ENV_FILE_LOADED="true"
}

# -----------------------------------------------------------------------------
# 从缓存中读取指定 key 的值
# -----------------------------------------------------------------------------
_read_from_cache() {
    local key="$1"

    [ -z "$_ENV_FILE_CACHE" ] && return 1

    local line value
    while IFS= read -r line; do
        # 跳过空行和注释
        [[ -z "$line" || "$line" =~ ^[[:space:]]*# ]] && continue

        # 匹配 key=value 格式
        if [[ "$line" =~ ^${key}= ]]; then
            # 提取等号后的值
            value="${line#*=}"
            # 去除首尾引号 (单引号或双引号)
            value="${value#\"}"
            value="${value%\"}"
            value="${value#\'}"
            value="${value%\'}"
            # 去除首尾空白
            value="${value#"${value%%[![:space:]]*}"}"
            value="${value%"${value##*[![:space:]]}"}"
            printf '%s' "$value"
            return 0
        fi
    done <<< "$_ENV_FILE_CACHE"

    return 1
}

# -----------------------------------------------------------------------------
# 获取配置值
# -----------------------------------------------------------------------------
# 功能：按优先级获取配置值
# 优先级：.env 文件 > 环境变量 > 默认值
#
# 用法：get_config KEY [DEFAULT]
# 参数：
#   $1 - 配置项名称 (如 FEISHU_WEBHOOK_URL)
#   $2 - 默认值 (可选，默认为空字符串)
# 输出：配置值
#
# 示例：
#   WEBHOOK=$(get_config "FEISHU_WEBHOOK_URL" "")
#   PORT=$(get_config "CALLBACK_SERVER_PORT" "8080")
# -----------------------------------------------------------------------------
get_config() {
    local key="$1"
    local default="${2:-}"

    # 确保缓存已加载
    _load_env_cache

    # 1. 优先从 .env 文件读取
    local env_value
    if env_value=$(_read_from_cache "$key"); then
        printf '%s' "$env_value"
        return
    fi

    # 2. 其次从环境变量读取
    local shell_env="${!key}"
    if [ -n "$shell_env" ]; then
        printf '%s' "$shell_env"
        return
    fi

    # 3. 使用默认值
    printf '%s' "$default"
}

# -----------------------------------------------------------------------------
# 重新加载 .env 文件
# -----------------------------------------------------------------------------
env_reload() {
    _ENV_FILE_CACHE=""
    _ENV_FILE_LOADED="false"
    _load_env_cache
}

# =============================================================================
# 第三部分：日志功能
# =============================================================================

# 日志文件路径
: "${LOG_FILE:=}"

# 日志配置
_LOG_MONTH_FORMAT="%Y-%m"
_LOG_DATE_FORMAT="%Y-%m-%d"
_LOG_DATETIME_FORMAT="%Y-%m-%d %H:%M:%S"
_LOG_HOOK_PATTERN="hook/{month}/{date}.log"
_LOG_COMMAND_PATTERN="command/{month}/{date}_{session}.log"

# -----------------------------------------------------------------------------
# 加载日志配置
# -----------------------------------------------------------------------------
_load_log_config() {
    local config_file="${SHARED_DIR}/logging.json"

    if [ -f "$config_file" ]; then
        # 一次性读出 5 个字段（每行一个），避免多次启动子进程；读取失败则保留顶部默认值
        local _cfg_out=""
        # 尝试使用 jq 读取配置
        if command -v jq &> /dev/null; then
            _cfg_out=$(jq -r '.month_format // "%Y-%m", .date_format // "%Y-%m-%d", .datetime_format // "%Y-%m-%d %H:%M:%S", .file_patterns.hook // "hook/{month}/{date}.log", .file_patterns.command // "command/{month}/{date}_{session}.log"' "$config_file" 2>/dev/null)
        # 尝试使用 python3 读取配置（chr(10) 即换行，使其保持单行可缩进且无需转义）
        elif [ -n "$PYTHON3" ]; then
            local _py='import sys, json; c = json.load(open(sys.argv[1])); p = c.get("file_patterns", {}); print(chr(10).join([c.get("month_format", "%Y-%m"), c.get("date_format", "%Y-%m-%d"), c.get("datetime_format", "%Y-%m-%d %H:%M:%S"), p.get("hook", "hook/{month}/{date}.log"), p.get("command", "command/{month}/{date}_{session}.log")]))'
            _cfg_out=$("$PYTHON3" -c "$_py" "$config_file" 2>/dev/null)
        fi

        if [ -n "$_cfg_out" ]; then
            IFS= read -r _LOG_MONTH_FORMAT
            IFS= read -r _LOG_DATE_FORMAT
            IFS= read -r _LOG_DATETIME_FORMAT
            IFS= read -r _LOG_HOOK_PATTERN
            IFS= read -r _LOG_COMMAND_PATTERN
        fi <<< "$_cfg_out"
    fi
}

# -----------------------------------------------------------------------------
# 初始化日志系统
# -----------------------------------------------------------------------------
# 功能：设置日志文件路径，创建日志目录
# 用法：log_init [log_file_path]
# 参数：
#   log_file_path - 可选，日志文件路径
# -----------------------------------------------------------------------------
log_init() {
    local log_file="${1:-}"

    # 加载配置
    _load_log_config

    if [ -n "$log_file" ]; then
        LOG_FILE="$log_file"
    else
        # date 一次输出两行（%n 为换行符）：第一行月份、第二行日期。同一时刻取值，
        # 避免两次 date 调用在午夜临界产生月/日错配（如 2026-05/2026-06-01）
        local log_month log_date
        {
            IFS= read -r log_month
            IFS= read -r log_date
        } <<< "$(date "+${_LOG_MONTH_FORMAT}%n${_LOG_DATE_FORMAT}")"
        local log_filename
        log_filename=$(echo "$_LOG_HOOK_PATTERN" | sed "s/{month}/${log_month}/g; s/{date}/${log_date}/g")
        LOG_FILE="${LOG_DIR}/${log_filename}"
    fi

    # 确保日志目录存在
    local log_dir_path
    log_dir_path="$(dirname "$LOG_FILE")"
    mkdir -p "$log_dir_path"

    # 创建日志文件
    touch "$LOG_FILE" 2>/dev/null || {
        echo "Warning: Cannot create log file: $LOG_FILE" >&2
        LOG_FILE="/dev/null"
    }

    export LOG_FILE
}

# -----------------------------------------------------------------------------
# 通用日志函数
# -----------------------------------------------------------------------------
log() {
    if [ -z "$LOG_FILE" ] || [ ! -f "$LOG_FILE" ]; then
        log_init
    fi

    echo "[$(date "+${_LOG_DATETIME_FORMAT}")] $1" >> "$LOG_FILE"
}

# -----------------------------------------------------------------------------
# 错误日志函数
# -----------------------------------------------------------------------------
log_error() {
    if [ -z "$LOG_FILE" ] || [ ! -f "$LOG_FILE" ]; then
        log_init
    fi

    echo "[$(date "+${_LOG_DATETIME_FORMAT}")] ERROR: $1" >> "$LOG_FILE"
}

# -----------------------------------------------------------------------------
# 原始日志函数（不带时间戳）
# -----------------------------------------------------------------------------
log_raw() {
    if [ -z "$LOG_FILE" ] || [ ! -f "$LOG_FILE" ]; then
        log_init
    fi

    echo "$1" >> "$LOG_FILE"
}

# -----------------------------------------------------------------------------
# 调试日志函数
# -----------------------------------------------------------------------------
log_debug() {
    if [ "${DEBUG:-0}" != "1" ]; then
        return
    fi

    if [ -z "$LOG_FILE" ] || [ ! -f "$LOG_FILE" ]; then
        log_init
    fi

    echo "[$(date "+${_LOG_DATETIME_FORMAT}")] DEBUG: $1" >> "$LOG_FILE"
}

# -----------------------------------------------------------------------------
# 记录输入数据
# -----------------------------------------------------------------------------
log_input() {
    local json_data="${1:-$INPUT}"

    if [ -z "$LOG_FILE" ] || [ ! -f "$LOG_FILE" ]; then
        log_init
    fi

    {
        echo "=========================================="
        echo "时间: $(date "+${_LOG_DATETIME_FORMAT}")"
        echo "=========================================="
        echo ""
        echo "=== 原始 JSON 数据 ==="
        echo "$json_data" | if command -v jq &> /dev/null; then jq .; else cat; fi
        echo ""
    } >> "$LOG_FILE"
}

# -----------------------------------------------------------------------------
# 记录命令日志
# -----------------------------------------------------------------------------
# 功能：将工具命令内容记录到按 session 分组的日志文件
# 用法：log_command "command_content" "request_id" "tool_name" "session_id"
# 参数：
#   $1 - command_content  - 命令内容（必填）
#   $2 - request_id       - 请求 ID（可选，默认 unknown）
#   $3 - tool_name        - 工具名称（可选，默认 unknown）
#   $4 - session_id       - 会话 ID（可选，默认 unknown）
# 输出：写入日志到 ${LOG_DIR}/command/${month}/${date}_${session_id}.log
# 返回：0 = 成功
# -----------------------------------------------------------------------------
log_command() {
    local command_content="$1"
    local request_id="${2:-unknown}"
    local tool_name="${3:-unknown}"
    local session_id="${4:-unknown}"

    # date 一次输出两行（%n 为换行符）：第一行月份、第二行日期。同一时刻取值，
    # 避免两次 date 调用在午夜临界产生月/日错配（如 2026-05/2026-06-01）
    local log_month log_date
    {
        IFS= read -r log_month
        IFS= read -r log_date
    } <<< "$(date "+${_LOG_MONTH_FORMAT}%n${_LOG_DATE_FORMAT}")"
    # session_id 来自外部输入且进入文件名，清洗为文件名安全字符，
    # 防止 sed 替换被特殊字符（/ & \）破坏及路径穿越
    local safe_session="${session_id//[^A-Za-z0-9._-]/_}"
    local log_filename
    log_filename=$(echo "$_LOG_COMMAND_PATTERN" | sed "s/{month}/${log_month}/g; s/{date}/${log_date}/g; s/{session}/${safe_session}/g")
    local log_file="${LOG_DIR}/${log_filename}"
    mkdir -p "$(dirname "$log_file")"

    {
        echo "=========================================="
        echo "时间: $(date "+${_LOG_DATETIME_FORMAT}")"
        echo "请求 ID: ${request_id}"
        echo "工具: ${tool_name}"
        echo "------------------------------------------"
        echo "$command_content"
        echo ""
    } >> "$log_file"

    log "Command logged to: ${log_filename}"
}

# 认证令牌文件按 IM_PLATFORM 分文件（与服务端 AuthTokenStore 同规则）。
# 空值兜底与 im.sh 的 IM_PLATFORM 分发写法一致；get_config 定义在文件
# 前部，故此赋值放文件尾
_auth_token_platform=$(get_config "IM_PLATFORM" "feishu")
[ -z "$_auth_token_platform" ] && _auth_token_platform="feishu"
AUTH_TOKEN_FILE="$RUNTIME_DIR/auth_token_${_auth_token_platform}.json"
unset _auth_token_platform
export AUTH_TOKEN_FILE
