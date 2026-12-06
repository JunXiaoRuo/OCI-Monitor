"""
实例监控模块

负责：
1. 拉取账号下所有实例（含子区间 compartment）
2. 通过 OCI Monitoring 服务读取实例资源指标
3. 检测实例状态变更
4. 根据阈值生成资源告警

⚠️ 重要说明（OCI SDK 版本适配）
OCI 官方 Python SDK 在版本演进中修改了多处命名，本文件已做兼容处理：
  · 模型类：SummarizeMetricDataDetails → SummarizeMetricsDataDetails（Metrics 为复数）
  · 时间粒度参数：granularity → resolution
  · 请求参数：summarize_metric_data_details → summarize_metrics_data_details

⚠️ 重要说明（OCI 指标名称）
oci_computeagent 命名空间下实际只有以下 10 个指标，名称必须完全一致：
  CpuUtilization         CPU 使用率（%）
  MemoryUtilization      内存使用率（%）
  MemoryAllocationStalls 内存分配停顿
  LoadAverage            系统负载
  NetworksBytesIn        网络入站字节（注意是 Networks，带 s）
  NetworksBytesOut       网络出站字节（注意是 Networks，带 s）
  DiskBytesRead          磁盘读取字节
  DiskBytesWritten       磁盘写入字节
  DiskIopsRead           磁盘读取 IOPS
  DiskIopsWritten        磁盘写入 IOPS
特别注意：OCI 不提供「磁盘使用率百分比」指标（DiskUtilization 并不存在），
因此本模块以 DiskIopsWritten（写 IOPS）代替，仅用于反映磁盘活动强度。
"""

import logging
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any

import oci

from app.oci_client import oci_client, OCIClient
from app.config import settings

logger = logging.getLogger("oci-monitor")


# ============================================================================
# SDK 版本兼容层
# ============================================================================
# 新版 SDK 用 SummarizeMetricsDataDetails（复数），旧版用 SummarizeMetricDataDetails（单数）。
# 这里按优先级探测，取到哪个用哪个，保证新旧 SDK 都能运行。
_SummarizeDetails = getattr(
    oci.monitoring.models, "SummarizeMetricsDataDetails", None
) or getattr(
    oci.monitoring.models, "SummarizeMetricDataDetails", None
)

if _SummarizeDetails is None:
    raise ImportError(
        "oci.monitoring.models 中既找不到 SummarizeMetricsDataDetails，"
        "也找不到 SummarizeMetricDataDetails，请检查 oci SDK 版本"
    )

# 时间粒度参数名：新版为 resolution，旧版为 granularity。
# 通过 swagger_types 判断当前 SDK 支持哪一个。
_DETAILS_FIELDS = getattr(_SummarizeDetails, "swagger_types", {}) or {}
_GRANULARITY_KEY = (
    "resolution" if "resolution" in _DETAILS_FIELDS
    else ("granularity" if "granularity" in _DETAILS_FIELDS else None)
)


# ============================================================================
# 实例列表
# ============================================================================
async def get_all_instances(client: OCIClient = None, account_id: int = None,
                            account_name: str = None) -> List[Dict[str, Any]]:
    """获取账号下所有实例。

    会先列出根区间（root / tenancy）与全部子区间，再逐个区间查询实例，
    这样即使实例被放在自定义 compartment 里也能被发现。

    参数:
        client       OCI 客户端；为空时使用全局单例
        account_id   账号 ID（多账号场景下用于区分）
        account_name 账号名称（仅用于展示与日志）

    返回:
        实例字典列表，每项包含 id / 名称 / 状态 / 规格 / 区间 等字段
    """
    if client is None:
        client = oci_client

    instances: List[Dict[str, Any]] = []

    try:
        tenancy = client.tenancy_ocid
        region = client.region
        compartments = client.list_compartments()

        # 根区间固定叫 root，然后追加所有子区间
        all_compartments = [{"id": tenancy, "name": "root"}]
        for c in compartments:
            all_compartments.append({"id": c.id, "name": c.name})

        for comp in all_compartments:
            raw_instances = client.list_instances(comp["id"])
            for inst in raw_instances:
                instances.append({
                    "id": inst.id,
                    "name": inst.display_name,
                    "status": inst.lifecycle_state,
                    "compartment": comp["name"],
                    "compartment_id": comp["id"],
                    "shape": inst.shape,
                    "region": region,
                    "time_created": inst.time_created.isoformat() if inst.time_created else None,
                    "time_updated": getattr(inst, "time_updated", None),
                })

    except Exception as e:
        logger.error(f"获取实例列表失败：{e}")

    return instances


# ============================================================================
# 资源指标
# ============================================================================
async def get_instance_metrics(compartment_id: str, instance_id: str,
                               client: OCIClient = None) -> Dict[str, Any]:
    """读取单个实例的资源指标。

    取最近 1 小时的数据，粒度 5 分钟，每个指标都独立 try/except，
    保证某一项失败不会影响其他指标。

    参数:
        compartment_id 实例所在区间 OCID
        instance_id    实例 OCID
        client         OCI 客户端；为空时使用全局单例

    返回:
        {
            "cpu_utilization":    CPU 使用率(%),
            "memory_utilization": 内存使用率(%),
            "disk_iops":          磁盘写入 IOPS（OCI 无磁盘使用率指标，此项是 IOPS 不是百分比），
            "network_bytes_in":   网络累计入站字节,
            "network_bytes_out":  网络累计出站字节,
        }
        取不到数据的项为 None
    """
    if client is None:
        client = oci_client

    now = datetime.now(timezone.utc)
    start = now - timedelta(hours=1)

    # 键名说明：
    #   disk_iops 沿用旧字段位置，但含义是磁盘写入 IOPS，不是使用率百分比。
    #   旧版本曾把它当作百分比与 85% 阈值比较，导致出现「Disk at 187525.7%」这类误报，
    #   现已改名并明确不参与百分比阈值告警。
    metrics: Dict[str, Any] = {
        "cpu_utilization": None,      # CPU 使用率（百分比）
        "memory_utilization": None,   # 内存使用率（百分比）
        "disk_iops": None,            # 磁盘写入 IOPS（不是百分比，不参与阈值告警）
        "network_bytes_in": None,     # 网络累计入站字节（自实例启动累计，非区间增量）
        "network_bytes_out": None,    # 网络累计出站字节（自实例启动累计，非区间增量）
    }

    # 方法名兼容：新版为 summarize_metrics_data，旧版为 summarize_metric_data
    summarize = (
        getattr(client.monitoring, "summarize_metrics_data", None)
        or getattr(client.monitoring, "summarize_metric_data", None)
    )
    if summarize is None:
        logger.warning("当前 OCI SDK 中找不到 summarize_metrics_data，跳过指标采集")
        return metrics

    # 请求参数名兼容：新版 summarize_metrics_data_details，旧版 summarize_metric_data_details
    import inspect as _inspect
    try:
        _params = _inspect.signature(summarize).parameters
    except (TypeError, ValueError):
        _params = {}
    _details_kwarg = next(
        (k for k in ("summarize_metrics_data_details", "summarize_metric_data_details")
         if k in _params),
        "summarize_metrics_data_details",
    )

    namespace = "oci_computeagent"

    def _query(query_str: str):
        """构造请求并调用 OCI Monitoring 接口。"""
        kwargs = {
            "namespace": namespace,
            "query": query_str,
            "start_time": start.isoformat(),
            "end_time": now.isoformat(),
        }
        # 时间粒度参数按当前 SDK 实际字段名传入
        if _GRANULARITY_KEY:
            kwargs[_GRANULARITY_KEY] = "5m"

        details = _SummarizeDetails(**kwargs)
        return summarize(compartment_id=compartment_id, **{_details_kwarg: details})

    def _last_point(resp):
        """取最后一个数据点的值（适用于使用率类指标）。"""
        try:
            if resp.data and resp.data[0].aggregated_datapoints:
                return resp.data[0].aggregated_datapoints[-1].value
        except (AttributeError, IndexError, TypeError):
            pass
        return None

    def _last_cumulative(resp):
        """取最后一个数据点作为累计值（适用于字节数这类累计计数器）。

        注意：NetworksBytesIn / NetworksBytesOut 本身是自实例启动以来的累计计数器，
        不能对数据点求和（那样会得到无意义的放大值），应直接取最新值。
        """
        return _last_point(resp)

    # ---- CPU 使用率 ----
    try:
        val = _last_point(_query(
            f'CpuUtilization[5m]{{resourceId = "{instance_id}"}}.mean()'
        ))
        if val is not None:
            metrics["cpu_utilization"] = round(val, 1)
    except Exception as e:
        logger.debug(f"CPU 指标查询失败：{type(e).__name__}: {str(e)[:120]}")

    # ---- 内存使用率 ----
    try:
        val = _last_point(_query(
            f'MemoryUtilization[5m]{{resourceId = "{instance_id}"}}.mean()'
        ))
        if val is not None:
            metrics["memory_utilization"] = round(val, 1)
    except Exception as e:
        logger.debug(f"内存指标查询失败：{type(e).__name__}: {str(e)[:120]}")

    # ---- 磁盘写入 IOPS ----
    # 说明：OCI 的 oci_computeagent 命名空间并不提供「磁盘使用率」这类百分比指标
    # （DiskUtilization / DiskUsed / FilesystemUtilization 均查询不到数据），
    # 因此这里改用真实存在的 DiskIopsWritten，反映磁盘写入活动强度。
    try:
        val = _last_point(_query(
            f'DiskIopsWritten[5m]{{resourceId = "{instance_id}"}}.mean()'
        ))
        if val is not None:
            metrics["disk_iops"] = round(val, 1)
    except Exception as e:
        logger.debug(f"磁盘 IOPS 指标查询失败：{type(e).__name__}: {str(e)[:120]}")

    # ---- 网络入站字节（累计值）----
    try:
        val = _last_cumulative(_query(
            f'NetworksBytesIn[5m]{{resourceId = "{instance_id}"}}.sum()'
        ))
        if val is not None:
            metrics["network_bytes_in"] = val
    except Exception as e:
        logger.debug(f"网络入站指标查询失败：{type(e).__name__}: {str(e)[:120]}")

    # ---- 网络出站字节（累计值）----
    try:
        val = _last_cumulative(_query(
            f'NetworksBytesOut[5m]{{resourceId = "{instance_id}"}}.sum()'
        ))
        if val is not None:
            metrics["network_bytes_out"] = val
    except Exception as e:
        logger.debug(f"网络出站指标查询失败：{type(e).__name__}: {str(e)[:120]}")

    return metrics


# ============================================================================
# 状态变更检测
# ============================================================================
async def check_instance_status_changes(current_instances, previous_states):
    """对比本次与上次的实例状态，返回发生变更的记录。

    参数:
        current_instances 本次拉取到的实例列表
        previous_states   {实例ID: 上次状态} 字典，会被就地更新

    返回:
        状态变更记录列表；仅当实例之前有记录且状态确实变化时才产生
    """
    changes = []

    for inst in current_instances:
        iid = inst["id"]
        old_status = previous_states.get(iid)

        # 首次见到的实例不产生变更（避免把"新建实例"误报为状态变化）
        if old_status and old_status != inst["status"]:
            changes.append({
                "instance_id": iid,
                "instance_name": inst["name"],
                "compartment": inst["compartment"],
                "account_name": inst.get("account_name", ""),
                "old_status": old_status,
                "new_status": inst["status"],
                "time": datetime.now(timezone.utc).isoformat(),
            })

        previous_states[iid] = inst["status"]

    return changes


# ============================================================================
# 资源告警
# ============================================================================
async def check_resource_alerts(instances, metrics_map):
    """按阈值检查资源告警。

    仅对使用率类指标（CPU、内存）做百分比阈值判断。
    网络字节是累计值、磁盘是 IOPS，都不适合直接与百分比阈值比较，故不参与告警。

    参数:
        instances   实例列表
        metrics_map {实例ID: 指标字典}

    返回:
        告警列表，每项含类型 / 实例 / 实测值 / 阈值 / 级别
    """
    alerts = []

    for inst in instances:
        iid = inst["id"]
        m = metrics_map.get(iid, {})

        # CPU 使用率超阈值
        cpu = m.get("cpu_utilization")
        if cpu is not None and cpu > settings.ALERT_CPU_THRESHOLD:
            alerts.append({
                "type": "CPU",
                "instance_id": iid,
                "instance_name": inst["name"],
                "value": cpu,
                "threshold": settings.ALERT_CPU_THRESHOLD,
                "severity": "warning",
            })

        # 内存使用率超阈值
        mem = m.get("memory_utilization")
        if mem is not None and mem > settings.ALERT_MEMORY_THRESHOLD:
            alerts.append({
                "type": "内存",
                "instance_id": iid,
                "instance_name": inst["name"],
                "value": mem,
                "threshold": settings.ALERT_MEMORY_THRESHOLD,
                "severity": "warning",
            })

    return alerts
