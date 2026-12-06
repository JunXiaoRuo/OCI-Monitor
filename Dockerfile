# ============================================================
# OCI Monitor 镜像构建文件
#
# 本镜像为纯 Python 项目，不包含需要编译的扩展，
# 因此在 x86_64(amd64) 与 ARM64(aarch64) 上均可原生构建运行。
#
# 构建示例：
#   docker build -t oci-monitor:local .
#
# 如在中国大陆构建，可取消下方阿里云镜像源的注释以加速依赖下载。
# ============================================================

FROM python:3.11-slim

# 打印构建目标架构，便于排查架构不匹配问题
ARG TARGETARCH
RUN echo "正在为 ${TARGETARCH} 架构构建镜像"

WORKDIR /app

# 关闭 pip 版本检查提示，减少构建日志噪音
ENV PIP_DISABLE_PIP_VERSION_CHECK=1

# ---- 中国大陆构建时可启用下面两行加速 ----
# ENV PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
# ENV PIP_TRUSTED_HOST=mirrors.aliyun.com

# 先安装依赖，利用 Docker 层缓存：只要 requirements.txt 不变就不重新装包
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 再复制应用代码
COPY app/ ./app/

# 预先建好数据与配置目录（运行时会被挂载覆盖）
RUN mkdir -p /app/data /app/config

# 面板监听端口
EXPOSE 8199

# 启动命令
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8199"]
