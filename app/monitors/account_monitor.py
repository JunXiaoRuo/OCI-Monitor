"""
账户类型检测模块

为什么需要它
============
OCI 有两种计费模式，两者风险完全不同：

  ALWAYS FREE（永久免费）
    · 超出免费额度后服务不可用，不会被扣费
    · 最坏结果是资源被停，不会产生账单

  PAYG（Pay As You Go，按量付费）
    · 超出免费额度**照样能用，直接扣费**
    · 可以开更大规格的实例，按小时计费
    · 流量超 10 TB 按 $0.0085/GB 计费
    · 闲置实例不会被回收，持续计费

因此「永久免费」这个标签对 PAYG 账户是错误的，会误导用户以为不会被收费。

数据来源
========
OCI 的 tenantmanagercontrolplane 服务提供订阅查询：
    SubscriptionClient(region).list_subscriptions(compartment_id=tenancy)

返回的 Subscription 对象含 payment_model 字段，实测取值：
    PAYG         按量付费
    FREE_TIER    永久免费
    （其他值以 OCI 文档为准）

该接口需要额外权限。若调用方没有权限，本模块不会报错，
而是返回 None 表示「类型未知」，面板按未知处理（不显示误导性标签）。
"""

import logging
from typing import Optional, Dict, Any

logger = logging.getLogger("oci-monitor")

# payment_model 取值 → 展示用中文/英文标签
_PAYMENT_MODEL_LABELS = {
    "PAYG": ("按量付费", "PAY AS YOU GO", "warn"),
    "FREE_TIER": ("永久免费", "ALWAYS FREE", "ok"),
    "CORPORATE": ("企业协议", "CORPORATE", "other"),
    "GOVERNMENT": ("政府云", "GOVERNMENT", "other"),
    "EDUCATION": ("教育优惠", "EDUCATION", "other"),
}


def get_payment_model(client=None) -> Optional[str]:
    """查询租户的计费模式。

    参数:
        client  OCIClient 实例；为空时使用全局单例

    返回:
        payment_model 原始字符串（如 "PAYG" / "FREE_TIER"）；
        查询失败或无权限时返回 None。
    """
    if client is None:
        from app.oci_client import oci_client
        client = oci_client

    try:
        # 延迟导入，避免 OCI 未配置时在模块加载阶段就抛错
        from oci.tenant_manager_control_plane import SubscriptionClient

        cfg = client._get_config()
        sc = SubscriptionClient(cfg)
        resp = sc.list_subscriptions(compartment_id=client.tenancy_ocid)

        # SDK 返回 SubscriptionCollection，实际数据在 .items；
        # 不同版本可能直接返回 list，做兼容处理。
        data = resp.data
        items = getattr(data, "items", data) or []

        for sub in items:
            model = getattr(sub, "payment_model", None)
            if model:
                # 一个租户通常只有一个 CLOUDCM 订阅，取到即返回
                return str(model).upper()

        logger.info("订阅列表中未找到 payment_model 字段")
        return None

    except Exception as e:
        # 常见原因：无 tenantmanagercontrolplane 权限、区域不支持等。
        # 这属于可降级情况，不应影响主流程。
        logger.warning(
            f"查询计费模式失败（可能是权限不足，属可忽略）："
            f"{type(e).__name__}: {str(e)[:150]}"
        )
        return None


def describe_payment_model(model: Optional[str]) -> Dict[str, Any]:
    """把 payment_model 转成界面可用的描述。

    返回:
        {
            "known":   是否已知类型,
            "raw":     原始值,
            "label_cn": 中文标签,
            "label_en": 英文标签,
            "tag":      样式类名（ok / warn / other）,
            "is_payg":  是否为按量付费,
            "risk_note": 风险提示文案,
        }

    未知类型时返回保守描述，不显示任何「永久免费」字样，
    避免误导用户以为没有费用风险。
    """
    if not model:
        return {
            "known": False,
            "raw": None,
            "label_cn": "计费模式未知",
            "label_en": "UNKNOWN",
            "tag": "other",
            "is_payg": False,
            "risk_note": "无法获取计费模式，请自行确认是否会产生费用",
        }

    raw = str(model).upper()
    cn, en, tag = _PAYMENT_MODEL_LABELS.get(
        raw, (raw, raw, "other")
    )

    is_payg = raw == "PAYG"

    if is_payg:
        risk = (
            "超出免费额度会直接扣费（不是服务不可用），"
            "建议把「预算告警金额」设为非零值"
        )
    elif raw == "FREE_TIER":
        risk = "超出免费额度通常不会扣费，但资源可能被限制使用"
    else:
        risk = f"计费模式为 {raw}，费用规则请参考 OCI 官方文档"

    return {
        "known": True,
        "raw": raw,
        "label_cn": cn,
        "label_en": en,
        "tag": tag,
        "is_payg": is_payg,
        "risk_note": risk,
    }
