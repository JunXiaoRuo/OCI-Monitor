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

    # 全局临时静默：测速、维护等场景下一键闭嘴。
    # 放在最底层统一拦截，这样即使某个新加的告警类型忘了调用
    # _should_send()，也不会在静默期间漏出去。
    import time as _time
    try:
        mute_until = float(getattr(settings, "MUTE_UNTIL_TS", 0) or 0)
    except (TypeError, ValueError):
        mute_until = 0
    if mute_until and _time.time() < mute_until:
        remain = int((mute_until - _time.time()) / 60) + 1
        logger.info(
            f"[全局静默] 跳过推送（剩余 {remain} 分钟）：{title}")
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


async def send_traffic_alert(warnings: List[Dict]):
    """发送流量额度告警。

    覆盖三种情况，都在同一个函数里处理，靠 message 区分：
      · 已超额度（severity=critical）—— 已开始产生费用
      · 接近额度（severity=warning） —— 还未超，只是提醒
      · 预估将超额（type=traffic_forecast）—— 按当前速度月底会超

    与前端的流量卡片数据同源（都来自 vnStat），因此通知里显示的
    数字与面板上看到的完全一致，不会出现两套口径。
    """
    if not warnings:
        return

    for w in warnings:
        is_forecast = w.get("type") == "traffic_forecast"

        if is_forecast:
            title = "📈 流量预估告警：月底将超额"
        elif w.get("severity") == "critical":
            title = "🚨 流量告警：已超出免费额度！"
        else:
            title = "⚠️ 流量提醒：接近免费额度"

        content = (
            f"**统计月份**：{w.get('month')}\n"
            f"**网卡**：{w.get('interface')}\n"
            f"**本月出站**：{w.get('used_tb', 0):.4f} TB\n"
            f"**免费额度**：{w.get('limit_tb', 0):.0f} TB\n"
            f"**已用比例**：{w.get('percent', 0):.1f}%\n"
        )
        if is_forecast:
            content += f"**月底预估**：{w.get('forecast_tb', 0):.2f} TB\n"
        if w.get("over_tb"):
            content += (
                f"**超出额度**：{w['over_tb']:.4f} TB\n"
                f"**预计费用**：约 ${w['over_tb'] * 1024 * 0.0085:.2f}"
                f"（按 $0.0085/GB 估算）\n"
            )
        content += (
            f"\n---\n"
            f"数据来源：本机 vnStat（自然月统计，仅计出站）\n"
            f"入站流量永久免费、不计入额度。"
        )
        await send_webhook(title, content, w)


async def send_billing_change_alert(warnings: List[Dict]):
    """发送账单变动通知（实际花费或预测花费发生变化）。

    与其它告警的区别：
      · 本函数描述的是「变化量」而不是「阈值」
      · 因此消息里必须同时给出旧值和新值，否则用户看不出变了多少
    """
    if not warnings:
        return

    for w in warnings:
        is_forecast = w.get("kind") == "forecast"
        if is_forecast:
            title = "📈 预测花费变动"
        elif w.get("severity") == "info":
            title = "📉 实际花费下降"
        else:
            title = "💵 实际花费变动"

        content = (
            f"**预算**：{w['budget_name']}\n"
            f"**上次**：${w['previous']:.4f}\n"
            f"**本次**：${w['current']:.4f}\n"
            f"**变化**：{w['diff']:+.4f}\n"
        )
        if "forecast" in w:
            content += f"**当前预测**：${w['forecast']:.4f}\n"

        content += (
            f"\n---\n"
            + ("这是 OCI 的月底花费预测，尚未实际扣费。"
               if is_forecast
               else "这是 OCI 侧已记录的实际花费变化。")
            + "\n如非预期消费，请到 OCI 控制台 Cost Analysis 核对。"
        )
        await send_webhook(title, content, w)


async def send_usage_cost_alert(usage: Dict):
    """发送「本月实际花费按服务拆分」通知。

    与预算告警的差异：Usage API 的数据更新更及时（约 4 小时 vs 16 小时），
    且能看出是哪个服务在花钱，适合定位「到底哪项开始收费了」。
    """
    if not usage or not usage.get("available"):
        return

    total = usage.get("total") or 0
    rows = usage.get("services") or []
    if total <= 0:
        return

    title = f"💰 本月已产生费用：${total:.4f}"
    lines = [
        f"**币种**：{usage.get('currency') or 'USD'}",
        f"**合计**：${total:.4f}",
        "",
        "**按服务拆分**：",
    ]
    for r in rows[:10]:
        if r["amount"] > 0:
            lines.append(f"· {r['service']}：${r['amount']:.4f}")

    if usage.get("lag_hours") is not None:
        lines.append("")
        lines.append(f"数据更新至 {usage.get('latest_data')}"
                     f"（滞后约 {usage['lag_hours']} 小时）")

    lines.append("")
    lines.append("---")
    lines.append("数据来源：OCI Usage API（实际计费金额）")

    await send_webhook(title, "\n".join(lines), usage)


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
