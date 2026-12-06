"""
数据库模块

使用 SQLite（通过 aiosqlite 异步访问），数据库文件路径由 settings.DB_PATH 指定。

表结构：
  oci_accounts    OCI 账号凭据
  instances       实例快照（含最新指标 JSON）
  alerts          告警历史
  budgets         预算快照
  status_history  实例状态变更历史
  spend_tracker   花费追踪（用于判断费用是否变动）

所有写操作都使用 UPSERT（INSERT ... ON CONFLICT），保证重复采集不会报错。
"""

import json
import logging
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional

import aiosqlite

from .config import settings

logger = logging.getLogger("oci-monitor")


# ======================================================================
# 初始化
# ======================================================================
async def init_db():
    """建表并执行必要的字段迁移（幂等，可反复调用）。"""
    async with aiosqlite.connect(settings.DB_PATH) as db:
        # ---- OCI 账号 ----
        await db.execute("""
            CREATE TABLE IF NOT EXISTS oci_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                tenancy_ocid TEXT NOT NULL,
                user_ocid TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                region TEXT NOT NULL,
                key_file TEXT NOT NULL,
                is_active INTEGER DEFAULT 1,
                created_at TEXT,
                last_check TEXT,
                payment_model TEXT
            )
        """)

        # ---- 实例快照 ----
        await db.execute("""
            CREATE TABLE IF NOT EXISTS instances (
                id TEXT PRIMARY KEY,
                name TEXT,
                status TEXT,
                compartment TEXT,
                shape TEXT,
                region TEXT,
                metrics_json TEXT,
                last_check TEXT,
                time_created TEXT
            )
        """)

        # ---- 告警历史 ----
        await db.execute("""
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                alert_type TEXT,
                title TEXT,
                content TEXT,
                severity TEXT,
                data_json TEXT,
                created_at TEXT
            )
        """)

        # ---- 预算快照 ----
        await db.execute("""
            CREATE TABLE IF NOT EXISTS budgets (
                id TEXT PRIMARY KEY,
                display_name TEXT,
                amount REAL,
                actual_spend REAL,
                forecast_spend REAL,
                time_spend_computed TEXT,
                last_check TEXT
            )
        """)

        # ---- 状态变更历史 ----
        await db.execute("""
            CREATE TABLE IF NOT EXISTS status_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                instance_id TEXT,
                instance_name TEXT,
                old_status TEXT,
                new_status TEXT,
                created_at TEXT
            )
        """)

        # ---- 花费追踪 ----
        await db.execute("""
            CREATE TABLE IF NOT EXISTS spend_tracker (
                budget_id TEXT PRIMARY KEY,
                last_known_spend REAL,
                last_known_forecast REAL,
                first_detected TEXT,
                last_checked TEXT
            )
        """)

        # ---- 字段迁移：为旧版本数据库补充多账号相关字段 ----
        # 若字段已存在会抛异常，此处静默忽略即可
        migrations = [
            "ALTER TABLE instances ADD COLUMN account_id INTEGER",
            "ALTER TABLE instances ADD COLUMN account_name TEXT",
            "ALTER TABLE budgets ADD COLUMN account_id INTEGER",
            "ALTER TABLE budgets ADD COLUMN account_name TEXT",
            "ALTER TABLE status_history ADD COLUMN account_name TEXT",
            # OCI 侧「实际花费」的重算时刻。
            # actual_spend 不是实时值，OCI 会周期性重算，必须把重算时间
            # 一并存下来并在界面展示，否则用户会误以为金额是实时的。
            "ALTER TABLE budgets ADD COLUMN time_spend_computed TEXT",
            # 租户计费模式（PAYG / FREE_TIER）。
            # PAYG 账户超出免费额度会直接扣费，与 Always Free 的风险完全不同，
            # 面板需要据此切换标签与告警策略。
            "ALTER TABLE oci_accounts ADD COLUMN payment_model TEXT",
            # 上次记录的预测花费，用于「预测变动」检测。
            "ALTER TABLE spend_tracker ADD COLUMN last_known_forecast REAL",
        ]
        for sql in migrations:
            try:
                await db.execute(sql)
            except Exception:
                pass  # 字段已存在，跳过

        await db.commit()

    logger.info("数据库初始化完成")


# ======================================================================
# 账号管理
# ======================================================================
async def save_account(name, tenancy_ocid, user_ocid, fingerprint,
                       region, key_file) -> int:
    """新增一个 OCI 账号，返回自增主键。"""
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(settings.DB_PATH) as db:
        cursor = await db.execute(
            "INSERT INTO oci_accounts "
            "(name, tenancy_ocid, user_ocid, fingerprint, region, key_file, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (name, tenancy_ocid, user_ocid, fingerprint, region, key_file, now),
        )
        await db.commit()
        return cursor.lastrowid


async def get_accounts() -> List[Dict]:
    """获取全部账号列表。"""
    async with aiosqlite.connect(settings.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM oci_accounts ORDER BY id")
        return [dict(r) for r in await cursor.fetchall()]


async def get_account(account_id: int) -> Optional[Dict]:
    """按 ID 获取单个账号。"""
    async with aiosqlite.connect(settings.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM oci_accounts WHERE id=?", (account_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None


async def delete_account(account_id: int):
    """删除指定账号。"""
    async with aiosqlite.connect(settings.DB_PATH) as db:
        await db.execute("DELETE FROM oci_accounts WHERE id=?", (account_id,))
        await db.commit()


async def update_account_check(account_id: int):
    """更新账号的最后检查时间。"""
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(settings.DB_PATH) as db:
        await db.execute(
            "UPDATE oci_accounts SET last_check=? WHERE id=?", (now, account_id))
        await db.commit()


async def update_account_payment_model(account_id: int, model: str):
    """保存账号的计费模式（PAYG / FREE_TIER 等）。

    该值变化频率极低（只有升级账户时才会变），因此不做缓存或去重，
    每次检查拿到新值就覆盖；拿到 None 时调用方不会调用本函数，
    避免因一次查询失败把已知的正确值清空。
    """
    if not model:
        return
    async with aiosqlite.connect(settings.DB_PATH) as db:
        await db.execute(
            "UPDATE oci_accounts SET payment_model=? WHERE id=?",
            (str(model).upper(), account_id),
        )
        await db.commit()


# ======================================================================
# 数据写入
# ======================================================================
async def save_instances(instances, metrics_map,
                         account_id=None, account_name=None):
    """保存或更新实例快照。

    参数:
        instances    实例列表
        metrics_map  {实例ID: 指标字典}，会被序列化为 JSON 存入 metrics_json
        account_id   所属账号 ID
        account_name 所属账号名称
    """
    now = datetime.now(timezone.utc).isoformat()

    async with aiosqlite.connect(settings.DB_PATH) as db:
        for inst in instances:
            metrics = metrics_map.get(inst["id"], {})
            await db.execute(
                """INSERT INTO instances
                   (id, account_id, account_name, name, status, compartment,
                    shape, region, metrics_json, last_check, time_created)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                       account_id   = excluded.account_id,
                       account_name = excluded.account_name,
                       name         = excluded.name,
                       status       = excluded.status,
                       compartment  = excluded.compartment,
                       shape        = excluded.shape,
                       region       = excluded.region,
                       metrics_json = excluded.metrics_json,
                       last_check   = excluded.last_check""",
                (
                    inst["id"], account_id, account_name,
                    inst["name"], inst["status"], inst["compartment"],
                    inst["shape"], inst["region"],
                    json.dumps(metrics), now, inst.get("time_created"),
                ),
            )
        await db.commit()


async def save_alert(alert_type, title, content, severity, data=None):
    """写入一条告警记录。"""
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(settings.DB_PATH) as db:
        await db.execute(
            "INSERT INTO alerts (alert_type, title, content, severity, data_json, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (alert_type, title, content, severity, json.dumps(data or {}), now),
        )
        await db.commit()


async def save_status_change(instance_id, instance_name,
                             old_status, new_status, account_name=None):
    """写入一条实例状态变更记录。"""
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(settings.DB_PATH) as db:
        await db.execute(
            "INSERT INTO status_history "
            "(account_name, instance_id, instance_name, old_status, new_status, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (account_name, instance_id, instance_name, old_status, new_status, now),
        )
        await db.commit()


async def save_budgets(budgets, account_id=None, account_name=None):
    """保存或更新预算快照。"""
    now = datetime.now(timezone.utc).isoformat()

    async with aiosqlite.connect(settings.DB_PATH) as db:
        for b in budgets:
            await db.execute(
                """INSERT INTO budgets
                   (id, account_id, account_name, display_name, amount,
                    actual_spend, forecast_spend, time_spend_computed, last_check)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                       account_id          = excluded.account_id,
                       account_name        = excluded.account_name,
                       display_name        = excluded.display_name,
                       amount              = excluded.amount,
                       actual_spend        = excluded.actual_spend,
                       forecast_spend      = excluded.forecast_spend,
                       time_spend_computed = excluded.time_spend_computed,
                       last_check          = excluded.last_check""",
                (
                    b["id"], account_id, account_name, b["display_name"],
                    b["amount"], b.get("actual_spend"), b.get("forecast_spend"),
                    b.get("time_spend_computed"), now,
                ),
            )
        await db.commit()


# ======================================================================
# 数据查询
# ======================================================================
async def get_instances():
    """获取全部实例（按账号、名称排序）。"""
    async with aiosqlite.connect(settings.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM instances ORDER BY account_name, name")
        return [dict(r) for r in await cursor.fetchall()]


async def get_recent_alerts(limit=50):
    """获取最近的告警记录。"""
    async with aiosqlite.connect(settings.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM alerts ORDER BY created_at DESC LIMIT ?", (limit,))
        return [dict(r) for r in await cursor.fetchall()]


async def has_recent_alert(alert_type, title, within_seconds):
    """判断同类告警是否在指定时间窗口内已经发过。

    用途：费用类告警（花费超限、预算超支）一旦成立就不会自动消失，
    账单检查每几分钟跑一次，若不去重就会把 Webhook 刷屏。
    这里用 (alert_type, title) 作为同类标识，配合时间窗口做冷却。

    参数:
        alert_type      告警类型，如 charge / budget
        title           告警标题（含账号前缀，用于区分多账号）
        within_seconds  冷却窗口（秒）

    返回:
        True 表示窗口内已有同类告警，调用方应跳过本次推送。
    """
    from datetime import timedelta

    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=within_seconds)).isoformat()

    async with aiosqlite.connect(settings.DB_PATH) as db:
        cursor = await db.execute(
            "SELECT 1 FROM alerts "
            "WHERE alert_type=? AND title=? AND created_at>=? LIMIT 1",
            (alert_type, title, cutoff),
        )
        return await cursor.fetchone() is not None


async def get_status_history(limit=100):
    async with aiosqlite.connect(settings.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM status_history ORDER BY created_at DESC LIMIT ?", (limit,))
        return [dict(r) for r in await cursor.fetchall()]


async def get_budgets():
    """获取全部预算快照。"""
    async with aiosqlite.connect(settings.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM budgets")
        return [dict(r) for r in await cursor.fetchall()]


async def get_last_known_spend(budget_id):
    """读取某预算上次记录的花费金额。"""
    async with aiosqlite.connect(settings.DB_PATH) as db:
        cursor = await db.execute(
            "SELECT last_known_spend FROM spend_tracker WHERE budget_id=?",
            (budget_id,))
        row = await cursor.fetchone()
        return row[0] if row else None


async def save_known_spend(budget_id, spend):
    """记录某预算的最新花费金额，供下次比对。"""
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(settings.DB_PATH) as db:
        await db.execute(
            """INSERT INTO spend_tracker
               (budget_id, last_known_spend, first_detected, last_checked)
               VALUES (?,?,?,?)
               ON CONFLICT(budget_id) DO UPDATE SET
                   last_known_spend = excluded.last_known_spend,
                   last_checked     = excluded.last_checked""",
            (budget_id, spend, now, now),
        )
        await db.commit()


async def get_last_known_forecast(budget_id):
    """读取上次记录的预测花费。

    返回 None 表示从未记录过（首次运行），调用方应据此跳过变动告警，
    避免一上线就误报。
    """
    async with aiosqlite.connect(settings.DB_PATH) as db:
        cursor = await db.execute(
            "SELECT last_known_forecast FROM spend_tracker WHERE budget_id=?",
            (budget_id,))
        row = await cursor.fetchone()
        return row[0] if row else None


async def save_known_forecast(budget_id, forecast):
    """记录某预算的最新预测花费，供下次比对。

    与 save_known_spend 分开写而不是合并成一条 UPDATE：
    实际花费的写入时机在变动检测之前（check_any_charge 内部即写），
    而预测值需要在全部检测完成后再写，否则会拿自己跟自己比。
    """
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(settings.DB_PATH) as db:
        await db.execute(
            """INSERT INTO spend_tracker
               (budget_id, last_known_forecast, first_detected, last_checked)
               VALUES (?,?,?,?)
               ON CONFLICT(budget_id) DO UPDATE SET
                   last_known_forecast = excluded.last_known_forecast,
                   last_checked        = excluded.last_checked""",
            (budget_id, forecast, now, now),
        )
        await db.commit()
