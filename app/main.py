"""
Web 服务入口

基于 FastAPI 提供：
  · Web 面板（纯 HTML 模板渲染）
  · REST API（供面板前端调用）
  · 登录认证（签名 Cookie 会话）

启动流程（lifespan）：
  1. 初始化数据库
  2. 判断 OCI 是否已配置（.env 或数据库账号）
  3. 已配置则启动调度器并立即执行一次实例检查
  4. 未配置则仅启动 Web 服务，等待用户在面板中添加账号
"""

import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app import database as db
from app.auth import (
    COOKIE_NAME,
    authenticate_user,
    create_session_token,
    is_auth_required,
    verify_session_token,
)
from app.config import save_overrides, settings
from app.config import SETTINGS_OVERRIDE_FILE as _SETTINGS_FILE
from app.monitors.account_monitor import describe_payment_model
from app.monitors.usage_monitor import get_usage_cost, summarize_for_view
from app.monitors.freetier_monitor import check_free_tier_compliance
from app.monitors.traffic_monitor import get_traffic_stats
from app.notifier import send_webhook
from app.scheduler import (
    run_billing_check,
    run_instance_check,
    run_traffic_check,
    setup_scheduler,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("oci-monitor")

scheduler = None


# ======================================================================
# 应用生命周期
# ======================================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用启动与关闭时的处理逻辑。"""
    global scheduler

    await db.init_db()

    # 启动时打印关键配置，便于确认面板设置是否已从文件正确加载
    if settings.WEBHOOK_URL:
        masked = settings.WEBHOOK_URL
        # 隐藏 URL 中的密钥部分，避免日志泄露
        if "key=" in masked:
            masked = masked.split("key=")[0] + "key=***"
        elif "access_token=" in masked:
            masked = masked.split("access_token=")[0] + "access_token=***"
        logger.info(f"Webhook 已配置：类型={settings.WEBHOOK_TYPE}，地址={masked}")
    else:
        logger.warning("Webhook 未配置，告警只会记录到面板，不会推送")

    if _SETTINGS_FILE.exists():
        logger.info(f"已加载面板设置文件：{_SETTINGS_FILE}")

    oci_ready = await _is_oci_ready()
    if oci_ready:
        scheduler = setup_scheduler(app)
        scheduler.start()
        logger.info("调度器已启动")

        # 启动时的首次检查：
        #   interval 触发器不会立即执行第一次，必须等满一个间隔
        #   （账单检查要等 3600 秒）。而容器每次重建都会重置计时器，
        #   导致账单检查在频繁重启的环境里永远轮不到执行，
        #   面板上长期显示「上次：尚未运行」。这里在启动时主动各跑一次。
        #
        # 注意顺序：先实例后账单，避免同时向 OCI 发请求造成限流。
        try:
            await run_instance_check()
        except Exception as e:
            logger.error(f"启动时的首次实例检查失败：{e}")

        try:
            await run_billing_check()
        except Exception as e:
            logger.error(f"启动时的首次账单检查失败：{e}")
    else:
        logger.warning("OCI 尚未配置，请通过 Web 面板添加账号")

    yield

    if scheduler:
        scheduler.shutdown()
        logger.info("调度器已停止")


app = FastAPI(title="OCI Monitor", version="1.0.0", lifespan=lifespan)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

# 无需登录即可访问的路径
PUBLIC_PATHS = {"/login", "/favicon.ico"}

# 静态资源前缀（当前未使用，预留）
STATIC_PREFIXES = ("/static", "/assets")


async def _is_oci_ready() -> bool:
    """判断 OCI 是否已配置：环境变量齐全，或数据库中已有账号。"""
    if settings.is_oci_configured():
        return True
    accounts = await db.get_accounts()
    return len(accounts) > 0


def _get_current_user(request: Request) -> Optional[str]:
    """从请求 Cookie 中解析并校验会话，返回用户名或 None。"""
    token = request.cookies.get(COOKIE_NAME)
    return verify_session_token(token)


async def _effective_region() -> str:
    """返回实际生效的区域。

    优先取数据库中已配置账号的 region；没有账号时回退到环境变量。
    避免面板显示环境变量默认值（如 ap-tokyo-1）而与实际不符。
    """
    try:
        accounts = await db.get_accounts()
        for acc in accounts:
            if acc.get("is_active") and acc.get("region"):
                return acc["region"]
    except Exception:
        pass
    return settings.OCI_REGION


def _fmt_bytes(value) -> str:
    """把字节数格式化为人类可读字符串，取不到值返回 "-"。"""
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


# ======================================================================
# 时区与时间格式化
# ======================================================================
def _mute_remain_minutes() -> int:
    """返回全局临时静默的剩余分钟数；0 表示未启用或已到期。

    配成独立函数是为了让 /api/config 与页面展示共用同一套计算，
    避免两处逻辑不一致（例如一处向上取整、一处向下取整）。
    """
    import time as _time

    try:
        until = float(getattr(settings, "MUTE_UNTIL_TS", 0) or 0)
    except (TypeError, ValueError):
        return 0

    remain = until - _time.time()
    return int(remain / 60) + 1 if remain > 0 else 0


def _traffic_view(stats: dict) -> dict:
    """把 traffic_monitor.get_traffic_stats() 的结果转成模板友好的结构。

    为什么要单独做一层转换：
      模板里不适合做单位换算和格式化，容易写错且难调试。
      这里统一算好可读字符串与进度条参数，模板只负责展示。

    单位说明（重要）：
      · TB / GB 用十进制（1000^4 / 1000^3），与 OCI 计费口径一致
      · 这样界面上的「已用 X TB」与 OCI 账单里的数字可以对得上
      · 不能用 GiB 那一套（1024^3），否则会比账单小 7%，容易误判余量
    """
    if not stats.get("available"):
        return {
            "available": False,
            "reason": stats.get("reason") or "流量数据不可用",
            "interface": stats.get("interface"),
        }

    def _fmt_dec(nbytes, unit_divisor, unit):
        """按十进制单位格式化，保留 2 位小数。"""
        try:
            return f"{float(nbytes) / unit_divisor:.2f} {unit}"
        except (TypeError, ValueError):
            return f"0.00 {unit}"

    tb = 1000 ** 4
    gb = 1000 ** 3

    percent = stats.get("percent") or 0.0
    # 进度条宽度封顶 100%，超限部分靠颜色和文字表达，避免溢出容器
    bar_pct = min(100.0, max(0.0, percent))

    return {
        "available": True,
        "reason": "",
        "interface": stats.get("interface"),
        "month": stats.get("month"),
        "rx_h": _fmt_dec(stats.get("rx_bytes"), gb, "GB"),
        "tx_h": _fmt_dec(stats.get("tx_bytes"), gb, "GB"),
        "tx_tb_h": _fmt_dec(stats.get("tx_bytes"), tb, "TB"),
        "total_h": _fmt_dec(stats.get("total_bytes"), gb, "GB"),
        "day_h": _fmt_dec(stats.get("day_bytes"), gb, "GB"),
        "used_tb": stats.get("used_tb") or 0.0,
        "limit_tb": stats.get("limit_tb") or 0.0,
        "remaining_tb": stats.get("remaining_tb") or 0.0,
        "forecast_tb": stats.get("forecast_tb") or 0.0,
        "percent": round(percent, 1),
        "bar_pct": round(bar_pct, 1),
        # 预警等级：超限 / 接近 / 正常，模板据此决定颜色
        "level": (
            "crit" if percent >= 100
            else ("warn" if percent >= 90 else "ok")
        ),
        # 预估是否会超额，用于在卡片上单独提示
        "forecast_over": (stats.get("forecast_tb") or 0) > (stats.get("limit_tb") or 0),
        # 数据更新时间：同时给出 vnStat 的落盘时间与页面渲染时刻。
        # vnStat 只在检测到流量变化时才写库，无流量时这个时间会停住，
        # 属于正常现象，因此额外用 stale 标记超过 10 分钟未落盘的情况。
        "updated_at": stats.get("updated_at"),
        # ⚠️ 这里不能用 _to_local()：vnStat 的 updated 字段存的是
        # 宿主机本地时间（vnstatd 按本地时间写库），再套一层 UTC→本地
        # 会凭空多出 8 小时，页面上就会显示成「27:15」这类未来时间。
        # 因此原样截断到秒即可。
        "updated_local": (
            str(stats.get("updated_at"))[:19]
            if stats.get("updated_at") else None
        ),
        "stale": stats.get("stale", False),
        "stale_note": stats.get("stale_note", ""),
    }


# 面板统一按此时区展示时间；数据库内仍存 UTC，避免夏令时与迁移问题
_DISPLAY_TZ_NAME = os.getenv("DISPLAY_TZ", "Asia/Shanghai")

try:
    from zoneinfo import ZoneInfo as _ZoneInfo
    _DISPLAY_TZ = _ZoneInfo(_DISPLAY_TZ_NAME)
except Exception:
    # 容器内缺 tzdata 时回退到固定 +8 偏移
    from datetime import timedelta as _timedelta
    from datetime import timezone as _timezone_
    _DISPLAY_TZ = _timezone_(_timedelta(hours=8))


def _to_local(value) -> Optional[str]:
    """把数据库中的 UTC 时间字符串转换为本地时间字符串。

    接受 ISO 8601 字符串（可带 Z 或 +00:00）或 datetime 对象。
    转换失败时原样返回，避免因格式异常导致页面空白。
    """
    if not value:
        return None

    # datetime 对象直接处理
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(text)
        except (ValueError, TypeError):
            return str(value)

    # 无时区信息的一律按 UTC 处理
    if dt.tzinfo is None:
        from datetime import timezone as _tz
        dt = dt.replace(tzinfo=_tz.utc)

    return dt.astimezone(_DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _disk_usage() -> Dict[str, object]:
    """读取根分区磁盘容量。

    OCI Monitoring 不提供「已用容量 / 总容量」这类数据，只有 IO 性能指标，
    因此这里直接读容器内的文件系统统计。由于 /app/data 与 /app/config
    均挂载自宿主机根分区 /dev/sda1，容器内读到的就是宿主机根分区容量。

    返回:
        {"total": 总字节, "used": 已用字节, "free": 可用字节,
         "percent": 使用率数值, "total_h": 可读字符串, ...}
    """
    path = os.getenv("DISK_CHECK_PATH", "/app/data")
    if not os.path.isdir(path):
        path = "/"

    try:
        st = os.statvfs(path)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = total - (st.f_bfree * st.f_frsize)

        percent = round(used / total * 100, 1) if total else 0.0

        return {
            "path": path,
            "total": total,
            "used": used,
            "free": free,
            "percent": percent,
            "total_h": _fmt_bytes(total),
            "used_h": _fmt_bytes(used),
            "free_h": _fmt_bytes(free),
        }
    except Exception as e:
        logger.warning(f"读取磁盘容量失败：{e}")
        return {
            "path": path,
            "total": 0, "used": 0, "free": 0, "percent": 0.0,
            "total_h": "-", "used_h": "-", "free_h": "-",
        }


# ======================================================================
# 认证中间件
# ======================================================================
@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """统一拦截未登录访问。

    · 公开路径与静态资源直接放行
    · 未配置用户名密码时完全不启用认证（兼容旧行为）
    · API 路径未登录返回 401 JSON
    · 页面路径未登录跳转登录页
    """
    path = request.url.path

    if path in PUBLIC_PATHS or any(path.startswith(p) for p in STATIC_PREFIXES):
        return await call_next(request)

    if not is_auth_required():
        return await call_next(request)

    user = _get_current_user(request)

    if user is None:
        if path.startswith("/api/"):
            return JSONResponse(
                status_code=401,
                content={"error": "需要登录后才能访问"},
            )
        return RedirectResponse(url="/login", status_code=302)

    # 把当前用户挂到 request 上，供后续处理使用
    request.state.user = user
    return await call_next(request)


# ======================================================================
# 登录相关路由
# ======================================================================
@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, error: str = ""):
    """登录页。已登录则直接跳转首页。"""
    if _get_current_user(request):
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(request, "login.html", {"error": error})


@app.post("/login")
async def login_submit(request: Request,
                       username: str = Form(...),
                       password: str = Form(...)):
    """处理登录表单提交。"""
    if not authenticate_user(username, password):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "用户名或密码错误"},
            status_code=401,
        )

    token = create_session_token(username)
    response = RedirectResponse(url="/", status_code=302)
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=86400 * 7,   # 7 天
        httponly=True,       # 禁止 JS 读取，防 XSS
        samesite="lax",      # 缓解 CSRF
        secure=False,        # 若通过 HTTPS 反代访问，应改为 True
    )
    return response


@app.get("/logout")
async def logout():
    """退出登录，清除会话 Cookie。"""
    response = RedirectResponse(url="/login", status_code=302)
    response.delete_cookie(COOKIE_NAME)
    return response


# ======================================================================
# 面板首页
# ======================================================================
@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    """渲染主面板。"""
    raw_instances = await db.get_instances()

    # 数据库里 metrics_json 存的是 JSON 字符串，模板里无法直接取字段，
    # 这里解析成字典挂到 metrics 上，供实例卡片直接渲染 CPU / 内存 / 磁盘 IOPS。
    instances = []
    for inst in raw_instances:
        row = dict(inst)
        try:
            row["metrics"] = json.loads(row.get("metrics_json") or "{}")
        except (ValueError, TypeError):
            row["metrics"] = {}
        # 说明：网络累计字节的换算已移除——OCI 的 NetworksBytesIn/Out 虚高约 25 倍，
        # 且已不再采集、界面也不再显示。真实流量见下方 traffic 卡片（vnStat）。
        # 采集时间转成本地时区展示
        row["last_check_local"] = _to_local(row.get("last_check"))
        instances.append(row)

    alerts = await db.get_recent_alerts(30)
    # 告警时间同样转为本地时区
    for a in alerts:
        a["created_at_local"] = _to_local(a.get("created_at"))

    budgets = await db.get_budgets()
    # 为每个预算补算使用率，避免在模板里做除法（模板中除零会渲染出错）。
    # amount 为 0 或缺失时 percentage 置为 None，模板据此隐藏进度条。
    for b in budgets:
        try:
            amt = float(b.get("amount") or 0)
            spent = float(b.get("actual_spend") or 0)
            b["percentage"] = round(spent / amt * 100, 1) if amt > 0 else None
        except (TypeError, ValueError):
            b["percentage"] = None
        # 每个预算各自的 OCI 重算时刻（数据库存的是 UTC ISO，需转本地）
        b["time_spend_computed_local"] = _to_local(b.get("time_spend_computed"))
    accounts = await db.get_accounts()

    # 账户计费模式（PAYG / FREE_TIER）：决定账单卡片显示哪个标签。
    # 取第一个已激活账号的值；多账号下若各账号类型不同，以第一个为准，
    # 并在页面上如实显示其原始值，不做猜测。
    payment_info = describe_payment_model(None)
    for acc in accounts:
        if acc.get("is_active") and acc.get("payment_model"):
            payment_info = describe_payment_model(acc["payment_model"])
            break

    # 用量与成本：从 Usage API 查（比预算的 actual_spend 新约 12 小时）。
    # 该调用有 429 限流，get_usage_cost 内部带 300 秒缓存，
    # 因此页面反复刷新只会命中缓存、不会打满限额。
    usage_view = summarize_for_view({})
    if await _is_oci_ready():
        try:
            from app.oci_client import create_client_from_account as _mk_client
            _act = next((a for a in accounts if a.get("is_active")), None)
            if _act:
                _uc = _mk_client(_act)
                usage_view = summarize_for_view(get_usage_cost(client=_uc))
                # 两个时间都转成本地时区：
                #   fetched_local  本次向 OCI 查询的时刻
                #   latest_local   OCI 侧数据结算到的时刻（数据新鲜度）
                usage_view["fetched_local"] = _to_local(usage_view.get("fetched_at"))
                usage_view["latest_local"] = _to_local(usage_view.get("latest_local"))
        except Exception as e:
            logger.warning(f"页面用量查询失败（不影响其它功能）：{e}")

    status_history = await db.get_status_history(20)
    for h in status_history:
        h["created_at_local"] = _to_local(h.get("created_at"))

    # 磁盘容量（OCI 不提供，直接读文件系统）
    disk = _disk_usage()
    # 磁盘容量的采集时间与「实例资源监控」同频（二者在同一任务里执行），
    # 因此直接复用该任务记录的最近运行时间，而不是页面渲染时刻，
    # 这样用户看到的「更新于」才真实反映数据何时采的。
    from app.scheduler import get_last_run_times as _get_last_runs
    _disk_last = _get_last_runs().get("disk_check") or _get_last_runs().get("instance_check")
    disk["updated_local"] = _to_local(_disk_last)

    # 流量统计（读本机 vnStat 数据库，自然月口径、只计出站）
    # 该函数只读 SQLite，开销极小，因此直接在页面渲染时同步读取；
    # 若 vnStat 未挂载或不可用，返回 available=False，页面显示提示而不报错。
    traffic = get_traffic_stats()
    traffic_view = _traffic_view(traffic)

    # 汇总账单信息
    billing_summary = {
        "total_spend": 0.0,
        "currency": "USD",
        "budgets": budgets,
        "last_check": None,
    }
    if budgets:
        for b in budgets:
            if b.get("actual_spend"):
                billing_summary["total_spend"] += b["actual_spend"]
        billing_summary["last_check"] = budgets[0].get("last_check")
        # OCI 侧「实际花费」的重算时刻。取所有预算中最新的一个：
        # 不同预算的重算时刻可能不同，展示最新的才符合"这份数据多新"的语义。
        computed = [
            b.get("time_spend_computed") for b in budgets
            if b.get("time_spend_computed")
        ]
        if computed:
            # ISO 字符串可直接按字典序比较，取最大值即最新
            billing_summary["spend_computed"] = max(computed)
    else:
        billing_summary["note"] = "未设置预算监控，当前 Always Free 账户花费：$0.00"

    billing_summary["last_check_local"] = _to_local(billing_summary["last_check"])
    # 注意：time_spend_computed 由 OCI 以 UTC 返回（形如 2026-12-05T20:46:46+00:00），
    # 因此这里要用 _to_local 转成本地时区展示，与 last_check 的处理方式一致。
    billing_summary["spend_computed_local"] = _to_local(
        billing_summary.get("spend_computed")
    )

    # 调度任务状态
    scheduler_status = None
    if scheduler:
        from app.scheduler import get_last_run_times

        last_runs = get_last_run_times()
        # 各任务对应的刷新间隔（秒），用于页面上直观展示
        interval_map = {
            "instance_check": settings.MONITOR_INTERVAL,
            "billing_check": settings.BILLING_CHECK_INTERVAL,
        }

        # 磁盘容量检查与实例监控同步执行（同一间隔、同一时刻），
        # 不在页面上单独列出，其最近运行时间并入「实例资源监控」展示。
        hidden_jobs = {"disk_check"}
        disk_last = last_runs.get("disk_check")

        scheduler_status = []
        for j in scheduler.get_jobs():
            if j.id in hidden_jobs:
                continue
            last_run = last_runs.get(j.id)
            # 实例监控顺带展示磁盘检查结果，说明二者同频执行
            if j.id == "instance_check" and disk_last:
                last_run = max(filter(None, [last_run, disk_last])) if last_run else disk_last
            scheduler_status.append({
                "id": j.id,
                "name": j.name,
                "next_run": _to_local(j.next_run_time) if j.next_run_time else None,
                "last_run": _to_local(last_run),
                "interval": interval_map.get(j.id),
            })

    oci_ready = await _is_oci_ready()

    return templates.TemplateResponse(request, "dashboard.html", {
        "instances": instances,
        "alerts": alerts,
        "budgets": budgets,
        "accounts": accounts,
        "billing_summary": billing_summary,
        "status_history": status_history,
        "scheduler_status": scheduler_status,
        "disk": disk,
        "traffic": traffic_view,
        "payment": payment_info,
        "usage": usage_view,
        "display_tz": _DISPLAY_TZ_NAME,
        "oci_configured": oci_ready,
        "webhook_configured": bool(settings.WEBHOOK_URL),
    })

# ======================================================================
# 账号管理 API
# ======================================================================
@app.get("/api/accounts")
async def api_get_accounts():
    """获取已配置的账号列表。"""
    return await db.get_accounts()


@app.post("/api/accounts")
async def api_add_account(request: Request):
    """新增账号。

    必填字段：name / tenancy_ocid / user_ocid / fingerprint / region / key_file
    注意 key_file 必须是容器内路径（如 /app/config/xxx.pem），
    而不是宿主机路径，否则容器内无法读取私钥。
    """
    data = await request.json()

    required = ["name", "tenancy_ocid", "user_ocid",
                "fingerprint", "region", "key_file"]
    for field in required:
        if not data.get(field):
            raise HTTPException(status_code=400, detail=f"缺少必填字段：{field}")

    account_id = await db.save_account(
        data["name"], data["tenancy_ocid"], data["user_ocid"],
        data["fingerprint"], data["region"], data["key_file"],
    )
    logger.info(f"新增账号：{data['name']}（ID={account_id}）")
    return {"message": f"账号「{data['name']}」已添加", "id": account_id}


@app.delete("/api/accounts/{account_id}")
async def api_delete_account(account_id: int):
    """删除账号。"""
    await db.delete_account(account_id)
    logger.info(f"删除账号 ID={account_id}")
    return {"message": "账号已删除"}


# ======================================================================
# 数据查询 API
# ======================================================================
@app.get("/api/instances")
async def api_instances():
    """实例列表（含最新指标）。"""
    return await db.get_instances()


@app.get("/api/alerts")
async def api_alerts(limit: int = 50):
    """告警历史。"""
    return await db.get_recent_alerts(limit)


@app.get("/api/budgets")
async def api_budgets():
    """预算信息。"""
    return await db.get_budgets()


@app.get("/api/status-history")
async def api_status_history(limit: int = 100):
    """实例状态变更历史。"""
    return await db.get_status_history(limit)


# ======================================================================
# 手动触发检查
# ======================================================================
@app.post("/api/check/instances")
async def api_trigger_instance_check():
    """手动触发一次实例检查。"""
    await run_instance_check()
    return {"message": "实例检查已触发"}


@app.post("/api/check/billing")
async def api_trigger_billing_check():
    """手动触发一次账单检查。"""
    await run_billing_check()
    return {"message": "账单检查已触发"}


@app.post("/api/check/traffic")
async def api_trigger_traffic_check():
    """手动触发一次流量检查（读取 vnStat 并判断是否超阈值）。"""
    await run_traffic_check()
    return {"message": "流量检查已触发"}


@app.post("/api/test-webhook")
async def api_test_webhook():
    """发送一条测试 Webhook 通知。"""
    await send_webhook("🔔 测试通知", "OCI Monitor Webhook 测试成功！", {"test": True})
    return {"message": "测试通知已发送"}


@app.get("/api/free-tier")
async def api_free_tier():
    """汇总所有账号的免费套餐使用情况。"""
    from app.oci_client import create_client_from_account
    from app.oci_client import oci_client as default_client

    accounts = await db.get_accounts()

    merged = {
        "compliant": True,
        "warnings": [],
        "instances": [],
        "totals": {
            "arm_ocpus": 0,
            "arm_memory_gb": 0,
            "amd_ocpus": 0,
            "amd_memory_gb": 0,
        },
        "limits": {"arm": "2 OCPU / 12 GB", "amd": "1 OCPU / 1 GB"},
    }

    if accounts:
        for acc in accounts:
            if not acc["is_active"]:
                continue
            try:
                client = create_client_from_account(acc)
                r = await check_free_tier_compliance(
                    client=client,
                    account_id=acc["id"],
                    account_name=acc["name"],
                )
                merged["instances"].extend(r.get("instances", []))
                merged["warnings"].extend(r.get("warnings", []))
                for k in merged["totals"]:
                    merged["totals"][k] += r["totals"].get(k, 0)
                if not r.get("compliant", True):
                    merged["compliant"] = False
            except Exception as e:
                logger.error(f"账号 {acc['name']} 免费套餐检查失败：{e}")
    else:
        r = await check_free_tier_compliance(client=default_client)
        merged["instances"] = r.get("instances", [])
        merged["warnings"] = r.get("warnings", [])
        merged["totals"] = r.get("totals", merged["totals"])
        merged["compliant"] = r.get("compliant", True)

    return merged


@app.post("/api/check/free-tier")
async def api_trigger_free_tier_check():
    """手动触发免费套餐检查。"""
    result = await api_free_tier()
    return {"message": "免费套餐检查完成", "result": result}


# ======================================================================
# 配置读取与修改
# ======================================================================
@app.get("/api/config")
async def api_config():
    """返回当前生效的配置，并标明各项来源。

    source 字段说明：
      env     来自环境变量（docker-compose 的 environment），面板改不动
      file    来自面板设置覆盖文件，重启后依然保留
      default 使用代码默认值
    """
    from app.config import get_override_keys

    oci_ready = await _is_oci_ready()

    def _source(env_key: str) -> str:
        if os.getenv(env_key) not in (None, ""):
            return "env"
        if env_key in get_override_keys():
            return "file"
        return "default"

    return {
        "oci_configured": oci_ready,
        "oci_region": await _effective_region(),
        "webhook_configured": bool(settings.WEBHOOK_URL),
        "webhook_url": settings.WEBHOOK_URL,
        "webhook_type": settings.WEBHOOK_TYPE,
        "webhook_source": _source("WEBHOOK_URL"),
        "monitor_interval": settings.MONITOR_INTERVAL,
        "status_check_interval": settings.STATUS_CHECK_INTERVAL,
        "billing_check_interval": settings.BILLING_CHECK_INTERVAL,
        "thresholds": {
            "cpu": settings.ALERT_CPU_THRESHOLD,
            "memory": settings.ALERT_MEMORY_THRESHOLD,
            "disk": settings.ALERT_DISK_THRESHOLD,
            "budget": settings.ALERT_BUDGET_LIMIT,
        },
        # 流量相关配置：网卡名、免费额度、提醒百分比
        "traffic": {
            "interface": settings.TRAFFIC_INTERFACE,
            "limit_tb": settings.TRAFFIC_LIMIT_TB,
            "warn_percent": settings.TRAFFIC_WARN_PERCENT,
            "limit_source": _source("TRAFFIC_LIMIT_TB"),
        },
        "notify": {
            "instance_status": settings.NOTIFY_INSTANCE_STATUS,
            "resource_alert": settings.NOTIFY_RESOURCE_ALERT,
            "billing": settings.NOTIFY_BILLING,
            "traffic": settings.NOTIFY_TRAFFIC,
        },
        # 通知静默时长（小时）：每类告警各自独立，填 0 表示不静默。
        # 前端用这个对象渲染 9 个输入框。
        "silence": {
            "charge": settings.SILENCE_CHARGE_HOURS,
            "budget": settings.SILENCE_BUDGET_HOURS,
            "spend": settings.SILENCE_SPEND_HOURS,
            "traffic": settings.SILENCE_TRAFFIC_HOURS,
            "forecast": settings.SILENCE_FORECAST_HOURS,
            "resource": settings.SILENCE_RESOURCE_HOURS,
            "disk": settings.SILENCE_DISK_HOURS,
            "status": settings.SILENCE_STATUS_HOURS,
            "freetier": settings.SILENCE_FREETIER_HOURS,
            # 账单变动：默认 0（不静默），因为变动是离散事件
            "billing_change": settings.SILENCE_BILLING_CHANGE_HOURS,
        },
        # 全局临时静默：返回剩余分钟数（0 表示未启用）
        "mute": {
            "until_ts": settings.MUTE_UNTIL_TS,
            "remain_minutes": _mute_remain_minutes(),
        },
        # 账单变动通知
        "billing_change": {
            "enabled": settings.NOTIFY_BILLING_CHANGE,
            "silence_hours": settings.SILENCE_BILLING_CHANGE_HOURS,
        },
        "settings_file": str(_SETTINGS_FILE),
        "settings_file_saved": _SETTINGS_FILE.exists(),
    }


@app.post("/api/settings")
async def api_update_settings(request: Request):
    """在线修改配置：立即生效，并写入文件持久化。

    与旧版的关键差异：
      旧版只修改内存中的 settings 对象，容器一重启（重建镜像、docker compose
      restart、服务器重启）所有面板设置都会丢失。
      本版把改动同时写入 data/settings_override.json，该文件位于数据卷中，
      容器重建后仍会保留，因此 Webhook 等配置不会再次莫名消失。

    仍有例外：若某项在 docker-compose.yml 的 environment 中显式设置，
    环境变量优先级最高，面板改不动它，此时会在返回信息中提示。
    """
    global scheduler

    data = await request.json()
    updated = []
    persisted = {}
    locked_by_env = []

    def _set(attr: str, env_key: str, value, label: str):
        """写入内存并登记持久化；若该键来自环境变量则记录为不可覆盖。"""
        if os.getenv(env_key) not in (None, ""):
            locked_by_env.append(env_key)
        setattr(settings, attr, value)
        persisted[attr] = value
        updated.append(label)

    # ---- 各类检查间隔 ----
    if "monitor_interval" in data:
        val = max(60, int(data["monitor_interval"]))
        _set("MONITOR_INTERVAL", "MONITOR_INTERVAL", val, f"资源监控间隔：{val} 秒")
        if scheduler:
            scheduler.reschedule_job("instance_check", trigger="interval", seconds=val)
            # 注：磁盘容量与流量检查已并入 instance_check 同频执行，
            # 不需要（也不能）单独 reschedule。改动上面这一行即可同时生效。

    if "status_check_interval" in data:
        val = max(30, int(data["status_check_interval"]))
        _set("STATUS_CHECK_INTERVAL", "STATUS_CHECK_INTERVAL", val, f"状态检查间隔：{val} 秒")
        # 说明：状态检查已合并进实例检查，此处仅记录配置值

    if "billing_check_interval" in data:
        val = max(300, int(data["billing_check_interval"]))
        _set("BILLING_CHECK_INTERVAL", "BILLING_CHECK_INTERVAL", val, f"账单检查间隔：{val} 秒")
        if scheduler:
            scheduler.reschedule_job("billing_check", trigger="interval", seconds=val)

    # ---- 告警阈值 ----
    if "alert_cpu_threshold" in data:
        val = int(data["alert_cpu_threshold"])
        _set("ALERT_CPU_THRESHOLD", "ALERT_CPU_THRESHOLD", val, f"CPU 阈值：{val}%")

    if "alert_memory_threshold" in data:
        val = int(data["alert_memory_threshold"])
        _set("ALERT_MEMORY_THRESHOLD", "ALERT_MEMORY_THRESHOLD", val, f"内存阈值：{val}%")

    if "alert_disk_threshold" in data:
        val = int(data["alert_disk_threshold"])
        _set("ALERT_DISK_THRESHOLD", "ALERT_DISK_THRESHOLD", val,
             f"磁盘阈值：{val}%（本机文件系统容量）")

    # 预算告警金额：实际花费超过该金额即推送 Webhook，0 表示不启用。
    # 注意这是面板本地阈值，不影响 OCI 控制台里创建的预算。
    if "alert_budget_limit" in data:
        try:
            val = max(0.0, round(float(data["alert_budget_limit"]), 2))
        except (TypeError, ValueError):
            val = 0.0
        _set("ALERT_BUDGET_LIMIT", "ALERT_BUDGET_LIMIT", val,
             f"预算告警金额：${val:.2f}" if val > 0 else "预算告警金额：已关闭")

    # 流量免费额度（TB）：OCI 每自然月前 10 TB 出站免费，
    # 实际默认取 9 TB 留 1 TB 安全余量，可在面板调整。
    if "traffic_limit_tb" in data:
        try:
            val = max(0.0, round(float(data["traffic_limit_tb"]), 2))
        except (TypeError, ValueError):
            val = 0.0
        _set("TRAFFIC_LIMIT_TB", "TRAFFIC_LIMIT_TB", val,
             f"流量额度：{val:.2f} TB")

    # ---- 通知静默时长（小时，填 0 表示每次都发）----
    # 键名与 /api/config 返回的 silence 对象一致，前端直接映射。
    _silence_fields = {
        "silence_charge_hours":   ("SILENCE_CHARGE_HOURS", "费用告警"),
        "silence_budget_hours":   ("SILENCE_BUDGET_HOURS", "预算使用率"),
        "silence_spend_hours":    ("SILENCE_SPEND_HOURS", "花费超限"),
        "silence_traffic_hours":  ("SILENCE_TRAFFIC_HOURS", "流量额度"),
        "silence_forecast_hours": ("SILENCE_FORECAST_HOURS", "流量预估"),
        "silence_resource_hours": ("SILENCE_RESOURCE_HOURS", "资源告警"),
        "silence_disk_hours":     ("SILENCE_DISK_HOURS", "磁盘容量"),
        "silence_status_hours":   ("SILENCE_STATUS_HOURS", "实例状态"),
        "silence_freetier_hours": ("SILENCE_FREETIER_HOURS", "免费套餐"),
    }
    for field, (attr, label) in _silence_fields.items():
        if field in data:
            try:
                val = max(0.0, round(float(data[field]), 2))
            except (TypeError, ValueError):
                val = 0.0
            _set(attr, attr, val,
                 f"{label}静默：{val:g} 小时" if val > 0 else f"{label}静默：关闭")

    # ---- 全局临时静默 ----
    # 前端传 mute_minutes 表示静默多少分钟，0 表示立即解除。
    if "mute_minutes" in data:
        import time as _time

        try:
            minutes = max(0, int(data["mute_minutes"]))
        except (TypeError, ValueError):
            minutes = 0
        until = _time.time() + minutes * 60 if minutes > 0 else 0
        _set("MUTE_UNTIL_TS", "MUTE_UNTIL_TS", until,
             f"全局静默：{minutes} 分钟" if minutes > 0 else "全局静默：已解除")

    # ---- 通知开关 ----
    if "notify_billing_change" in data:
        val = bool(data["notify_billing_change"])
        _set("NOTIFY_BILLING_CHANGE", "NOTIFY_BILLING_CHANGE", val,
             f"账单变动通知：{'开' if val else '关'}")

    if "silence_billing_change_hours" in data:
        try:
            val = max(0.0, round(float(data["silence_billing_change_hours"]), 2))
        except (TypeError, ValueError):
            val = 0.0
        _set("SILENCE_BILLING_CHANGE_HOURS", "SILENCE_BILLING_CHANGE_HOURS", val,
             f"账单变动静默：{val:g} 小时" if val > 0 else "账单变动静默：关闭")

    # ---- 通知开关 ----
    if "notify_instance_status" in data:
        val = bool(data["notify_instance_status"])
        _set("NOTIFY_INSTANCE_STATUS", "NOTIFY_INSTANCE_STATUS", val,
             f"实例状态通知：{'开' if val else '关'}")

    if "notify_resource_alert" in data:
        val = bool(data["notify_resource_alert"])
        _set("NOTIFY_RESOURCE_ALERT", "NOTIFY_RESOURCE_ALERT", val,
             f"资源告警通知：{'开' if val else '关'}")

    if "notify_billing" in data:
        val = bool(data["notify_billing"])
        _set("NOTIFY_BILLING", "NOTIFY_BILLING", val,
             f"账单通知：{'开' if val else '关'}")

    # ---- Webhook ----
    if "webhook_url" in data:
        val = str(data["webhook_url"]).strip()
        _set("WEBHOOK_URL", "WEBHOOK_URL", val,
             "Webhook 地址已更新" if val else "Webhook 地址已清空")

    if "webhook_type" in data:
        val = str(data["webhook_type"]).strip().lower()
        if val in ("custom", "wecom", "feishu", "dingtalk"):
            _set("WEBHOOK_TYPE", "WEBHOOK_TYPE", val, f"Webhook 类型：{val}")

    # ---- 持久化到文件 ----
    ok = save_overrides(persisted) if persisted else True

    logger.info(
        f"配置已更新：{', '.join(updated) if updated else '无变更'}"
        f"（持久化{'成功' if ok else '失败'}）"
    )

    message = "设置已更新并已保存"
    if not ok:
        message = "设置已在当前会话生效，但写入文件失败，重启后会丢失"
    if locked_by_env:
        message += f"；以下项由环境变量固定，面板修改重启后会被覆盖：{', '.join(sorted(set(locked_by_env)))}"

    return {
        "message": message,
        "updated": updated,
        "persisted": ok,
        "locked_by_env": sorted(set(locked_by_env)),
    }
