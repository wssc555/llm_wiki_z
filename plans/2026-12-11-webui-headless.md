# WebUI 纯 Web 化改造方案（Rust headless 服务 + 浏览器访问）

**Status:** Design validated, not started.
**Date:** 2026-12-11
**Code baseline:** `main`，v0.6.13（前端 React 19 + Vite，Rust 35,422 行，Tauri v2）

---

## Goal

去掉桌面壳（Tauri 窗口层），LLM Wiki 以 **Rust headless 服务**运行，前端演进为 **WebUI**，浏览器即唯一入口：

1. `start.sh` / `start.bat` 启动 Rust 服务二进制（脚本仅一行，无平台分支）。
2. 服务绑定 `127.0.0.1:19828`，托管前端静态产物，启动成功后**自动打开默认浏览器**进入主页。
3. 现有全部功能（ingest、chat、graph、search、review、deep research、clip、MCP、API）行为不变。

**架构一句话**：`启动脚本 → Rust 服务进程 → (托管 WebUI 静态文件 + HTTP/SSE API) → 系统默认浏览器`。
跨平台逻辑全部收敛在 Rust 内（`webbrowser` crate 处理 win/mac/linux 打开浏览器的差异），脚本零平台分支。

## Non-goals（第一版明确不做）

- 系统托盘、开机自启、macOS close-to-hide —— 需要时用 systemd/launchd/计划任务等系统机制补，不进代码。
- 原生文件对话框之外的系统集成（文件关联、协议注册）。
- 局域网/远程访问（绑定地址改非回环 + 鉴权强化留到后续版本，架构上预留）。
- 双击无窗口启动增强（Windows `.vbs`、Linux `.desktop`）。
- 后端语言替换或重写——Rust 后端 35K 行资产全量保留。

---

## 改造项

### 1. Rust headless 服务入口

**现状**：`src-tauri/src/main.rs` 是 `tauri::Builder` 薄壳；`api_server::start_api_server(app.handle())` 在 Tauri setup 钩子里启动；10 个文件耦合 `AppHandle`（`api_server.rs`、`clip_server.rs`、`commands/{claude_cli,codex_cli,file_sync,fs,project}.rs`、`lib.rs`、`server_bind.rs`、`tray.rs`），用途集中在两类：向 webview 发事件、共享状态。

**改造**：
- 新增独立 binary：`src-tauri/src/bin/server.rs`，绕过 `tauri::Builder`，直接初始化 AppState → 启动 api_server + clip_server。
- 引入 `EventSink` trait 抽象 `AppHandle`：桌面实现（emit 到 webview）/ 服务实现（SSE 广播）。`dataVersion` 等信号事件改为 SSE 推送。
- `#[tauri::command]` 函数本身是普通 Rust 函数，HTTP handler 直接调用；带 `AppHandle` 参数的命令改为带 `&dyn EventSink`。
- `tray.rs`、`tauri-plugin-{dialog,autostart,store}` 相关代码移入条件编译或直接移除（store 的持久化改为服务端文件存储，沿用现有 `.llm-wiki/` 配置体系）。
- Cargo.toml：`tauri` 依赖降级为 optional 或移除（若彻底无壳，直接移除；`tauri-plugin-http` 前端用的 fetch 代理能力改由服务端转发端点承担）。

### 2. HTTP API 对账补齐

**现状**：`api_server.rs`（4106 行）已覆盖 `health / projects / files / files/content / reviews / search / chat(SSE) / graph / sources/rescan / pages/embed`。
**缺口**：前端还依赖以下 command 模块未被 API 覆盖：

| 模块 | 行数 | 前端用途 |
|---|---|---|
| `commands/fs.rs` | 3121 | 文件树、读写、目录操作、导入 |
| `commands/search.rs` | 2453 | 检索流水线细节 |
| `commands/file_sync.rs` | 2018 | 源文件夹监听与同步 |
| `commands/vectorstore.rs` | 1336 | 向量库管理 |
| `commands/extract_images.rs` | 1175 | 多模态图片提取 |
| `commands/page_embedding.rs` | 893 | 页面嵌入 |
| `commands/file_history.rs` | 880 | 文件历史 |
| `commands/claude_cli.rs` / `codex_cli.rs` | 715 / 572 | CLI agent 桥接 |
| `commands/ebook.rs` | 383 | EPUB/MOBI |
| `commands/project.rs` / `project_maintenance.rs` | 378 / 355 | 项目管理、导入导出 |
| `commands/cli_resolver.rs` | 340 | CLI 定位 |

**改造**：逐一对账 `src/commands/*.ts`（前端封装层）调用面 vs API 路由表，缺口补 REST 端点；流式命令复用现有 SSE 模式（`chat` 已验证）。这是工作量最大的单项（估 2–4 周）。

### 3. 前端 transport 抽象层

**现状**：38 处 `@tauri-apps` import——`invoke` ×14、`event listen` ×4、`dialog` ×6、`opener` ×6、`store` ×2、`autostart` ×2、`window` ×1、`convertFileSrc` ×3；invoke 调用点集中在 6 个文件（`src/commands/fs.ts` 为主要封装层）。

**改造**：
- 新建 `src/lib/transport/` 接口层：`invoke / listen / openFileDialog / saveFileDialog / openExternal / persistentStore / fileUrl` 七个能力接口。
- 两实现：`tauri-transport.ts`（保留，若临时需要壳）与 `http-transport.ts`（fetch + SSE + token）。
- 38 处引用全部改为走接口层；`getCurrentWindow`（主题监听）在 Web 下改 CSS `prefers-color-scheme`。
- autostart 能力在 WebUI 设置页隐藏（对应 Non-goal）。

### 4. 静态托管与 asset 协议替代

- 服务托管 `dist/`（tiny_http 加 static file handler，或引入 axum 一步到位——推荐后者，顺带统一路由与 SSE）。
- `convertFileSrc` / `asset:` 协议替换为 HTTP 端点 `/files/...`（带 token 鉴权，路径穿越防护沿用 `server_bind.rs` 既有机制）。
- 可选 `rust-embed` 把 `dist/` 编译进二进制，实现单文件分发（第一版先 dist 目录 + 二进制，YAGNI）。

### 5. 自动打开浏览器

- 依赖 `webbrowser` crate；服务绑定成功且静态资源就绪后调用 `webbrowser::open("http://127.0.0.1:19828")`。
- 加 `--no-browser` / 环境变量 `LLM_WIKI_NO_BROWSER=1` 开关（脚本嵌套调用、CI 场景需要）。
- 打开失败仅告警不退出（headless/SSH 场景正常）。

### 6. 启动脚本

```
start.sh:  #!/usr/bin/env bash
           exec "$(dirname "$0")/bin/llm-wiki-server"
start.bat: @echo off
           start "" /min "%~dp0bin\llm-wiki-server.exe"
```

- bat 注意：路径含空格靠 `%~dp0` 引号包裹；文件保持 ASCII 内容（避免编码坑）；黑窗口最小化显示服务日志，属预期行为。
- sh 注意：前台运行，Ctrl+C 即停；后台化交给 systemd/launchd，脚本不做。

### 7. 生命周期与健壮性

- 端口占用：启动时探测 19828/19827，占用则明确报错退出（提示已运行实例的 URL）。
- 优雅退出：补 Ctrl+C/SIGTERM shutdown hook（tokio `signal`），队列已有持久化+崩溃恢复，确保 ingest 中途不丢状态。
- 防火墙：绑定 `127.0.0.1` 一般不触发 Windows 防火墙弹窗；沿用 `server_bind.rs` 既有绑定逻辑。
- 日志：Windows 控制台强制 UTF-8 输出，避免 GBK 乱码。

---

## 迁移步骤

| Phase | 内容 | 验收标准 | 估时 |
|---|---|---|---|
| P1 | Rust headless 入口 + EventSink 解耦 + 静态托管 | `cargo run --bin server` 后浏览器手工打开可完整浏览 WebUI（只读功能） | 1–2 周 |
| P2 | 前端 transport 抽象层 + 38 处引用迁移 + asset 协议替代 | 全功能走 HTTP 正常；桌面壳入口同步仍可用（回归保护） | 1–2 周 |
| P3 | HTTP API 对账补齐（fs/file_sync/vectorstore/images/ebook/project/cli 等） | 对账清单逐项打勾，两阶段 ingest 全链路 HTTP 可跑 | 2–4 周 |
| P4 | webbrowser 自动打开 + 启动脚本 + 优雅退出 + 移除壳与托盘 | 双脚本三平台启动即用；CI 产出三平台二进制 | 3–5 天 |

依赖关系：P1 → P2 →（P3 可与 P4 并行）。

## 风险表

| 风险 | 影响 | 缓解 |
|---|---|---|
| API 对账范围失控（前端 invoke 命令面 ≈78 个 command） | P3 超期 | 先对账清单再动手；低频命令（ebook、file_history）可延后 |
| `tauri-plugin-http` 前端 fetch 代理依赖 | CORS/自签名场景断 | 服务端加转发端点 |
| Firefox/Safari 对 File System Access API 支持弱 | 目录导入降级 | `<input webkitdirectory>` 降级路径 |
| 事件模型改造遗漏（dataVersion 类信号） | 图谱/列表不刷新 | SSE 广播 + 对账清单专列事件项 |
| Windows 防火墙/杀软误报新二进制 | 启动受阻 | 绑定回环 + 文档说明 |

## 测试策略

- Rust 侧：现有测试全量保留；新增 server binary 冒烟测试（启动 → health 200 → 退出码 0）。
- API 对账：为每个新端点补集成测试，对照前端调用参数做契约断言。
- 前端：transport 层以 mock 双实现跑通现有 vitest 套件；真实 LLM 测试不受影响。
- 手工矩阵：Windows bat / macOS sh / Linux sh 各跑一次 P4 验收。
