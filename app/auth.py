"""
登录认证模块

实现方式：签名 Cookie 会话，不依赖任何第三方库，
只用标准库的 hmac + hashlib + secrets + time。

工作流程：
  1. 用户提交用户名密码 → authenticate_user 校验
  2. 校验通过 → create_session_token 生成「用户名.时间戳.签名」
  3. 后续请求带上该 Cookie → verify_session_token 验签并检查有效期

安全说明：
  · 签名使用 HMAC-SHA256，密钥取自 SECRET_KEY（未配置时回退为 WEB_PASSWORD）
  · 比较使用 hmac.compare_digest，防止时序攻击
  · 会话默认有效期 7 天
"""

import hashlib
import hmac
import secrets
import time
from typing import Optional

from app.config import settings

COOKIE_NAME = "oci_monitor_session"
COOKIE_MAX_AGE = 86400 * 7          # 会话有效期：7 天（秒）
SIGNATURE_DELIMITER = "."           # 令牌各段的分隔符


def _get_secret_key() -> str:
    """获取签名密钥。

    优先级：SECRET_KEY > WEB_PASSWORD > 内置固定值
    建议显式配置 SECRET_KEY，否则修改密码会导致所有会话失效。
    """
    return settings.SECRET_KEY or settings.WEB_PASSWORD or "oci-monitor-fallback-key"


def create_session_token(username: str) -> str:
    """生成签名会话令牌，格式为「用户名.时间戳.签名」。"""
    secret = _get_secret_key()
    payload = f"{username}{SIGNATURE_DELIMITER}{int(time.time())}"
    sig = hmac.new(
        secret.encode(), payload.encode(), hashlib.sha256
    ).hexdigest()[:32]
    return f"{payload}{SIGNATURE_DELIMITER}{sig}"


def verify_session_token(token: str) -> Optional[str]:
    """校验会话令牌。

    参数:
        token Cookie 中的令牌字符串

    返回:
        校验通过返回用户名；否则返回 None
    """
    if not token:
        return None

    parts = token.split(SIGNATURE_DELIMITER)
    if len(parts) != 3:
        return None

    username, ts_str, sig = parts

    # 用户名必须仍在有效用户列表中（支持改密码后失效）
    valid_users = _get_valid_users()
    if username not in valid_users:
        return None

    # 验签（使用常量时间比较，防时序攻击）
    secret = _get_secret_key()
    payload = f"{username}{SIGNATURE_DELIMITER}{ts_str}"
    expected_sig = hmac.new(
        secret.encode(), payload.encode(), hashlib.sha256
    ).hexdigest()[:32]

    if not hmac.compare_digest(sig, expected_sig):
        return None

    # 检查是否过期
    try:
        ts = int(ts_str)
    except ValueError:
        return None

    if time.time() - ts > COOKIE_MAX_AGE:
        return None

    return username


def authenticate_user(username: str, password: str) -> bool:
    """校验用户名密码是否正确。"""
    valid_users = _get_valid_users()

    if username in valid_users:
        # 常量时间比较，防时序攻击
        return hmac.compare_digest(valid_users[username], password)

    return False


def _get_valid_users() -> dict:
    """从配置构造有效用户字典。"""
    users = {}
    if settings.WEB_USERNAME and settings.WEB_PASSWORD:
        users[settings.WEB_USERNAME] = settings.WEB_PASSWORD
    return users


def is_auth_required() -> bool:
    """判断是否启用了登录保护（用户名与密码都配置了才启用）。"""
    return bool(settings.WEB_USERNAME and settings.WEB_PASSWORD)
