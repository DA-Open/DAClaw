# DaraOS 的 Windows 桌面壳

桌面壳启动现有的本人版 React 页面与 V1-A 本机 Python 桥。常驻 API、账号与项目仍由原服务负责。

## 安装版与同机网页共用飞书账号

适用于网页、API 和桌面端都在同一台电脑、同一系统用户下的个人部署。先配置网页飞书登录和唯一的账号绑定，API 只监听 `127.0.0.1`，启用 `remote_local_folders`。两端都使用现有网页服务的账号、数据库、Worker 和模型配置。App 通过系统浏览器让用户确认，授权有效期 30 天，可在「设置 → 个人信息」退出桌面登录。网页不能创建评测、选本机目录或写回原件。

部署程序可在创建 API 时调用 `scripts.harness.desktop_site.configure_local_site(login, entries, runtime, api_origin)`，把返回的认证器和同一个 `login` 传给 `create_app`。也可在安装时一次调用 `enroll(runtime, owner, web_origin, api_origin)`，将返回的摘要设为 API 服务的 `DARAOS_LOGIN_DESKTOP_DIGEST`。两个地址使用各自的 `http://127.0.0.1:端口`。安装必须在桌面用户身份下运行。桌面数据目录传绝对路径，Windows 默认为 `%LOCALAPPDATA%\DaraOS-Desktop\runtime`，macOS 为 `~/Library/Application Support/DaraOS-Desktop/runtime`。

安装信息 `desktop-site.json` 仅保存在该用户的运行目录，禁止打入安装包或提交仓库。已配置的共享模式在服务不可用时提示重试，不会转到其他账号。未登记的安装仍保留原本的独立模式。切换前请关闭 App，备份两端数据。旧本机数据库和目录授权不会自动并入飞书账号。

「新建评测」默认选择当前账号模型，可以改选另一份配置和推理强度。只有确认用量后才发起推理。账号服务沿用聊天的 Chat Completions 接口，模型须支持所选推理强度。账号密钥留在服务端，求解进程只获得本题的临时调用权限。运行前或逐题调用时配置发生变更，需要重新确认。已配置的环境模型仍可单独选择，使用原预设的 Responses 接口。对比成绩时请核对模型、接口与强度。

## 试跑

需要 Windows x64、Node.js 22.12 或更高版本，以及已可运行 Harness 的 Python 环境。从仓库根目录构建。

```powershell
npm --prefix web run build
npm --prefix desktop ci
npm --prefix desktop test
npm --prefix desktop start -- --config 'C:\DaraTrial\desktop.json'
```

将配置保存为当前 Windows 用户的私有文件，替换以下所有示例目录、账号和 API 地址。Python 环境需能从 `cwd` 导入 `scripts.harness.remote_folder_bridge` 和 `harness`。源码开发环境可按已有 Harness 安装方式设置 `PYTHONPATH`。

```json
{
  "origin": "http://127.0.0.1:8190",
  "userData": "C:/DaraTrial/profile",
  "notifications": false,
  "python": {
    "executable": "C:/Env/dara/Scripts/python.exe",
    "cwd": "C:/Checkout/DAClaw",
    "argv": [
      "-m", "scripts.harness.remote_folder_bridge",
      "--upstream", "https://api.example.org",
      "--scope", "my-scope", "--actor", "my-account",
      "--state-dir", "C:/DaraTrial/bridge-state",
      "--web-dist", "C:/Checkout/DAClaw/daclaw_cli/web_dist",
      "--port", "8190"
    ]
  }
}
```

远端 API 使用可信 HTTPS。本机合成测试可用字面地址 `127.0.0.1`。壳只在对应 Python 子进程以本轮 nonce 证明 HTTP 就绪后载入该 loopback 页面。固定端口与专用 Chromium profile 支持稳定登录。已受信的远端桥在变更字面回环端口后可使用原私有安装状态读取已有目录授权，桌面可能需要重新登录。Python CLI 的长参数支持成对形式及 `--scope=my-scope` 形式。同一 profile 的第二次启动聚焦原窗口。支持 `--conversation ID` 及可选的 `--message ID` 打开已授权的原会话。

首次登录时，可以主动勾选「在此桌面保持登录」。Electron 主进程向同一 Python 桥复核令牌和所配置的账号，然后通过 Windows DPAPI 加密保存。普通进程退出后可再次核验和恢复。在「个人设置 → 切换账号」移除该登录。一个桌面配置只连接所指定的一个服务端账号。使用其他账号时，退出应用后用对应账号的独立配置、桥状态目录和 Electron profile 重新启动。浏览器入口继续使用自己的会话行为。

如果开启本机写入，`--state-dir` 下的私有操作目录与项目原文件必须在同一磁盘卷。跨卷时仍然可用原预览，原件修改会显示同卷要求。使用其他卷的写入按相应私有状态目录在独立配置启动并明确授权。

## 通知和离线

设置 `notifications: true` 后，在已打开的会话收到新提醒或成功回复且桌面窗口无焦点时，可发送系统通知。通知只显示通用文案，点击回到原会话和消息。Windows 原生通知需在受信安装阶段正确登记 `com.daraos.desktop` 的开始菜单快捷方式和系统通知激活信息。这个免安装试包可验证会话定位，系统通知展示仍需在完成登记的环境验收。

本机桥接退出或页面加载失败时，应用会显示可重试的本机连接提示。常驻服务断开时，现有页面显示 API 连接状态。窗口关闭会通知同一 Python 子进程退出，必要时有界回收。诊断或自动测试可加 `hidden: true`，该模式会禁止真实桌面通知。

## 试包、更新与回退

```powershell
npm --prefix desktop run pack:win -- 'C:\DaraTrial\shell-new'
& 'C:\DaraTrial\shell-new\DaraOS.exe' --config 'C:\DaraTrial\desktop.json'
```

试包是可解压运行的 Electron 壳和 Windows 运行时，Python 环境、同版桥接代码和 React 构建按配置路径提供。Electron 版本由 lockfile 固定。未配置更新源时，可在新目录生成试包，退出旧窗口后用新目录启动。保留旧目录、上一版 Python 桥与对应 React 构建可一并回退。也可直接从浏览器访问独立启动的既有回环页面。

安装版从「设置 → 版本」查看当前版本并主动选择「检查更新」。启动后保持待检查状态。发现新版时，发布说明和退出重启提示会在同一页面展示。可选择「暂不更新」或「一键更新」。确认后才下载并验证安装包。应用退出本机服务并等待原映像释放后，安装器按 Windows 当前用户已登记的安装位置静默升级，沿用原数据与快捷方式选项，再启动已登记的新版本。手动打开安装包仍显示安装向导。安装失败时会尝试重开原版本，错误可在版本页查看。没有配置更新源的构建不会发出更新请求。

普通网页的「检查更新」只读取同源站点的发布元数据。发现站点构建变化时，可在保存正在编辑的内容后选择「刷新加载」或「暂不更新」。从安装版配对的本机浏览器，通过桌面设置更新应用。

### 更新通道配置

统一发布的 Windows 安装包默认内置 DaraOS GitHub 通道的公钥。用户主动检查时，桌面验证公开 `daraos-updates` 分支的 `stable.json` 签名，再从对应 GitHub Release 获取签名清单指定的安装包。发布渠道暂时没有正式版本时，版本页会直接显示该状态。自动构建默认只保留制品，只有通过保护规则并显式配置分发的产品标签可触发发布。

隔离试验或自建分发可给打包器提供不同的构建配置。静态测试源配置接受下表中的字段。

| 字段 | 约束 |
| --- | --- |
| feed_url | 受信 HTTPS 静态目录，用斜杠结尾，不含账号、密码、查询或片段。 |
| public_key | Ed25519 SPKI PEM 公钥。签名私钥需在打包器之外保管。 |
| allow_loopback_http | 仅隔离测试可设为 true，允许字面地址 127.0.0.1 的 HTTP 源。 |

目录提供 release-manifest.json、release-manifest.sig 和实际安装包。清单以 UTF-8 编码并按原始文件字节签名，分离签名文件为 Ed25519 的标准 Base64。清单包含 version、commit、architecture、api_compat、pg_schema、issued_at、expires_at、asset，可选 notes。asset 包含 name、bytes 和 sha256。安装包名须为 DaraOS-Setup.exe 或 DaraOS-Setup-<版本标识>.exe。时间使用 UTC，并限制有效期最多 30 天。只有结构、架构、API 兼容级别、PG 迁移标识和当前客户端版本校验通过后才提示。检查拒绝比本机当前版本或可信通道历史最高版本更低的更新，也拒绝已观察版本重新绑定不同安装包。首版仅允许同 API 兼容级别、同 PG 迁移标识的更新。

更新通道的 Ed25519 签名验证的是清单和其中的安装包摘要。Windows 发布者和系统信任提示由 Authenticode 决定。测试公钥和回环配置仅用于临时验证。

Electron 的相关要求见[桌面应用安全](https://www.electronjs.org/docs/latest/tutorial/security)、[Windows 通知](https://www.electronjs.org/docs/latest/tutorial/notifications#platform-considerations)和[本机凭据加密](https://www.electronjs.org/docs/latest/api/safe-storage)。
