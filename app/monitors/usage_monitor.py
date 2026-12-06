"""
用量与成本监控模块（基于 OCI Usage API）

================================ 为什么需要它 ================================
预算（Budget）的 actual_spend 数据刷新很慢。实测 time_spend_computed
停在 16 小时前，对 PAYG（按量付费）账户风险偏大——真产生费用时可能
迟迟不知道。

OCI Usage API 的数据更及时：实测最新数据点距今约 4 小时，
比预算快约 4 倍，而且能按服务拆分，看得出是哪项在花钱。

================================ 返回的是什么 ================================
query_type='COST' 返回的是**实际计费金额**（computed_amount），
不是用量估算。字段含义：

    computed_amount   按该分组维度算出的金额
    currency          币种（实测 USD）
    is_forecast       False 表示实际值，True 表示预测值
    service           服务名（Compute / Block Storage / VCN / Telemetry ...）
    time_usage_started / time_usage_ended   该条记录的统计区间

================================ 日期参数的两个坑 ================================
1. 精确度要求极严，错误提示为：
     "Passed UTC date does not have the right precision:
      hours, minutes, seconds, and second fractions must be 0"
   · DAILY  粒度：必须按天对齐（hour / minute / second 全为 0）
   · HOURLY 粒度：必须按小时对齐（minute / second 为 0）
   · 只把 microsecond 归零是不够的，会一直报同一个错。

2. 有速率限制，连续快速调用会返回 429 TooManyRequests。
   因此本模块只应被低频调用（账单检查 3600 秒一次），
   且失败后不做密集重试。
"""

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger("oci-monitor")

# ==================== 进程内缓存 ====================
# 为什么必须缓存：
#   Usage API 有严格的速率限制，实测连续调用会返回
#   "Too many requests for the user"（429）。
#   而 dashboard 每次刷新都会读取用量数据，用户点几次刷新就会打满限额。
#
# 缓存策略：
#   同一次调用在 300 秒内复用结果。该数据本身在 OCI 侧就滞后约 4 小时，
#   5 分钟缓存不会让用户看到过时信息，却能避免 99% 的无效请求。
#
# 注意：缓存键用租户 OCID，多账号场景下各账号独立缓存。
_CACHE_TTL = 300
_cache: Dict[str, Dict[str, Any]] = {}


def _cache_get(key: str) -> Optional[Dict[str, Any]]:
    """取缓存；过期或不存在返回 None。"""
    ent = _cache.get(key)
    if not ent:
        return None
    if time.time() - ent["ts"] > _CACHE_TTL:
        return None
    return ent["data"]


def _cache_put(key: str, data: Dict[str, Any]):
    _cache[key] = {"ts": time.time(), "data": data}

# Usage API 一笔查询最多返回的明细条数（OCI 侧默认上限较小，留余量）
_MAX_PAGES = 5


def _align_day(dt: datetime) -> datetime:
    """把时间对齐到当天 00:00:00（DAILY 粒度要求）。"""
    return dt.astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )


def _align_hour(dt: datetime) -> datetime:
    """把时间对齐到整点（HOURLY 粒度要求）。"""
    return dt.astimezone(timezone.utc).replace(
        minute=0, second=0, microsecond=0
    )


def _make_client(client):
    """从 OCIClient 构造 UsageapiClient。"""
    from oci.usage_api import UsageapiClient
    return UsageapiClient(client._get_config())


def get_usage_cost(client=None) -> Dict[str, Any]:
    """查询本月累计实际花费，按服务拆分。

    参数:
        client  OCIClient 实例

    返回:
        {
            "available":  是否成功取到数据,
            "reason":     失败原因,
            "currency":   币种,
            "total":      本月累计金额（浮点）,
            "services":   [{"service": 名称, "amount": 金额}, ...]  按金额降序,
            "day_rows":   [{"date": 日期, "amount": 金额}, ...]    按天汇总，用于看走势,
            "latest_data": 最新数据点的结束时刻（ISO 字符串），
            "lag_hours":  该时刻距现在的小时数,
            "fetched_at": 本次查询时刻,
        }
    """
    empty: Dict[str, Any] = {
        "available": False,
        "reason": "",
        "currency": "USD",
        "total": 0.0,
        "services": [],
        "day_rows": [],
        "latest_data": None,
        "lag_hours": None,
        "fetched_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }

    if client is None:
        from app.oci_client import oci_client
        client = oci_client

    # ---- 缓存命中则直接返回，避免触发 429 ----
    try:
        ckey = str(client.tenancy_ocid)
    except Exception:
        ckey = "default"
    cached = _cache_get(ckey)
    if cached is not None:
        return cached

    try:
        from oci.usage_api.models import RequestSummarizedUsagesDetails
    except ImportError as e:
        empty["reason"] = f"OCI SDK 缺少 usage_api 模块：{e}"
        return empty

    now = datetime.now(timezone.utc)
    # DAILY 粒度必须按天对齐，end 取今天 00:00（今天的数据还没结算完）
    end_day = _align_day(now)
    start_day = end_day.replace(day=1)

    try:
        uc = _make_client(client)

        # ---- 1. 本月按服务拆分（COST 类型 = 实际计费金额）----
        details = RequestSummarizedUsagesDetails(
            tenant_id=client.tenancy_ocid,
            time_usage_started=start_day,
            time_usage_ended=end_day,
            granularity="DAILY",
            query_type="COST",
            group_by=["service"],
        )
        resp = uc.request_summarized_usages(details)
        items = getattr(resp.data, "items", resp.data) or []

        services: Dict[str, float] = {}
        total = 0.0
        currency = "USD"
        for it in items:
            svc = str(getattr(it, "service", None) or "未分类")
            amt = float(getattr(it, "computed_amount", 0) or 0)
            services[svc] = services.get(svc, 0.0) + amt
            total += amt
            c = getattr(it, "currency", None)
            if c:
                currency = str(c)

        # 金额为 0 的服务也保留（说明该项在免费额度内），但排序靠后
        svc_list = [
            {"service": k, "amount": round(v, 6)}
            for k, v in sorted(services.items(), key=lambda x: (-x[1], x[0]))
        ]

        # ---- 2. 查最新数据点（用 HOURLY，找到数据结算到哪一刻）----
        # ⚠️ 两个实测限制：
        #   1. HOURLY 粒度的查询窗口**不能超过 36 小时**，否则报
        #      "Hourly range is more than 36 hours"。因此这里用 30 小时留余量。
        #   2. 该查询是第二次 API 调用，容易触发 429。失败时不影响主流程
        #      （总额已经拿到），只是页面不显示「数据结算至」那一行。
        latest_iso = None
        lag_hours = None
        try:
            h_end = _align_hour(now)
            h_start = h_end - timedelta(hours=30)
            h_details = RequestSummarizedUsagesDetails(
                tenant_id=client.tenancy_ocid,
                time_usage_started=h_start,
                time_usage_ended=h_end,
                granularity="HOURLY",
                query_type="COST",
            )
            h_resp = uc.request_summarized_usages(h_details)
            h_items = getattr(h_resp.data, "items", h_resp.data) or []
            stamps = [
                getattr(it, "time_usage_ended", None) for it in h_items
            ]
            stamps = [s for s in stamps if s is not None]
            if stamps:
                latest = max(stamps)
                latest_iso = latest.isoformat()
                lag_hours = round(
                    (now - latest).total_seconds() / 3600, 1
                )
        except Exception as e:
            # 最新数据点查询失败不影响主流程（总额已经拿到了）
            logger.info(
                f"查询最新数据点失败（不影响总额）："
                f"{getattr(e, 'message', str(e))[:120]}"
            )

        # ---- 3. 按天汇总（用于展示走势）----
        day_agg: Dict[str, float] = {}
        for it in items:
            ts = getattr(it, "time_usage_started", None)
            if ts is None:
                continue
            key = ts.astimezone(timezone.utc).strftime("%Y-%m-%d")
            day_agg[key] = day_agg.get(key, 0.0) + float(
                getattr(it, "computed_amount", 0) or 0
            )
        day_rows = [
            {"date": k, "amount": round(v, 6)}
            for k, v in sorted(day_agg.items())
        ]

        result = {
            "available": True,
            "reason": "",
            "currency": currency,
            "total": round(total, 6),
            "services": svc_list,
            "day_rows": day_rows,
            "latest_data": latest_iso,
            "lag_hours": lag_hours,
            "fetched_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        }
        # 成功结果写入缓存，供 TTL 内的后续请求复用，避免触发 429
        _cache_put(ckey, result)
        return result

    except Exception as e:
        msg = getattr(e, "message", None) or str(e)
        # 429 单独标注，便于判断是否需要降低调用频率
        if "TooManyRequests" in str(msg) or "429" in str(msg):
            empty["reason"] = "Usage API 触发限流（429），下个周期会重试"
        else:
            empty["reason"] = f"Usage API 查询失败：{str(msg)[:200]}"
        logger.warning(f"用量查询失败：{empty['reason']}")
        return empty


def summarize_for_view(usage: Dict[str, Any]) -> Dict[str, Any]:
    """把 usage 数据转成模板友好的结构（预格式化，避免模板里做运算）。"""
    if not usage.get("available"):
        return {
            "available": False,
            "reason": usage.get("reason") or "用量数据不可用",
        }

    cur = usage.get("currency") or "USD"
    sym = "$" if cur == "USD" else f"{cur} "

    def money(v):
        return f"{sym}{float(v):.4f}"

    # 只展示有金额或有意义的服务；全为 0 时列出服务名说明"都在免费额度内"
    services = usage.get("services") or []
    nonzero = [s for s in services if s["amount"] > 0]

    return {
        "available": True,
        "reason": "",
        "currency": cur,
        "total_h": money(usage.get("total") or 0),
        "total": usage.get("total") or 0.0,
        "service_rows": [
            {"name": s["service"], "amount_h": money(s["amount"]),
             "amount": s["amount"]}
            for s in (nonzero or services)
        ],
        "all_free": not nonzero,
        "latest_data": usage.get("latest_data"),
        "lag_hours": usage.get("lag_hours"),
        # 本次查询时刻：让用户知道这个数字是何时去 OCI 取的
        "fetched_at": usage.get("fetched_at"),
        # 数据结算时刻（OCI 侧真实算到哪一刻），与 fetched_at 语义不同
        "latest_local": usage.get("latest_data"),
    }
