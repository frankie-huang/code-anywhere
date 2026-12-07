#!/bin/bash
# =============================================================================
# src/start-server.sh - 启动/停止 code-anywhere 回调服务
#
# 用法:
#   ./src/start-server.sh [start|stop|restart|status|state]
#   不带参数默认为 start
#
# 功能:
#   启动 HTTP + Socket 双协议服务器，处理飞书按钮回调请求
#
# 环境变量:
#   FEISHU_WEBHOOK_URL          - 飞书 Webhook URL (可选，仅用于日志)
#   CALLBACK_SERVER_URL         - 回调服务外部访问地址 (默认: http://localhost:8080)
#   CALLBACK_SERVER_PORT        - HTTP 服务端口 (默认: 8080)
#   PERMISSION_SOCKET_PATH      - Unix Socket 路径 (默认: /tmp/claude-permission.sock)
#   PERMISSION_REQUEST_TIMEOUT  - 权限请求超时秒数 (需为正整数，默认值见 .env.example)
# =============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# 引入配置模块 (优先级: .env > 环境变量 > 默认值)
# PROJECT_ROOT / RUNTIME_DIR / LOG_DIR 由 core.sh 统一推导（readlink -f 物理路径），
# 本脚本不自算：is_running 依赖命令行与 PROJECT_ROOT 同形态匹配，逻辑/物理两套
# 形态并存时（symlink 路径调用）会误判服务未运行
source "${SCRIPT_DIR}/lib/core.sh"

SERVER_DIR="${PROJECT_ROOT}/src/server"
STATE_FILE="${RUNTIME_DIR}/server.state"
PID_FILE="${RUNTIME_DIR}/server.pid"  # 旧版兼容，仅读取迁移用

# 确保目录存在（log/ 供 startup_error.log 重定向使用）
mkdir -p "$LOG_DIR"
mkdir -p "$RUNTIME_DIR"

# =============================================================================
# 状态持久化（内部方法：读写删统一封装，外部不直接操作 STATE_FILE / PID_FILE）
# =============================================================================

# 读取状态数据
# 用法: _state_read [field]  — 指定字段返回值，不指定返回原始 JSON
# 无状态文件时返回 1
_state_read() {
    [ -f "$STATE_FILE" ] || return 1
    if [ -z "${1:-}" ]; then
        cat "$STATE_FILE"
    else
        "$PYTHON3" -c "import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2],''))" "$STATE_FILE" "$1" 2>/dev/null
    fi
}

# 写入状态（PID + 运行参数），同时清理旧版 PID 文件
_state_write() {
    local pid="$1" port="$2" socket_path="$3"
    "$PYTHON3" -c "
import json, sys
with open(sys.argv[4], 'w') as f:
    json.dump({'pid': int(sys.argv[1]), 'port': sys.argv[2], 'socket_path': sys.argv[3]}, f)
" "$pid" "$port" "$socket_path" "$STATE_FILE"
    rm -f "$PID_FILE"
}

# 清除状态文件
_state_clear() {
    rm -f "$STATE_FILE" "$PID_FILE"
}

# 获取进程 ID（优先从状态文件读取，降级读旧版 PID 文件）
get_pid() {
    _state_read pid || { [ -f "$PID_FILE" ] && cat "$PID_FILE"; }
}

# 检查 pid 是否为存活且归属本目录的服务进程，否则返回 1
# 用法: _pid_owned_by_project <pid>
# 归属依据: 命令行含本目录路径——目录拷贝会连带 runtime/server.state，其中 pid
#   可能指向其他目录的存活服务，仅凭 pid 存活会误认他人服务（init 豁免占用检测、stop 误停）
# 命令行读取: Linux 读 /proc/<pid>/cmdline，不用 ps -p（busybox 的 ps 无 -p 选项、
#   -o 无 command 字段，Alpine 默认未装 procps）；cmdline 不可读（hidepid）或无 /proc（macOS）时降级 ps
# 存活判定: 不用 kill -0——对他人进程返回 EPERM，会把活服务误判为已退出
_pid_owned_by_project() {
    local pid="$1"
    local cmd
    # 非数字 pid（旧 PID 文件残留等）按不存在处理，同时避免拼接出越界 /proc 路径
    case "$pid" in
        *[!0-9]*) return 1 ;;
    esac
    if [ -r "/proc/$pid/cmdline" ]; then
        # /proc/<tid>/cmdline 同样可读且与主进程相同，pid 恰被复用为线程 TID 时会误认
        # （stop 会向该数值发信号，打到的是整个进程），核对 Tgid 只采信线程组长
        [ "$(awk '/^Tgid:/{print $2}' "/proc/$pid/status" 2>/dev/null)" = "$pid" ] || return 1
        cmd=$(cat "/proc/$pid/cmdline" 2>/dev/null | tr '\000' ' ')
    elif [ -d "/proc/self" ] && [ ! -d "/proc/$pid" ]; then
        # Linux 上 pid 目录不存在：已退出，或 hidepid 对当前用户隐藏（ps 同样查不到）
        return 1
    else
        # 进程存活但命令行不在 /proc（Linux hidepid）或系统无 /proc（macOS），降级 ps
        cmd=$(ps -p "$pid" -o command= 2>/dev/null)
    fi
    case "$cmd" in
        *"${PROJECT_ROOT}/"*) return 0 ;;
    esac
    return 1
}

# 检查服务是否运行
is_running() {
    local pid=$(get_pid)
    if [ -z "$pid" ]; then
        return 1
    fi

    if _pid_owned_by_project "$pid"; then
        return 0
    fi
    # 状态文件指向他人进程或进程已不存在，清理
    _state_clear
    return 1
}

# 输出服务运行状态（JSON 格式，供其他脚本读取）
show_state() {
    if ! is_running; then
        echo "{}"
        return 1
    fi
    local raw
    raw=$(_state_read)
    if [ -n "$raw" ]; then
        echo "$raw"
    else
        # 旧版兼容：只有 PID 文件，无 state 数据
        local pid=$(get_pid)
        echo "{\"pid\":$pid,\"port\":\"\",\"socket_path\":\"\"}"
    fi
}

# state 子命令：提前退出，确保只输出 JSON，不受后续 echo 影响
if [ "${1:-start}" = "state" ]; then
    if [ -n "$PYTHON3" ]; then
        show_state
        exit $?
    fi
    echo "{}"
    exit 1
fi

# =============================================================================
# 以下为人类交互逻辑（state 已提前退出，不会执行到这里）
# =============================================================================

# 检查 Python 3（使用 core.sh 统一检测的 PYTHON3 变量）
if [ -z "$PYTHON3" ]; then
    echo "Error: python3 is required but not found."
    echo "Searched: .env PYTHON_PATH, .venv, VIRTUAL_ENV, CONDA_PREFIX, pyenv, PATH"
    exit 1
fi
echo "Using Python: $PYTHON3"

# 验证 .env 中的 PYTHON_PATH 是否与实际使用的 Python 一致
# core.sh 已完成检测和验证，此处仅对比 .env 值与检测结果是否一致
validate_env_python_path() {
    local env_file="${PROJECT_ROOT}/.env"
    [ ! -f "$env_file" ] && return 0

    local env_python_path
    env_python_path=$(sed -n 's/^PYTHON_PATH=//p' "$env_file" 2>/dev/null | head -1)
    [ -z "$env_python_path" ] && return 0

    # 去除引号
    env_python_path="${env_python_path#\"}" ; env_python_path="${env_python_path%\"}"
    env_python_path="${env_python_path#\'}" ; env_python_path="${env_python_path%\'}"

    # 对比 .env 记录的路径与 core.sh 实际检测到的路径
    if [ "$env_python_path" != "$PYTHON3" ]; then
        echo ""
        echo "Warning: PYTHON_PATH in .env ($env_python_path) differs from detected Python ($PYTHON3)"
        echo "         To fix, manually edit .env or re-run ./setup.sh with configuration parameters"
        echo ""
        return 1
    fi

    return 0
}

# =============================================================================
# 服务管理
# =============================================================================

# 启动服务
start_service() {
    if is_running; then
        local pid=$(get_pid)
        echo "Service is already running (PID: $pid)"
        return 0
    fi

    echo "Starting code-anywhere Callback Server..."

    # 验证 .env 中的 PYTHON_PATH（如果存在）
    validate_env_python_path

    # 检查必需的配置
    local webhook_url
    webhook_url=$(get_config "FEISHU_WEBHOOK_URL" "")
    if [ -z "$webhook_url" ]; then
        echo "Warning: FEISHU_WEBHOOK_URL is not set. Notifications will be skipped."
    fi

    # 后台启动服务：stdout 丢弃（由 Python 内部 FileHandler 直接写日志文件），stderr 捕获到错误文件
    local date_part
    date_part=$(date +%Y-%m-%d)
    local log_file="$LOG_DIR/callback/${date_part%-*}/${date_part}.log"
    local error_file="$LOG_DIR/startup_error.log"
    nohup "$PYTHON3" "${SERVER_DIR}/main.py" >/dev/null 2>"$error_file" &
    local pid=$!

    # 写入状态（PID + 实际运行参数）
    local _port _socket_path
    _port=$(get_config "CALLBACK_SERVER_PORT" "8080")
    _socket_path=$(get_config "PERMISSION_SOCKET_PATH" "/tmp/claude-permission.sock")
    _state_write "$pid" "$_port" "$_socket_path"

    # 等待启动完成（每秒检查一次）
    # 服务初始化约需 5 秒，成功后继续运行，失败则进程退出
    local count=0
    local min_stable_time=5  # 进程至少稳定运行 5 秒才算成功
    local startup_timeout=$((min_stable_time + 2))  # 超时保护

    echo -n "Waiting for service to start"
    while [ $count -lt $startup_timeout ]; do
        echo -n "."
        sleep 1
        count=$((count + 1))

        # 如果进程已退出，立即失败
        if ! is_running; then
            echo " failed."
            echo "Failed to start service."
            if [ -s "$error_file" ]; then
                echo "Error:"
                cat "$error_file"
            else
                echo "Check logs: $log_file"
            fi
            _state_clear
            return 1
        fi

        # 进程稳定运行超过 min_stable_time 秒且无致命错误，认为启动成功
        if [ $count -ge $min_stable_time ]; then
            if [ -s "$error_file" ] && grep -qE "^Traceback|^OSError:|^Exception:" "$error_file" 2>/dev/null; then
                echo " failed."
                echo "Failed to start service."
                echo "Error:"
                cat "$error_file"
                _state_clear
                return 1
            fi
            # 进程稳定运行且无致命错误
            echo " done."
            echo "Service started successfully (PID: $pid)"
            echo "Logs: $log_file"
            rm -f "$error_file"
            return 0
        fi
    done

    # 超时
    echo " timeout."
    echo "Check logs: $log_file"
    return 1
}

# 停止服务
stop_service() {
    if ! is_running; then
        echo "Service is not running."
        _state_clear
        return 0
    fi

    local pid=$(get_pid)
    echo -n "Stopping service (PID: $pid)"

    # 尝试优雅关闭
    kill "$pid" 2>/dev/null

    # 等待进程优雅退出：正常约 3.5 秒（WS 通知 1s + 各客户端停止），
    # 异常路径下各 join 会耗满超时，故留出充足余量，避免被下方 SIGKILL 打断
    local count=0
    while is_running && [ $count -lt 15 ]; do
        echo -n "."
        sleep 1
        count=$((count + 1))
    done

    # 如果还在运行，强制终止
    if is_running; then
        echo " timeout."
        echo "Force killing service..."
        kill -9 "$pid" 2>/dev/null
        sleep 1
    else
        echo " done."
    fi

    # 清理 socket 文件（优先从 state 读取实际运行时路径，降级读 .env）
    local socket_path
    socket_path=$(_state_read socket_path 2>/dev/null)
    [ -z "$socket_path" ] && socket_path=$(get_config "PERMISSION_SOCKET_PATH" "/tmp/claude-permission.sock")
    if [ -S "$socket_path" ]; then
        rm -f "$socket_path"
        echo "Cleaned up socket file: $socket_path"
    fi

    # 先确认进程状态，再清理状态文件
    if is_running; then
        echo "Failed to stop service."
        return 1
    else
        echo "Service stopped."
        _state_clear
        return 0
    fi
}

# 重启服务
restart_service() {
    echo "Restarting service..."
    stop_service
    sleep 1
    start_service
}

# 显示服务状态
show_status() {
    if is_running; then
        local pid=$(get_pid)
        echo "Service is running (PID: $pid)"

        # 显示端口监听状态（优先从 state 读取实际运行值）
        if command -v netstat &> /dev/null; then
            local port
            port=$(_state_read port 2>/dev/null)
            [ -z "$port" ] && port=$(get_config "CALLBACK_SERVER_PORT" "8080")
            if netstat -tln 2>/dev/null | grep -q ":$port "; then
                echo "HTTP server listening on port $port"
            fi
        fi

        # 显示 socket 文件状态（优先从 state 读取实际运行值）
        local socket_path
        socket_path=$(_state_read socket_path 2>/dev/null)
        [ -z "$socket_path" ] && socket_path=$(get_config "PERMISSION_SOCKET_PATH" "/tmp/claude-permission.sock")
        if [ -S "$socket_path" ]; then
            echo "Socket server listening on $socket_path"
        fi

        return 0
    else
        echo "Service is not running."
        return 1
    fi
}

# =============================================================================
# 主逻辑
# =============================================================================

case "${1:-start}" in
    start)
        start_service
        ;;
    stop)
        stop_service
        ;;
    restart)
        restart_service
        ;;
    status)
        show_status
        ;;
    state)
        # 正常由上方 state 提前退出分支处理，此处为兜底
        show_state
        ;;
    *)
        echo "Usage: $0 {start|stop|restart|status|state}"
        exit 1
        ;;
esac

exit $?
