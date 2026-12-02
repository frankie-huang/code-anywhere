"""iLink 微信扫码登录

首次启动时通过扫码获取 bot_token + owner_id（ilink_user_id），
后续启动从 runtime/wechat_token.json 直接读取，无需重复登录。

token 长期有效（无明确过期时间），但可能因腾讯风控失效；
失效时需要重新扫码登录（手动删 token 文件触发）。
"""

import json
import logging
import shutil
import subprocess
import time
from http.client import HTTPException
from typing import Callable, Optional, Tuple
from urllib import request as url_request

logger = logging.getLogger(__name__)

# 扫码状态轮询间隔
POLL_INTERVAL_SEC = 2
# 扫码总超时（deadline 计时，见下方循环；单次状态请求为长轮询，挂 35 秒）
LOGIN_TIMEOUT_SEC = 300
SINGLE_POLL_TIMEOUT_SEC = 35


def _http_get_json(url: str, timeout: int = 30) -> dict:
    """GET 请求返回 JSON dict（QR 登录端点无需 Bearer token）

    Args:
        url: 请求 URL
        timeout: 超时秒数（get_qrcode_status 是长轮询，需要 30+ 秒）

    顶层非 dict（合法 JSON null / 数组等）抛 ValueError——调用方按解析失败
    处理，避免 None.get() 的 AttributeError 逃出登录流程
    """
    req = url_request.Request(url, method='GET')
    with url_request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode('utf-8')
        data = json.loads(raw) if raw else {}
        if not isinstance(data, dict):
            raise ValueError(f'non-dict JSON body: {type(data).__name__}')
        return data


def _try_open_url(url: str) -> None:
    """尝试用系统默认程序打开 URL（服务器上通常无 GUI，主要靠用户复制）

    参数列表方式调用（不经 shell）——URL 来自远端 QR 端点响应，经 shell
    拼接会让其中的 $() / 反引号被本地执行；Popen 不 wait，保持原后台语义
    """
    for name in ('xdg-open', 'open', 'wslview'):
        opener = shutil.which(name)
        if opener:
            try:
                subprocess.Popen([opener, url],
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            except OSError as e:
                logger.warning("[wechat-login] %s 打开 URL 失败: %s", opener, e)
            return


def login(base_url: str, interactive: bool = False) -> Optional[Tuple[str, str]]:
    """QR 扫码登录

    Args:
        base_url: iLink API 地址
        interactive: True 时用 print 输出到终端（setup_init.py 调用）；
                     False 时用 logger 输出到日志文件（adapter fallback）

    Returns:
        (bot_token, owner_id) — owner_id 即 ilink_user_id，发消息时作为 receive_id
        登录失败/超时返回 None
    """
    def _emit(msg: str) -> None:
        if interactive:
            print(msg)
        else:
            logger.info(msg)

    _emit(f'[wechat-login] 开始扫码登录（base_url={base_url}）')
    _emit("=" * 60)
    _emit("iLink 微信扫码登录")
    _emit("=" * 60)

    # 1. 获取二维码
    try:
        resp = _http_get_json(
            f'{base_url}/ilink/bot/get_bot_qrcode?bot_type=3',
            timeout=15,
        )
    except Exception as e:
        logger.error("[wechat-login] 获取二维码失败: %s", e)
        return None

    if resp.get('ret', -1) != 0:
        logger.error("[wechat-login] 获取二维码失败: %s", resp)
        return None

    qr_key = resp.get('qrcode', '')
    qr_url = resp.get('qrcode_img_content', '')
    if not qr_key or not qr_url:
        logger.error("[wechat-login] 返回数据缺少 qrcode 字段")
        return None

    # 2. 输出二维码 URL
    _emit("[wechat-login] 请用微信扫描二维码登录")
    _emit("[wechat-login] 步骤 1: 浏览器打开此 URL 显示二维码图片:")
    _emit(f'[wechat-login]   {qr_url}')
    _emit("[wechat-login] 步骤 2: 用微信「扫一扫」扫描浏览器中的二维码图片")
    _try_open_url(qr_url)

    # 3. 轮询扫码状态
    return _poll_login_status(base_url, qr_key, _emit)


def _poll_login_status(base_url: str, qr_key: str,
                       _emit: Callable[[str], None]) -> Optional[Tuple[str, str]]:
    """轮询扫码状态直到确认/过期/总超时（login 的子步骤）

    长轮询：用户扫码前服务端会挂起，单次挂 35 秒。超时按总时长（deadline）
    控制——单次请求失败也消耗预算，按次数计数会让最坏情况（每次都请求超时）
    拖到次数 × 37s，远超 5 分钟
    """
    deadline = time.monotonic() + LOGIN_TIMEOUT_SEC
    attempt = 0
    last_status = ''
    while time.monotonic() < deadline:
        attempt += 1
        remaining = deadline - time.monotonic()
        try:
            status_resp = _http_get_json(
                f'{base_url}/ilink/bot/get_qrcode_status?qrcode={qr_key}',
                timeout=min(SINGLE_POLL_TIMEOUT_SEC, max(int(remaining), 1)),
            )
        except (OSError, ValueError, HTTPException) as e:
            # URLError / HTTPError / TimeoutError / socket.timeout 都是 OSError 子类；
            # body 非 JSON（代理错误页）或顶层非 dict 时抛 ValueError（见
            # _http_get_json）；body 短于 Content-Length 时 read() 抛
            # IncompleteRead（HTTPException 子类）。均不逃出——炸调用方会让
            # 扫码流程意外中断而非在 deadline 内重试
            logger.warning("[wechat-login] 查询状态失败（attempt %d，剩余 %ds）: %s",
                           attempt, int(deadline - time.monotonic()), e)
            time.sleep(min(POLL_INTERVAL_SEC, max(deadline - time.monotonic(), 0)))
            continue

        status = status_resp.get('status', 'wait')

        if status != last_status:
            if status == 'wait':
                _emit("[wechat-login] 等待扫码...")
            elif status == 'scaned':
                _emit("[wechat-login] 已扫码，请在手机上点击确认登录...")
            elif status == 'confirmed':
                token = status_resp.get('bot_token', '')
                bot_id = status_resp.get('ilink_bot_id', '')
                user_id = status_resp.get('ilink_user_id', '')
                _emit(f'[wechat-login] 登录成功 (bot_id={bot_id}, user_id={user_id})')
                if token and user_id:
                    return token, user_id
                logger.error("[wechat-login] 登录成功但缺少 token 或 user_id")
                return None
            elif status == 'expired':
                logger.error("[wechat-login] 二维码已过期")
                return None
            else:
                logger.warning("[wechat-login] 未知状态: %s", status)
            last_status = status

        time.sleep(min(POLL_INTERVAL_SEC, max(deadline - time.monotonic(), 0)))

    logger.error("[wechat-login] 扫码超时（%d 秒）", LOGIN_TIMEOUT_SEC)
    return None
