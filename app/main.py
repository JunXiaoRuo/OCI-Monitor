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

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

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
from app.config import settings
from app.monitors.freetier_monitor import check_free_tier_compliance
from app.notifier import send_webhook
from app.scheduler import run_billing_check, run_instance_check, setup_scheduler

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

    oci_ready = await _is_oci_ready()
    if oci_ready:
        scheduler = setup_scheduler(app)
        scheduler.start()
        logger.info("调度器已启动")
        try:
            await run_instance_check()
        except Exception as e:
            logger.error(f"启动时的首次检查失败：{e}")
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
    instances = await db.get_instances()
    alerts = await db.get_recent_alerts(30)
    budgets = await db.get_budgets()
    accounts = await db.get_accounts()
    status_history = await db.get_status_history(20)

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
    else:
        billing_summary["note"] = "未设置预算监控，当前 Always Free 账户花费：$0.00"

    # 调度任务状态
    scheduler_status = None
    if scheduler:
        scheduler_status = [
            {
                "id": j.id,
                "name": j.name,
                "next_run": str(j.next_run_time) if j.next_run_time else None,
            }
            for j in scheduler.get_jobs()
        ]

    oci_ready = await _is_oci_ready()

    return templates.TemplateResponse(request, "dashboard.html", {
        "instances": instances,
        "alerts": alerts,
        "budgets": budgets,
        "accounts": accounts,
        "billing_summary": billing_summary,
        "status_history": status_history,
        "scheduler_status": scheduler_status,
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
    """返回当前生效的配置。"""
    oci_ready = await _is_oci_ready()

    return {
        "oci_configured": oci_ready,
        "oci_region": settings.OCI_REGION,
        "webhook_configured": bool(settings.WEBHOOK_URL),
        "webhook_url": settings.WEBHOOK_URL,
        "webhook_type": settings.WEBHOOK_TYPE,
        "monitor_interval": settings.MONITOR_INTERVAL,
        "status_check_interval": settings.STATUS_CHECK_INTERVAL,
        "billing_check_interval": settings.BILLING_CHECK_INTERVAL,
        "thresholds": {
            "cpu": settings.ALERT_CPU_THRESHOLD,
            "memory": settings.ALERT_MEMORY_THRESHOLD,
            "disk": settings.ALERT_DISK_THRESHOLD,
            "budget": settings.ALERT_BUDGET_LIMIT,
        },
        "notify": {
            "instance_status": settings.NOTIFY_INSTANCE_STATUS,
            "resource_alert": settings.NOTIFY_RESOURCE_ALERT,
            "billing": settings.NOTIFY_BILLING,
        },
    }


@app.post("/api/settings")
async def api_update_settings(request: Request):
    """在线修改配置，立即生效（无需重启容器）。

    注意：这里修改的是内存中的 settings 对象，容器重启后会恢复为
    docker-compose.yml 或 .env 中的值。如需持久化请直接改配置文件。
    """
    global scheduler

    data = await request.json()
    updated = []

    # ---- 各类检查间隔 ----
    if "monitor_interval" in data:
        val = max(60, int(data["monitor_interval"]))
        settings.MONITOR_INTERVAL = val
        updated.append(f"资源监控间隔：{val} 秒")
        if scheduler:
            scheduler.reschedule_job("instance_check", trigger="interval", seconds=val)

    if "status_check_interval" in data:
        val = max(30, int(data["status_check_interval"]))
        settings.STATUS_CHECK_INTERVAL = val
        updated.append(f"状态检查间隔：{val} 秒")
        # 说明：状态检查已合并进实例检查，此处仅记录配置值

    if "billing_check_interval" in data:
        val = max(300, int(data["billing_check_interval"]))
        settings.BILLING_CHECK_INTERVAL = val
        updated.append(f"账单检查间隔：{val} 秒")
        if scheduler:
            scheduler.reschedule_job("billing_check", trigger="interval", seconds=val)

    # ---- 告警阈值 ----
    if "alert_cpu_threshold" in data:
        settings.ALERT_CPU_THRESHOLD = int(data["alert_cpu_threshold"])
        updated.append(f"CPU 阈值：{settings.ALERT_CPU_THRESHOLD}%")

    if "alert_memory_threshold" in data:
        settings.ALERT_MEMORY_THRESHOLD = int(data["alert_memory_threshold"])
        updated.append(f"内存阈值：{settings.ALERT_MEMORY_THRESHOLD}%")

    if "alert_disk_threshold" in data:
        settings.ALERT_DISK_THRESHOLD = int(data["alert_disk_threshold"])
        updated.append(f"磁盘阈值：{settings.ALERT_DISK_THRESHOLD}%（OCI 无磁盘使用率指标，当前不生效）")

    # ---- 通知开关 ----
    if "notify_instance_status" in data:
        settings.NOTIFY_INSTANCE_STATUS = bool(data["notify_instance_status"])
        updated.append(f"实例状态通知：{'开' if settings.NOTIFY_INSTANCE_STATUS else '关'}")

    if "notify_resource_alert" in data:
        settings.NOTIFY_RESOURCE_ALERT = bool(data["notify_resource_alert"])
        updated.append(f"资源告警通知：{'开' if settings.NOTIFY_RESOURCE_ALERT else '关'}")

    if "notify_billing" in data:
        settings.NOTIFY_BILLING = bool(data["notify_billing"])
        updated.append(f"账单通知：{'开' if settings.NOTIFY_BILLING else '关'}")

    # ---- Webhook ----
    if "webhook_url" in data:
        settings.WEBHOOK_URL = str(data["webhook_url"]).strip()
        updated.append("Webhook 地址已更新")

    if "webhook_type" in data:
        val = str(data["webhook_type"]).strip().lower()
        if val in ("custom", "wecom", "feishu", "dingtalk"):
            settings.WEBHOOK_TYPE = val
            updated.append(f"Webhook 类型：{val}")

    logger.info(f"配置已更新：{', '.join(updated) if updated else '无变更'}")
    return {"message": "设置已更新", "updated": updated}
