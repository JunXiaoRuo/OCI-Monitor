"""
账单与费用监控模块

核心目标：对 Always Free（永久免费）用户，任何非零花费都应立即告警。

提供三类查询：
1. 预算列表（amount / actual_spend / forecast_spend）
2. 预算告警规则
3. 非零花费检测（含与上次记录的对比，避免重复告警）
"""

import logging
from typing import List, Dict, Any

from app import database as db
from app.config import settings
from app.oci_client import oci_client, OCIClient

logger = logging.getLogger("oci-monitor")


async def get_budgets(client: OCIClient = None, account_id: int = None,
                      account_name: str = None) -> List[Dict[str, Any]]:
    """获取租户下的所有预算。

    参数:
        client       OCI 客户端；为空时使用全局单例
        account_id   账号 ID（多账号场景使用）
        account_name 账号名称（仅用于展示）

    返回:
        预算字典列表，含金额、实际花费、预测花费等字段
    """
    if client is None:
        client = oci_client

    budgets: List[Dict[str, Any]] = []

    try:
        tenancy = client.tenancy_ocid
        response = client.budget.list_budgets(compartment_id=tenancy)

        for b in response.data:
            # ⚠️ 字段名注意：OCI SDK 的 BudgetSummary 实际字段为
            #     processing_period_type（不是 budget_type）
            #     forecasted_spend（不是 forecast_spend，多一个 ed）
            #   旧版代码直接访问 b.budget_type 会抛 AttributeError，
            #   导致整个预算列表获取失败、费用告警完全失效。
            #   这里统一用 getattr 做兜底，兼容不同 SDK 版本。
            budgets.append({
                "id": b.id,
                "display_name": b.display_name,          # 预算名称
                "amount": b.amount,                      # 预算金额
                # 预算周期类型：MONTH / YEAR 等
                "budget_type": getattr(b, "processing_period_type", None),
                "lifecycle_state": b.lifecycle_state,    # 生命周期状态
                "actual_spend": getattr(b, "actual_spend", None),      # 实际花费
                # 预测花费：优先 forecasted_spend，回退旧名 forecast_spend
                "forecast_spend": (
                    getattr(b, "forecasted_spend", None)
                    if getattr(b, "forecasted_spend", None) is not None
                    else getattr(b, "forecast_spend", None)
                ),
                "time_created": b.time_created.isoformat() if b.time_created else None,
                "reset_period": getattr(b, "reset_period", None),      # 重置周期
                "target_type": getattr(b, "target_type", None),        # 目标类型
            })

    except Exception as e:
        logger.error(f"获取预算列表失败：{e}")

    return budgets


async def get_budget_alerts(client: OCIClient = None) -> List[Dict[str, Any]]:
    """获取所有预算下配置的告警规则。"""
    if client is None:
        client = oci_client

    alerts: List[Dict[str, Any]] = []

    try:
        budgets = await get_budgets(client=client)

        for b in budgets:
            try:
                response = client.budget.list_alert_rules(budget_id=b["id"])
                for rule in response.data:
                    alerts.append({
                        "budget_id": b["id"],
                        "budget_name": b["display_name"],
                        "alert_rule_id": rule.id,
                        "display_name": rule.display_name,
                        "threshold": rule.threshold,              # 阈值
                        "threshold_type": rule.threshold_type,    # 阈值类型（百分比/绝对值）
                        "type": rule.type,
                        "message": rule.message,
                        "lifecycle_state": rule.lifecycle_state,
                    })
            except Exception as e:
                logger.warning(f"获取预算 {b['id']} 的告警规则失败：{e}")

    except Exception as e:
        logger.error(f"获取预算告警规则失败：{e}")

    return alerts


async def check_budget_alerts(client: OCIClient = None) -> List[Dict[str, Any]]:
    """检查预算使用率，超过 90% 视为告警、超过 100% 视为严重。"""
    if client is None:
        client = oci_client

    warnings: List[Dict[str, Any]] = []

    try:
        budgets = await get_budgets(client=client)

        for b in budgets:
            actual = b.get("actual_spend")
            amount = b.get("amount", 0)

            # 只有预算金额与实际花费都有效时才计算比例
            if actual and amount and amount > 0:
                pct = (actual / amount) * 100

                if pct >= 90:
                    warnings.append({
                        "budget_id": b["id"],
                        "budget_name": b["display_name"],
                        "amount": amount,
                        "actual_spend": actual,
                        "percentage": round(pct, 1),
                        "severity": "critical" if pct >= 100 else "warning",
                        "message": (
                            f"预算 {b['display_name']} 已使用 {pct:.1f}%"
                            f"（${actual:.2f} / ${amount:.2f}）"
                        ),
                    })

    except Exception as e:
        logger.error(f"预算检查失败：{e}")

    return warnings


async def check_any_charge(client: OCIClient = None) -> List[Dict[str, Any]]:
    """检测是否存在任何非零花费（Always Free 用户的核心诉求）。

    每次检测到花费都会与数据库中记录的上次花费比对，
    以便区分「首次产生费用」与「费用发生变动」。
    """
    if client is None:
        client = oci_client

    warnings: List[Dict[str, Any]] = []

    try:
        budgets = await get_budgets(client=client)

        for b in budgets:
            actual = b.get("actual_spend")

            # 只有实际花费大于 0 才告警
            if actual is not None and actual > 0:
                last_known = await db.get_last_known_spend(b["id"])

                if last_known and last_known > 0:
                    message = (
                        f"🚨 检测到费用！预算 [{b['display_name']}] "
                        f"当前花费: ${actual:.2f}（上次: ${last_known:.2f}）"
                    )
                else:
                    message = (
                        f"🚨 检测到费用！预算 [{b['display_name']}] "
                        f"当前花费: ${actual:.2f}（首次检测到非零花费）"
                    )

                warnings.append({
                    "budget_id": b["id"],
                    "budget_name": b["display_name"],
                    "actual_spend": actual,
                    "last_known_spend": last_known,
                    "severity": "critical",
                    "message": message,
                    "is_new_charge": (last_known is None or last_known == 0),
                })

                # 记录本次花费，供下次比对
                await db.save_known_spend(b["id"], actual)

    except Exception as e:
        logger.error(f"费用检查失败：{e}")

    return warnings
