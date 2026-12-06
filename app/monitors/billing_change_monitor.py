"""
账单变动检测模块

================================ 设计意图 ================================
前面的告警都是"阈值型"：花费超过某个金额、流量超过某个额度才通知。
但用户往往还想知道**任何变动**——比如今天突然多出 $0.01，
即使远低于阈值，也应该立刻知道，因为那代表某种"不该发生的计费"开始了。

本模块检测两类变动：
  1. 实际花费变化    上一次记录 vs 本次记录，金额不同即视为变动
  2. 预测花费变化    同上，针对 OCI 的 forecasted_spend

================================ 为什么不用静默 ================================
变动是**离散事件**：$0.00 → $0.01 只会发生一次，不会像"CPU 持续超 85%"
那样反复成立。因此默认不静默（SILENCE_BILLING_CHANGE_HOURS = 0），
每次都通知。

但保留可配置：若用户觉得变动太频繁（例如费用在几美分之间反复抖动），
可在设置里把静默时长调大。

================================ 与其它告警的关系 ================================
本模块与以下两者独立、可同时生效，互不影响：
  · check_any_charge    任何非零花费（无变动比对，只看是否 > 0）
  · check_spend_limit   超过自定义金额（阈值型）

变动检测更细粒度：即使一直有费用，只要**金额变了**就会通知，
而 check_any_charge 在费用持续存在时不会重复提醒。
"""

import logging
from typing import Any, Dict, List, Optional

from app import database as db

logger = logging.getLogger("oci-monitor")


def _fmt_money(v: Optional[float]) -> str:
    """金额格式化，None 视为 0。"""
    try:
        return f"${float(v or 0):.4f}"
    except (TypeError, ValueError):
        return "$0.0000"


async def check_billing_changes(
    budgets: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """比对本次与上一次的账单快照，检测金额变动。

    参数:
        budgets  本次从 OCI 取到的预算列表（含 actual_spend / forecast_spend）

    返回:
        变动告警列表；无变动时为空列表。

    说明:
        对比基准来自 spend_tracker 表（记录上次已知花费），
        该表原本就用于 check_any_charge 的去重判断，这里复用同一份数据。
        首次运行（无历史记录）不产生变动告警，避免一上线就误报。
    """
    warnings: List[Dict[str, Any]] = []

    for b in budgets or []:
        bid = b.get("id")
        name = b.get("display_name") or "未命名预算"
        actual = b.get("actual_spend")
        forecast = b.get("forecast_spend")

        if bid is None:
            continue

        try:
            last = await db.get_last_known_spend(bid)
        except Exception as e:
            logger.debug(f"读取历史花费失败（{name}）：{e}")
            last = None

        # 首次运行：只记录基准，不告警
        if last is None:
            logger.info(f"账单变动检测：{name} 首次记录基准值 {_fmt_money(actual)}")
            continue

        cur = float(actual or 0)
        prev = float(last or 0)

        # ---- 实际花费变动 ----
        # 用极小阈值判断，避免浮点误差导致的假变动（如 0.0000001 的差）。
        if abs(cur - prev) >= 0.0001:
            direction = "上升" if cur > prev else "下降"
            diff = cur - prev
            warnings.append({
                "type": "billing_change",
                "kind": "actual",
                "budget_id": bid,
                "budget_name": name,
                "previous": round(prev, 6),
                "current": round(cur, 6),
                "diff": round(diff, 6),
                "forecast": round(float(forecast or 0), 6),
                "severity": "warning" if cur > prev else "info",
                "message": (
                    f"💵 实际花费{direction}：{name} "
                    f"{_fmt_money(prev)} → {_fmt_money(cur)}"
                    f"（{'+' if diff > 0 else ''}{diff:.4f}）"
                ),
            })

    return warnings


async def check_forecast_changes(
    budgets: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """检测预测花费的变动。

    单独拆出来是因为语义不同：
      · 实际花费变动 = 已经发生的钱
      · 预测花费变动 = OCI 估算的月底趋势，可能只是趋势调整
    两者分开通知，用户能一眼分清"已经花了"和"可能要花"。

    预测值经常为 0（Always Free 或数据不足），
    因此只在「从有到有」且数值真的不同时才告警，避免 0→0 的噪音。
    """
    warnings: List[Dict[str, Any]] = []

    for b in budgets or []:
        bid = b.get("id")
        name = b.get("display_name") or "未命名预算"
        forecast = b.get("forecast_spend")

        if bid is None or forecast is None:
            continue

        try:
            last_fc = await db.get_last_known_forecast(bid)
        except Exception:
            last_fc = None

        # 首次记录基准
        if last_fc is None:
            continue

        cur = float(forecast or 0)
        prev = float(last_fc or 0)

        # 预测值长期为 0，只有真正出现非零变化才值得通知
        if abs(cur - prev) < 0.0001:
            continue
        if cur == 0 and prev == 0:
            continue

        direction = "上调" if cur > prev else "下调"
        warnings.append({
            "type": "billing_forecast_change",
            "kind": "forecast",
            "budget_id": bid,
            "budget_name": name,
            "previous": round(prev, 6),
            "current": round(cur, 6),
            "diff": round(cur - prev, 6),
            "severity": "warning",
            "message": (
                f"📈 预测花费{direction}：{name} "
                f"{_fmt_money(prev)} → {_fmt_money(cur)}"
            ),
        })

    return warnings


async def save_billing_snapshot(budgets: List[Dict[str, Any]]):
    """把本次金额写入 spend_tracker，作为下次比对的基准。

    必须在检测之后调用，否则会拿自己跟自己比、永远检测不到变动。
    """
    for b in budgets or []:
        bid = b.get("id")
        if bid is None:
            continue
        try:
            await db.save_known_forecast(bid, b.get("forecast_spend"))
        except Exception as e:
            logger.debug(f"保存预测花费快照失败：{e}")
