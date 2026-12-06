"""
通知分发模块

支持四类 Webhook：
  wecom     企业微信机器人
  feishu    飞书机器人
  dingtalk  钉钉机器人
  custom    自定义接口（通用 JSON 格式）

每种类型对应不同的消息体结构，由 _build_payload 统一转换。
所有发送失败只记日志，不抛出异常，避免影响监控主流程。
"""

import json
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List

import httpx

from .config import settings

logger = logging.getLogger("oci-monitor")


# ======================================================================
# 基础发送
# ======================================================================
async def send_webhook(title: str, content: str, data: Dict[str, Any] = None):
    """按当前配置的 Webhook 类型发送一条通知。

    参数:
        title   通知标题
        content 通知正文（markdown 格式）
        data    附加的结构化数据，随通知一起发出（仅 custom 类型会带上）
    """
    if not settings.WEBHOOK_URL:
        logger.warning("Webhook 未配置，跳过通知")
        return

    payload = _build_payload(title, content, data)

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                settings.WEBHOOK_URL,
                json=payload,
                headers={"Content-Type": "application/json"},
            )
            resp.raise_for_status()
            logger.info(f"Webhook 已发送：{title} -> HTTP {resp.status_code}")

    except Exception as e:
        logger.error(f"Webhook 发送失败：{e}")


def _build_payload(title: str, content: str, data: Dict[str, Any] = None) -> Dict:
    """根据 Webhook 类型构造对应的消息体。"""
    extra = {"data": data} if data else {}

    # ---- 企业微信机器人 ----
    if settings.WEBHOOK_TYPE == "wecom":
        return {
            "msgtype": "markdown",
            "markdown": {
                "content": f"### 🚨 {title}\n\n{content}",
            },
        }

    # ---- 飞书机器人（卡片消息）----
    if settings.WEBHOOK_TYPE == "feishu":
        return {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"🚨 {title}"},
                    "template": "red",
                },
                "elements": [
                    {"tag": "div", "text": {"tag": "lark_md", "content": content}},
                ],
            },
        }

    # ---- 钉钉机器人 ----
    if settings.WEBHOOK_TYPE == "dingtalk":
        return {
            "msgtype": "markdown",
            "markdown": {
                "title": f"🚨 {title}",
                "text": f"### 🚨 {title}\n\n{content}",
            },
        }

    # ---- 自定义接口（通用 JSON）----
    return {
        "title": title,
        "content": content,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **extra,
    }


# ======================================================================
# 各类业务通知
# ======================================================================
async def send_instance_status_alert(changes: List[Dict]):
    """发送实例状态变更通知。"""
    if not settings.NOTIFY_INSTANCE_STATUS or not changes:
        return

    for change in changes:
        status_emoji = {
            "RUNNING": "🟢",
            "STOPPED": "🔴",
            "TERMINATED": "⚠️",
            "PROVISIONING": "🟡",
        }.get(change["new_status"], "⚪")

        title = f"实例状态变更：{change['instance_name']}"
        content = (
            f"**实例**：{change['instance_name']}\n"
            f"**所在区间**：{change['compartment']}\n"
            f"**状态**：{status_emoji} {change['old_status']} → **{change['new_status']}**\n"
            f"**时间**：{change['time']}"
        )
        await send_webhook(title, content, change)


async def send_resource_alert(alerts: List[Dict]):
    """发送资源使用率超阈值告警。"""
    if not settings.NOTIFY_RESOURCE_ALERT or not alerts:
        return

    for alert in alerts:
        title = f"{alert['type']} 告警：{alert['instance_name']}"

        # 磁盘项实际是 IOPS 而非使用率，这里区分展示
        if alert["type"] == "磁盘":
            metric_desc = "磁盘写入 IOPS"
            current_desc = str(alert["value"])
            threshold_desc = str(alert["threshold"])
        else:
            metric_desc = f"{alert['type']} 使用率"
            current_desc = f"{alert['value']}%"
            threshold_desc = f"{alert['threshold']}%"

        content = (
            f"**实例**：{alert['instance_name']}\n"
            f"**指标**：{metric_desc}\n"
            f"**当前值**：{current_desc}\n"
            f"**阈值**：{threshold_desc}\n"
            f"**严重程度**：{alert['severity'].upper()}"
        )
        await send_webhook(title, content, alert)


async def send_budget_alert(warnings: List[Dict]):
    """发送预算使用率告警。"""
    if not settings.NOTIFY_BILLING or not warnings:
        return

    for w in warnings:
        title = f"预算告警：{w['budget_name']}"
        content = (
            f"**预算**：{w['budget_name']}\n"
            f"**预算上限**：${w['amount']:.2f}\n"
            f"**已花费**：${w['actual_spend']:.2f}\n"
            f"**使用率**：{w['percentage']}%\n"
            f"**严重程度**：{w['severity'].upper()}"
        )
        await send_webhook(title, content, w)


async def send_spend_limit_alert(warnings: List[Dict]):
    """发送「花费超过面板设定金额」告警。

    与 send_budget_alert 的区别：
      · send_budget_alert 说的是「花了预算的百分之多少」
      · 本函数说的是「花了多少钱，超过了我自己设定的那个数值」
    两者可以同时触发，邮箱/企业微信里会看到两条不同的通知。
    """
    if not settings.NOTIFY_BILLING or not warnings:
        return

    for w in warnings:
        title = "💸 花费超过设定金额！"
        content = (
            f"**设定金额**：${w['limit']:.2f}\n"
            f"**当前花费**：${w['total_spend']:.2f}\n"
            f"**超出金额**：${w['over_by']:.2f}\n"
            f"**明细**：{w['detail']}\n"
            f"**严重程度**：{w['severity'].upper()}\n\n"
            f"---\n"
            f"该金额由面板「设置 → 预算告警金额」控制，\n"
            f"在 OCI 控制台创建预算不会改变此通知规则。"
        )
        await send_webhook(title, content, w)


async def send_free_tier_alert(warnings: List[Dict]):
    """发送免费套餐额度超标告警。"""
    if not warnings:
        return

    for w in warnings:
        title = f"⚠️ 免费套餐超标：{w['type']}"
        content = (
            f"**告警类型**：{w['type']}\n"
            f"**详情**：{w['message']}\n"
            f"**严重程度**：{w['severity'].upper()}\n\n"
            f"---\n"
            f"请检查实例配置，确保不超过 Always Free 套餐限制，避免产生额外费用。"
        )
        await send_webhook(title, content, w)


async def send_charge_alert(warnings: List[Dict]):
    """发送费用告警（最关键的一类）。

    Always Free 用户的正常花费应为 $0，一旦检测到非零花费必须立即通知。
    """
    if not warnings:
        return

    for w in warnings:
        is_new = w.get("is_new_charge", False)
        last_spend = w.get("last_known_spend", 0) or 0

        status_text = (
            "🆕 首次检测到费用"
            if is_new
            else f"📈 花费发生变动（上次：${last_spend:.2f}）"
        )

        title = "🚨 费用告警：检测到非零花费！"
        content = (
            f"**⚠️ 重要**：你的 OCI 账户产生了费用！\n\n"
            f"**预算**：{w['budget_name']}\n"
            f"**当前花费**：${w['actual_spend']:.2f}\n"
            f"**状态**：{status_text}\n\n"
            f"---\n"
            f"**⚡ 建议立即检查**：\n"
            f"1. 登录 OCI 控制台查看账单详情\n"
            f"2. 检查实例是否超出免费套餐配额\n"
            f"3. 如需降配，请立即操作避免费用继续累积\n\n"
            f"账单查询路径：OCI 控制台 > Billing & Cost Management > Cost Analysis"
        )
        await send_webhook(title, content, w)
