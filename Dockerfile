# Cat MCP Server — 公网部署容器镜像
#
# 多阶段构建：builder 构建并安装到独立前缀 → 运行阶段仅复制安装结果
# 运行阶段基于 python:3.12-slim（非 distroless），以专用非 root 用户运行
# 配置：TOML 文件（默认 /etc/cat/config.toml，参见 config.example.toml），
#       监听地址取自配置项 [server].listen，代码不读取 CAT_* 环境变量
# 依据: CAT-34

# ---- Build stage ----
FROM python:3.12-slim AS builder

WORKDIR /build

# 复制项目并以非 editable 方式安装到 /install 前缀
COPY pyproject.toml README.md ./
COPY src/ ./src/

RUN pip install --no-cache-dir --prefix=/install .

# ---- Run stage ----
FROM python:3.12-slim

# 安全：创建专用非 root 用户（UID 1001）
RUN groupadd --gid 1001 cat && \
    useradd --uid 1001 --gid cat --shell /sbin/nologin --no-create-home cat

# cat_git_* 只读工具需要 git 可执行文件（slim 基础镜像不含）
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

# 创建数据目录（SQLite 状态库，默认 /var/lib/cat/state.db）
RUN mkdir -p /var/lib/cat && chown cat:cat /var/lib/cat

# 仅复制已安装的包与入口脚本（无源码、无 editable 引用）
COPY --from=builder /install /usr/local

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# 健康检查：探测无鉴权的 /health（端口须与配置 [server].listen 一致，默认 8765）
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=3)"]

# 安全加固（drop capabilities、no-new-privileges、只读根文件系统）
# 在 docker-compose 或 k8s securityContext 中配置

USER cat:cat

# 仅声明端口；不要用 -p 发布到宿主机，由同一内部网络中的 Caddy 访问
EXPOSE 8765

ENTRYPOINT ["cat-mcp"]
CMD ["--config", "/etc/cat/config.toml"]
