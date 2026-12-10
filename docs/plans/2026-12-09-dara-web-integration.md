# DaraOS 正式 Web 联网部署

默认入口 `/` 使用已认证的 Harness 工作区。设置 `VITE_DARA_HARNESS=0` 可构建独立浏览器演示，演示数据保存在本机。产品功能和复验入口见[交接清单](2026-12-10-web-coverage-handoff.md)。

## 本机联调

1. 准备独立的 PostgreSQL 16、Harness 策略 YAML、产物目录和数据版本目录。使用获准的个人测试账号及合成表。Bearer 策略只保存令牌摘要。按 [Harness 部署说明](../../src/harness/README.md) 准备测试用户、数据权限和所需的模型授权。
2. 配置 `DARAOS_HARNESS_DATABASE_DSN`、`DARAOS_HARNESS_POLICY_FILE`、`DARAOS_HARNESS_ARTIFACT_ROOT`、`DARAOS_HARNESS_DATA_VERSION_ROOT`。API、Worker 和需要投递的 Scheduler 共享稳定的 `DARAOS_HARNESS_ACTOR_MODEL_KEY`（32 字节随机值的 URL-safe Base64）。对已有部署，复用原密钥和持久目录。在改动数据库前备份并在副本上验证。
3. 从仓库根目录运行以下命令。启用部署模型、工具和数据权限后，给 API 命令加 `--model-config /path/to/model.yaml`。仅提供个人模型的运行方式适合文本对话，数据专家及部分后台任务仍需部署能力。

```bash
uv venv --python 3.11
source .venv/bin/activate
uv pip install -e '.[harness,dev]'
uv pip install 'pandas>=1.5,<3' 'openpyxl>=3.1,<4'
export PYTHONPATH=src
python -m harness.storage.migrate upgrade
python -m harness.storage.migrate current
python -m harness.api --with-worker --with-scheduler --port 8190
```

PowerShell 使用 `uv pip install -p .venv/Scripts/python.exe -e '.[harness,dev]'` 安装到项目环境，执行命令前用 `$env:PYTHONPATH = 'src'` 设置模块路径。指定同一个 Python 安装数据依赖和执行命令。

4. 在另一个终端启动正式 Web，再从浏览器登录。

```bash
cd web
npm ci
DARA_HARNESS_API_TARGET=http://127.0.0.1:8190 npm run dev -- --host 127.0.0.1 --port 5187 --strictPort
npm run build
npm run build:harness
```

PowerShell 启动前用 `$env:DARA_HARNESS_API_TARGET = 'http://127.0.0.1:8190'`。本地正式入口为 `http://127.0.0.1:5187/`。生产反向代理需分流 SPA 与 `/api/harness`。Harness 镜像保留独立的 `/harness.html`。旧实验前端的 `/api/da` 和 `/api/lb` 仍可经其独立部署访问。

## 部署选项

- Feishu OAuth 和机器人私聊投递各有独立配置。OAuth 需要所属应用、允许的回调地址和私有持久存储，兼容按管理员已核验的映射登录旧账号。机器人投递需 Scheduler 心跳、当前人的收件验证与派发授权。联调默认关闭外发。证据应区分 API 接受、站内消息和本人实际收件。 [登录、机器人与安全配置](../../src/harness/README.md)
- 个人模型支持可选的公网 DNS 代理兼容名单 `DARAOS_HARNESS_MODEL_PUBLIC_DNS_HOSTS`。缺省为空。只有名单中的准确主机名且本地 DNS 全部返回代理映射网段时才使用独立 HTTPS 解析。公网地址限制和原域名 TLS 校验仍生效。
- 公共网页搜索可选 Tavily 部署凭据，并支持现有无需密钥的搜索服务。查询与目标页面均受运行时权限、地址和时间预算限制。论文监测保留 arXiv 等已配置来源。
- 分进程运行时，给 API、Worker 和 Scheduler 使用一致的数据库、策略及必要持久路径。Compose 采用隔离解析器、数据挂载和各进程各自的凭据范围，请按该部署方式检查授权和健康状态。 [Harness 配置与生产启动](../../src/harness/README.md)
