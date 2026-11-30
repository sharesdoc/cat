# CAT-34 / CAT-35 容器部署实测记录（2026-11-30）

环境：macOS arm64，Docker Desktop（Engine 20.10.24，Compose v2.17.2），本机架构 linux/arm64。
方法：真实构建镜像，用临时目录里的 compose 副本（端口仅绑 127.0.0.1:18080，另起一个本地 IdP 容器提供 JWKS）起栈，再用真实 MCP 客户端（带 RS256 JWT）调用工具。测试后全部清理。

## 一、实测中发现并修复的问题

| # | 现象 | 根因 | 修复 |
|---|------|------|------|
| 1 | 容器启动即崩溃（ModuleNotFoundError: pathspec） | pyproject.toml 未声明运行依赖 pathspec | pyproject.toml 增加 pathspec |
| 2 | 同上类问题：JWT 校验与编码检测依赖缺失 | 代码 import 了 jwt（含 cryptography）、chardet，但未声明；此前仅靠宿主机 conda 环境碰巧有 | 增加 pyjwt[crypto]、chardet；实测 cat_read_file 由 UNSUPPORTED_ENCODING 恢复正常 |
| 3 | cat_git_status 在容器内不可用 | python:3.12-slim 不含 git | Dockerfile 运行阶段安装 git（实测 git 2.47.3，cat_git_status 返回正常） |
| 4 | internal 网络与 JWKS 冲突（设计缺陷，文档未说明） | internal: true 禁止出网，而令牌校验要访问 issuer 的 JWKS，公网 IdP 会全部校验失败 | docker-compose.yml 头部注释、README.md、README.zh-CN.md 说明两种方案：IdP 入 internal 网络（实测可行），或额外出网网络并防火墙限制 |
| 5 | pids 限制缺失；Caddy 无资源限制、无 no-new-privileges | compose 未配置 | cat-mcp 与 caddy 加 pids_limit: 256；Caddy 加 cpus 1 / memory 256M / no-new-privileges；已 inspect 验证生效 |

说明：依赖缺失（1、2）不是容器特有问题，裸机 pip 安装同样会缺，属于打包缺陷。

## 二、验证项与结果

构建：`docker build -t cat-mcp:test .` 通过（修复上述依赖后）。
启动：`docker compose -f docker-compose.yml -f idp.yml -p cattest up -d`，cat-mcp 状态 healthy，Caddy 随后启动。

| 项目 | 命令 | 结果摘要 | 结论 |
|------|------|----------|------|
| 非 root | `docker exec cat-mcp id` | uid=1001(cat) gid=1001 | 通过 |
| 根文件系统只读 | `touch /x`、`touch /usr/local/x` | Read-only file system；/tmp、/var/lib/cat 可写 | 通过 |
| cap_drop | `docker inspect`；`/proc/1/status` | CapDrop=[ALL]；CapEff/CapPrm/CapBnd 全 0；no-new-privileges 生效 | 通过 |
| 后端端口未发布 | inspect Ports；宿主 curl 127.0.0.1:8765 | Ports={}；宿主连接失败 | 通过 |
| Caddy 到后端链路 | `curl http://127.0.0.1:18080/health` | ok [200] | 通过（用 :80 测试配置，见下） |
| 无令牌访问 /mcp | `curl -X POST /mcp` | 401 unauthorized | 通过 |
| 错误 audience 令牌 | MCP 客户端 | 被拒，日志 Token audience mismatch | 通过 |
| 无令牌的 MCP 客户端 | MCP 客户端 | 被拒（ExceptionGroup/401） | 通过 |
| 容器无法出网 | 容器内 urllib 访问 1.1.1.1、example.com | 超时 / DNS 解析失败 | 通过 |
| internal 网络 | `docker network inspect` | internal=true | 通过 |
| 资源限制 | inspect | cat-mcp Memory=512MiB、NanoCpus=2e9、PidsLimit=256；caddy 256MiB、1 核、256 pids | 通过 |
| 挂载范围外不可见 | 容器内 ls /srv/cat/projects、/Users | 只有 demo-app、demo-lib；宿主 /Users 不存在；无 docker.sock | 通过 |
| 只读挂载 | 容器内向 demo-lib 写文件 | Read-only file system | 通过 |
| 读写挂载 | 容器内向 demo-app 写文件 | 成功 | 通过 |
| 工具实调：列表 | cat_list_projects（经 Caddy，带 JWT） | 返回 demo-app(read,write)、demo-lib(read) | 通过 |
| 工具实调：读 | cat_open_workspace + cat_read_file | 返回 "hello app" | 通过 |
| 工具实调：写 | cat_write_file 写 demo-app | ok，宿主侧文件落盘 | 通过 |
| 只读工程写入被拒 | cat_write_file 写 demo-lib | FORBIDDEN | 通过 |
| 路径越界 | path=../outside/secret.txt | PATH_OUT_OF_BOUNDS | 通过 |
| 绝对路径 | path=/etc/passwd | INVALID_PATH | 通过 |
| git 工具 | cat_git_status（demo-lib 初始化仓库） | branch=main，clean | 通过 |
| 状态持久化 | `ls /var/lib/cat` | state.db 存在于命名卷 | 通过 |
| 修复后重启 | 应用 pids/Caddy 限制后重新 up | 全部仍通过 | 通过 |
| amd64 | `docker buildx build --platform linux/amd64 --load` | 构建成功；容器内 platform.machine()=x86_64，import cat_mcp 及依赖成功（QEMU 模拟） | 构建与导入通过；未做完整栈运行 |

测试用的配置要点：config.toml 为 listen=0.0.0.0:8765、require_auth=true、issuer=http://idp:8000（idp 为临时容器，用 python http.server 提供 /.well-known/jwks.json，位于 internal 网络）；Caddyfile 副本把站点地址改为 `:80`（避免域名与证书申请，不外联）；compose 副本去掉 build、端口改绑 127.0.0.1:18080。

## 三、未验证 / 局限

- systemd（cat-mcp.service）：macOS 无法实测，未验证。
- Caddy 自动 TLS 与真实域名：未验证（仅测 :80 明文）。生产 443 证书申请需 edge 网络出网，本次不涉及。
- amd64 完整栈运行：仅验证构建与依赖导入，未完整起栈压测。
- 令牌过期、签名错误、JWKS 轮换等细分场景：未做（单元测试另有覆盖）。
- internal 网络下 IdP 为公网地址时的失败行为：依据网络隔离实测（容器无法出网）与代码 fail-closed 推断，未单独构造该场景。
- 压测、渗透、逃逸测试：不在本次范围。
- Docker Desktop 在 macOS 上运行于虚拟机，Linux 原生主机的 cgroup/网络行为可能略有差异。

## 四、清理

已执行 `docker compose -p cattest down -v`、`docker rmi cat-mcp:test cat-mcp:test-amd64`，并删除临时目录与临时客户端脚本；未触碰其他容器与镜像。清理后无 cattest 相关容器、卷、网络残留。

## 五、回归

全量 pytest：318 passed。
