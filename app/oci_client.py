"""
OCI 客户端封装

对官方 Python SDK 做一层薄封装，主要提供两件事：
1. 各类客户端（计算、监控、预算、身份、通知）的懒加载单例，避免重复创建连接
2. 支持多账号：每个账号一份配置，各自持有独立的客户端实例

配置来源优先级：
  构造函数传入的 account_config > .env / 环境变量中的全局配置
"""

import logging
from typing import Optional

import oci

from .config import settings

logger = logging.getLogger("oci-monitor")


class OCIClient:
    """OCI Python SDK 客户端的封装，支持多账号。"""

    def __init__(self, account_config: dict = None):
        # 传入即用传入的配置，否则回退到全局配置（.env）
        self._config = account_config
        # 各类客户端按需创建后缓存于此
        self._compute_client = None
        self._monitoring_client = None
        self._budget_client = None
        self._identity_client = None
        self._ons_client = None

    def _get_config(self) -> dict:
        """返回当前生效的 OCI 认证配置字典。"""
        if self._config is None:
            if not settings.is_oci_configured():
                raise RuntimeError("OCI 未配置，请在 .env 或面板中配置账号")
            self._config = {
                "user": settings.OCI_USER_OCID,
                "fingerprint": settings.OCI_FINGERPRINT,
                "tenancy": settings.OCI_TENANCY_OCID,
                "region": settings.OCI_REGION,
                "key_file": settings.OCI_KEY_FILE,
            }
        return self._config

    # ==================================================================
    # 各类客户端（懒加载）
    # ==================================================================
    @property
    def compute(self):
        """计算服务客户端：查询实例、实例规格等。"""
        if self._compute_client is None:
            self._compute_client = oci.core.ComputeClient(self._get_config())
        return self._compute_client

    @property
    def monitoring(self):
        """监控服务客户端：查询 CPU / 内存 / 网络等指标。"""
        if self._monitoring_client is None:
            self._monitoring_client = oci.monitoring.MonitoringClient(self._get_config())
        return self._monitoring_client

    @property
    def budget(self):
        """预算服务客户端：查询预算与花费。"""
        if self._budget_client is None:
            self._budget_client = oci.budget.BudgetClient(self._get_config())
        return self._budget_client

    @property
    def identity(self):
        """身份服务客户端：查询区间（compartment）等。"""
        if self._identity_client is None:
            self._identity_client = oci.identity.IdentityClient(self._get_config())
        return self._identity_client

    @property
    def ons(self):
        """通知服务客户端。"""
        if self._ons_client is None:
            self._ons_client = oci.ons.NotificationControlPlaneClient(self._get_config())
        return self._ons_client

    # ==================================================================
    # 常用便捷属性
    # ==================================================================
    @property
    def tenancy_ocid(self) -> str:
        """当前账号的租户 OCID。"""
        return self._get_config().get("tenancy", settings.OCI_TENANCY_OCID)

    @property
    def region(self) -> str:
        """当前账号所在区域。"""
        return self._get_config().get("region", settings.OCI_REGION)

    # ==================================================================
    # 查询封装（内部已做异常捕获，失败时返回空列表而非抛出）
    # ==================================================================
    def list_compartments(self):
        """列出根区间下所有 ACTIVE 状态的子区间。"""
        try:
            response = self.identity.list_compartments(
                compartment_id=self.tenancy_ocid,
                compartment_id_in_subtree=True,
                lifecycle_state="ACTIVE",
            )
            return response.data
        except Exception as e:
            logger.error(f"获取区间列表失败：{e}")
            return []

    def list_instances(self, compartment_id: str):
        """列出指定区间内的所有实例。"""
        try:
            response = self.compute.list_instances(compartment_id=compartment_id)
            return response.data
        except Exception as e:
            logger.error(f"获取实例列表失败（区间 {compartment_id}）：{e}")
            return []


def create_client_from_account(account: dict) -> OCIClient:
    """根据数据库中的账号记录创建独立的 OCI 客户端。

    参数:
        account 账号记录字典，需包含 user_ocid / fingerprint / tenancy_ocid / region / key_file
    """
    config = {
        "user": account["user_ocid"],
        "fingerprint": account["fingerprint"],
        "tenancy": account["tenancy_ocid"],
        "region": account["region"],
        "key_file": account["key_file"],
    }
    return OCIClient(config)


# 默认单例：未指定账号时使用（配置取自 .env）
oci_client = OCIClient()
