"""
配置模块

所有配置项均从环境变量读取，也支持项目根目录下的 .env 文件。
优先级：环境变量 > .env 文件 > 代码中的默认值

在 docker-compose.yml 的 environment 段或 .env 文件中设置即可，无需改动代码。
"""

import os
from pathlib import Path

from dotenv import load_dotenv

# 加载项目根目录下的 .env 文件（若不存在则静默跳过）
_env_path = Path(__file__).parent.parent / ".env"
load_dotenv(_env_path)


class Settings:
    """全局配置，所有值来自环境变量。"""

    # ==================================================================
    # OCI 身份认证
    # ==================================================================
    # 以下四项可在 OCI 控制台「用户设置 → API 密钥」处获取
    OCI_TENANCY_OCID: str = os.getenv("OCI_TENANCY_OCID", "")   # 租户 OCID
    OCI_USER_OCID: str = os.getenv("OCI_USER_OCID", "")         # 用户 OCID
    OCI_FINGERPRINT: str = os.getenv("OCI_FINGERPRINT", "")     # 公钥指纹
    OCI_REGION: str = os.getenv("OCI_REGION", "ap-tokyo-1")     # 区域，如 us-phoenix-1
    OCI_KEY_FILE: str = os.getenv("OCI_KEY_FILE", "/app/config/oci_api_key.pem")  # 私钥路径

    # ==================================================================
    # Webhook 通知
    # ==================================================================
    WEBHOOK_URL: str = os.getenv("WEBHOOK_URL", "")
    # 可选类型：custom（自定义）/ wecom（企业微信）/ feishu（飞书）/ dingtalk（钉钉）
    WEBHOOK_TYPE: str = os.getenv("WEBHOOK_TYPE", "custom")

    # ==================================================================
    # 监控间隔（单位：秒）
    # ==================================================================
    MONITOR_INTERVAL: int = int(os.getenv("MONITOR_INTERVAL", "300"))          # 资源指标采集
    BILLING_CHECK_INTERVAL: int = int(os.getenv("BILLING_CHECK_INTERVAL", "3600"))  # 账单检查
    STATUS_CHECK_INTERVAL: int = int(os.getenv("STATUS_CHECK_INTERVAL", "60"))      # 实例状态检查

    # ==================================================================
    # 告警阈值
    # ==================================================================
    ALERT_CPU_THRESHOLD: int = int(os.getenv("ALERT_CPU_THRESHOLD", "85"))       # CPU 使用率 %
    ALERT_MEMORY_THRESHOLD: int = int(os.getenv("ALERT_MEMORY_THRESHOLD", "90"))  # 内存使用率 %
    # 注意：OCI 不提供磁盘使用率百分比指标，本项阈值实际未参与判断，保留以兼容配置
    ALERT_DISK_THRESHOLD: int = int(os.getenv("ALERT_DISK_THRESHOLD", "85"))
    ALERT_BUDGET_LIMIT: float = float(os.getenv("ALERT_BUDGET_LIMIT", "0"))     # 预算上限（0 表示不限）

    # ==================================================================
    # Web 面板
    # ==================================================================
    WEB_PORT: int = int(os.getenv("WEB_PORT", "8199"))
    WEB_USERNAME: str = os.getenv("WEB_USERNAME", "")   # 留空则不启用登录保护
    WEB_PASSWORD: str = os.getenv("WEB_PASSWORD", "")
    SECRET_KEY: str = os.getenv("SECRET_KEY", "")       # 会话签名密钥，留空自动生成

    # ==================================================================
    # 通知开关
    # ==================================================================
    NOTIFY_INSTANCE_STATUS: bool = os.getenv("NOTIFY_INSTANCE_STATUS", "true").lower() == "true"
    NOTIFY_RESOURCE_ALERT: bool = os.getenv("NOTIFY_RESOURCE_ALERT", "true").lower() == "true"
    NOTIFY_BILLING: bool = os.getenv("NOTIFY_BILLING", "true").lower() == "true"

    # ==================================================================
    # 数据库
    # ==================================================================
    DB_PATH: str = os.getenv("DB_PATH", "/app/data/monitor.db")

    @classmethod
    def is_oci_configured(cls) -> bool:
        """判断 OCI 认证三项必需信息是否齐全。"""
        return all([cls.OCI_TENANCY_OCID, cls.OCI_USER_OCID, cls.OCI_FINGERPRINT])


settings = Settings()
