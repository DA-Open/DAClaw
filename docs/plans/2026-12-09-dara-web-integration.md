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

## 网页认证与信任边界

- **手动输入 Harness 访问令牌。** 正式工作区验证通过后，把明文 Bearer 保存在当前同源标签页的 `sessionStorage`（`daraos-harness-session`），并由客户端放入同源 `/api/harness` 请求的 `Authorization` 头。刷新同一标签页会恢复令牌并重新向服务端验证。用「在新窗口中打开」时，前端也会把当前 Bearer 复制到新窗口自己的 `sessionStorage`，网址不含令牌。退出成功会清除当前标签的令牌，恢复连接收到 401 时也会清除。网页退出不会撤销服务器已发的 Bearer，也不会清除其他窗口的副本。此认证按生效策略中的令牌摘要验证，网页没有单独的 Bearer 到期或撤销机制。需让已发令牌失效时，由部署方移除或轮换策略中的摘要并使新策略生效。独立 `/harness.html` 也有自己的同源标签页存储键 `daraos:harness:login`。 [正式工作区客户端](../../web/src/workspace/harnessClient.ts) · [登录与退出](../../web/src/workspace/HarnessWorkspace.tsx) · [Bearer 校验](../../src/harness/api/auth.py) · [独立 Harness 入口](../../web/src/harness/main.tsx)
- **飞书 OAuth 登录。** 启用后，飞书访问令牌只在服务端回调中用于核验用户身份。浏览器收到随机的 DaraOS 会话 Cookie `dara_web_session`，属性为 `HttpOnly`、`SameSite=Lax`，路径为 `/api/harness`。HTTPS 部署设置 `Secure`，本机回环 HTTP 开发例外。服务端私有 SQLite 保存随机会话值的摘要、账号和到期时间，有效期为 30 天。飞书 Cookie 认证的写请求及退出均检查同源；成功退出删除服务端当前会话并清除 Cookie，过期会话也不再被接受。有显式 `Authorization` 头时，业务 API 按 Bearer 验证。 [OAuth 会话与退出](../../src/harness/api/feishu_login.py) · [请求认证](../../src/harness/api/app.py)
- **记住本机配对。** 这条路径依赖部署显式接入本机回环预览的 `LoopbackPersonalSession`，由已核验本人会话生成 8 位、5 分钟内可用、限尝试的一次性配对码。兑换后浏览器持有 `HttpOnly`、`Secure`、`SameSite=Strict` 的 `dara_personal_session` Cookie，路径同为 `/api/harness`。本机 SQLite 保存会话摘要和到期时间，有效期为 90 天，成功从会话状态接口恢复时续期；退出时删除当前会话与 Cookie。浏览器不会收到中间件持有的本人 Bearer。现有显式 Bearer 请求优先，配对接口与依赖 Cookie 的写操作校验本机同源。 [本机配对实现](../../scripts/harness/local_personal_session.py)
- **同源脚本。** 能在应用同源页面执行的脚本可读取该标签的 `sessionStorage`。XSS、被篡改的依赖或以脚本方式加载的第三方代码都可能读出并带走手动 Bearer，继而在其权限范围内重放。两种 `HttpOnly` Cookie 对页面脚本隐藏会话值，但恶意同源脚本仍可让浏览器代发认证请求。生产环境优先启用飞书登录，避免加载不受信任的脚本，并限制手动 Bearer 的权限和发放范围。

OAuth 的 `login_flows` 和 `login_sessions` 在同一个启用登录的 API 所配置的 SQLite 文件。单实例使用本机持久磁盘。同一主机运行多个 API 进程时，让它们以同一服务账号访问同一份本地文件，使用相同的飞书应用、前端 origin 和账号映射。跨主机部署时，将 OAuth 登录、回调、注销及所有依赖该 Cookie 认证的 `/api/harness` 请求统一交给这一台登录 API。独立的节点本地数据库会把流程和登录态分开。当前实现没有跨主机的共享会话后端，请使用集中登录 API 拓扑并将数据目录留在本机文件系统。 [会话库拓扑与文件权限](../../src/harness/README.md#website-sign-in-with-feishu)

## 个人凭据密钥的备份与轮换

`DARAOS_HARNESS_ACTOR_MODEL_KEY` 是 32 字节随机密钥的 URL-safe Base64 编码。它同时保护 PostgreSQL `dialogue_profiles.model_envelope`（旧单配置和当前多配置模型）及 `dialogue_profiles.feishu_envelope`（账号机器人凭据和验证状态）。两类信封都使用 AES-GCM，按信封类型、`scope_id` 和 `actor_id` 绑定。给读取这些凭据的 API、Worker 和 Scheduler 注入同一个密钥。独立 Compose Scheduler 使用个人模型或账号机器人时，也须通过部署配置向该服务显式注入密钥。飞书 OAuth 登录用的独立应用凭据、SQLite 会话及部署级机器人环境变量有各自的存储。 [模型信封](../../src/harness/runtime/models/personal.py) · [机器人信封](../../src/harness/personal/feishu_bots.py)

1. 用密钥管理系统备份旧钥，记录其对应的 PostgreSQL 备份。限制两份备份的访问权限，密钥和密文备份分开保存。先在隔离副本验证能加载旧钥并解开两种信封。
2. 切换前暂停所有访问这些凭据的 API、Worker、Scheduler 和其他写入者，保留停写时的可恢复快照。运维离线处理两列的所有非空信封。用旧钥按原类型和账号认证数据解密，再用新钥、同一认证数据与每条信封新生成的随机 nonce 加密。保留原账号标识、配置、选中项和验证状态，明文仅在受控迁移进程的内存中处理。一个信封校验失败就停止切换。数据库替换应原子提交。
3. 对照迁移前后两列的账号与非空条目数，用新钥验证每条信封可解且内容一致。新密文全部准备好后，统一切换服务密钥，验证读取模型配置和机器人状态后恢复业务。如果失败，停止服务并一起恢复原数据库快照和旧钥，再用旧钥复验。保留配对备份直到回退窗口结束。

当前版本读取单一密钥，信封无密钥版本标识，未提供后台自动轮换或双钥过渡。恢复旧钥与匹配的密文即可恢复读取。旧钥无法找回时，旧密文无法恢复。个人模型可以用 `DELETE /me/model` 清除当前账号不可解的整个模型信封，再重新配置。账号机器人没有对应的自助清除入口，需由管理员恢复备份，或在备份后离线重置受影响账号的机器人信封，再由本人重新添加和验证。

## 个人模型探测限制

- `POST /me/model/list` 向供应商发出 `GET /models`，出站总超时 20 秒。共用的连接校验 `POST /me/model/check` 与 `POST /me/model/profiles/{profile_id}/check` 发出一次限定输出为 24 tokens 的 Chat Completions 请求，出站总超时 40 秒，HTTPX 各网络阶段超时配置为 25 秒。两条出站路径的成功响应读取解压后最多 1 MiB。连接校验解析部分供应商错误详情时最多读取 16 KiB。出站预算包含当次地址解析。请求保持公网 HTTPS 地址检查、固定已校验 IP 及原主机名的 TLS 校验。 [个人模型传输](../../src/harness/runtime/models/personal.py)
- 上述三个入口的探测尝试按已认证的 `(scope_id, actor_id)` 共用每 60 秒滚动 6 次额度。额度在调用供应商前扣除，并发请求也共用。超额返回 HTTP 429、以秒为单位的 `Retry-After` 和可重试提示。额度保存在单个 API 应用实例内，各副本独立计数，重启后重新计数。部署多个 API 副本仍要保证账号全局额度时，把这三个入口统一路由到单个 API 实例，或在共享入口按已验证的账号身份追加统一限额。 [探测入口与限额](../../src/harness/api/account.py)

## 部署选项

- Feishu OAuth 和机器人私聊投递各有独立配置。OAuth 需要所属应用、允许的回调地址和私有持久存储，兼容按管理员已核验的映射登录旧账号。机器人投递需 Scheduler 心跳、当前人的收件验证与派发授权。联调默认关闭外发。证据应区分 API 接受、站内消息和本人实际收件。 [登录、机器人与安全配置](../../src/harness/README.md)
- 个人模型支持可选的公网 DNS 代理兼容名单 `DARAOS_HARNESS_MODEL_PUBLIC_DNS_HOSTS`。缺省为空。只有名单中的准确主机名且本地 DNS 全部返回代理映射网段时才使用独立 HTTPS 解析。公网地址限制和原域名 TLS 校验仍生效。
- 公共网页搜索可选 Tavily 部署凭据，并支持现有无需密钥的搜索服务。查询与目标页面均受运行时权限、地址和时间预算限制。论文监测保留 arXiv 等已配置来源。
- 分进程运行时，给 API、Worker 和 Scheduler 使用一致的数据库、策略及必要持久路径。Compose 采用隔离解析器、数据挂载和各进程各自的凭据范围，请按该部署方式检查授权和健康状态。 [Harness 配置与生产启动](../../src/harness/README.md)
