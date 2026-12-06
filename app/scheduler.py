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

告警静默：
  所有通知都经过 _should_send() 统一判断，按「告警类型 + 标题」查数据库
  判断是否在静默窗口内，同类告警不会重复推送，不同类互不影响。
  静默时长可在面板「设置 → 通知静默」调整，填 0 表示不静默。
  另有全局临时静默（MUTE_UNTIL_TS），用于测速/维护时一键闭嘴。

  早期版本用的是内存集合 _alerted_keys，有两个缺陷：
    · 容器重启即清空，导致重启后重复推送
    · 永久锁定，问题消失再出现时不会再提醒
  现已全部改为数据库时间窗口方案。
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
from app.monitors.account_monitor import get_payment_model
from app.monitors.billing_change_monitor import (
    check_billing_changes,
    check_forecast_changes,
    save_billing_snapshot,
)
from app.monitors.freetier_monitor import check_free_tier_compliance
from app.monitors.usage_monitor import get_usage_cost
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
    send_billing_change_alert,
    send_budget_alert,
    send_charge_alert,
    send_free_tier_alert,
    send_instance_status_alert,
    send_resource_alert,
    send_spend_limit_alert,
    send_traffic_alert,
    send_usage_cost_alert,
)
from app.oci_client import create_client_from_account, oci_client

logger = logging.getLogger("oci-monitor")

# 上一次各实例的状态，用于对比出状态变更
_previous_instance_states: Dict[str, str] = {}

# 各任务上次执行完成时间，供面板展示
_last_run_times: Dict[str, str] = {}


def get_last_run_times() -> Dict[str, str]:
    """返回各任务上次执行完成时间（ISO 字符串）。"""
    return dict(_last_run_times)


def _alert_key(alert_type: str, title: str) -> str:
    """拼装告警去重键。"""
    return f"{alert_type}:{title}"


def _silence_seconds(kind: str) -> float:
    """按告警类别取出配置的静默时长（秒）。

    参数:
        kind  告警类别标识，见下方映射

    返回:
        静默秒数；0 表示不静默。

    说明：
        所有静默时长都可在面板「设置 → 通知静默」调整，
        代码里不再硬编码任何数字，避免改一处漏一处。
    """
    mapping = {
        "charge": settings.SILENCE_CHARGE_HOURS,       # 出现非零花费
        "budget": settings.SILENCE_BUDGET_HOURS,       # 预算使用率 ≥90%
        "spend": settings.SILENCE_SPEND_HOURS,         # 超过自定义金额
        "traffic": settings.SILENCE_TRAFFIC_HOURS,     # 本月流量接近/超出额度
        "forecast": settings.SILENCE_FORECAST_HOURS,   # 预估月底超额
        "resource": settings.SILENCE_RESOURCE_HOURS,   # CPU / 内存
        "disk": settings.SILENCE_DISK_HOURS,           # 磁盘容量
        "status": settings.SILENCE_STATUS_HOURS,       # 实例状态变更
        "freetier": settings.SILENCE_FREETIER_HOURS,   # 免费套餐超标
        "billing_change": settings.SILENCE_BILLING_CHANGE_HOURS,  # 账单/预测变动
    }
    try:
        hours = float(mapping.get(kind, 0) or 0)
    except (TypeError, ValueError):
        hours = 0.0
    return max(0.0, hours) * 3600.0


async def _should_send(alert_type: str, title: str, kind: str) -> bool:
    """判断这条告警当前是否应该推送（统一入口）。

    统一在这里处理三件事，避免各调用点各写一套：
      1. 全局临时静默（MUTE_UNTIL_TS）：调试/测速时一键闭嘴
      2. 分类静默：同一类告警的同一对象在窗口内不重复推送
      3. 放行后不写库——写库由调用方负责，
         因为「入库」和「推送」是两件事：告警应该记录，
         但不一定每次都打扰用户。

    返回:
        True 表示可以推送，False 表示应跳过（仅记录不推送）。
    """
    import time as _time

    # ---- 1. 全局临时静默 ----
    mute_until = float(getattr(settings, "MUTE_UNTIL_TS", 0) or 0)
    if mute_until and _time.time() < mute_until:
        remain = int((mute_until - _time.time()) / 60)
        logger.info(
            f"[全局静默] 通知被临时静音，剩余 {remain} 分钟：{title}")
        return False

    # ---- 2. 分类静默 ----
    window = _silence_seconds(kind)
    if window <= 0:
        return True   # 0 表示不静默，每次都推

    if await db.has_recent_alert(alert_type, title, int(window)):
        logger.info(f"[静默中] {title} 在 {window/3600:.1f} 小时内已推送过，跳过")
        return False

    return True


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
    # 状态变更是离散事件（启动/停止只发生一次），默认不静默（SILENCE_STATUS_HOURS=0），
    # 但仍走统一入口，这样「全局临时静默」对它同样生效。
    changes = await check_instance_status_changes(
        instances, _previous_instance_states)
    if changes:
        for change in changes:
            await db.save_status_change(
                change["instance_id"], change["instance_name"],
                change["old_status"], change["new_status"],
                account_name=account_name)
        if await _should_send("status", "实例状态变更", "status"):
            await send_instance_status_alert(changes)

    # ---- 资源阈值告警 ----
    # 这里的静默改为查数据库，不再用内存集合。
    # 旧做法的问题：集合只存在内存，容器一重启就清空，导致重启后重复推送；
    # 更糟的是永久锁定——CPU 从 90% 降到 50% 再升回 90% 时不会再提醒。
    # 改用时间窗口后，问题持续存在就按 SILENCE_RESOURCE_HOURS 周期提醒。
    alerts = await check_resource_alerts(instances, metrics_map)
    if alerts:
        new_alerts = []
        for a in alerts:
            title = f"{a['type']} 告警：{a['instance_name']}"
            if await _should_send("resource", title, "resource"):
                await db.save_alert(
                    "resource", title,
                    _format_alert_content(a),
                    a["severity"],
                    a,
                )
                new_alerts.append(a)
        if new_alerts:
            await send_resource_alert(new_alerts)

    # ---- 免费套餐合规 ----
    # 传入计费模式，使超额度提示的措辞能区分 PAYG（会扣费）与 Always Free（资源受限）。
    # 这里现查一次而不是依赖数据库缓存，避免首次运行时数据库还没有该值。
    try:
        _pm = get_payment_model(client=client)
    except Exception:
        _pm = None
    ft_result = await check_free_tier_compliance(
        client=client, account_id=account_id, account_name=account_name,
        payment_model=_pm)
    for w in ft_result.get("warnings", []):
        # severity=info 属于提示性信息（如老用户保留了 4 OCPU），不入库不推送
        if w["severity"] != "info":
            prefix = f"[{account_name}] " if account_name else ""
            title = f"{prefix}{w['type']}"
            if await _should_send("free_tier", title, "freetier"):
                await db.save_alert(
                    "free_tier", title,
                    w["message"], w["severity"], w)
                # 免费套餐超标此前只入库、从不推送，用户根本收不到，
                # 这里补上 Webhook 通知。
                await send_free_tier_alert([w])

    logger.info(
        f"账号 {account_name or 'default'}：共 {len(instances)} 台实例")

    return len(instances)


async def run_instance_check():
    """遍历所有账号执行实例检查。

    磁盘容量检查与流量检查都与本任务合并执行（同一间隔），
    因此不再单独注册任务，页面的「定时任务」卡片上也不会多出条目。
    两者都与 OCI 账号无关（前者读本机文件系统，后者读本机 vnStat），
    故在账号循环之前先各执行一次。
    """
    logger.info("开始执行实例检查…")

    # ---- 磁盘容量检查（本机文件系统，与账号无关）----
    try:
        await _check_disk_capacity_impl()
        from datetime import datetime, timezone
        _last_run_times["disk_check"] = datetime.now(timezone.utc).isoformat()
    except Exception as e:
        logger.error(f"磁盘容量检查失败：{e}", exc_info=True)

    # ---- 流量检查（读本机 vnStat 数据库，与账号无关）----
    # 说明：该检查不调用 OCI API，开销极小，与实例监控同频执行。
    # 告警推送仍受「通知静默 → 流量额度」的时长约束，不会因频率提高而刷屏。
    try:
        await _check_traffic_impl()
    except Exception as e:
        logger.error(f"流量检查失败：{e}", exc_info=True)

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

                    # 顺带刷新计费模式（PAYG / FREE_TIER）。
                    # 放在实例检查里做是因为二者同频，且该值几乎不变，
                    # 不需要单独的任务。查询失败时返回 None，
                    # update_account_payment_model 会直接跳过，
                    # 避免把已知的正确值覆盖成空。
                    model = get_payment_model(client=client)
                    if model:
                        await db.update_account_payment_model(acc["id"], model)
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
        # 回落到阈值以下时清除静默标记，便于下次再次超限时能立即告警
        # 说明：数据库冷却方案下无需显式清除，窗口到期自然失效；
        # 这里保留日志便于排查。
        logger.info(f"磁盘容量已回落至 {percent}%（阈值 {threshold}%），无需告警")
        return

    if not await _should_send("resource", "磁盘容量告警", "disk"):
        return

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
    # 旧版这里没有任何去重，账单检查每小时跑一次就会每小时推一次，
    # 属于刷屏级缺陷。现在按 SILENCE_CHARGE_HOURS 静默。
    charge_warnings = await check_any_charge(client=client)
    if charge_warnings:
        sendable = []
        for w in charge_warnings:
            title = f"{prefix}费用告警"
            # 无论是否静默都入库：告警记录必须完整，便于日后追溯
            await db.save_alert(
                "charge", title,
                w["message"], w["severity"], w)
            if await _should_send("charge", title, "charge"):
                sendable.append(w)
        if sendable:
            await send_charge_alert(sendable)

    # ---- 预算使用率告警 ----
    # 同样旧版没有去重，且「花费超预算 90%」会持续成立，必须静默。
    warnings = await check_budget_alerts(client=client)
    if warnings:
        sendable = []
        for w in warnings:
            title = f"{prefix}{w['budget_name']}"
            await db.save_alert(
                "budget", title,
                w["message"], w["severity"], w)
            if await _should_send("budget", title, "budget"):
                sendable.append(w)
        if sendable:
            await send_budget_alert(sendable)

    # ---- 自定义金额超限告警（面板设置的「预算告警金额」）----
    # 说明：这一项与上面的预算使用率告警互相独立。
    #   预算使用率 = 实际花费 / OCI 预算金额
    #   金额超限   = 实际花费 > 面板里自己填的绝对金额
    # 只有用户在设置里填了大于 0 的值才会生效。
    limit_warnings = await check_spend_limit(client=client)
    if limit_warnings:
        for w in limit_warnings:
            title = f"{prefix}花费超限"
            await db.save_alert(
                "charge", title, w["message"], w["severity"], w)
            if await _should_send("charge", title, "spend"):
                await send_spend_limit_alert([w])

    # ---- 账单变动通知（实际花费 / 预测花费发生变化）----
    # 与前面几种的区别：那些是「阈值型」（超过某值才报），
    # 这里是「变动型」——金额只要变了就报，哪怕远低于阈值，
    # 因为任何变化都可能意味着某种不该发生的计费开始了。
    #
    # 变动是离散事件，默认不静默（SILENCE_BILLING_CHANGE_HOURS=0）。
    # 注意执行顺序：必须在 check_any_charge 之后，
    # 因为后者内部会把本次花费写入 spend_tracker 作为历史基准，
    # 若在它之前比对，就会拿自己跟自己比，永远检测不到变动。
    if settings.NOTIFY_BILLING_CHANGE and budgets:
        change_warnings = await check_billing_changes(budgets)
        for w in change_warnings:
            title = f"{prefix}账单变动"
            await db.save_alert(
                "charge", title, w["message"], w["severity"], w)
            if await _should_send("charge", title, "billing_change"):
                await send_billing_change_alert([w])

        forecast_warnings = await check_forecast_changes(budgets)
        for w in forecast_warnings:
            title = f"{prefix}预测变动"
            await db.save_alert(
                "budget", title, w["message"], w["severity"], w)
            if await _should_send("budget", title, "billing_change"):
                await send_billing_change_alert([w])

        # 全部检测完成后，才把本次预测值写为下次的比对基准。
        # 若提前写入，本轮告警就永远触发不了（自己跟自己比）。
        await save_billing_snapshot(budgets)

    # ---- 用量与成本（OCI Usage API，比预算的 actual_spend 更及时）----
    # 数据延迟约 4 小时（预算约 16 小时），且能按服务拆分，
    # 用于定位「到底是哪个服务在花钱」。
    usage = get_usage_cost(client=client)
    if usage.get("available"):
        logger.info(
            f"用量查询：本月合计 ${usage.get('total') or 0:.4f}"
            f"（数据滞后 {usage.get('lag_hours')} 小时）"
        )
        # 有非零费用时推送一次明细；静默用「费用告警」的同一套设置，
        # 因为它们语义相近，都是「已经开始花钱了」。
        if (usage.get("total") or 0) > 0:
            title = f"{prefix}用量计费"
            await db.save_alert(
                "charge", title,
                f"本月已产生费用 ${usage['total']:.4f}", "warning", usage)
            if await _should_send("charge", title, "charge"):
                await send_usage_cost_alert(usage)
    else:
        logger.warning(f"用量查询跳过：{usage.get('reason')}")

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


async def _check_traffic_impl():
    """流量检查的实际逻辑。

    与磁盘容量检查一样，被 run_instance_check 调用，
    不再单独注册定时任务，避免在页面上多出一个「流量监控」条目。
    """
    try:
        stats = await asyncio.to_thread(get_traffic_stats)

        if not stats.get("available"):
            logger.warning(f"流量检查跳过：{stats.get('reason')}")
            return

        logger.info(
            f"流量检查：{stats['month']} {stats['interface']} — "
            f"出站 {stats['used_tb']:.4f} TB / {stats['limit_tb']:.0f} TB"
            f"（{stats['percent']:.2f}%）"
        )

        # ---- 已超额度 / 接近额度 ----
        warnings = await asyncio.to_thread(check_traffic_alerts, stats)
        for w in warnings:
            await db.save_alert("traffic", "本月流量告警", w["message"],
                                w["severity"], w)
            if await _should_send("traffic", "本月流量告警", "traffic"):
                await send_traffic_alert([w])

        # ---- 预估将超额 ----
        forecasts = await asyncio.to_thread(check_traffic_forecast, stats)
        for w in forecasts:
            await db.save_alert("traffic", "流量预估告警", w["message"],
                                w["severity"], w)
            if await _should_send("traffic", "流量预估告警", "forecast"):
                await send_traffic_alert([w])

    except Exception as e:
        logger.error(f"流量检查失败：{e}", exc_info=True)
    finally:
        _last_run_times["traffic_check"] = datetime.now(timezone.utc).isoformat()


async def run_traffic_check():
    """手动触发一次流量检查（供 /api/check/traffic 调用）。

    定时执行已并入 run_instance_check，本函数仅供面板手动按钮使用，
    因此不再注册到调度器。
    """
    await _check_traffic_impl()


# ======================================================================
# 调度器装配
# ======================================================================
def setup_scheduler(app):
    """创建并配置 APScheduler 实例。

    注意：实例资源监控与实例状态检查原本都指向 run_instance_check，
    但检查间隔不同（前者 300 秒、后者 60 秒）。两个任务同时存在会让
    实例检查实际以 60 秒的频率执行，白白增加 OCI API 调用量。

    当前实际注册的定时任务只有两个：
      instance_check  实例指标 + 资源阈值 + 磁盘容量 + 流量额度 + 免费套餐
      billing_check   花费与预算

    磁盘容量与流量检查都不调用 OCI API（分别读本机文件系统和 vnStat），
    因此并入 instance_check 同频执行，不再单独注册，
    既省去一个任务条目，也避免同一时刻重复触发。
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

    # 磁盘容量检查与流量检查都已并入 run_instance_check 同频执行，
    # 不再单独注册任务，避免页面上多出条目、也避免同一时刻重复触发。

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
