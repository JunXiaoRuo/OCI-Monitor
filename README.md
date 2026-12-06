# ☁️ OCI Monitor — 甲骨文云监控指挥中心

自托管的甲骨文云（Oracle Cloud Infrastructure）监控面板，部署在自己的服务器或 NAS 上，
通过 Webhook 实时推送告警通知。

> 本项目基于 [serenalee87/OCI-Monitor](https://github.com/serenalee87/OCI-Monitor) 二次修改。
> 主要改动见文末「与原版的差异」。

---

## ✨ 功能特性

| 功能 | 说明 |
|------|------|
| 📊 **实例监控** | CPU、内存使用率（OCI 提供）；磁盘容量与流量另见下方两项 |
| 💾 **磁盘容量** | 本机文件系统容量、使用率与进度条 |
| 💰 **账单监控** | 预算金额与使用率、花费变动检测、$0 持续监控 |
| 🔄 **状态变更** | 实例启动 / 停止 / 删除实时通知 |
| 🌐 **流量额度** | 读取本机 vnStat，按自然月统计出站用量与剩余免费额度 |
| 🆓 **免费套餐检查** | ARM / AMD 实例配置是否超出 Always Free 限制 |
| 👤 **多账号支持** | 一个面板管理多个 OCI 账号 |
| 🔔 **Webhook 通知** | 支持企业微信、飞书、钉钉及任意自定义接口 |
| 🔐 **登录鉴权** | 用户名密码登录保护，防止未授权访问 |
| 🖥️ **3D 指挥中心** | 科幻风格 Web 面板，鼠标跟随 3D 倾斜效果 |
| ⚙️ **在线设置** | 调整监控间隔、告警阈值、预算告警金额、流量额度、通知静默与开关 |
| 🐳 **多架构构建** | 纯 Python 项目，ARM64 / x86_64 均可原生构建运行 |

---

## 🚀 快速开始

### 方式一：本地构建（推荐，ARM 服务器必须用这个）

Docker Hub 上的官方镜像**只有 amd64 架构**，在 ARM 服务器（如 Oracle A1.Flex、
树莓派、Apple Silicon）上会报错：

```
exec /usr/local/bin/uvicorn: exec format error
```

ARM 用户请务必使用本地构建方式：

```bash
# 1. 克隆仓库
git clone https://github.com/JunXiaoRuo/OCI-Monitor.git
cd OCI-Monitor

# 2. 准备配置与数据目录
mkdir -p config data

# 3. 放入 OCI API 私钥
cp /path/to/your/oci_api_key.pem config/

# 4. 修改登录用户名密码
vi docker-compose.yml

# 5. 构建并启动
docker compose up -d --build
```

### 方式二：直接拉取镜像（仅 x86_64）

```bash
mkdir -p ~/oci-monitor/config ~/oci-monitor/data
cd ~/oci-monitor

curl -O https://raw.githubusercontent.com/JunXiaoRuo/OCI-Monitor/main/docker-compose.hub.yml
mv docker-compose.hub.yml docker-compose.yml

# 修改用户名密码
vi docker-compose.yml

# 放入私钥
cp /path/to/your/oci_api_key.pem config/

docker compose up -d
```

启动后访问 `http://<服务器IP>:8199`，首次登录后可配置 OCI 认证、Webhook、监控参数等。

---

## 📋 OCI API Key 配置指南

### 第一步：登录 OCI 控制台

打开 https://cloud.oracle.com 登录。

### 第二步：生成 API Key

1. 点击右上角 **头像** → **User Settings**（用户设置）
2. 左侧菜单 → **API Keys**（API 密钥）
3. 点击 **Add API Key**（添加 API 密钥）
4. 选择 **Generate API key pair**（生成 API 密钥对）
5. **点击下载私钥文件（.pem）——务必下载，关闭页面后无法再获取**
6. 点击 **Add**（添加）完成

> ⚠️ **常见错误：只下载了私钥但没点 Add**
>
> 生成密钥对后必须点击 `Add` 按钮才会真正把公钥注册到 OCI。
> 如果没点，之后所有 API 调用都会返回 `401 NotAuthenticated`。

### 第三步：记录配置信息

添加完成后，控制台会显示一段配置文件片段，形如：

```ini
[DEFAULT]
user=ocid1.user.oc1..aaaaaaaaxxxxx
fingerprint=aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99
tenancy=ocid1.tenancy.oc1..aaaaaaaayyyyy
region=us-phoenix-1
key_file=<path to your private keyfile> # TODO
```

对应关系：

| 字段 | 环境变量 | 说明 |
|------|----------|------|
| user | `OCI_USER_OCID` | 用户 OCID，`ocid1.user.oc1..` 开头 |
| fingerprint | `OCI_FINGERPRINT` | 公钥指纹，冒号分隔的 16 组十六进制 |
| tenancy | `OCI_TENANCY_OCID` | 租户 OCID，`ocid1.tenancy.oc1..` 开头 |
| region | `OCI_REGION` | 区域代码，如 `us-phoenix-1` |
| key_file | `OCI_KEY_FILE` | 默认 `/app/config/oci_api_key.pem` |

> 💡 **OCID 里同时含数字 `1` 和小写字母 `l`，极易看错**
>
> 建议直接从控制台复制粘贴，不要手抄。抄错一个字符就会 401。

### 第四步：确认区域代码

| 区域 | 代码 |
|------|------|
| 凤凰城 | `us-phoenix-1` |
| 阿什本 | `us-ashburn-1` |
| 圣何塞 | `us-sanjose-1` |
| 大阪 | `ap-osaka-1` |
| 东京 | `ap-tokyo-1` |
| 首尔 | `ap-seoul-1` |
| 新加坡 | `ap-singapore-1` |
| 法兰克福 | `eu-frankfurt-1` |

---

## 🔑 私钥常见问题

### 私钥文件末尾多一行 `OCI_API_KEY`

从 OCI 控制台下载的私钥文件，末尾可能被附加一行 `OCI_API_KEY`。
OpenSSL 能容忍这行，但 OCI SDK 读取时会出错。请手动删除，确保文件以
`-----END PRIVATE KEY-----` 结尾。

### 私钥权限

Linux 上建议设为 600：

```bash
chmod 600 config/oci_api_key.pem
```

### key_file 路径填容器内路径

在面板里添加账号时，`key_file` 必须填**容器内路径**：

```
✅ /app/config/oci_api_key.pem
❌ /www/server/panel/data/compose/oci-monitor/config/oci_api_key.pem
```

因为 `./config` 在容器内挂载为 `/app/config`，填宿主机路径容器里看不到。

### 验证私钥与指纹是否匹配

```bash
openssl pkey -in config/oci_api_key.pem -pubout -outform DER 2>/dev/null \
  | openssl md5 -c | sed 's/.*= //'
```

输出的指纹应与控制台显示的一致。

---

## 🔔 Webhook 配置

### 企业微信机器人

```yaml
- WEBHOOK_URL=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=YOUR_KEY
- WEBHOOK_TYPE=wecom
```

### 飞书机器人

```yaml
- WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/YOUR_HOOK_ID
- WEBHOOK_TYPE=feishu
```

### 钉钉机器人

```yaml
- WEBHOOK_URL=https://oapi.dingtalk.com/robot/send?access_token=YOUR_TOKEN
- WEBHOOK_TYPE=dingtalk
```

### 自定义 Webhook

```yaml
- WEBHOOK_URL=https://your-endpoint.com/alert
- WEBHOOK_TYPE=custom
```

发送格式：

```json
{
  "title": "告警标题",
  "content": "告警内容",
  "timestamp": "2026-01-01T00:00:00Z",
  "data": { }
}
```

---

## 📊 监控策略

### 自动监控

| 检查项 | 默认间隔 | 触发通知 |
|--------|----------|----------|
| 实例状态与资源 | 5 分钟 | 状态变更、资源超阈值时 |
| 磁盘容量 | 同实例检查 | 占用率超阈值时 |
| 流量额度 | 同实例检查 | 本月出站接近/超出免费额度、预估将超额 |
| 账单 / 费用 | 1 小时 | 检测到任何非零花费、预算超支、花费超设定金额 |

> 说明：磁盘容量与流量检查都不调用 OCI API（分别读本机文件系统与 vnStat），
> 因此并入「实例资源监控」同频执行，不再单独注册定时任务。
> 定时任务卡片上只会看到 `instance_check` 与 `billing_check` 两项。

**启动时的首次检查**

APScheduler 的 `interval` 触发器**不会立即执行第一次**，必须等满一个间隔。
账单检查间隔是 3600 秒，如果只依赖触发器，容器启动后要等 1 小时才会首跑；
而频繁重建容器会把计时器反复重置，导致它实际上永远轮不到执行
（现象就是面板上长期显示「上次：尚未运行」）。

因此应用在 `lifespan` 启动逻辑里，会在调度器启动后**立即各主动执行一次**
实例检查和账单检查（先实例后账单，避免同时向 OCI 发请求造成限流）。
效果：无论重启多少次，启动后几秒内就有完整的最新数据。

> 注：`_last_run_times` 记录在内存中，容器重启后清空，
> 但由于上述首跑机制，页面上的「上次」几乎不会出现空白。

### 告警阈值

| 指标 | 默认阈值 | 说明 |
|------|----------|------|
| CPU | 85% | 运行中实例 CPU 使用率 |
| 内存 | 90% | 运行中实例内存使用率 |
| 磁盘 | 85% | 本机文件系统容量占用率（非 OCI 指标，见下节） |
| 费用 | $0.00 | Always Free 用户任何花费 |
| 预算告警金额 | 0（不启用） | 实际花费超过该金额即推送，面板设置 |
| 流量额度 | 9 TB | 本月出站达到该值即推送（实际免费 10 TB，留余量） |

### 通知静默（去重冷却）

告警一旦成立往往会**持续存在**（例如「CPU 超过 85%」「本月流量已超额」），
而检查是周期性执行的。若不做静默，同一个问题会被反复推送、淹没其他通知。

面板「设置 → 🔕 通知静默」可为每类告警单独设置静默时长（单位：小时，填 `0` 表示不静默）：

| 类别 | 默认 | 理由 |
|------|------|------|
| 费用告警 | 6h | 会真金白银，需持续提醒直到处理 |
| 预算使用率 | 6h | 同上 |
| 花费超限 | 6h | 同上 |
| 流量额度 | 6h | 超出即在计费 |
| 流量预估 | 12h | 仅预测，避免与真实超额告警重复 |
| 资源告警（CPU/内存） | 1h | 波动性强，1 小时一次足够 |
| 磁盘容量 | 6h | 增长缓慢，不急于提醒 |
| 实例状态 | 0 | 离散事件，每次都该通知 |
| 免费套餐 | 24h | 配置不变就一直超标，无需频繁 |

**静默的作用范围是「同一类告警的同一个对象」，不同类互不影响**：
CPU 告警的静默不会屏蔽内存告警，A 实例的告警也不会影响 B 实例。
实现上以 `(alert_type, title)` 为键查数据库判断时间窗口。

#### 为什么从内存集合改成了数据库时间窗口

早期版本用内存集合 `_alerted_keys` 去重，有两个缺陷：

- **容器重启即清空** → 重启后会重复推送一遍
- **永久锁定** → CPU 从 90% 降到 50% 再升回 90% 时**不会再提醒**

改为数据库时间窗口后，问题持续存在就按周期重提醒，问题消失后窗口自然过期。

#### 全局临时静默

设置页底部有「⏸️ 临时静默全部通知」，输入分钟数即可让**所有** Webhook 停止推送，
用于测速、调试、维护等不希望被打扰的场景。到期自动恢复，也可随时手动解除。

该判断放在 `send_webhook()` 最底层统一拦截，即使将来新加的告警类型忘了调用
`_should_send()`，也不会在静默期间漏出去。
**静默期间告警仍会记录到数据库**，解除后可在告警列表查看。

### 关于账单与预算

面板里有**两套互相独立**的金额判断，容易混淆，这里说明清楚：

| 名称 | 判断依据 | 在哪里设置 | 默认值 |
|------|----------|------------|--------|
| 预算使用率告警 | 实际花费 ÷ OCI 预算金额 ≥ 90% / 100% | OCI 控制台的 Budget | 90%、100% |
| 预算告警金额 | 实际花费 > 你填写的绝对金额 | 面板「设置 → 预算告警金额」 | 0（不启用） |

两者的典型用途不同：

- **OCI 预算**适合「我给自己定个 $1 的心理上限，用到 90% 提醒我」
- **预算告警金额**适合「不管预算怎么设，花超过 $0.5 就立刻告诉我」

「预算告警金额」填 0 表示不启用；填大于 0 的值后，每次账单检查都会比对一次。
由于"超限"是一个持续状态（不会自动恢复），
程序对该告警做了 **6 小时冷却**，避免账单检查每几分钟推一条把 Webhook 刷屏。

#### 预算字段名（SDK 兼容）

OCI Python SDK 的 `BudgetSummary` 实际字段名与直觉不符，早期版本误用了不存在的字段，
导致获取预算列表时抛 `AttributeError`，整个预算监控静默失效（表面现象是"预算是 0 个、花费永远是 $0"）：

| 直觉写法（错误） | 实际字段名（正确） |
|------------------|--------------------|
| `b.budget_type` | `b.processing_period_type` |
| `b.forecast_spend` | `b.forecasted_spend` |

代码中统一用 `getattr` 兜底，兼容不同 SDK 版本。

### 关于磁盘与网络指标的说明

**OCI 不提供「磁盘使用率百分比」这类指标。**

`oci_computeagent` 命名空间下实际只有以下 10 个指标：

| 指标名 | 含义 |
|--------|------|
| `CpuUtilization` | CPU 使用率（%） |
| `MemoryUtilization` | 内存使用率（%） |
| `MemoryAllocationStalls` | 内存分配停顿 |
| `LoadAverage` | 系统负载 |
| `NetworksBytesIn` | 网络入站字节（**注意是 Networks，带 s**） |
| `NetworksBytesOut` | 网络出站字节（**注意是 Networks，带 s**） |
| `DiskBytesRead` | 磁盘读取字节 |
| `DiskBytesWritten` | 磁盘写入字节 |
| `DiskIopsRead` | 磁盘读取 IOPS |
| `DiskIopsWritten` | 磁盘写入 IOPS |

只有 IO 性能指标，**没有容量占用率**。因此面板的「磁盘容量」卡片改为
由服务自身用 `os.statvfs` 读取挂载点容量得到，随实例资源监控同频刷新；
它监控的是**容器所在文件系统的容量**，不是 OCI 卷层面的数据。

`DiskIopsRead/Written` 因对用户没有实际参考价值，已从面板与告警阈值中移除。

**本面板实际只采集其中 2 个指标：**

| 实际采集 | 用途 |
|----------|------|
| `CpuUtilization` | 实例卡片 CPU 百分比、CPU 阈值告警 |
| `MemoryUtilization` | 实例卡片内存百分比、内存阈值告警 |

`network_bytes_in` / `network_bytes_out` 的采集代码**已彻底移除**（原因见下），
每轮检查因此少 2 次 OCI Monitoring API 调用。

**网络字节是累计计数器，且数值不可信 —— 已从实例卡片移除。**

`NetworksBytesIn/Out` 反映的是**自实例启动至今**的累计收发字节，只增不减、不会按天/按月归零。
更严重的是它的数值本身被严重放大：实测同一时刻

| 来源 | 入站 rx | 出站 tx |
|------|---------|---------|
| OCI `NetworksBytesIn/Out` | 346.16 GB | 322.35 GB |
| 内核 `/sys/class/net/.../statistics` | 13.56 GB | 12.29 GB |

**OCI 报出的值约为真实值的 25 倍。**

原因是该指标会把这台机器上**容器网络、Cloudflare 隧道、xray 代理等多层虚拟网卡的流量重复累加**。
另外做一次测速（实际流量约 750 MB）时，它涨了 100 GB 以上，完全无法作为流量依据。

因此实例卡片上已**移除**「↓累计 / ↑累计」两个标签，只保留 CPU、内存与更新时间。
**真实流量统一看「🌐 流量额度」卡片，数据来自本机 vnStat。**

### 流量额度监控（基于 vnStat）

OCI 的出站流量免费额度是**每自然月 10 TB**（只计出站，入站永久免费、不计入），
每月 1 日归零重算，超出部分按量计费。判断是否超额度必须用**自然月的出站增量**，
而 OCI 的 `NetworksBytesIn/Out` 既不可信也不按月归零，无法胜任。

因此面板改为读取本机 **vnStat** 的数据库：

| 项目 | 说明 |
|------|------|
| 数据来源 | `/var/lib/vnstat/vnstat.db`（SQLite） |
| 挂载方式 | `docker-compose` 中 `/var/lib/vnstat:/vnstat:ro` 只读挂载 |
| 打开方式 | SQLite URI `mode=ro`，只读事务不与 vnstatd 写入抢锁 |
| 采样周期 | vnStat 每 60 秒采样一次，但**每 5 分钟才写一次库**（`SaveInterval`） |
| 网卡过滤 | 只统计 `enp0s6`，排除 `docker0` / `br-*`，避免容器互访流量重复计入 |

> ⚠️ **测量延迟**：因为 `SaveInterval` 默认为 5 分钟，vnStat 数据库最多滞后 5 分钟；
> 叠加面板 300 秒刷新，最坏约 10 分钟才能在页面上看到变化。
> 需要立即刷出数据时执行 `systemctl restart vnstat`，它会立刻落盘。

> ⚠️ **容器内读不到内核计数器**：容器使用独立网络命名空间，
> `/sys/class/net` 里只有 `eth0` 和 `lo`，没有宿主机的 `enp0s6`，
> 因此无法用内核值补齐 vnStat 的落盘空窗。用 `--network host` 或 `privileged`
> 可以解决，但会显著扩大容器权限，故不采用。

面板新增「🌐 流量额度 TRAFFIC QUOTA」卡片，展示：

- 本月出站（计费项）与入站（免费）
- 免费额度上限与剩余额度
- 使用率进度条（≥90% 变黄，≥100% 变红）
- 今日出站、按当前速率预估的整月底用量

**单位固定用十进制 TB/GB（1000 进制）**，与 OCI 计费口径一致。
若用 GiB（1024 进制），显示值会比账单小约 7%，容易误判剩余额度。

#### 告警规则

流量检查与账单检查同频执行（默认 1 小时），触发两类通知：

| 条件 | 级别 | 冷却 |
|------|------|------|
| 本月出站 ≥ 额度 100% | critical | 6 小时 |
| 本月出站 ≥ 额度 90% | warning | 6 小时 |
| 按当前速率预估月底会超额 | warning | 12 小时 |

冷却是为了避免「超限」这个持续状态每小时推一条、把 Webhook 刷屏。
月初前 3 天数据量太小，线性外推没有意义，因此不做预估判断。

#### 免费额度默认 9 TB 而非 10 TB

`TRAFFIC_LIMIT_TB` 默认 **9**，故意留 1 TB 安全余量：
等真用满 10 TB 时往往已经产生费用，留余量才能在计费发生前介入。
可在面板「设置 → 流量 TRAFFIC」调整。

#### 宿主机 vnStat 安装与检查

```bash
apt install -y vnstat          # Debian / Ubuntu
systemctl enable --now vnstat
vnstat -i enp0s6 -m            # 按月统计
vnstat -i enp0s6 --oneline     # 单行汇总
```

若宿主机未安装 vnStat，compose 的 `create_host_path` 会自动创建空目录，
面板显示「流量数据不可用」并给出原因，**不会导致容器启动失败**。

> 说明：早期版本通过宿主机 `/root/traffic-alert.sh` + cron 发邮件告警，
> 现已移除，统一由面板的流量检查（并入 `instance_check` 同频执行）走 Webhook，
> 避免两套通知重复打扰。旧脚本与邮件配置保留为 `.disabled` 以便回滚。

### 实例监控插件

资源指标依赖实例上的 **Oracle Cloud Agent** 及 **Compute Instance Monitoring** 插件。

检查插件是否在运行：

```bash
# Ubuntu / Oracle Linux（snap 安装）
snap services | grep oracle-cloud-agent

# 查看上报日志
tail -f /var/log/oracle-cloud-agent/plugins/gomon/monitoring.log
```

日志中出现以下内容表示上报正常：

```
Sent metrics status: 200; took: 63ms
```

若插件未启用，请在 OCI 控制台操作：

```
实例详情 → Oracle Cloud Agent → 启用「计算实例监视」
```

> 注意：控制台显示「已停止」有时是状态滞后，以实例内进程和日志为准。

---

## 🔐 登录鉴权

在 `docker-compose.yml` 的 `environment` 中配置用户名和密码即可启用登录保护：

```yaml
environment:
  - WEB_USERNAME=admin
  - WEB_PASSWORD=your_secure_password_here
```

| 变量 | 必填 | 说明 |
|------|------|------|
| `WEB_USERNAME` | ✅ | 登录用户名 |
| `WEB_PASSWORD` | ✅ | 登录密码 |
| `SECRET_KEY` | ❌ | 会话签名密钥，留空则自动使用密码 |

**其他可选环境变量**（均可在面板「设置」里改，这里只是给出默认值供参考）：

| 变量 | 默认 | 说明 |
|------|------|------|
| `MONITOR_INTERVAL` | 300 | 实例资源监控间隔（秒），磁盘与流量跟随此值 |
| `BILLING_CHECK_INTERVAL` | 3600 | 账单检查间隔（秒） |
| `ALERT_CPU_THRESHOLD` | 85 | CPU 告警阈值（%） |
| `ALERT_MEMORY_THRESHOLD` | 90 | 内存告警阈值（%） |
| `ALERT_DISK_THRESHOLD` | 85 | 磁盘容量告警阈值（%） |
| `ALERT_BUDGET_LIMIT` | 0 | 花费超限告警金额（USD），0 为不启用 |
| `TRAFFIC_INTERFACE` | `enp0s6` | 统计流量的网卡名，**不要填 docker0** |
| `TRAFFIC_LIMIT_TB` | 9 | 流量免费额度（TB） |
| `TRAFFIC_WARN_PERCENT` | 90 | 接近额度的提醒百分比 |
| `NOTIFY_INSTANCE_STATUS` | true | 实例状态变更通知 |
| `NOTIFY_RESOURCE_ALERT` | true | 资源告警通知 |
| `NOTIFY_BILLING` | true | 账单/费用通知 |
| `NOTIFY_TRAFFIC` | true | 流量告警通知 |
| `SILENCE_*_HOURS` | 见下 | 各类通知的静默时长（小时），9 类可分别设置 |
| `MUTE_UNTIL_TS` | 0 | 全局临时静默的截止时间戳，0 为不静默 |

`SILENCE_*_HOURS` 的默认值：`CHARGE`/`BUDGET`/`SPEND`/`TRAFFIC`/`DISK` 各 6，
`FORECAST` 12，`RESOURCE` 1，`STATUS` 0，`FREETIER` 24。
详见上文「通知静默（去重冷却）」。

> 注：环境变量优先级最高。若某项在 `docker-compose.yml` 的 `environment` 中显式设置，
> 面板改不动它，`/api/settings` 的返回信息里会提示哪些项被环境变量固定。

**行为说明**

- 未配置（任一为空）→ 面板完全开放，无需登录
- 已配置 → 所有页面与 API 均受保护，未登录跳转登录页
- 会话有效期 7 天，Cookie 为 HttpOnly
- API 未认证时返回 `401` JSON

**建议**

- 使用强密码
- 设置随机的 `SECRET_KEY`，否则改密码会使所有会话失效
- 如通过 HTTPS 反向代理访问，把 `main.py` 中的 `secure=False` 改为 `True`

---

## 👤 多账号管理

### 通过 Web 面板添加

1. 点击右上角 **👤 按钮**
2. 点击 **+ ADD ACCOUNT**
3. 填入 Tenancy OCID、User OCID、Fingerprint、Region、私钥路径
4. 确认添加

### 通过 docker-compose 配置（单账号）

在 `environment` 中填入 OCI 认证信息，面板会自动使用。

**优先级**：面板添加的账号 > docker-compose 默认配置

---

## ⚙️ 在线设置

点击右上角 **⚙️ 按钮**，可直接在面板调整：

- 检查间隔（秒）
- 告警阈值（%）：CPU、内存、磁盘
- 预算告警金额（USD）
- 流量免费额度（TB）
- 通知开关
- 通知静默时长（9 类分别设置）
- 临时静默全部通知
- Webhook 地址与类型

修改后**立即生效**，无需重建容器。

> 注意：设置会写入 `data/settings_override.json` 持久化，容器重建后仍保留。
> 但若某项在 `docker-compose.yml` 的 `environment` 中显式设置，
> 环境变量优先级最高，面板改不动它（返回信息中会提示）。

---

## 🖥️ 面板功能

| 区域 | 说明 |
|------|------|
| 顶部状态栏 | OCI 连接状态、Webhook 状态、账号/设置入口 |
| 统计卡片 | 总实例、活跃、停止、告警数 |
| 操作按钮 | 手动扫描、检查账单、检查流量、免费套餐、测试通知 |
| 免费套餐 | ARM/AMD 资源用量 vs 限制 |
| 磁盘容量 | 本机文件系统容量占用率与进度条 |
| 流量额度 | 本月出站/入站、免费额度、剩余额度、进度条、整月预估 |
| 实例列表 | 所有实例状态、规格、账号归属 |
| 告警历史 | 最近告警记录 |
| 账单 | 当前总花费、每个预算的金额上限与使用率、预测花费 |
| 定时任务 | 调度器运行状态、下次执行时间（仅 instance_check 与 billing_check） |
| 通知静默 | 9 类告警各自的静默时长 + 全局临时静默（在设置弹窗内） |

---

## 🔧 API 接口

| 端点 | 方法 | 说明 |
|------|------|------|
| `/` | GET | Web 面板 |
| `/api/instances` | GET | 实例列表 |
| `/api/alerts` | GET | 告警历史 |
| `/api/budgets` | GET | 预算信息 |
| `/api/status-history` | GET | 状态变更历史 |
| `/api/accounts` | GET | 账号列表 |
| `/api/accounts` | POST | 添加账号 |
| `/api/accounts/{id}` | DELETE | 删除账号 |
| `/api/check/instances` | POST | 手动触发实例检查 |
| `/api/check/billing` | POST | 手动触发账单检查 |
| `/api/check/traffic` | POST | 手动触发流量检查（读 vnStat） |
| `/api/check/free-tier` | POST | 手动触发套餐检查 |
| `/api/free-tier` | GET | 免费套餐合规数据 |
| `/api/test-webhook` | POST | 发送测试通知 |
| `/api/config` | GET | 当前配置 |
| `/api/settings` | POST | 更新设置 |

---

## 🐛 常见问题

### Q: 容器反复重启，日志报 `exec format error`

镜像架构与服务器不匹配。Docker Hub 镜像只有 amd64，ARM 服务器需本地构建：

```bash
docker compose up -d --build
```

### Q: API 调用返回 `401 NotAuthenticated`

按顺序排查：

1. **控制台是否点了 Add** —— 只下载私钥不点 Add 不生效
2. **OCID 是否抄错** —— 从控制台直接复制，注意 `1` 和 `l` 的区别
3. **指纹是否匹配** —— 用上一节的 openssl 命令验证
4. **私钥末尾是否有 `OCI_API_KEY`** —— 有则删除
5. **key_file 是否是容器内路径** —— 应为 `/app/config/xxx.pem`

### Q: 添加账号报 400 `Missing field: xxx`

后端要求这六个字段齐全：

```
name, tenancy_ocid, user_ocid, fingerprint, region, key_file
```

注意是 `tenancy_ocid` / `user_ocid`，不是 `tenancy` / `user`。

### Q: 指标全部显示为空（null）

两个原因，依次排查：

**① 监控插件未上报**

```bash
tail -20 /var/log/oracle-cloud-agent/plugins/gomon/monitoring.log
```

应看到 `Sent metrics status: 200`。若没有，在 OCI 控制台启用「计算实例监视」。

**② SDK 版本不兼容**

本项目已修复，但若你用的是旧版代码，可能遇到以下报错：

| 报错 | 原因 |
|------|------|
| `no attribute 'SummarizeMetricDataDetails'` | 类名应为 `SummarizeMetricsDataDetails`（复数） |
| `Unrecognized keyword arguments: granularity` | 参数应为 `resolution` |
| `missing required argument: 'summarize_metrics_data_details'` | 参数名应为 `summarize_metrics_data_details`（复数） |

### Q: 不产生费用告警

这是正常的。Always Free 用户花费应该是 $0，只有真的产生费用才会告警。

若想加一道「花了超过某个金额就立刻通知我」的保险，
可在面板「设置 → 预算告警金额」填入金额（默认 0 表示不启用）。

### Q: 账单检查「上次」显示尚未运行

旧版本确实存在这个问题：`interval` 触发器不会立即执行第一次，
账单检查要等满 3600 秒，而频繁重建容器会不断重置计时器，
导致它永远轮不到执行。

现已修复——应用启动时会立即主动执行一次账单与实例检查。
若仍看到「尚未运行」，说明容器刚启动几秒内，稍等即可刷新。

### Q: 流量卡片显示「数据不可用」

依次检查：

```bash
# 1. 宿主机是否装了 vnstat 且服务在跑
systemctl is-active vnstat
ls -l /var/lib/vnstat/vnstat.db

# 2. 容器是否挂载成功
docker exec oci-monitor ls -l /vnstat/vnstat.db

# 3. 网卡名是否正确（不能填 docker0）
ip -br link show
```

`docker-compose.yml` 中需要有 `/var/lib/vnstat:/vnstat:ro` 挂载，
且 `TRAFFIC_INTERFACE` 要指向真实对外网卡（如 `enp0s6`）。

### Q: 流量数字比测速结果对不上

vnStat 的 `SaveInterval` 默认 5 分钟才写一次库，加上面板 300 秒刷新，
最坏要等约 10 分钟才能看到变化。需要立即刷出可执行：

```bash
systemctl restart vnstat    # 强制落盘
```

另外不要用内核计数器去和 vnStat 直接比较——vnStat 若晚于开机时间安装，
两者会差一个「安装前的历史量」，只应比较 vnStat 自身前后的增量。

### Q: 免费套餐显示超标

预期行为。若你的 ARM 实例是早期开通的 4 OCPU / 24 GB，而新限制是
2 OCPU / 12 GB，系统仅提示（severity=info），不会判定为严重违规，
也不会自动降配。

---

## 📁 项目结构

```
OCI-Monitor/
├── docker-compose.yml          # 部署配置（本地构建版）
├── docker-compose.hub.yml      # 部署配置（Docker Hub 镜像版）
├── Dockerfile                  # 镜像构建文件
├── requirements.txt            # Python 依赖
├── README.md                   # 本文件
│
├── config/
│   └── oci_api_key.pem         # OCI API 私钥（需自行放入）
│
├── data/
│   └── monitor.db              # SQLite 数据库（自动创建）
│
└── app/
    ├── main.py                 # FastAPI 入口与路由
    ├── config.py               # 配置加载
    ├── oci_client.py           # OCI SDK 封装（多账号）
    ├── database.py             # 数据库操作
    ├── notifier.py             # Webhook 通知
    ├── auth.py                 # 登录认证（签名 Cookie）
    ├── scheduler.py            # 定时任务调度
    │
    ├── monitors/
    │   ├── instance_monitor.py     # 实例监控与资源指标
    │   ├── billing_monitor.py      # 账单 / 费用监控
    │   ├── traffic_monitor.py      # 流量额度监控（读 vnStat）
    │   └── freetier_monitor.py     # 免费套餐合规检查
    │
    └── templates/
        ├── dashboard.html          # 3D 风格主面板
        └── login.html              # 登录页
```

---

## 📝 与原版的差异

本仓库在原版基础上做了以下修改：

### 1. 修复 OCI SDK 版本兼容问题（关键）

原版代码写于旧版 SDK 时期，升级到新版后指标采集完全失效。修复内容：

| 问题 | 原版写法 | 修复后 |
|------|----------|--------|
| 模型类名 | `SummarizeMetricDataDetails` | `SummarizeMetricsDataDetails`（复数） |
| 时间粒度参数 | `granularity=` | `resolution=` |
| 请求参数名 | `summarize_metric_data_details=` | `summarize_metrics_data_details=`（复数） |

代码中加入了运行时探测逻辑，新旧版本 SDK 都能正常工作。

### 2. 修复错误的指标名称

| 问题 | 原版写法 | 修复后 |
|------|----------|--------|
| 网络指标不存在 | `NetworkBytesIn` / `NetworkBytesOut` | `NetworksBytesIn` / `NetworksBytesOut`（带 s） |
| 磁盘指标不存在 | `DiskUtilization`（OCI 无此指标） | 改为读取本机 `os.statvfs` |

> 网络指标虽然名称修对了，但后续实测发现其数值虚高约 25 倍，
> **采集代码已在后续版本中彻底移除**，真实流量改用本机 vnStat。见下文第 6 条。

### 3. 修复预算监控静默失效（关键）

OCI SDK 的 `BudgetSummary` 实际字段名与直觉不符，原版访问了不存在的字段，
导致获取预算列表时抛 `AttributeError`，整个预算监控静默失效——
表面现象是"预算是 0 个、花费永远是 $0"，既不报错也不告警。

| 直觉写法（错误） | 实际字段名（正确） |
|------------------|--------------------|
| `b.budget_type` | `b.processing_period_type` |
| `b.forecast_spend` | `b.forecasted_spend` |

现已统一用 `getattr` 兜底，兼容不同 SDK 版本。

### 4. 修复调度器重复注册

原版把「实例资源监控」和「实例状态检查」都指向 `run_instance_check`，
导致实例检查实际以更短的间隔重复执行，白白增加 API 调用。
已移除重复任务，并把磁盘容量、流量额度并入实例监控同频执行，
定时任务最终只保留 `instance_check` 与 `billing_check` 两项。

### 5. 修复通知系统多处缺陷

| 缺陷 | 原版表现 | 修复后 |
|------|----------|--------|
| 费用告警刷屏 | 完全没有去重，账单检查每小时推一次 | 按 6 小时静默 |
| 预算告警刷屏 | 同上 | 按 6 小时静默 |
| 内存去重失效 | 容器重启即清空，且永久锁定问题不再提醒 | 改为数据库时间窗口 |
| 免费套餐不推送 | 只入库、从不发 Webhook，用户收不到 | 补上推送 |
| 静默不可配 | 硬编码 | 9 类分别可配 + 全局临时静默 |

### 6. 新增流量额度监控（基于 vnStat）

OCI 的 `NetworksBytesIn/Out` 会被本机容器网络、代理隧道等多层虚拟网卡
流量重复累加（实测虚高 25 倍），且不按自然月归零，无法判断 10 TB 免费额度。

改为读取本机 vnStat 数据库，自然月口径、只计出站，误差 <3%。
深色面板新增「🌐 流量额度」卡片，展示出站/入站/额度/剩余/进度条/整月预估。

### 7. 新增磁盘容量监控

OCI 不提供容量类指标，改为服务自身用 `os.statvfs` 读取挂载点容量，
随实例资源监控同频刷新。

### 8. 面板体验改进

- **设置弹窗可滚动**：原 CSS 的 `overflow:hidden` 覆盖了 `overflow-y:auto`，
  设置项增多后下方内容被裁掉且无法滚动，已修正并补充滚动条样式
- **磁盘/流量卡片显示更新时间**：与实例卡片一致
- **时区本地化**：所有时间按 `Asia/Shanghai` 展示
- **在线设置持久化**：写入 `data/settings_override.json`，容器重建不丢
- 预算卡片显示金额上限、使用率进度条与预测花费

### 9. 全中文注释

所有源码注释、日志输出、界面提示均改为中文。

### 10. 支持 ARM64 原生构建

Dockerfile 移除了硬编码的中国镜像源（在原版中反而拖慢海外服务器构建速度），
并标注了 ARM 构建说明。官方镜像仅 amd64，ARM 服务器（如 A1.Flex）需本地构建。

---

## 📜 License

MIT

---

## 🔗 相关链接

- [原项目](https://github.com/serenalee87/OCI-Monitor)
- [OCI Python SDK 文档](https://docs.oracle.com/en-us/iaas/tools/python/latest/)
- [OCI 指标参考](https://docs.oracle.com/en-us/iaas/Content/Compute/References/computemetrics.htm)
- [Always Free 套餐说明](https://www.oracle.com/cloud/free/)
