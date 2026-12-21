# 登录门禁设计（Login Gate）

日期：2026-12-21
状态：设计确认，待实现

## 1. 目标与范围

为 WebUI 增加一道密码门禁：首次访问要求设置密码，之后输入密码进入。

已确认的决策：

| 决策点 | 选择 |
| --- | --- |
| 保护范围 | 全部入口：本机 UI + 局域网 WebUI/API 都要密码，服务端统一校验，前端无法绕过 |
| 会话有效期 | 记住 7 天（localStorage + 7 天过期） |
| 密码存储 | 独立文件 `auth.json` + scrypt 哈希，绝不存明文 |
| 错误锁定 | 服务端内存、按客户端 IP 计数；3 次错误锁 60s，到期重新累计 |
| 忘记密码 | 删除 `auth.json` 后重启，回到首次设置流程 |

范围外（明确不改动）：

- **clip server**（端口 19827）：自有鉴权模型（loopback 信任 / LAN 需 API token，见 `http/clip.py`），维持现状。
- **MCP server**：走 `apiConfig.token` Bearer（`mcp-server/src/api-client.ts`），登录启用后天然兼容，无需改动。

## 2. 现状约束（实现前必读）

- 现有鉴权唯一入口：`llm_wiki_server/http/app.py::create_app` 的 `pipeline` 中间件 → `security.is_authorized()`。所有 `/api/v1/*` 请求都经过它。
- `security.is_token_authorized()` 接受三种凭据：`?token=`、`x-llm-wiki-token`、`Authorization: Bearer`，候选 token 来自 `config.api_token(settings)`（用户配置）与 `settings.web_token`（每次运行随机生成）。
- **关键风险**：`static_files.inject_bootstrap()` 会把 `settings.web_token` 注入 loopback 页面 `index.html` 的 `window.__LLM_WIKI_BOOTSTRAP__`，前端 `transport/runtime.ts::apiToken()` 自动把它挂到每个请求上。若登录启用后仍注入，本机用户天然携带有效 token，登录页形同虚设。**登录启用时必须停止注入 `web_token`。**
- 前端 `apiToken()` 与 `authHeaders()` 是统一出口，`apiPath()` 还会把 token 追加到 `?token=`（供 EventSource 用）。复用这条管道即可覆盖全部请求，无需逐处改动。
- `api.router` 末尾有 `{rest:path}` wildcard，所以新增的 `auth.router` 必须在 `api.router` 之前注册（参照 `dialog.router` / `usage_api.router` 的注释）。
- i18n 有 parity 测试 `src/i18n/i18n-parity.test.ts`，新增文案键必须同时写入 `zh/en/ru/it` 四个 JSON。

## 3. 架构与数据流

### 3.1 启动门禁流程

```
浏览器启动
  → GET /api/v1/auth/status（免 token，随请求携带本地已有会话 token）
  → 未配置密码 → 设置密码页 → POST /auth/setup → 签发会话 token
  → 已配置且 authenticated=true → 直接进入应用（7 天内免输）
  → 已配置且 authenticated=false → 登录页 → POST /auth/login → 签发会话 token
  → token 写入 localStorage → 进入应用，token 随所有 API 请求发送
```

门禁放在 `src/App.tsx` 顶层：`init()` 里先 `await authStatus()`，依据返回决定渲染登录页或现有 `WelcomeScreen`/`AppLayout`。"是否已登录"以 status 返回的 `authenticated`（服务端会话校验）为准；前端本地过期判断只用于提前清理，不能作为放行依据。

### 3.2 请求鉴权链

`security.is_token_authorized()` 候选凭据扩充为：

1. `config.api_token(settings)` —— 用户显式配置的 API token，始终有效（脚本/扩展用）。
2. 有效会话 token —— 见 4.2。
3. `settings.web_token` —— **仅当密码未配置时**才作为候选；密码配置后从候选中移除。

`pipeline` 中 `/api/v1/auth/*` 四个端点加入免 token 白名单（与 `/health` 同级）；它们的防暴破由 5.1 的状态机负责，不依赖通用 120 req/s 限流。

## 4. 后端设计

### 4.1 密码文件 `auth.json`

位置：`settings.app_data_dir() / "auth.json"`（与 `app-state.json` 同目录，独立文件）。

字段：

| 字段 | 说明 |
| --- | --- |
| `version` | 格式版本，固定 `1`，便于后续升级 KDF 参数 |
| `salt` | 16 字节随机，hex 编码 |
| `hash` | `hashlib.scrypt(password, salt, n=2**14, r=8, p=1, dklen=32, maxmem=64*1024*1024)`，hex 编码 |
| `sessionKey` | 32 字节随机，hex 编码，HMAC 签名密钥 |
| `createdAt` | ISO 时间戳 |

- 用标准库 `hashlib.scrypt`，不引入新依赖（`pyproject.toml` 不变）。显式传 `maxmem=64MiB`：所需内存 128·r·n = 16 MiB，部分 OpenSSL 构建默认 `maxmem` 偏小会直接 raise。
- 校验用 `hmac.compare_digest` 做常量时间比较。
- 创建文件时 POSIX 平台 `chmod 0o600`；Windows 上尽力而为（本地单用户场景可接受）。
- `config.py` 增加 `auth_state_path(settings)` 与 `auth_configured(settings)`（文件存在且可解析即视为已配置）。

### 4.2 会话 token（无状态签名）

格式：`base64url(payload).base64url(sig)`

- `payload` = JSON `{"v":1,"exp":<unix秒>,"nonce":<16B随机hex>}`，`exp = now + 7*86400`
- `sig` = `HMAC-SHA256(sessionKey, payload_base64url_bytes)`

校验步骤：拆分两段 → 用 `sessionKey` 重算签名并 `compare_digest` → 解析 payload → 检查 `v==1` 且 `exp > now`。

无状态签名使 token 跨服务重启仍有效，兑现"记住 7 天"，且无需内存会话表。代价：退出登录只能清前端 localStorage，服务端无法单独吊销某个 token；忘记密码走"删 `auth.json`"路径时 `sessionKey` 随之改变，所有旧 token 自动失效。

`security.is_token_authorized()` 增加：当字符串 token 不是配置的 API token 时，尝试按会话 token 校验。

`sessionKey` 读取沿用 `config.py` 中 `app-state.json` 的 TTL 缓存模式（`load_app_state` 先例），避免每个请求都读一次 `auth.json`；setup 写入后立即 invalidate。

### 4.3 新端点（`llm_wiki_server/http/auth.py`）

| 方法 | 路径 | 说明 | 免 token |
| --- | --- | --- | --- |
| GET | `/api/v1/auth/status` | 返回 `{ configured, authenticated, locked, retryAfter }`；`authenticated` 由请求携带 token 的会话校验得出，不含任何哈希材料 | 是 |
| POST | `/api/v1/auth/setup` | body `{ password }`；仅 `!configured` 且 loopback 可用（否则 409 / 403）；写 `auth.json` 并签发 token | 是 |
| POST | `/api/v1/auth/login` | body `{ password }`；含 5.1 锁定状态机；成功返回 `{ token, expiresAt }` | 是 |
| POST | `/api/v1/auth/logout` | 前端清 localStorage 即可，此端点可选（保留为空操作以便将来扩展吊销） | 是 |

注册顺序：`app.include_router(auth.router)` 放在 `api.router` 之前。

`/auth/setup` 额外要求 `security.client_is_loopback(request)`，非 loopback 返回 403：开启 `allowLanAccess` 时，防止局域网攻击者在全新安装（未设密码）窗口期抢先设置密码锁死真用户。

### 4.4 防绕过改动

- `static_files.inject_bootstrap(html, settings, *, include_token: bool)`：`include_token=False` 时 payload 里 `token` 置空字符串或省略。
- `build_file_response()` 调用处传入 `include_token = not config.auth_configured(settings)`。
- `security._candidate_tokens()`：`web_token` 仅在未配置密码时加入。
- **`allowUnauthenticated` 失效**（关键，否则构成完整绕过）：`config.api_auth_required()` 改为 `not api_allow_unauthenticated(settings) or auth_configured(settings)`。`security.py:188-195` 的 `is_authorized()` 在 `api_auth_required` 为 False 时对读端点直接放行——若用户同时开启"允许匿名读取"，局域网可不带密码读所有内容。
- `inject_bootstrap` payload 增加 `authRequired: bool` 字段，供前端决定 token 来源（见 6.1）。

## 5. 错误锁定状态机

在 `security.py`（或 `auth.py`）内实现，按 `request.client.host` 分桶（复用现有 `client_is_loopback` 的 host 取值思路）：

```
state[ip] = { failures: int, lockedUntil: float }

login(password, ip):
  rec = state.get(ip)
  if rec and now < rec.lockedUntil:
      return 429 { retryAfter: ceil(rec.lockedUntil - now) }   # 不校验密码
  if rec and now >= rec.lockedUntil:
      del state[ip]                                            # 到期自动解锁并重新累计
  if verify(password) 成功:
      state.pop(ip, None)
      return token
  rec = state.setdefault(ip, {failures:0, lockedUntil:0})
  rec.failures += 1
  if rec.failures >= 3:
      rec.lockedUntil = now + 60
      rec.failures = 0                                        # 锁定触发即清零
      return 429 { retryAfter: 60 }
  return 401 { remaining: 3 - rec.failures }
```

- 纯内存，进程重启清零（已确认）。
- 锁定期内即使密码正确也拒绝，避免绕过。
- `/auth/status` 的 `locked`/`retryAfter` 读同一份状态，供前端展示倒计时。
- **线程模型**：login/setup 端点用 `def`（FastAPI 自动线程池）而非 `async def`——scrypt 是同步 CPU 操作（几十 ms），在事件循环里会阻塞全部并发请求；放线程池后并发登录会竞态读写计数桶，桶状态与 setup 原子写统一用 `threading.Lock` 保护。
- 桶 key 永远取 `request.client.host`，不读 `X-Forwarded-For`（可伪造换桶重置计数）。

## 6. 前端设计

### 6.1 新增/改动文件

- **新增** `src/lib/auth.ts`：`authStatus()`、`setupPassword(password)`、`login(password)`、`logout()`；`getSessionToken()` / `setSessionToken(token, exp)` / `clearSessionToken()` 用 localStorage，键名 `llm-wiki.session`。
- **改动** `src/lib/transport/runtime.ts::apiToken()`：依据 bootstrap 新增的 `authRequired` 标志决定来源——`authRequired=true` 读 localStorage 会话 token，否则读 bootstrap token。**不能**写成"localStorage 优先"：删除 `auth.json` 重置后旧会话 token 仍在 localStorage，会抢占重新注入的 bootstrap token，导致启动请求全部 401。`authHeaders()` 与 `apiPath()` 无需改动，自动沿用。
- **新增** `src/components/auth/login-gate.tsx`：两个视图（设置密码 / 登录），含错误提示、剩余次数、锁定倒计时（用 `retryAfter` 驱动定时器）。
- **改动** `src/App.tsx`：顶层门禁，见 3.1。
- **改动** `src/i18n/{zh,en,ru,it}.json`：新增 `auth.*` 文案键，保持四语言对齐。

### 6.2 401 处理

在请求层（`src/lib/transport/http.ts` 的 `request()`）统一拦截：收到 401 且非 auth 端点 → 清 localStorage 会话 token → 触发门禁重新渲染（用一个极简的 zustand store 或 window 事件，避免循环依赖）。

EventSource 不经 `request()`：`/events` 的 `onerror` **只触发门禁重查（bump epoch），不清 token、不主动关闭连接**。SSE 报错可能只是瞬断或服务重启，此时无状态会话 token 仍然有效，浏览器会自动重连；清掉有效 token 会破坏"记住 7 天"。（修订：初版设计写的"清 token 回登录页"会把瞬断误判为登出，实现按本条执行。）是否真正失效以重查 `/auth/status` 的服务端判定为准：判定 `authenticated=false` 时清 token、调用 transport 层 `resetEventSource()` 关闭携带旧 token 的 SSE 源并回登录页；重新登录后组件重挂载，由 `listen()` → `ensureEventSource()` 用新 token 重建 SSE。

## 7. 错误处理

- `password` 为空或过短（建议最小 6 字符）：setup/login 返回 400，前端即时校验。
- `data_dir` 解析为 `None`（如 Windows `APPDATA` 缺失）：`auth_state_path` 为 None，setup 直接返回 400 并说明原因，绝不落入临时目录。
- `auth.json` 损坏：`auth_configured()` 视为未配置，允许重新 setup 覆盖。
- 并发 setup：两个请求同时读到 `!configured` —— 写入用原子操作（临时文件 + `os.replace`），第二个请求写入前再次检查，已存在则 409。
- 锁定状态桶无上限增长：可在每次登录时顺带清理过期桶（YAGNI 阶段可不做，本地使用场景压力极低）。

## 8. 测试计划

后端 `tests/`：

- scrypt 哈希：相同密码+相同 salt 结果一致；不同 salt 结果不同；`compare_digest` 正确性。
- 会话 token：正确签名通过；篡改 payload/sig 拒绝；`exp` 过期拒绝。
- 锁定状态机：连续 3 次失败进入锁定；锁定期正确密码仍 429；`retryAfter` 递减；到期后重新累计；成功清空桶。
- 端点：`/auth/status` 免 token 可访问；未配置时 setup 成功、已配置时 409；登录启用后不带 token 访问普通 API 返回 401；带 bootstrap token（模拟本机页面）访问普通 API 返回 401（防绕过回归测试）。
- 防绕过回归 2：`auth_configured=true` 且 `allowUnauthenticated=true` 时，读端点仍要求 token。
- `/auth/setup` 非 loopback 返回 403；loopback 正常。
- bootstrap payload：auth 配置时 `authRequired=true` 且 `token` 为空。

前端 `src/`（vitest）：

- `getSessionToken` / `setSessionToken` / `clearSessionToken` 读写与过期判断。
- `apiToken()` 在无 bootstrap token 时回退 localStorage；有会话 token 时优先。
- 401 后 token 被清除。
- SSE 瞬断只 bump 重查计数，不清有效会话（`notifyAuthRecheck`）。

## 9. 明确不做（YAGNI）

- 修改密码功能（忘记密码走删文件重置）。
- 恢复码 / 密保问题。
- 会话 token 的服务端主动吊销单条能力。
- 密码复杂度策略（仅最小长度校验）。
