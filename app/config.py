"""
配置模块

配置来源与优先级（从高到低）：
  1. 环境变量（docker-compose.yml 的 environment 段）
  2. 面板设置覆盖文件（data/settings_override.json，面板「保存设置」写入）
  3. 代码中的默认值

设计说明：
  环境变量优先级最高，适合由运维在部署时固定下来的值（如时区、端口）；
  面板里可改的项（Webhook、阈值、间隔）通常不写在环境变量里，
  这样面板修改后会落到覆盖文件中，容器重启依然生效。
"""

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict

from dotenv import load_dotenv

logger = logging.getLogger("oci-monitor")

# 加载项目根目录下的 .env 文件（若不存在则静默跳过）
_env_path = Path(__file__).parent.parent / ".env"
load_dotenv(_env_path)

# 面板设置覆盖文件路径，可通环境变量自定义
# 默认放在数据目录下，该目录已挂载，容器重建不会丢失
_OVERRIDE_PATH = Path(
    os.getenv("SETTINGS_OVERRIDE_FILE", "/app/data/settings_override.json")
)


def _load_overrides() -> Dict[str, Any]:
    """读取面板保存的覆盖配置，读取失败时返回空字典。"""
    try:
        if _OVERRIDE_PATH.exists():
            raw = _OVERRIDE_PATH.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
            logger.warning("覆盖配置文件格式不是字典，已忽略")
    except Exception as e:
        logger.warning(f"读取覆盖配置失败，将使用环境变量与默认值：{e}")
    return {}


_OVERRIDES: Dict[str, Any] = _load_overrides()


def _raw(key: str, default: str = "") -> str:
    """按优先级取原始字符串值：环境变量 > 覆盖文件 > 默认值。"""
    val = os.getenv(key)
    if val is not None and val != "":
        return val
    if key in _OVERRIDES and _OVERRIDES[key] not in (None, ""):
        return str(_OVERRIDES[key])
    return default


def _str(key: str, default: str = "") -> str:
    return _raw(key, default)


def _int(key: str, default: int) -> int:
    try:
        return int(_raw(key, str(default)))
    except (TypeError, ValueError):
        return default


def _float(key: str, default: float) -> float:
    try:
        return float(_raw(key, str(default)))
    except (TypeError, ValueError):
        return default


def _bool(key: str, default: bool) -> bool:
    return _raw(key, str(default)).strip().lower() in ("1", "true", "yes", "on")


class Settings:
    """全局配置，所有值来自环境变量或覆盖文件。"""

    # ==================================================================
    # OCI 身份认证
    # ==================================================================
    # 以下四项可在 OCI 控制台「用户设置 → API 密钥」处获取
    OCI_TENANCY_OCID: str = _str("OCI_TENANCY_OCID", "")   # 租户 OCID
    OCI_USER_OCID: str = _str("OCI_USER_OCID", "")         # 用户 OCID
    OCI_FINGERPRINT: str = _str("OCI_FINGERPRINT", "")     # 公钥指纹
    OCI_REGION: str = _str("OCI_REGION", "ap-tokyo-1")     # 区域，如 us-phoenix-1
    OCI_KEY_FILE: str = _str("OCI_KEY_FILE", "/app/config/oci_api_key.pem")

    # ==================================================================
    # Webhook 通知
    # ==================================================================
    WEBHOOK_URL: str = _str("WEBHOOK_URL", "")
    # 可选类型：custom（自定义）/ wecom（企业微信）/ feishu（飞书）/ dingtalk（钉钉）
    WEBHOOK_TYPE: str = _str("WEBHOOK_TYPE", "custom")

    # ==================================================================
    # 监控间隔（单位：秒）
    # ==================================================================
    MONITOR_INTERVAL: int = _int("MONITOR_INTERVAL", 300)                  # 资源指标采集
    BILLING_CHECK_INTERVAL: int = _int("BILLING_CHECK_INTERVAL", 3600)     # 账单检查
    STATUS_CHECK_INTERVAL: int = _int("STATUS_CHECK_INTERVAL", 60)         # 实例状态检查

    # ==================================================================
    # 告警阈值
    # ==================================================================
    ALERT_CPU_THRESHOLD: int = _int("ALERT_CPU_THRESHOLD", 85)       # CPU 使用率 %
    ALERT_MEMORY_THRESHOLD: int = _int("ALERT_MEMORY_THRESHOLD", 90)  # 内存使用率 %
    # 磁盘容量告警阈值（%）。OCI Monitoring 不提供容量指标，
    # 本项针对的是面板自行读取的文件系统容量（见 main.py 的 _disk_usage）。
    ALERT_DISK_THRESHOLD: int = _int("ALERT_DISK_THRESHOLD", 85)
    # 预算告警金额（美元）。含义：OCI 账户的实际花费一旦超过这个金额，
    # 就立即推送 Webhook 通知。0 表示不启用该项。
    #
    # 默认值取 $0.01 而非 0：
    #   本面板主要面对 PAYG（按量付费）账户。与 Always Free 不同，
    #   PAYG 超出免费额度**会直接扣费**而不是服务不可用，因此任何非零花费
    #   都应尽快知晓。0.01 相当于"只要产生任何费用就告警"，
    #   配合 SILENCE_SPEND_HOURS（默认 6 小时静默）不会刷屏。
    #   若确实不想启用，在面板里填 0 即可。
    #
    # 与 OCI 预算（Budget）的区别：
    #   · OCI 预算的金额是在 OCI 控制台里创建的，代码只能读取（见 billing_monitor.get_budgets）
    #   · 本项是面板自己定义的阈值，只用于本地判断是否发通知，不会影响 OCI 计费
    #   · 两者互不影响，可同时启用（预算使用率 90%/100% + 自定义金额超限）
    ALERT_BUDGET_LIMIT: float = _float("ALERT_BUDGET_LIMIT", 0.01)

    # ==================================================================
    # 流量监控（基于 vnStat）
    # ==================================================================
    # ⚠️ 为什么不用 OCI 的 NetworksBytesIn/Out：
    #   那两个指标是「自实例启动至今」的累计计数器，不按自然月归零，
    #   还包含容器网络内部流量，无法判断本月是否超出免费额度。
    #   因此改为读取本机 vnStat 数据库，它与 OCI 计费口径一致
    #   （自然月、只算出站）。
    #
    # 网卡名：必须填真实对外网卡，不能填 docker0/br-* 这类网桥，
    # 否则会把容器之间互访的流量重复计入。
    TRAFFIC_INTERFACE: str = _str("TRAFFIC_INTERFACE", "enp0s6")

    # 出站免费额度（TB）。OCI 每自然月前 10 TB 出站免费（按大区计）。
    # 这里按十进制 TB（1000^4 字节）计算，与 OCI 计费单位一致。
    # 设为 9 而非 10，是故意留 1 TB 安全余量：等到真用满 10 TB 才告警
    # 往往已经来不及，留余量可以让用户在计费发生前就介入。
    TRAFFIC_LIMIT_TB: float = _float("TRAFFIC_LIMIT_TB", 9.0)

    # 接近阈值的提醒百分比。例如 90 表示用量达到额度的 90% 时先发一次警告，
    # 此时尚未超限、不产生费用，只是提醒尽快处理。
    TRAFFIC_WARN_PERCENT: float = _float("TRAFFIC_WARN_PERCENT", 90.0)

    # ==================================================================
    # Web 面板
    # ==================================================================
    WEB_PORT: int = _int("WEB_PORT", 8199)
    WEB_USERNAME: str = _str("WEB_USERNAME", "")   # 留空则不启用登录保护
    WEB_PASSWORD: str = _str("WEB_PASSWORD", "")
    SECRET_KEY: str = _str("SECRET_KEY", "")       # 会话签名密钥

    # ==================================================================
    # 通知开关
    # ==================================================================
    NOTIFY_INSTANCE_STATUS: bool = _bool("NOTIFY_INSTANCE_STATUS", True)
    NOTIFY_RESOURCE_ALERT: bool = _bool("NOTIFY_RESOURCE_ALERT", True)
    NOTIFY_BILLING: bool = _bool("NOTIFY_BILLING", True)
    NOTIFY_TRAFFIC: bool = _bool("NOTIFY_TRAFFIC", True)

    # ==================================================================
    # 通知静默（去重冷却）
    # ==================================================================
    # 用途：告警一旦成立往往会持续存在（如「CPU 超过 85%」「本月流量超额度」），
    # 而检查是周期性执行的。若不做静默，同一个问题会被反复推送、淹没其他通知。
    #
    # ⚠️ 静默的作用范围是「同一类告警的同一个对象」，不同类互不影响：
    #      · CPU 告警的静默不会影响内存告警
    #      · A 实例的告警不会影响 B 实例
    #      · 流量告警与费用告警完全独立
    #    实现方式见 database.has_recent_alert(alert_type, title, seconds)。
    #
    # 单位：小时。填 0 表示不静默（每次检查都推送）。
    #
    # 默认值的取舍：
    #   费用/预算/流量 等「会产生真金白银」的告警取 6 小时——
    #     既要反复提醒直到用户处理，又不至于每小时刷屏。
    #   资源告警（CPU/内存）波动性强，1 小时一次足够。
    #   流量「预估超额」只是一项预测，12 小时足够，避免与真实超额告警重复。
    #   实例状态是离散事件，每次都必须通知，故为 0。
    SILENCE_CHARGE_HOURS: float = _float("SILENCE_CHARGE_HOURS", 6)      # 费用告警
    SILENCE_BUDGET_HOURS: float = _float("SILENCE_BUDGET_HOURS", 6)      # 预算使用率
    SILENCE_SPEND_HOURS: float = _float("SILENCE_SPEND_HOURS", 6)        # 花费超限
    SILENCE_TRAFFIC_HOURS: float = _float("SILENCE_TRAFFIC_HOURS", 6)    # 流量额度
    SILENCE_FORECAST_HOURS: float = _float("SILENCE_FORECAST_HOURS", 12)  # 流量预估
    SILENCE_RESOURCE_HOURS: float = _float("SILENCE_RESOURCE_HOURS", 1)  # CPU / 内存
    SILENCE_DISK_HOURS: float = _float("SILENCE_DISK_HOURS", 6)          # 磁盘容量
    SILENCE_STATUS_HOURS: float = _float("SILENCE_STATUS_HOURS", 0)      # 实例状态
    SILENCE_FREETIER_HOURS: float = _float("SILENCE_FREETIER_HOURS", 24)  # 免费套餐

    # 账单变动通知的静默时长。
    # 变动是**离散事件**（$0.00 → $0.01 只发生一次），不是持续状态，
    # 因此默认 0（不静默），每次变动都通知。
    # 若费用在几美分之间反复抖动觉得吵，可在面板调大。
    SILENCE_BILLING_CHANGE_HOURS: float = _float("SILENCE_BILLING_CHANGE_HOURS", 0)

    # 账单变动检测开关。关闭后不比对也不推送，仅保留阈值类告警。
    NOTIFY_BILLING_CHANGE: bool = _bool("NOTIFY_BILLING_CHANGE", True)

    # 全局临时静默：设大于 0 时，在这个时间窗内不推送任何 Webhook。
    # 用于测速、调试、维护等不希望被打扰的场景。
    # 实现方式是记录一个截止时间戳，到期自动恢复，无需手动关闭。
    MUTE_UNTIL_TS: float = _float("MUTE_UNTIL_TS", 0)

    # ==================================================================
    # 数据库
    # ==================================================================
    DB_PATH: str = _str("DB_PATH", "/app/data/monitor.db")

    # ==================================================================
    # 逻辑方法
    # ==================================================================
    @classmethod
    def is_oci_configured(cls) -> bool:
        """判断 OCI 认证三项必需信息是否齐全。"""
        return all([cls.OCI_TENANCY_OCID, cls.OCI_USER_OCID, cls.OCI_FINGERPRINT])

    @classmethod
    def snapshot(cls) -> Dict[str, Any]:
        """把当前所有可变配置导出为字典，用于写入覆盖文件。"""
        keys = [
            "WEBHOOK_URL", "WEBHOOK_TYPE",
            "MONITOR_INTERVAL", "BILLING_CHECK_INTERVAL", "STATUS_CHECK_INTERVAL",
            "ALERT_CPU_THRESHOLD", "ALERT_MEMORY_THRESHOLD",
            "ALERT_DISK_THRESHOLD", "ALERT_BUDGET_LIMIT",
            "TRAFFIC_INTERFACE", "TRAFFIC_LIMIT_TB", "TRAFFIC_WARN_PERCENT",
            "NOTIFY_INSTANCE_STATUS", "NOTIFY_RESOURCE_ALERT", "NOTIFY_BILLING",
            "NOTIFY_TRAFFIC",
            # 通知静默时长（小时）
            "SILENCE_CHARGE_HOURS", "SILENCE_BUDGET_HOURS", "SILENCE_SPEND_HOURS",
            "SILENCE_TRAFFIC_HOURS", "SILENCE_FORECAST_HOURS",
            "SILENCE_RESOURCE_HOURS", "SILENCE_DISK_HOURS",
            "SILENCE_STATUS_HOURS", "SILENCE_FREETIER_HOURS",
            "SILENCE_BILLING_CHANGE_HOURS", "NOTIFY_BILLING_CHANGE",
            "MUTE_UNTIL_TS",
        ]
        return {k: getattr(cls, k) for k in keys}


settings = Settings()

# 覆盖文件路径（供接口展示）
SETTINGS_OVERRIDE_FILE = _OVERRIDE_PATH


def get_override_keys() -> set:
    """返回覆盖文件中已持久化的键集合，用于判断配置来源。"""
    return set(_OVERRIDES.keys())


# ======================================================================
# 覆盖文件读写
# ======================================================================
def save_overrides(updates: Dict[str, Any]) -> bool:
    """把面板修改的配置写入覆盖文件，使其在容器重启后依然生效。

    参数:
        updates 需要持久化的键值对，键名与 Settings 的属性名一致

    返回:
        写入成功返回 True
    """
    global _OVERRIDES

    try:
        # 路径可能不在容器内（如本地直接运行），确保父目录存在
        _OVERRIDE_PATH.parent.mkdir(parents=True, exist_ok=True)

        # 保留文件中已有但本次未修改的项
        merged = dict(_OVERRIDES)
        merged.update(updates)

        # 先写临时文件再原子替换，避免写入中断导致配置损坏
        tmp = _OVERRIDE_PATH.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(merged, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, _OVERRIDE_PATH)

        # 尽量收紧权限，文件中可能含 Webhook 密钥
        try:
            os.chmod(_OVERRIDE_PATH, 0o600)
        except OSError:
            pass

        _OVERRIDES = merged
        logger.info(f"配置已持久化到 {_OVERRIDE_PATH}，共 {len(updates)} 项")
        return True

    except Exception as e:
        logger.error(f"保存覆盖配置失败：{e}")
        return False
