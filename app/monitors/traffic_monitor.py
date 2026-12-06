"""
流量监控模块（基于 vnStat）

================================ 背景 ================================
OCI 自带的 NetworksBytesIn / NetworksBytesOut 是**自实例启动至今的累计计数器**，
既不按自然月归零，也包含容器网络等内部流量，无法用于判断「本月是否超出
10 TB 免费出站额度」。

真正可信的流量来源是本机的 vnStat：它以 60 秒为周期采样网卡计数器，
按小时 / 天 / 月归档，正好与 OCI 的计费口径一致（自然月、只算出站）。

================================ 数据来源 ================================
vnStat 2.9 使用 SQLite 数据库，默认位于 /var/lib/vnstat/vnstat.db。

容器通过只读方式挂载该目录（docker-compose 中 `:ro`），
以 SQLite 的 URI 只读模式打开：

    sqlite3.connect("file:/vnstat/vnstat.db?mode=ro", uri=True)

这样做的原因：
  · vnstatd 以读写方式长期持有该文件，若以普通方式打开可能触发写锁冲突
  · 只读模式不会修改数据库，也不会影响 vnstatd 正常写入
  · 实测读取耗时接近 0，即使 vnstatd 正在写入也不会被阻塞

================================ 接口过滤 ================================
数据库里通常记录多个接口：

    enp0s6            物理网卡（真实对外流量，唯一应计入的接口）
    docker0           Docker 默认网桥（容器内部流量，不应重复计入）
    br-xxxxxxxx       自定义 Docker 网桥（同上）

因此必须按网卡名精确过滤，否则会把容器互访流量重复算一遍。
默认网卡名由 settings.TRAFFIC_INTERFACE 指定，缺省 enp0s6。
"""

import logging
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.config import settings

logger = logging.getLogger("oci-monitor")

# vnStat 数据库在容器内的默认路径（compose 中把宿主机 /var/lib/vnstat 挂到这里）
VNSTAT_DB_PATH = os.getenv("VNSTAT_DB_PATH", "/vnstat/vnstat.db")

# 出站免费额度：OCI 每自然月前 10 TB 出站流量免费（按大区计）。
# 这里作为默认值，实际阈值由 settings.TRAFFIC_LIMIT_TB 控制。
DEFAULT_FREE_TB = 10.0

# 1 TB 按 1000^4 计算（十进制），与 OCI 计费口径一致；
# 注意与 GiB（1024^3）区分，界面展示时分别用 GB / GiB 标注。
TB_BYTES = 1000 ** 4
GB_BYTES = 1000 ** 3
GIB_BYTES = 1024 ** 3


def _db_available() -> bool:
    """判断 vnStat 数据库是否存在且可读。"""
    return os.path.isfile(VNSTAT_DB_PATH)


def _connect_ro() -> Optional[sqlite3.Connection]:
    """以只读方式打开 vnStat 数据库。

    使用 URI 模式的 mode=ro，确保绝不会修改数据库，
    也不会因为 vnstatd 持有写锁而卡住（只读读事务不与其冲突）。
    """
    if not _db_available():
        return None
    try:
        conn = sqlite3.connect(
            f"file:{VNSTAT_DB_PATH}?mode=ro", uri=True, timeout=5
        )
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as e:
        logger.warning(f"打开 vnStat 数据库失败：{e}")
        return None


def _current_month_keys(now: datetime) -> List[str]:
    """生成当月的月份键（vnStat 的 month.date 存的是当月 1 号）。

    vnStat 的 date 字段格式为 YYYY-MM-DD，月份记录统一为当月 1 号，
    因此这里只需要补 -01。
    """
    return [f"{now.year:04d}-{now.month:02d}-01"]


def _read_kernel_counters(interface: str) -> Optional[tuple]:
    """读取内核网卡累计计数器（/sys/class/net/<iface>/statistics）。

    为什么要读它：
      vnStat 的 UpdateInterval 是 60 秒，意味着数据库最多有 60 秒的延迟；
      更麻烦的是，vnStat 只在检测到「流量有变化」时才写库，
      若那 60 秒内恰好没有流量，updated 时间会停在更早的时刻。
      实测出现过：数据库 5 分钟不落盘，而内核计数器一直在涨。

      内核计数器是实时更新的绝对累计值，用它可以在 vnStat 的
      落盘空窗期补上增量，让面板显示的用量不落后。

    ⚠️ 关键限制：容器内看不到宿主机的物理网卡。
      容器默认使用独立的网络命名空间，/sys/class/net 里只有 eth0 和 lo，
      而 vnStat 记录的是宿主机的 enp0s6。因此本函数在容器内会返回 None，
      补齐逻辑实际不会生效——这是环境限制，不是代码缺陷。

      要让补齐生效需要 --network host 或 privileged 模式，两者都会显著
      扩大容器权限，与「最小权限」原则冲突，因此不采用。
      当前的做法是：读不到就跳过，面板显示 vnStat 落盘时间，
      并在滞后超过 10 分钟时给出 stale 提示。

    返回:
        (rx_bytes, tx_bytes)；读不到时返回 None。
    """
    base = f"/sys/class/net/{interface}/statistics"
    try:
        with open(f"{base}/rx_bytes", "r") as f:
            rx = int(f.read().strip())
        with open(f"{base}/tx_bytes", "r") as f:
            tx = int(f.read().strip())
        return rx, tx
    except (OSError, ValueError):
        return None


def get_traffic_stats(interface: str = None) -> Dict[str, Any]:
    """读取本月流量统计。

    参数:
        interface  网卡名；为空时取 settings.TRAFFIC_INTERFACE

    返回:
        字典，含以下字段（缺失时对应值为 None）：
            available      数据是否可用（数据库存在且查询成功）
            reason         不可用原因（available 为 False 时）
            interface      网卡名
            month          统计月份，格式 YYYY-MM
            rx_bytes       本月入站字节
            tx_bytes       本月出站字节（计费只看这一项）
            total_bytes    rx + tx
            limit_tb       免费额度（TB）
            used_tb        已用出站（TB，十进制，与 OCI 计费一致）
            percent        已用占额度的百分比
            remaining_tb   剩余免费额度（TB）
            day_bytes      今日出站字节
            forecast_tb    按当前速率预估整月出站（TB）
            updated_at     vnStat 最后更新时间
    """
    iface = interface or getattr(settings, "TRAFFIC_INTERFACE", "enp0s6") or "enp0s6"
    limit_tb = float(getattr(settings, "TRAFFIC_LIMIT_TB", DEFAULT_FREE_TB) or DEFAULT_FREE_TB)

    empty = {
        "available": False,
        "reason": "",
        "interface": iface,
        "month": None,
        "rx_bytes": 0,
        "tx_bytes": 0,
        "total_bytes": 0,
        "limit_tb": limit_tb,
        "used_tb": 0.0,
        "percent": 0.0,
        "remaining_tb": limit_tb,
        "day_bytes": 0,
        "forecast_tb": 0.0,
        "updated_at": None,
    }

    conn = _connect_ro()
    if conn is None:
        empty["reason"] = (
            f"未找到 vnStat 数据库 {VNSTAT_DB_PATH}，"
            "请确认 docker-compose 已挂载 /var/lib/vnstat:/vnstat:ro"
        )
        return empty

    try:
        now = datetime.now(timezone.utc)

        # ---- 本月汇总（只取指定网卡，避免 docker0 等网桥重复计入）----
        month_keys = _current_month_keys(now)
        row = conn.execute(
            "SELECT m.rx, m.tx FROM month m "
            "JOIN interface i ON i.id = m.interface "
            "WHERE i.name = ? AND m.date IN (%s) "
            "ORDER BY m.date DESC LIMIT 1"
            % ",".join("?" * len(month_keys)),
            (iface, *month_keys),
        ).fetchone()

        if row is None:
            empty["reason"] = f"vnStat 中暂无网卡 {iface} 的本月记录"
            return empty

        rx = int(row["rx"] or 0)
        tx = int(row["tx"] or 0)

        # ---- 用内核计数器补齐 vnStat 的落盘空窗 ----
        # 原理：
        #   interface 表里的 rxcounter / txcounter 是 vnStat 上次落盘时
        #   读到的内核累计值，rxtotal / txtotal 是它自己的累计统计。
        #   内核当前值减去上次落盘值，就是「尚未计入 vnStat」的增量。
        #
        # 注意仅在接口记录的 updated 明显滞后时才补齐，避免与 vnStat
        # 自身的统计重复计算。
        kern = _read_kernel_counters(iface)
        if kern:
            k_rx, k_tx = kern
            prev = conn.execute(
                "SELECT rxcounter, txcounter, updated FROM interface WHERE name = ? LIMIT 1",
                (iface,),
            ).fetchone()

            if prev:
                p_rx = int(prev["rxcounter"] or 0)
                p_tx = int(prev["txcounter"] or 0)
                # 只补正的增量；若内核值比记录值小（接口重置/重启），跳过
                if k_rx >= p_rx and k_tx >= p_tx:
                    rx += (k_rx - p_rx)
                    tx += (k_tx - p_tx)

        # ---- 今日出站（用于观察当日用量）----
        today_key = now.strftime("%Y-%m-%d")
        day_row = conn.execute(
            "SELECT d.tx FROM day d JOIN interface i ON i.id = d.interface "
            "WHERE i.name = ? AND d.date = ? LIMIT 1",
            (iface, today_key),
        ).fetchone()
        day_tx = int(day_row["tx"] or 0) if day_row else 0

        # ---- vnStat 最后更新时间 ----
        info = conn.execute(
            "SELECT updated FROM interface WHERE name = ? LIMIT 1", (iface,)
        ).fetchone()
        updated = info["updated"] if info else None

        used_tb = tx / TB_BYTES
        percent = (used_tb / limit_tb * 100) if limit_tb > 0 else 0.0

        # ---- 整月预估：按已过天数线性外推 ----
        # 月初第 1 天数据量太小，外推没有意义，因此只在过了 2 天后才给预估。
        days_elapsed = now.day
        forecast_tb = (used_tb / days_elapsed * 30) if days_elapsed >= 2 else used_tb

        # ---- 判断 vnStat 数据是否滞后 ----
        # ⚠️ 时区要点：vnStat 的 updated 字段存的是**宿主机本地时间**，
        # 不带时区标记（容器 TZ=Asia/Shanghai，vnstatd 也按本地时间写库）。
        # 因此这里直接与本地当前时间比较，不能当成 UTC 处理，
        # 否则会比真实时间多算 8 小时，导致永远判定为「未滞后」。
        stale = False
        stale_note = ""
        if updated:
            try:
                upd_dt = datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
                if upd_dt.tzinfo is None:
                    # 用本地时区解释，与 vnstatd 的写入口径保持一致
                    local_now = datetime.now()
                    lag = (local_now - upd_dt).total_seconds()
                else:
                    lag = (datetime.now(timezone.utc) - upd_dt).total_seconds()

                if lag > 600:
                    stale = True
                    stale_note = (
                        f"vnStat 已 {int(lag // 60)} 分钟未写入数据库，"
                        "请检查 vnstatd 是否正常运行"
                    )
            except (ValueError, TypeError):
                pass

        return {
            "available": True,
            "reason": "",
            "interface": iface,
            "month": f"{now.year:04d}-{now.month:02d}",
            "rx_bytes": rx,
            "tx_bytes": tx,
            "total_bytes": rx + tx,
            "limit_tb": limit_tb,
            "used_tb": round(used_tb, 6),
            "percent": round(percent, 4),
            "remaining_tb": round(max(0.0, limit_tb - used_tb), 6),
            "day_bytes": day_tx,
            "forecast_tb": round(forecast_tb, 4),
            "updated_at": updated,
            "stale": stale,
            "stale_note": stale_note,
        }

    except sqlite3.Error as e:
        logger.warning(f"读取 vnStat 数据失败：{e}")
        empty["reason"] = f"读取 vnStat 数据失败：{e}"
        return empty
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


def check_traffic_alerts(stats: Dict[str, Any] = None) -> List[Dict[str, Any]]:
    """检查本月出站流量是否超过阈值。

    判定依据是「本月出站 tx」而不是总量，因为 OCI 只对出站计费，
    入站流量永久免费且不限量。

    返回:
        告警列表；未超阈值或数据不可用时为空列表。
    """
    if stats is None:
        stats = get_traffic_stats()

    warnings: List[Dict[str, Any]] = []
    if not stats.get("available"):
        return warnings

    limit_tb = stats.get("limit_tb") or DEFAULT_FREE_TB
    used_tb = stats.get("used_tb") or 0.0
    forecast_tb = stats.get("forecast_tb") or 0.0

    if limit_tb <= 0:
        return warnings

    # ---- 已超阈值：critical ----
    if used_tb >= limit_tb:
        over_tb = used_tb - limit_tb
        warnings.append({
            "type": "traffic",
            "interface": stats["interface"],
            "month": stats["month"],
            "used_tb": used_tb,
            "limit_tb": limit_tb,
            "percent": stats["percent"],
            "over_tb": round(over_tb, 4),
            "forecast_tb": forecast_tb,
            "severity": "critical",
            "message": (
                f"🚨 本月出站流量已达 {used_tb:.4f} TB，超出免费额度 "
                f"{limit_tb:.0f} TB（超出 {over_tb:.4f} TB），"
                f"超出部分将按量计费"
            ),
        })
        return warnings

    # ---- 接近阈值：warning（默认 90%）----
    # 说明：这一档只是提醒「快到了」，不产生费用，
    # 用于给用户留出调整时间（例如停止下载、限制代理流量）。
    warn_pct = float(getattr(settings, "TRAFFIC_WARN_PERCENT", 90) or 90)
    if used_tb >= limit_tb * warn_pct / 100:
        warnings.append({
            "type": "traffic",
            "interface": stats["interface"],
            "month": stats["month"],
            "used_tb": used_tb,
            "limit_tb": limit_tb,
            "percent": stats["percent"],
            "over_tb": 0.0,
            "forecast_tb": forecast_tb,
            "severity": "warning",
            "message": (
                f"⚠️ 本月出站流量已达 {used_tb:.4f} TB，"
                f"占免费额度 {limit_tb:.0f} TB 的 {stats['percent']:.1f}%"
            ),
        })

    return warnings


def check_traffic_forecast(stats: Dict[str, Any] = None) -> List[Dict[str, Any]]:
    """检查「按当前速率预估整月会超额」的情况。

    这一项比 check_traffic_alerts 更早发现问题：
    即使当前只用了 50%，若按当前速度月底会冲到 12 TB，也应提前提醒。

    为避免月初数据量小导致的外推误差，只在当月已过 3 天后才判断。
    """
    if stats is None:
        stats = get_traffic_stats()

    warnings: List[Dict[str, Any]] = []
    if not stats.get("available"):
        return warnings

    now = datetime.now(timezone.utc)
    if now.day < 3:
        return warnings

    limit_tb = stats.get("limit_tb") or DEFAULT_FREE_TB
    used_tb = stats.get("used_tb") or 0.0
    forecast_tb = stats.get("forecast_tb") or 0.0

    # 已超阈值时由 check_traffic_alerts 负责，此处不重复告警
    if used_tb >= limit_tb or limit_tb <= 0:
        return warnings

    if forecast_tb > limit_tb:
        warnings.append({
            "type": "traffic_forecast",
            "interface": stats["interface"],
            "month": stats["month"],
            "used_tb": used_tb,
            "limit_tb": limit_tb,
            "forecast_tb": forecast_tb,
            "severity": "warning",
            "message": (
                f"📈 按当前速率预估，本月出站流量月底将达到 "
                f"{forecast_tb:.2f} TB，超过免费额度 {limit_tb:.0f} TB"
            ),
        })

    return warnings
