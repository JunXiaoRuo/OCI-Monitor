"""
免费套餐合规检查模块

OCI 的 Always Free（永久免费）额度对 ARM 与 AMD 分别计算：
  ARM（A1.Flex）  最多 2 OCPU / 12 GB 内存
  AMD（E2.1.Micro）最多 1 OCPU / 1 GB 内存

⚠️ 历史差异说明
老用户早期开通的 ARM 实例可能是 4 OCPU / 24 GB，OCI 后来把新限制调整为
2 OCPU / 12 GB。已开通的老实例不会被强制降配，因此超出新限额时本模块
只给出提示（severity=info），不判定为严重违规。

本模块只做展示与提示，不会自动调整或删除任何实例。
"""

import logging
from typing import List, Dict, Any

from app.oci_client import oci_client, OCIClient
from app.config import settings

logger = logging.getLogger("oci-monitor")


# 免费套餐额度上限（新限制）
FREE_TIER_LIMITS = {
    "ARM": {
        "max_ocpus": 2,
        "max_memory_gb": 12,
        "shapes": ["VM.Standard.A1.Flex"],
    },
    "AMD": {
        "max_ocpus": 1,
        "max_memory_gb": 1,
        "shapes": ["VM.Standard.E2.1.Micro", "VM.Standard.E3.Flex"],
    },
}


def parse_shape(shape: str) -> Dict[str, Any]:
    """根据实例规格名称判断它属于 ARM、AMD 还是裸金属。

    参数:
        shape 实例规格名称，如 VM.Standard.A1.Flex

    返回:
        {"raw": 原始名称, "type": ARM/AMD/BARE_METAL/unknown, "is_flex": 是否 Flex 规格}
    """
    info = {"raw": shape, "type": "unknown", "is_flex": False}

    if "A1.Flex" in shape:
        info["type"] = "ARM"
        info["is_flex"] = True
    elif "E2.1.Micro" in shape:
        info["type"] = "AMD"
    elif "E3.Flex" in shape or "E4.Flex" in shape or "E5.Flex" in shape:
        info["type"] = "AMD"
        info["is_flex"] = True
    elif "VM.Standard" in shape:
        info["type"] = "AMD"
    elif "BM" in shape:
        info["type"] = "BARE_METAL"

    return info


async def check_free_tier_compliance(client: OCIClient = None,
                                     account_id: int = None,
                                     account_name: str = None,
                                     payment_model: str = None) -> Dict[str, Any]:
    """检查账号下所有实例是否在免费套餐额度内。

    参数:
        client        OCI 客户端；为空时使用全局单例
        account_id    账号 ID（多账号场景使用）
        account_name  账号名称
        payment_model 计费模式（PAYG / FREE_TIER）。传入后告警措辞会据此调整：
                      Always Free 超额度一般是资源受限，PAYG 超额度会真实扣费。
                      不传或传 None 时按「未知」处理，措辞保持中性。

    返回:
        {
            "compliant": 是否完全合规,
            "warnings":  告警列表,
            "instances": 参与统计的实例列表,
            "totals":    ARM/AMD 各自累计的 OCPU 与内存,
            "limits":    额度上限说明文本,
        }
    """
    if client is None:
        client = oci_client

    result: Dict[str, Any] = {
        "compliant": True,
        "warnings": [],
        "instances": [],
        "account_name": account_name or "default",
        "totals": {
            "arm_ocpus": 0,
            "arm_memory_gb": 0,
            "amd_ocpus": 0,
            "amd_memory_gb": 0,
        },
        "limits": {
            "arm": f"{FREE_TIER_LIMITS['ARM']['max_ocpus']} OCPU / "
                   f"{FREE_TIER_LIMITS['ARM']['max_memory_gb']} GB",
            "amd": f"{FREE_TIER_LIMITS['AMD']['max_ocpus']} OCPU / "
                   f"{FREE_TIER_LIMITS['AMD']['max_memory_gb']} GB",
        },
    }

    try:
        tenancy = client.tenancy_ocid
        compartments = client.list_compartments()

        # 根区间 + 所有子区间
        all_compartments = [{"id": tenancy, "name": "root"}]
        for c in compartments:
            all_compartments.append({"id": c.id, "name": c.name})

        for comp in all_compartments:
            instances = client.list_instances(comp["id"])

            for inst in instances:
                # 已终止的实例不计入额度
                if inst.lifecycle_state in ("TERMINATED",):
                    continue

                shape_info = parse_shape(inst.shape)

                ocpus = 0
                memory_gb = 0
                if hasattr(inst, "shape_config") and inst.shape_config:
                    ocpus = getattr(inst.shape_config, "ocpus", 0) or 0
                    memory_gb = getattr(inst.shape_config, "memory_in_gbs", 0) or 0

                result["instances"].append({
                    "id": inst.id,
                    "name": inst.display_name,
                    "shape": inst.shape,
                    "type": shape_info["type"],
                    "status": inst.lifecycle_state,
                    "ocpus": ocpus,
                    "memory_gb": memory_gb,
                    "compartment": comp["name"],
                })

                # 按类型累计额度占用
                if shape_info["type"] == "ARM":
                    result["totals"]["arm_ocpus"] += ocpus
                    result["totals"]["arm_memory_gb"] += memory_gb
                elif shape_info["type"] == "AMD":
                    result["totals"]["amd_ocpus"] += ocpus
                    result["totals"]["amd_memory_gb"] += memory_gb

        # ---------------- ARM 额度检查 ----------------
        totals = result["totals"]
        arm_limit = FREE_TIER_LIMITS["ARM"]

        # 措辞按计费模式区分：
        #   Always Free 超出额度 → 资源受限，一般不扣费
        #   PAYG        超出额度 → 直接按量计费，会真实扣费
        # 原本文案统一写「老用户暂未调整」，对 PAYG 账户是误导。
        is_payg = str(payment_model or "").upper() == "PAYG"
        _tail = (
            "— 按量付费账户，超出部分将产生费用"
            if is_payg else
            "— 老用户暂未调整，超出部分通常不额外收费"
        )

        # 老用户可能保留 4 OCPU / 24 GB 的历史配置，故仅提示不判违规
        if totals["arm_ocpus"] > arm_limit["max_ocpus"]:
            result["compliant"] = False
            result["warnings"].append({
                "type": "ARM_OCPU",
                "severity": "info",
                "message": (
                    f"ARM OCPU: {totals['arm_ocpus']} OCPU"
                    f"（新限制 {arm_limit['max_ocpus']}）{_tail}"
                ),
                "current": totals["arm_ocpus"],
                "limit": arm_limit["max_ocpus"],
            })

        if totals["arm_memory_gb"] > arm_limit["max_memory_gb"]:
            result["compliant"] = False
            result["warnings"].append({
                "type": "ARM_MEMORY",
                "severity": "info",
                "message": (
                    f"ARM 内存: {totals['arm_memory_gb']} GB"
                    f"（新限制 {arm_limit['max_memory_gb']}）{_tail}"
                ),
                "current": totals["arm_memory_gb"],
                "limit": arm_limit["max_memory_gb"],
            })

        # ---------------- AMD 额度检查 ----------------
        amd_limit = FREE_TIER_LIMITS["AMD"]

        if totals["amd_ocpus"] > amd_limit["max_ocpus"]:
            result["compliant"] = False
            result["warnings"].append({
                "type": "AMD_OCPU",
                "severity": "critical",
                "message": (
                    f"AMD OCPU 超标: {totals['amd_ocpus']}"
                    f"（限制 {amd_limit['max_ocpus']}）"
                ),
                "current": totals["amd_ocpus"],
                "limit": amd_limit["max_ocpus"],
            })

        if totals["amd_memory_gb"] > amd_limit["max_memory_gb"]:
            result["compliant"] = False
            result["warnings"].append({
                "type": "AMD_MEMORY",
                "severity": "critical",
                "message": (
                    f"AMD 内存超标: {totals['amd_memory_gb']}"
                    f"（限制 {amd_limit['max_memory_gb']}）"
                ),
                "current": totals["amd_memory_gb"],
                "limit": amd_limit["max_memory_gb"],
            })

    except Exception as e:
        logger.error(f"免费套餐检查失败：{e}")
        result["warnings"].append({
            "type": "CHECK_FAILED",
            "severity": "error",
            "message": f"检查失败：{e}",
        })

    return result
