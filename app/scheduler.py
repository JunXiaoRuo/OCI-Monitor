"""
定时任务调度模块

使用 APScheduler 注册三类定时任务：
  实例资源监控   采集实例指标 + 检查资源阈值 + 检查免费套餐（MONITOR_INTERVAL）
  账单检查       检查花费与预算（BILLING_CHECK_INTERVAL）
  流量监控       读取 vnStat 本月流量并检查额度（BILLING_CHECK_INTERVAL）

说明：实例状态检查已并入实例资源监控，不再单独注册任务；
      磁盘容量检查同样并入实例资源监控，与其同频执行。

多账号处理：
  数据库中配置了账号时，逐个账号独立检查，任一账号失败不影响其他账号；
  数据库中没有账号时，回退到 .env 中的全局配置。

告警去重：
  _alerted_keys 记录已发送过的告警键，避免同一问题反复推送。
  注意该集合仅存在于内存，容器重启后会清空（重启后可能重发一次告警）。
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Dict

from app import database as db
from app.config import settings
from app.monitors.billing_monitor import (
    check_any_charge,
    check_budget_alerts,
    check_spend_limit,
    get_budgets,
)
from app.monitors.freetier_monitor import check_free_tier_compliance
from app.monitors.traffic_monitor import (
    check_traffic_alerts,
    check_traffic_forecast,
    get_traffic_stats,
)
from app.monitors.instance_monitor import (
    check_instance_status_changes,
    check_resource_alerts,
    get_all_instances,
    get_instance_metrics,
)
from app.notifier import (
    send_budget_alert,
    send_charge_alert,
    send_instance_status_alert,
    send_resource_alert,
    send_spend_limit_alert,
    send_traffic_alert,
)
from app.oci_client import create_client_from_account, oci_client

logger = logging.getLogger("oci-monitor")

# 上一次各实例的状态，用于对比出状态变更
_previous_instance_states: Dict[str, str] = {}

# 已发送过告警的键集合，用于去重
_alerted_keys: set = set()

# 各任务上次执行完成时间，供面板展示
_last_run_times: Dict[str, str] = {}


def get_last_run_times() -> Dict[str, str]:
    """返回各任务上次执行完成时间（ISO 字符串）。"""
    return dict(_last_run_times)


def _alert_key(alert_type: str, title: str) -> str:
    """拼装告警去重键。"""
    return f"{alert_type}:{title}"


def _format_alert_content(alert: Dict) -> str:
    """按告警类型生成合适的告警文本。

    磁盘项实际是 IOPS 而非百分比，这里做区分处理，避免出现「187525%」这类误解。
    """
    if alert["type"] == "磁盘":
        return (
            f"磁盘写入 IOPS 为 {alert['value']}"
            f"（阈值 {alert['threshold']}）"
        )
    return (
        f"{alert['type']} 使用率 {alert['value']}%"
        f"（阈值 {alert['threshold']}%）"
    )


# ======================================================================
# 实例检查
# ======================================================================
async def _check_instances_for_client(client, account_id=None, account_name=None):
    """对单个 OCI 账号执行完整的实例检查流程。

    步骤：
      1. 拉取实例列表
      2. 仅对 RUNNING 的实例采集指标
      3. 落库
      4. 对比状态变更并通知
      5. 检查资源阈值并通知
      6. 检查免费套餐合规
    """
    instances = await get_all_instances(
        client=client, account_id=account_id, account_name=account_name)
    if not instances:
        return 0

    # 只有运行中的实例才值得采集指标
    metrics_map = {}
    for inst in instances:
        if inst["status"] == "RUNNING":
            metrics_map[inst["id"]] = await get_instance_metrics(
                inst["compartment_id"], inst["id"], client=client)

    await db.save_instances(
        instances, metrics_map, account_id=account_id, account_name=account_name)

    # ---- 状态变更 ----
    changes = await check_instance_status_changes(
        instances, _previous_instance_states)
    if changes:
        for change in changes:
            await db.save_status_change(
                change["instance_id"], change["instance_name"],
                change["old_status"], change["new_status"],
                account_name=account_name)
        await send_instance_status_alert(changes)

    # ---- 资源阈值告警 ----
    alerts = await check_resource_alerts(instances, metrics_map)
    if alerts:
        new_alerts = []
        for a in alerts:
            key = _alert_key("resource", f"{a['type']}: {a['instance_name']}")
            if key not in _alerted_keys:
                _alerted_keys.add(key)
                await db.save_alert(
                    "resource",
                    f"{a['type']} 告警：{a['instance_name']}",
                    _format_alert_content(a),
                    a["severity"],
                    a,
                )
                new_alerts.append(a)
        if new_alerts:
            await send_resource_alert(new_alerts)

    # ---- 免费套餐合规 ----
    ft_result = await check_free_tier_compliance(
        client=client, account_id=account_id, account_name=account_name)
    for w in ft_result.get("warnings", []):
        # severity=info 属于提示性信息（如老用户保留了 4 OCPU），不入库不推送
        if w["severity"] != "info":
            prefix = f"[{account_name}] " if account_name else ""
            key = _alert_key("free_tier", f"{account_name}:{w['type']}")
            if key not in _alerted_keys:
                _alerted_keys.add(key)
                await db.save_alert(
                    "free_tier", f"{prefix}{w['type']}",
                    w["message"], w["severity"], w)

    logger.info(
        f"账号 {account_name or 'default'}：共 {len(instances)} 台实例")

    return len(instances)


async def run_instance_check():
    """遍历所有账号执行实例检查。

    磁盘容量检查也与本任务合并执行（同一间隔），因此不再单独注册任务。
    磁盘容量与 OCI 账号无关，属于本机文件系统，故在账号循环之前先执行一次。
    """
    logger.info("开始执行实例检查…")

    # ---- 磁盘容量检查（本机文件系统，与账号无关）----
    try:
        await _check_disk_capacity_impl()
        from datetime import datetime, timezone
        _last_run_times["disk_check"] = datetime.now(timezone.utc).isoformat()
    except Exception as e:
        logger.error(f"磁盘容量检查失败：{e}", exc_info=True)

    try:
        accounts = await db.get_accounts()

        if accounts:
            # ---- 多账号模式 ----
            for acc in accounts:
                if not acc["is_active"]:
                    continue
                try:
                    client = create_client_from_account(acc)
                    await _check_instances_for_client(
                        client, account_id=acc["id"], account_name=acc["name"])
                    await db.update_account_check(acc["id"])
                except Exception as e:
                    logger.error(
                        f"账号 {acc['name']} 检查失败：{e}", exc_info=True)
        else:
            # ---- 单账号模式（使用 .env 配置）----
            count = await _check_instances_for_client(oci_client)
            logger.info(f"实例检查完成：共 {count} 台实例")

    except Exception as e:
        logger.error(f"实例检查整体失败：{e}", exc_info=True)
    finally:
        from datetime import datetime, timezone
        _last_run_times["instance_check"] = datetime.now(timezone.utc).isoformat()


# ======================================================================
# 磁盘容量检查
# ======================================================================
def _fmt_bytes(value) -> str:
    """把字节数格式化为人类可读字符串。

    这里保留一份本地实现，避免与 main.py 形成循环导入。
    """
    try:
        n = float(value)
    except (TypeError, ValueError):
        return "-"
    if n < 0:
        return "-"
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    idx = 0
    while n >= 1024 and idx < len(units) - 1:
        n /= 1024.0
        idx += 1
    return f"{n:.1f} {units[idx]}" if idx > 0 else f"{int(n)} {units[idx]}"


def _read_disk_percent(path: str = None) -> float:
    """读取指定路径所在分区的使用率百分比。

    OCI Monitoring 不提供「已用容量 / 总容量」这类指标，只提供磁盘 IO 性能，
    因此容量由本服务直接读取文件系统统计得到。
    默认路径 /app/data 挂载自宿主机根分区，读到的即宿主机根分区容量。
    """
    import os as _os

    target = path or _os.getenv("DISK_CHECK_PATH", "/app/data")
    if not _os.path.isdir(target):
        target = "/"

    try:
        st = _os.statvfs(target)
        total = st.f_blocks * st.f_frsize
        if not total:
            return 0.0
        used = total - (st.f_bfree * st.f_frsize)
        return round(used / total * 100, 1)
    except Exception as e:
        logger.warning(f"读取磁盘容量失败：{e}")
        return 0.0


async def check_disk_capacity():
    """独立执行磁盘容量检查（保留供手动调用）。

    注意：定时调度中已并入 run_instance_check 同频执行，
    此函数仅用于需要单独触发的场景。
    """
    from datetime import datetime, timezone

    try:
        await _check_disk_capacity_impl()
    except Exception as e:
        logger.error(f"磁盘容量检查失败：{e}", exc_info=True)
    finally:
        _last_run_times["disk_check"] = datetime.now(timezone.utc).isoformat()


async def _check_disk_capacity_impl():
    """磁盘容量检查的实际逻辑（由 check_disk_capacity 包裹）。"""
    percent = _read_disk_percent()
    threshold = settings.ALERT_DISK_THRESHOLD

    logger.info(
        f"磁盘容量：已用 {percent}%（阈值 {threshold}%）")

    if percent < threshold:
        # 回落到阈值以下时清除去重标记，便于下次再次超限时能正常告警
        _alerted_keys.discard("disk:capacity")
        return

    key = "disk:capacity"
    if key in _alerted_keys:
        return
    _alerted_keys.add(key)

    # 取详细容量数据用于告警内容
    import os as _os
    target = _os.getenv("DISK_CHECK_PATH", "/app/data")
    if not _os.path.isdir(target):
        target = "/"
    try:
        st = _os.statvfs(target)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = total - (st.f_bfree * st.f_frsize)
        total_h = _fmt_bytes(total)
        used_h = _fmt_bytes(used)
        free_h = _fmt_bytes(free)
    except Exception:
        total_h = used_h = free_h = "?"

    severity = "critical" if percent >= 95 else "warning"
    content = (
        f"磁盘使用率 {percent}%（阈值 {threshold}%）\n"
        f"总量 {total_h} / 已用 {used_h} / 可用 {free_h}\n"
        f"挂载点 {target}"
    )

    await db.save_alert(
        "resource", "磁盘容量告警", content, severity,
        {"percent": percent, "threshold": threshold, "path": target})

    await send_webhook(
        f"💾 磁盘容量告警：{percent}%",
        f"**磁盘使用率**：{percent}%（阈值 {threshold}%）\n"
        f"**总量**：{total_h}\n"
        f"**已用**：{used_h}\n"
        f"**可用**：{free_h}\n"
        f"**挂载点**：{target}\n\n"
        f"建议清理日志或扩容，避免写满后服务异常。",
        {"percent": percent, "threshold": threshold},
    )


# ======================================================================
# 账单检查
# ======================================================================
async def _check_billing_for_client(client, account_id=None, account_name=None):
    """对单个账号执行账单检查：费用告警 + 预算告警。"""
    prefix = f"[{account_name}] " if account_name else ""

    budgets = await get_budgets(
        client=client, account_id=account_id, account_name=account_name)
    if budgets:
        await db.save_budgets(
            budgets, account_id=account_id, account_name=account_name)

    # ---- 费用告警（Always Free 用户最关键的一项）----
    charge_warnings = await check_any_charge(client=client)
    if charge_warnings:
        for w in charge_warnings:
            await db.save_alert(
                "charge", f"{prefix}费用告警",
                w["message"], w["severity"], w)
        await send_charge_alert(charge_warnings)

    # ---- 预算使用率告警 ----
    warnings = await check_budget_alerts(client=client)
    if warnings:
        for w in warnings:
            await db.save_alert(
                "budget", f"{prefix}{w['budget_name']}",
                w["message"], w["severity"], w)
        await send_budget_alert(warnings)

    # ---- 自定义金额超限告警（面板设置的「预算告警金额」）----
    # 说明：这一项与上面的预算使用率告警互相独立。
    #   预算使用率 = 实际花费 / OCI 预算金额
    #   金额超限   = 实际花费 > 面板里自己填的绝对金额
    # 只有用户在设置里填了大于 0 的值才会生效。
    #
    # 「超限」是一个持续状态，账单检查每几分钟执行一次，
    # 若不做冷却会在超限期间每分钟推一条，把 Webhook 刷屏。
    # 此处按 title 做 6 小时冷却：既保证能及时收到，又不会淹没其他通知。
    limit_warnings = await check_spend_limit(client=client)
    if limit_warnings:
        for w in limit_warnings:
            title = f"{prefix}花费超限"
            if await db.has_recent_alert("charge", title, 6 * 3600):
                logger.info(f"{title} 告警处于冷却期，跳过推送")
                continue
            await db.save_alert(
                "charge", title, w["message"], w["severity"], w)
            await send_spend_limit_alert([w])

    logger.info(
        f"账单检查：{account_name or 'default'} — {len(budgets)} 个预算")

    return len(budgets)


async def run_billing_check():
    """遍历所有账号执行账单检查。"""
    logger.info("开始执行账单检查…")

    try:
        accounts = await db.get_accounts()

        if accounts:
            for acc in accounts:
                if not acc["is_active"]:
                    continue
                try:
                    client = create_client_from_account(acc)
                    await _check_billing_for_client(
                        client, account_id=acc["id"], account_name=acc["name"])
                except Exception as e:
                    logger.error(
                        f"账号 {acc['name']} 账单检查失败：{e}", exc_info=True)
        else:
            count = await _check_billing_for_client(oci_client)
            logger.info(f"账单检查完成：共 {count} 个预算")

    except Exception as e:
        logger.error(f"账单检查整体失败：{e}", exc_info=True)
    finally:
        from datetime import datetime, timezone
        _last_run_times["billing_check"] = datetime.now(timezone.utc).isoformat()


async def run_traffic_check():
    """读取 vnStat 本月流量，超阈值则推送告警。

    说明：
      · 该任务不调用 OCI API，只读本机 SQLite，开销极小
      · 与账单检查同频执行（默认 1 小时），因为流量判断本身不需要更频繁
      · 原先由宿主机 cron 上的 traffic-alert.sh 发邮件实现，
        现在统一到面板，邮件脚本已移除，避免两套通知重复
    """
    try:
        stats = await asyncio.to_thread(get_traffic_stats)

        if not stats.get("available"):
            logger.warning(f"流量检查跳过：{stats.get('reason')}")
            _last_run_times["traffic_check"] = datetime.now(timezone.utc).isoformat()
            return

        logger.info(
            f"流量检查：{stats['month']} {stats['interface']} — "
            f"出站 {stats['used_tb']:.4f} TB / {stats['limit_tb']:.0f} TB"
            f"（{stats['percent']:.2f}%）"
        )

        # ---- 已超额度 / 接近额度 ----
        warnings = await asyncio.to_thread(check_traffic_alerts, stats)
        for w in warnings:
            # 冷却 6 小时：超限是持续状态，每小时检查一次，
            # 若不去重会在超限期间每小时推一条，把 Webhook 刷屏。
            if await db.has_recent_alert("traffic", "本月流量告警", 6 * 3600):
                logger.info("流量告警处于冷却期，跳过推送")
                continue
            await db.save_alert("traffic", "本月流量告警", w["message"],
                                w["severity"], w)
            await send_traffic_alert([w])

        # ---- 预估将超额 ----
        forecasts = await asyncio.to_thread(check_traffic_forecast, stats)
        for w in forecasts:
            if await db.has_recent_alert("traffic", "流量预估告警", 12 * 3600):
                logger.info("流量预估告警处于冷却期，跳过推送")
                continue
            await db.save_alert("traffic", "流量预估告警", w["message"],
                                w["severity"], w)
            await send_traffic_alert([w])

    except Exception as e:
        logger.error(f"流量检查失败：{e}", exc_info=True)
    finally:
        _last_run_times["traffic_check"] = datetime.now(timezone.utc).isoformat()


# ======================================================================
# 调度器装配
# ======================================================================
def setup_scheduler(app):
    """创建并配置 APScheduler 实例。

    注意：实例资源监控与实例状态检查原本都指向 run_instance_check，
    但检查间隔不同（前者 300 秒、后者 60 秒）。两个任务同时存在会让
    实例检查实际以 60 秒的频率执行，白白增加 OCI API 调用量。

    当前实际注册的任务：
      instance_check  实例指标 + 资源阈值 + 磁盘容量 + 免费套餐
      billing_check   花费与预算
      traffic_check   本月流量额度（读 vnStat，不调用 OCI API）
    """
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    scheduler = AsyncIOScheduler()

    # 完整检查：实例列表 + 指标 + 阈值 + 免费套餐
    scheduler.add_job(
        run_instance_check,
        "interval",
        seconds=settings.MONITOR_INTERVAL,
        id="instance_check",
        name="实例资源监控",
        replace_existing=True,
    )

    # 磁盘容量检查已并入 run_instance_check 同频执行，无需单独注册任务。
    # 若单独注册会与实例监控在同一时刻重复触发，造成日志与告警重复。

    # 流量检查（读本机 vnStat，不调用 OCI API，开销极小）
    # 与「实例资源监控」同频（默认 5 分钟），这样流量卡片上的
    # 「更新于」与实例卡片的刷新节奏一致，测速时也能较快看到变化。
    # 注意：告警推送仍受 6/12 小时冷却约束，提高检查频率不会导致刷屏。
    scheduler.add_job(
        run_traffic_check,
        "interval",
        seconds=settings.MONITOR_INTERVAL,
        id="traffic_check",
        name="流量监控",
        replace_existing=True,
    )

    # 账单检查
    scheduler.add_job(
        run_billing_check,
        "interval",
        seconds=settings.BILLING_CHECK_INTERVAL,
        id="billing_check",
        name="账单检查",
        replace_existing=True,
    )

    return scheduler
