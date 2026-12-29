# V1.3 公网 HTTPS 部署与客户端发布说明

本目录仅包含部署配置模板与发布构建脚本，不含任何真实域名、密钥、管理令牌或内网 IP。所有配置与命令中的域名、隧道 ID、证书路径均为占位符，实施时替换。

## 1. 拓扑与已拍板决策

- **D-01 = Cloudflare Tunnel（主线）**：本机 `cloudflared` 主动出连，Cloudflare 边缘终止 TLS 并按 `ingress` 白名单转发；本机**不开放任何入站端口**，不需要公网 IP、端口映射或 DDNS。
- **服务端绑定保持不变**：`启动服务端.bat` 中的 `uvicorn server.app:app --host 127.0.0.1 --port 29371` 不得改为 `0.0.0.0`，也不得把 29371 映射到公网。
- **FR-02 管理面隔离**：公网仅放行 `/health` 与 `/v1/.*`；`/admin`、`/admin/keys`、`/admin/keys/delete`、`/admin/keys/renew`、`/admin/keys/freeze`、`/admin/keys/unfreeze` 及其余路径一律 404；不泄露后端版本头；`X-Admin-Token` 绝不经过隧道。服务端另对携带 `Cf-Ray` 头的 `/admin*` 请求直接返回 404 作为纵深防御。
- **可选方案**：`deploy/Caddyfile`（模板 A）与 `deploy/nginx.conf`（模板 B）与 V1.3 §4.1.3 / §4.1.4 对齐，作为 D-01 的备选反代模板保留。

## 2. Cloudflare Tunnel 申请与启动

1. 准备自有域名并接入 Cloudflare，在 Dashboard 的 SSL/TLS 设置中开启 **Always Use HTTPS**（公网入口只允许 HTTPS，禁止明文 HTTP 传输 `X-License-Key` 与 `/v1/auth/verify` 请求体）。
2. 安装 `cloudflared`，执行登录：`cloudflared tunnel login`。
3. 创建隧道：`cloudflared tunnel create <TUNNEL_ID_OR_NAME>`，记录输出的隧道 ID 与 credentials JSON 文件路径。
4. 复制 `deploy/cloudflared/config.yml` 到实际部署位置，替换以下占位符（**不要提交替换后的真实文件**）：
   - `<TUNNEL_ID_OR_NAME>` → 隧道 UUID 或名称
   - `<PATH_TO_CREDENTIALS_JSON>` → credentials JSON 的绝对路径
   - `example.yourdomain.com` → 你自己的公网主机名
5. 配置 DNS 路由：`cloudflared tunnel route dns <TUNNEL_ID_OR_NAME> <YOUR_PUBLIC_HOSTNAME>`（CNAME 指向隧道）。
6. 启动隧道：`cloudflared tunnel --config <PATH_TO_CONFIG>/config.yml run`（生产环境建议以服务方式常驻并配置崩溃自启）。
   **Windows 服务常驻注意**：`cloudflared service install` 后服务以 `LocalSystem` 运行，其 `%USERPROFILE%` 为 `C:\Windows\System32\config\systemprofile`，默认读取 `C:\Windows\System32\config\systemprofile\.cloudflared\config.yml`（不是 `%ProgramData%\cloudflared\config.yml`）。若只把 `config.yml` 放进该目录而其中的 `credentials-file` 仍指向别处，服务会每 20 秒重启循环、公网 502；**推荐显式修改服务注册表 `ImagePath` 并指向已验证可用的配置**：
   ```bat
   reg add "HKLM\SYSTEM\CurrentControlSet\Services\Cloudflared" /v ImagePath /t REG_SZ /d "\"C:\absolute\path\cloudflared.exe\" --config=\"C:\absolute\path\config.yml\" tunnel run" /f & net start cloudflared
   ```
   路径必须用绝对路径（不要写 `%LOCALAPPDATA%`，LocalSystem 会展开到 systemprofile）。修改后以 `cloudflared tunnel info <TUNNEL_NAME>` 出现 4 条 active connection 且公网 `/health` 200 为准。
7. 路径白名单位于 `ingress`，顺序不可颠倒（`cloudflared` 的 `path` 是**非锚定 Go 正则**，不是 glob，必须用 `^`/`$` 锚定；`/v1/*` 会误匹配 `/admin/v1/keys`）：
   1. `path: ^/health$` → `http://127.0.0.1:29371`
   2. `path: ^/v1/.*$` → `http://127.0.0.1:29371`
   3. 该 hostname 兜底 `http_status:404`（拦截 `/admin`、`/admin/*` 与任意其它路径）
   4. 全局兜底 `http_status:404`
   替换占位域名后，先用 `cloudflared tunnel --config <PATH_TO_CONFIG>/config.yml ingress validate` 与 `cloudflared tunnel --config <PATH_TO_CONFIG>/config.yml ingress rule https://<YOUR_PUBLIC_HOSTNAME>/admin/keys` 验证路由命中 404。
   `cloudflared` ingress **不支持**增删请求/响应头；如需显式移除 `Server` / `X-Powered-By`，请在 Cloudflare Dashboard 的 Rules → Transform Rules 中配置（Cloudflare 边缘通常也会替换 `Server`）。`X-Admin-Token` 不经隧道，服务端对携带 `Cf-Ray` 的 `/admin*` 请求一律 404。
8. 上线前验收（在外部网络执行，域名替换为实际主机名）：
   - `curl -I https://<YOUR_PUBLIC_HOSTNAME>/health` → 可达，响应头无后端版本信息；
   - `/v1/auth/verify`、`/v1/analyze`、`/v1/quota` 走一轮真实业务流程；
   - `GET`/`POST` 探测 `/admin`、`/admin/keys`、`/admin/keys/delete`、`/admin/keys/renew` 及任意其它路径 → 全部 404/403，无管理页 HTML、无版本头；
   - 抓包确认公网请求中不含 `X-Admin-Token`。

## 3. 服务端配置与限流建议初值

- `server.env` 由 `deploy/server_daemon.py` 统一加载：登录自启 `Startup\WTA-Server.cmd` 与手动启停 `deploy/server_ctl.py` 均使用 `pythonw.exe` + `DETACHED_PROCESS|CREATE_NEW_PROCESS_GROUP|CREATE_NO_WINDOW` 无控制台启动，日志落 `logs/server.log`，桌面不会出现黑色终端窗口。
- `SERVER_NO_BROWSER=1`：避免每次启动服务端自动弹出本机管理页。
- `SERVER_ADMIN_TOKEN`：仅用于本机回环浏览器 `http://127.0.0.1:29371/admin` 的签发/列表/删除/续费/冻结/解冻管理，令牌只存浏览器 `sessionStorage`，不进代码仓库、日志、隧道或客户端分发包；请及时轮换，切勿外发。
- 授权查询防滥用：`/v1/auth/verify` 每密钥每小时 10 次正常查询（每次实时读库返回最新剩余额度）；第 11～13 次返回「请不要恶意查询，有封号风险」并自动冻结；冻结后 3 次返回「请联系管理员解冻」，之后该密钥的所有请求均不再收到任何响应。管理员可在管理页「解冻」恢复并清零计数。
- `SERVER_UPSTREAM_PROXY` 保持默认直连；反代/隧道目标显式指向 `127.0.0.1:29371`。
- FR-03 限流建议初值（**建议初值，实施后按实测调整，非已验证值**）：
  - `SERVER_TENANT_MAX_CONCURRENCY=2`（每租户并发上限）
  - `SERVER_TENANT_RATE_PER_SEC=1.0`（每租户速率）
  - `SERVER_TENANT_BURST=2`（每租户突发）
  - `SERVER_GLOBAL_MAX_CONCURRENCY=8`（全局并发上限）
- 请求体上限（`20m` / `20MB`）与读超时（`75s`）均为建议初值，需按真实截图组合与 `SERVER_TIMEOUT`（默认 60 s）实测后定稿。

## 4. 可选 Caddy / Nginx 模板

- `deploy/Caddyfile`：`header -Server` 隐藏版本头，`@admin` 显式 404，`@allowed` 仅 `/health` 与 `/v1/*`，其余 404；自动续期 TLS。
- `deploy/nginx.conf`：`server_tokens off` + `proxy_hide_header Server/X-Powered-By`，`location ~ ^/admin(/|$)` 返回 404，仅 `/health` 与 `/v1/*` 反代到 `127.0.0.1:29371`，80 端口仅 301 跳转 HTTPS。
- 两个模板均只含占位域名 `example.yourdomain.com` 与证书路径占位；部署时替换证书路径与域名，并复核公网 `/admin*` 拒绝与版本头隐藏。

## 5. D-02：构建时注入公网 HTTPS 地址

- 注入载体固定为 `app/release_url.py`，内容**只有一行**：`RELEASE_SERVICE_URL = "<PUBLIC_SERVICE_URL>"`（UTF-8、纯 ASCII、无其它逻辑）。
- 该文件是**构建生成物**，不入源码版本管理；由 `deploy/build_release.py` 构建时写入，可用 `--clean-release-url` 清理（仅当内容与生成格式一致时才会删除）。
- 地址校验：`https://` 开头、主机非空、纯 ASCII、无空白/引号/控制字符、无内嵌凭据/查询串/片段；非法地址直接报错退出。
- 发布打包前强制校验已注入合法 `PUBLIC_SERVICE_URL`，未注入或非法则拒绝构建。客户端「服务地址」栏仍保留可编辑能力，换域名需重新打包。

## 6. D-04：发布构建命令

### 环境准备

```bat
.venv\Scripts\pip install -r requirements.txt pyinstaller
```

安装包路径需要 Inno Setup 6（`ISCC.exe`，脚本自动检测或用 `--iscc` 指定）。代码签名需要 Windows SDK `signtool.exe`、Authenticode `.pfx` 证书与 RFC 3161 时间戳服务。缺工具时脚本如实报错，不会伪造成功。

### 校验（只读，不写任何文件/产物）

```bat
.venv\Scripts\python.exe deploy\build_release.py --check --service-url https://example.yourdomain.com
```

### zip 绿色包 / 安装包 / 两者

```bat
.venv\Scripts\python.exe deploy\build_release.py --format zip --service-url https://example.yourdomain.com
.venv\Scripts\python.exe deploy\build_release.py --format installer --service-url https://example.yourdomain.com
.venv\Scripts\python.exe deploy\build_release.py --format both --service-url https://example.yourdomain.com
```

也可设置会话级环境变量 `PUBLIC_SERVICE_URL` 代替 `--service-url`。产物默认输出到 `dist/release/`：`AIWrittenTestAssist-1.3.0-portable.zip`（绿色包）与 `AIWrittenTestAssist-1.3.0-Setup.exe`（安装包）。

### 代码签名（发布版）

在当前构建会话临时设置环境变量（**不要写入脚本、仓库或日志**）：

```bat
set "SIGNTOOL_PATH=<PATH_TO_SIGNTOOL.EXE>"
set "PFX_PATH=<PATH_TO_CERT.PFX>"
set "PFX_PASSWORD=<PFX_PASSWORD>"
set "TIMESTAMP_URL=<RFC3161_TIMESTAMP_URL>"
.venv\Scripts\python.exe deploy\build_release.py --format both --sign --service-url https://example.yourdomain.com
```

`--sign` 调用 `deploy/sign_client.bat` 对客户端 exe（zip 打包前）与安装包 exe 做 SHA-256 Authenticode 签名并加盖时间戳；缺工具/证书/密码明确失败。非 `--sign` 模式打印醒目「UNSIGNED BUILD」警告。Authenticode 不直接作用于 zip 容器本身，zip 内的客户端 exe 已签名。

### 安全黑名单与分发注意事项

- 构建脚本对 PyInstaller 输出做显式清单过滤并打印 `[EXCLUDED]`，禁止包含：`server.env`、`config.json`、`data/`、`logs/`、`tests/`、`server/`、`*.db`、`*.log`、`*.pyc`、`__pycache__`、`.venv`、证书/私钥文件及常见明文密钥模式。
- 分发包只含客户端；禁止附带 `server.env`、真实授权密钥、`SERVER_ADMIN_TOKEN`、`DEEPSEEK_API_KEY` 或任何服务端数据。
- zip 绿色包解压后运行 `AIWrittenTestAssist.exe`；安装包提供开始菜单与卸载入口，无需管理员权限（每用户安装）。
- 上线专项实测：Windows 隐身（`SetWindowDisplayAffinity`）、全局热键（`RegisterHotKey`）、mss 截图、DPAPI 密钥落盘；客户端在系统代理/TUN 开启与关闭两种环境下均可连通公网 HTTPS 地址。
- 回滚只需停用隧道/撤掉 DNS；服务端仍只监听 `127.0.0.1:29371`，立即回到本机回环形态。
