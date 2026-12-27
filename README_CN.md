# LLM Wiki

<p align="center">
  <img src="logo.jpg" width="128" height="128" style="border-radius: 22%;" alt="LLM Wiki Logo">
</p>

<p align="center">
  <strong>一个能自我构建的个人知识库。</strong><br>
  LLM 阅读你的文档，构建结构化 Wiki，并持续保持更新。
</p>

<p align="center">
  <a href="#项目变更">项目变更</a> •
  <a href="#这是什么">这是什么？</a> •
  <a href="#我们的修改与新增">功能特性</a> •
  <a href="#技术栈">技术栈</a> •
  <a href="#安装">安装</a> •
  <a href="#致谢">致谢</a> •
  <a href="#许可证">许可证</a>
</p>

<p align="center">
  <a href="README.md">English</a> | 中文 | <a href="README_JA.md">日本語</a> | <a href="README_KO.md">한국어</a>
</p>

## 项目变更

**2026.12.27**

- **审阅页批量重建** —— 待审阅页仅将选中条目作为后台队列任务重建，提供进度、取消与结果摘要。
- **移除一键重建** —— 删除头部「一键重建」按钮及页内中止状态，改由选择工具栏触发。
- **任务队列泛化** —— 队列引擎统一以 kind 调度提取、审阅重建与去重合并任务，共享持久化与命令通道。
- **去重合并迁移** —— 去重合并从浏览器本地队列迁至后台 worker，恢复的积压任务保持挂起直到手动继续。
- **审阅重建并发度设置** —— 「设置 → 通用」新增 1–8 的并发度配置（默认 3），控制单个重建任务内的 LLM 复核并发。
- **重建写路径保护** —— 批量重建运行期间自动挂起浏览器端审阅列表保存，完成后从磁盘重载，防止陈旧列表覆盖重建结果。
- **使用日志趋势预设** —— 趋势图新增 24 小时/3 天/7 天预设与带校验的自定义时间段，桶宽自动适配并按区间起点对齐。

**2026.12.26**

- **文件同步监视线程崩溃修复** —— watchdog 事件处理器引用了未导入的 `EVENT_TYPE_DELETED`，目录每次被删除/移动都会导致监视线程死亡（26 小时运行中崩溃 6 次），此后只能退化为每 10 秒一次的全量重扫，直到下次 `/file-sync/start` 才重建监听；现已补上导入，目录事件可正确处理。

**2026.12.25**

- **批量提取不再卡死** —— 先入队、解析移入后台任务（90 秒等待超时），提交前检查 worker 健康并凭回执确认命令应用。
- **PDF 解析可终止** —— 文本提取改在子进程执行并带硬截止（默认 300 秒），卡死解析进程被回收，后续文件可继续解析。
- **知识库侧栏搜索** —— 新增始终可见的标题/路径搜索框，服务端页面索引增量缓存加客户端在途去重。
- **用量日志改进** —— RPM/TPM 按完成时间统计并支持 60 秒/5 分钟/1 小时窗口，新增进行中请求卡片、Token/请求趋势图与流式标识。
- **后端连接标识** —— 左下角新增连接状态行（已连接/未连接/连接中，基于探测状态），取代冗余的 Clip 状态点。
- **空闲 CPU 降低** —— worker 轮询指数退避并经长轮询在命令到达时唤醒，文件同步 watcher 收窄监听范围。
- **未解析一键选中** —— 原始资料页新增「选中未解析（N）」按钮，一键勾选所有尚未成功提取的文件（含失败/已取消）。

**2026.12.23**

- **/proxy SSRF 防护** —— `/api/v1/proxy` 现在拒绝回环、内网、保留和多播上游地址（此前仅拦截链路本地），禁用重定向，并可通过 `proxyAllowPrivate` 显式放行本地 LLM 端点。
- **匿名访问收紧** —— 开启匿名读取后，`GET /state` 不再暴露 API token，所有写请求都要求携带 token。
- **State API** —— `PUT /state` 以显式 `deletes` 键列表取代整份文档 `replace` 覆盖，多标签页并发不再互相覆盖。
- **请求体大小限制** —— 所有端点统一经共享受限读取器读取请求体，超大上传在缓冲前即返回 413。
- **阻塞操作移出事件循环** —— 聊天准备/持久化、页面写入、图谱加载、审核更新、状态轮询和文件同步状态改为线程池执行。
- **定时导入安全** —— 源文件变为被排除、超限或鉴权失败时保留已导入镜像，仅在确认源文件消失（404）后删除。
- **SSE 监听器修复** —— 重复监听不再叠加处理器，最后一个订阅者移除时注销监听，Agent 流式读取始终释放 reader。
- **前端测试与 CI** —— 新增基于 happy-dom 的组件/Store 测试（`npm run test:mocks`）；CI 会构建后台 Worker 并运行 Worker 端到端测试，产物缺失时判失败而非跳过。
- **模型下载原子化、可取消** —— 嵌入模型在临时目录构建后锁保护下原子替换并支持回滚，PDF 引擎下载由看门狗线程立即终止，设置页显示官方+镜像下载地址与「已取消」提示。
- **transformers v5 兼容** —— 为 nomic-embed-text 的远程建模代码补回 `get_extended_attention_mask`，缺依赖错误提示 `uv sync`（新增 `einops`）。
- **摄取修复** —— 追踪快照按最后更新时间淘汰且回放不覆盖新状态；「重启已停止任务」也能恢复停留在旧「LLM not configured」提示的待执行任务并报告重新排队数量。

**2026.12.22**

- **常驻后台摄取 Worker** —— 摄取由 Python 服务托管的常驻 Node.js Worker 执行，关闭浏览器后队列仍继续处理。
- **Worker 构建与运行时** —— 构建额外产出 `dist-worker/`，由 Python 服务托管，因此运行时也需要 Node.js 20+。
- **项目导出改为服务端写盘** —— 项目归档直接写入应用根目录的 `export/`，不再走浏览器下载。
- **浏览器端服务器文件夹选择器** —— 缺少 tkinter 时，文件夹对话框回退为可浏览服务器文件系统的浏览器端选择器。
- **欢迎页导入** —— 欢迎页可直接导入项目归档或应用配置文件。
- **Wiki 侧边栏批量索引** —— 侧边栏目录树改为一次请求读取全部页面元数据，不再逐个 markdown 文件请求。
- **Worker 流量豁免限流** —— 携带 Worker token 的请求不受浏览器每秒 120 次限流约束。
- **摄取追踪快照回填** —— 刷新页面即可恢复已在运行任务的步骤记录。
- **租约争用改为重排** —— 项目租约被其他写入方持有时任务重新排队，而不是判定失败。
- **剪藏桥经由主服务访问** —— WebUI 通过同源接口访问剪藏桥，只有 Chrome 扩展需要 19827 端口。

**2026.12.21**

- **远程访问部署** —— `start.sh` 默认监听 `0.0.0.0:19828`，其他设备可访问 WebUI。
- **密码登录门禁** —— WebUI 需密码登录，会话记住 7 天，同一 IP 连续 3 次错误锁定 60 秒。
- **LLM 用量日志** —— 新增视图，记录每次 LLM 调用的提供商、模型、状态、耗时与 Token 数。
- **本地向量嵌入模型** —— 「设置 → 向量嵌入」可进程内运行 nomic-embed-text、bge-m3 或 EmbeddingGemma 2，支持页面内下载。
- **向量索引重建与清除** —— 开启向量搜索后可一键重建或清除索引，嵌入调用统一由服务端处理。

**2026.12.20**

- **应用配置导出 / 导入** —— 「设置 → 通用」可将应用配置导出为 JSON 文件或从文件导入。
- **LLM 请求预览（curl）** —— 提供商设置可生成与实际请求一致的可运行 curl 命令。
- **审核条目一键重建** —— 审核页先用确定性规则筛除失效条目，再用 LLM 复核其余条目。
- **任务追踪子步骤** —— 写入阶段在任务面板中展示带计时的子步骤。
- **start.sh / stop.sh 改进** —— `./start.sh --bg` 后台运行、`./stop.sh` 停止服务，WebUI 每次启动都会重建。

**2026.12.14**

- **全局任务 Dock 与任务详情面板** —— 所有视图下可见的任务 Dock，加上展示摄取各步骤耗时的详情面板。
- **原始资料批量操作** —— 多选来源批量摄取、覆盖重摄，或移除（保留磁盘文件并可恢复）。
- **「清空所有数据」** —— 一键删除全部 wiki 页面、媒体、向量与缓存，保留原始资料。
- **任意文件夹导入** —— 导入流程支持选择任意文件夹。
- **全局并发设置** —— 「设置 → 通用」新增解析 / 摄取并发数输入框。
- **自动展开修复** —— 任务面板尊重手动折叠。

**2026.12.12**

- **移除 Tauri 桌面端** —— 改用 `start.bat`（Windows）或 `start.sh`（macOS / Linux）启动服务，并在浏览器中打开 WebUI。
- **多引擎 PDF 解析** —— 共七种 PDF 引擎可选，支持模型一键下载，默认仍为 **pdfium**。
- 其余修改均为 Bug 修复和界面优化。

---

<p align="center">
  <img src="assets/overview.jpg" width="100%" alt="概览">
</p>

## 功能亮点

- **两步思维链摄入** — LLM 先分析再生成 Wiki 页面，来源可追溯，支持增量缓存
- **多模态图片摄入** — 自动提取 PDF 内嵌图片，调用视觉模型生成事实性描述，搜索结果按图文分区，支持 lightbox 预览与跳转到原始文档对应位置
- **多格式文档解析** — 支持 PDF、Office 文档、EPUB/MOBI、Org mode、图片、音视频、网页剪藏和批量 URL 导入；七种 PDF 引擎（pdfium、MinerU、Docling、Marker、PaddleOCR、PyMuPDF、pdfmux）任选，模型一键下载
- **灵活的模型配置** — 支持项目级模型配置、Chat/Ingest 独立模型路由，以及自定义 Provider、请求头和流式输出
- **原始资料检索** — 可使用“只读原文”模式，仅依据导入的原始资料回答
- **项目管理与迁移** — 支持完整项目归档的跨设备导入导出，并可根据现有 Wiki 页面重建索引
- **四信号知识图谱** — 直接链接、来源重叠、Adamic-Adar、类型亲和四维关联度模型
- **Louvain 社区检测** — 自动发现知识聚类，内聚度评分
- **图谱洞察** — 惊奇连接与知识空白检测，一键触发 Deep Research
- **向量语义搜索** — 可选的 embedding 检索，基于 LanceDB，支持任意 OpenAI 兼容端点
- **持久摄取队列** —— 串行处理、崩溃恢复、取消/重试与进度可视化，由常驻后台 Worker 执行，关闭浏览器标签页后仍继续运行
- **文件夹导入** — 递归导入保留目录结构，文件夹路径作为 LLM 分类上下文
- **Source 文件夹自动监听** — 检测 `raw/sources/` 的外部变更，并同步触发摄入或删除清理
- **深度研究** — LLM 智能生成搜索主题，通过 Tavily、SerpApi 或 SearXNG 进行多查询网络搜索，研究结果自动摄入 Wiki
- **Rust 后端 Chat Agent** — 支持工具调用的聊天运行时，可进行 Wiki/Source/Graph/Web 检索、workspace 文件生成、shell 审批、取消和流式工具事件展示
- **Agent Skills** — 扫描并启用本地 `SKILL.md` 目录，在聊天中用 `/skill` 选择，让 Agent 按需读取 Skill 指令
- **生成物预览** — Agent 生成的 Markdown、HTML、图片等 workspace 文件会作为生成物展示，支持预览和快速打开目录
- **Mermaid 流程图渲染** — 聊天和预览中可直接渲染 Mermaid 代码块，语法错误会显示为紧凑错误卡片
- **异步审核系统** — LLM 在摄入时标记需人工判断的项，预定义操作，预生成搜索查询
- **Chrome 网页剪藏** — 一键捕获网页内容，自动摄入知识库
- **本地 HTTP API + MCP Server + AI Agent Skill** — 内置 `127.0.0.1:19828` JSON API 和随包提供的 MCP Server，支持 Hybrid 检索、文件读取、知识图谱遍历、源资料重新扫描；配套 [agent skill](https://github.com/nashsu/llm_wiki_skill) 一行命令接入 Claude Code / Codex（`npx skills add …`）

## 这是什么？

LLM Wiki 是一个本地服务 + 浏览器 WebUI 的应用，能将你的文档自动转化为有组织、相互关联的知识库。与传统 RAG（每次查询都从头检索和回答）不同，LLM 会从你的资料中**增量构建并维护一个持久化的 Wiki**。知识只编译一次并持续更新，而非每次查询都重新推导。

本项目基于 [Karpathy 的 LLM Wiki 方法论](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) —— 一套使用 LLM 构建个人知识库的方法论。llm_wiki 由 [nash_su](https://x.com/nash_su) 创建和维护，并在保留核心理念的基础上，将其实现为完整的本地 Web 应用，加入了大量增强。

<p align="center">
  <img src="assets/llm_wiki_arch.jpg" width="100%" alt="LLM Wiki 架构图">
</p>

## 致谢

基础方法论来自 **Andrej Karpathy** 的 [llm-wiki.md](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)，描述了使用 LLM 增量构建和维护个人 Wiki 的设计模式。原始文档是一个抽象的设计范式；本项目是一个具体的实现，并有大量扩展。

## 保留的原始设计

核心架构忠实遵循 Karpathy 的方法论：

- **三层架构**：原始资料（不可变）→ Wiki（LLM 生成）→ Schema（规则和配置）
- **三个核心操作**：Ingest（摄入）、Query（查询）、Lint（检查）
- **index.md** 作为内容目录和 LLM 导航入口
- **log.md** 作为可解析格式的时序操作记录
- **[[wikilink]]** 语法用于交叉引用
- **YAML frontmatter** 存在于每个 Wiki 页面
- **Obsidian 兼容** —— Wiki 目录可直接作为 Obsidian 仓库使用
- **人类策展，LLM 维护** —— 基本角色分工

<p align="center">
  <img src="assets/5-obsidian_compatibility.jpg" width="100%" alt="Obsidian 兼容">
</p>

## 我们的修改与新增

### 1. 从命令行到 WebUI 应用

原始设计是一个抽象的模式文档，设计上是复制粘贴给 LLM agent 使用的。我们将其构建为**完整的浏览器 WebUI 应用**：
- **三栏布局**：知识树 / 文件树（左）+ 聊天（中）+ 预览（右）
- **图标侧边栏** —— 在 Wiki、资料源、搜索、图谱、Lint、审核、深度研究、设置之间快速切换
- **自定义可调面板** —— 左右面板支持拖拽调整大小，带最小/最大约束
- **活动面板** —— 实时处理状态，逐文件显示摄入进度
- **全状态持久化** —— 对话、设置、审核项、项目配置在重启后保持
- **场景模板** —— 研究、阅读、个人成长、商业、通用 —— 每个模板预配置 purpose.md 和 schema.md

### 2. Purpose.md —— Wiki 的灵魂

原始设计有 Schema（Wiki 如何运作），但没有正式定义 **为什么** 这个 Wiki 存在。我们新增了 `purpose.md`：
- 定义目标、关键问题、研究范围、演进中的论点
- LLM 在每次摄入和查询时都会读取它以获取上下文
- LLM 可以根据使用模式建议更新
- 与 schema 不同 —— schema 是结构规则，purpose 是方向意图

### 3. 两步思维链摄入

原始设计描述的是 LLM 同时阅读和写入的单步摄入。我们将其拆分为**两次顺序 LLM 调用**，显著提升质量：

```
第一步（分析）：LLM 阅读资料 → 结构化分析
  - 关键实体、概念、论点
  - 与现有 Wiki 内容的关联
  - 与现有知识的矛盾和张力
  - Wiki 结构建议

第二步（生成）：LLM 基于分析 → 生成 Wiki 文件
  - 带 frontmatter 的资料摘要（type, title, sources[]）
  - 实体页面、概念页面及交叉引用
  - 更新 index.md、log.md、overview.md
  - 需要人工判断的审核项
  - 深度研究的搜索查询
```

超越原始设计的摄入增强：
- **SHA256 增量缓存** —— 摄入前检查源文件内容哈希，未变更则自动跳过，节省 LLM token 和时间
- **持久化摄入队列** —— 串行处理防止并发 LLM 调用；队列持久化到磁盘，应用重启后自动恢复；失败任务自动重试最多 3 次
- **文件夹导入** —— 递归导入保留目录结构；文件夹路径作为分类上下文传给 LLM（如 "papers > energy" 帮助分类）
- **Source 文件夹自动监听** —— 在应用外新增、修改或删除 `raw/sources/` 文件时会被自动检测，并复用应用内相同的摄入/删除生命周期
- **队列可视化** —— 活动面板显示进度条、排队/处理中/失败任务，支持取消和重试
- **自动 Embedding** —— 开启向量搜索时，新页面摄入后自动生成 embedding
- **来源可追溯** —— 每个生成的 Wiki 页面在 YAML frontmatter 中包含 `sources: []` 字段，链接回贡献的原始资料文件
- **overview.md 自动更新** —— 全局概要页面在每次摄入后重新生成，反映 Wiki 最新状态
- **保证资料摘要生成** —— 兜底机制确保资料摘要页面始终被创建，即使 LLM 遗漏
- **语言感知生成** —— LLM 按用户配置的语言（中文或英文）响应
- **资料源渐进渲染** —— 大型资料目录会随滚动分批渲染，保持 Sources 页面流畅

### 4. 知识图谱与关联度模型

<p align="center">
  <img src="assets/3-knowledge_graph.jpg" width="100%" alt="知识图谱">
</p>

原始设计提到了 `[[wikilinks]]` 用于交叉引用，但没有图分析。我们构建了**完整的知识图谱可视化和关联度引擎**：

**四信号关联度模型：**
| 信号 | 权重 | 描述 |
|------|------|------|
| 直接链接 | ×3.0 | 通过 `[[wikilinks]]` 链接的页面 |
| 来源重叠 | ×4.0 | 共享同一原始资料的页面（通过 frontmatter `sources[]`） |
| Adamic-Adar | ×1.5 | 共享共同邻居的页面（按邻居度数加权） |
| 类型亲和 | ×1.0 | 相同页面类型的加分（实体↔实体，概念↔概念） |

**图谱可视化（sigma.js + graphology + ForceAtlas2）：**
- 按页面类型或社区着色节点，按链接数缩放节点大小（√ 缩放）
- 边的粗细和颜色按关联权重变化（绿色=强，灰色=弱）
- 悬停交互：邻居节点保持可见，非邻居变暗，边高亮并显示关联度分数
- 缩放控件（放大、缩小、适应屏幕）
- 位置缓存防止数据更新时布局跳动
- 图例根据着色模式自动切换类型计数或社区信息

### 5. Louvain 社区检测

原始设计中没有。基于 **Louvain 算法**（graphology-communities-louvain）自动发现知识聚类：

- **自动聚类** —— 根据链接拓扑发现哪些页面自然归为一组，独立于预定义的页面类型
- **类型 / 社区 一键切换** —— 按页面类型（实体、概念、资料...）或按发现的知识集群着色
- **内聚度评分** —— 每个社区按内部边密度（实际边数 / 可能边数）评分；低内聚社区（< 0.15）标警告
- **12 色调色板** —— 集群之间视觉区分清晰
- **社区图例** —— 显示核心节点标签、成员数和内聚度

<p align="center">
  <img src="assets/kg_community.jpg" width="100%" alt="Louvain 社区检测">
</p>

### 6. 图谱洞察 —— 惊奇连接与知识空白

原始设计中没有。系统**自动分析图谱结构**，呈现可操作的洞察：

**惊奇连接：**
- 检测意外关联：跨社区边、跨类型链接、边缘↔核心耦合
- 复合惊奇度评分排序最值得关注的连接
- 可消除 —— 标记为已查看后不再重复出现

**知识空白：**
- **孤立页面**（度 ≤ 1）—— 与 Wiki 其余部分缺少连接的页面
- **稀疏社区**（cohesion < 0.15，≥ 3 页）—— 内部交叉引用薄弱的知识领域
- **桥接节点**（连接 3+ 个集群）—— 维系多个知识领域的关键枢纽页面

**交互：**
- 点击洞察卡片**高亮**图谱中对应节点和边；再次点击取消
- 知识空白和桥接节点附带 **Deep Research 按钮** —— 触发 LLM 智能主题生成（读取 overview.md + purpose.md 获取领域上下文）
- 研究主题在**可编辑确认对话框**中展示 —— 用户可修改主题和搜索查询后再启动

<p align="center">
  <img src="assets/kg_insights.jpg" width="100%" alt="图谱洞察">
</p>

### 7. 优化的查询检索管线

原始设计描述了 LLM 读取相关页面的简单查询。我们构建了支持可选向量搜索的**多阶段检索管线**：

```
阶段 1：分词搜索
  - 英文：分词 + 停用词过滤
  - 中文：CJK 二元组分词（每个 → [每个, 个…]）
  - 标题匹配加分（+10 分）
  - 同时搜索 wiki/ 和 raw/sources/

阶段 1.5：向量语义搜索（可选）
  - 通过任意 OpenAI 兼容的 /v1/embeddings 端点生成 embedding
  - 存储在 LanceDB（Rust 后端）中进行快速 ANN 检索
  - 余弦相似度发现即使没有关键词重叠也语义相关的页面
  - 结果合并：增强已有匹配 + 添加新发现

阶段 2：图谱扩展
  - 搜索结果作为种子节点
  - 四信号关联度模型发现相关页面
  - 2 跳遍历带衰减，发现更深层关联

阶段 3：预算控制
  - 可配置上下文窗口：4K → 1M tokens
  - 比例分配：60% Wiki 页面，20% 聊天历史，5% 索引，15% 系统提示
  - 页面按搜索 + 图谱关联度综合分数排序

阶段 4：上下文组装
  - 编号页面附完整内容（非仅摘要）
  - 系统提示包含：purpose.md、语言规则、引用格式、index.md
  - LLM 被指示按编号引用页面：[1]、[2] 等
```

**向量搜索**完全可选 —— 默认关闭，在设置中开启，有独立的端点、API Key 和模型配置。关闭时管线 fallback 到分词搜索 + 图谱扩展。基准测试：开启向量搜索后整体召回率从 58.2% 提升至 71.4%。

### 8. 多对话聊天与持久化

原始设计只有单一查询接口。我们构建了**完整的多对话支持**：

- **独立聊天会话** —— 创建、重命名、删除对话
- **对话侧边栏** —— 快速切换不同主题
- **逐对话持久化** —— 每个对话保存到 `.llm-wiki/chats/{id}.json`
- **可配置历史深度** —— 限制作为上下文发送的消息数量（默认：10）
- **引用参考面板** —— 每条回复上可折叠的区域，显示使用了哪些 Wiki 页面，按类型分组并附图标
- **引用持久化** —— 引用的页面直接存储在消息数据中，重启后稳定不变
- **重新生成** —— 一键重新生成最后一条回复（移除最后的助手+用户消息对，重新发送）
- **保存到 Wiki** —— 将有价值的回答归档到 `wiki/queries/`，然后自动摄入提取实体/概念到知识网络

### 9. Rust 后端 Chat Agent 与 Skills

原始设计中没有。聊天现在由 Rust 后端 Agent runtime 驱动，而不是只在浏览器端运行 TypeScript 循环：

- **工具型 Agent** —— 可自主选择 Wiki 检索、Source 检索、图谱检索、网页搜索、AnyTXT、workspace 文件工具、已批准的 shell 命令和 Skill 文件读取
- **Skill 管理** —— 扫描项目级和用户级 Skill 目录，启用或禁用 Skill，并在每个会话中通过 `/skill` 补全选择 Skill
- **生成物管理** —— Agent 工具生成的文件统一放在 `agent-workspace/` 下，并作为生成物在聊天中展示、预览或打开目录
- **用户交互表单** —— Skill 可以请求单选、多选或自由文本等结构化用户输入，不需要为每个 Skill 硬编码专用界面
- **更安全的执行模型** —— 项目 workspace 内的命令可以顺畅继续执行，外部 shell 命令仍需要明确批准

### 10. 思维链 / 推理过程展示

原始设计中没有。针对会输出 `<think>` 块的 LLM（DeepSeek、QwQ 等）：

- **流式思维展示** —— 生成中滚动显示 5 行，带透明度渐变
- **默认折叠** —— 生成完成后思维块隐藏，点击展开
- **视觉分离** —— 思维内容以独特样式显示，与主回复分开

### 11. Markdown 渲染：KaTeX 数学公式与 Mermaid 图表

原始设计中没有。聊天和预览支持更丰富的 Markdown 渲染：

- **KaTeX 渲染** —— 行内 `$...$` 和块级 `$$...$$` 公式通过 remark-math + rehype-katex 渲染
- **Milkdown 数学插件** —— 预览编辑器通过 @milkdown/plugin-math 原生渲染数学公式
- **自动检测** —— 裸 `\begin{aligned}` 等 LaTeX 环境自动补上 `$$` 定界符
- **Unicode 降级** —— 100+ 符号映射（α, ∑, →, ≤ 等）用于数学块外的简单行内符号
- **Mermaid 代码块** —— fenced `mermaid` 代码块可直接渲染为流程图、时序图等 Mermaid 支持的图表
- **紧凑 Mermaid 错误** —— 语法错误会被收敛到小型错误卡片中，不会把原始解析器输出铺满聊天界面

### 12. 审核系统（异步人机协作）

原始设计建议在摄入时全程参与。我们新增了**异步审核队列**：

- LLM 在摄入过程中标记需要人工判断的项目
- **预定义操作类型**：创建页面、深度研究、跳过 —— 约束操作防止 LLM 凭空生成任意操作
- **摄入时生成搜索查询** —— LLM 预先为每个审核项生成优化的网络搜索查询
- 用户可在方便时处理审核 —— 不阻塞摄入流程

### 13. 深度研究

<p align="center">
  <img src="assets/1-deepresearch.jpg" width="100%" alt="深度研究">
</p>

原始设计中没有。当 LLM 识别出知识空白时：

- **网络搜索** 支持 Tavily、SerpApi 或 SearXNG，查找相关资料并返回完整内容（非截断摘要）
- **Provider 独立配置** —— Tavily 和 SerpApi 使用各自 API Key；SerpApi 支持选择搜索引擎，SearXNG 使用实例 URL 和搜索分类
- **多条搜索查询** —— 摄入时由 LLM 生成，针对搜索引擎优化
- **LLM 智能主题生成** —— 从图谱洞察触发时，LLM 读取 overview.md + purpose.md 生成领域精准的研究主题和查询（非泛泛关键词）
- **用户确认对话框** —— 研究主题和搜索查询可编辑，确认后才开始研究
- **LLM 综合** 搜索结果生成 Wiki 研究页面，并交叉引用现有 Wiki
- **思维链展示** —— 综合过程中 `<think>` 块显示为可折叠区域，自动滚动到最新内容
- **自动摄入** —— 研究结果自动进入两步摄入流程，提取实体/概念到 Wiki
- **任务队列** —— 最多 3 个并发任务
- **研究面板** —— 专用侧边面板，动态高度，实时流式进度

### 14. 浏览器扩展（网页剪藏）

<p align="center">
  <img src="assets/4-chrome_extension_webclipper.jpg" width="100%" alt="Chrome 扩展网页剪藏">
</p>

原始设计提到了 Obsidian Web Clipper。我们构建了**专用 Chrome 扩展**（Manifest V3）：

- **Mozilla Readability.js** 精确提取文章内容（去除广告、导航、侧边栏）
- **Turndown.js** 将 HTML 转换为 Markdown，支持表格
- **项目选择器** —— 选择剪藏到哪个 Wiki（支持多项目）
- **本地 HTTP API**（端口 19827，tiny_http）—— 扩展 ↔ 应用通信；WebUI 从 `/api/v1/health` 读取剪藏桥状态，并通过同源的 `/api/v1/clips/*` 接口轮询与配置剪藏桥，因此只有扩展需要能访问 19827 端口
- **自动摄入** —— 剪藏内容自动触发两步摄入流程
- **剪藏监听** —— 每 3 秒轮询新剪藏，自动处理
- **离线预览** —— 即使应用未运行也能显示提取的内容

### 15. 多格式文档支持

原始设计聚焦于纯文本/Markdown。我们支持保留文档语义的结构化提取：

| 格式 | 方法 |
|------|------|
| PDF | 内置 pdfium + 文件缓存；六种可选引擎（MinerU、Docling、Marker、PaddleOCR、PyMuPDF、pdfmux）解析复杂排版 |
| DOCX | docx-rs —— 标题、加粗/斜体、列表、表格 → 结构化 Markdown |
| PPTX | ZIP + XML —— 逐页提取，保留标题/列表结构 |
| XLSX/XLS/ODS | calamine —— 正确的单元格类型、多工作表支持、Markdown 表格 |
| EPUB/MOBI | 提取电子书元数据、章节和正文，转换为可摄取内容 |
| 图片 | 原生预览（png, jpg, gif, webp, svg 等） |
| 视频/音频 | 内置播放器 |
| 网页剪藏 | Readability.js + Turndown.js → 干净的 Markdown |

> PDF 解析引擎在**设置 → PDF 解析引擎**中选择。内置 **pdfium** 引擎是默认选项，无需任何配置。**MinerU**（云端或自托管 Local API）、**Docling**、**Marker**、**PaddleOCR（PP-StructureV3）**、**PyMuPDF** 与 **pdfmux** 均为可选。本地引擎全程在你自己机器上处理，提取的图片保存到项目管理的 `wiki/media/<资料>/<引擎>/` 目录。若引擎失败，LLM Wiki 会回退到内置解析器。

#### PDF 引擎选择

| 引擎 | 需要模型 | 说明 |
|------|---------|------|
| **pdfium**（默认） | 否 | 内置解析器——快速、零配置 |
| **MinerU** | 否 | 云端 API 或自托管 `mineru-api`；本地服务自行管理模型（mineru 2.x 支持 `MINERU_MODEL_SOURCE=modelscope`，默认即国内源） |
| **Docling**（IBM） | 是（约 500MB–1GB） | 版面与表格结构模型；设置页可一键下载 |
| **Marker** | 是（约 3GB） | Surya 神经管线；CPU 较慢——可指向 `marker-api` 端点分摊算力 |
| **PaddleOCR** | 是（约 500MB+） | PP-StructureV3；对中文扫描件表现突出 |
| **PyMuPDF** | 否 | 快速原生文本提取 |
| **pdfmux** | 仅 `[tables]` 需要 | 自愈式多通道提取，并给出逐页置信度 |

Docling 与 Marker 也可运行在**远程 HTTP 端点**（`docling-serve` / `marker-api`）——当推理需要交给带 GPU 的机器时很有用。

**模型一键下载。** 设置页为每个引擎显示状态徽标（未安装 / 未下载模型 / 已就绪）与**下载模型**按钮。下载源是全局选项：**国内镜像**（Hugging Face 模型走 hf-mirror.com，PaddleOCR 走百度 BOS，默认）或**官方源**。模型落在引擎自己的缓存目录，离线部署时拷贝该目录即可。

**切换引擎。** 新引擎对之后导入的 PDF 生效；已摄取的 PDF 仍保留旧解析结果，直到你**重新扫描原始资料**——摄取缓存会记录产出该条目的引擎，因此重新扫描会用新引擎重新解析。

### 16. 文件删除级联清理

原始设计没有删除机制。我们新增了**智能级联删除**：

- 删除资料文件时同时移除其 Wiki 摘要页面
- **三重匹配** 查找相关 Wiki 页面：frontmatter `sources[]` 字段、资料摘要页面名称、frontmatter 章节引用
- **共享实体保护** —— 链接到多个资料的实体/概念页面仅从其 `sources[]` 数组中移除被删除的资料，而非删除整个页面
- **索引清理** —— 被移除的页面从 index.md 中清除
- **Wiki 链接清理** —— 指向已删除页面的失效 `[[wikilinks]]` 从其余 Wiki 页面中移除

### 17. 可配置上下文窗口

原始设计中没有。用户可配置 LLM 接收多少上下文：

- **4K 到 1M tokens 滑块** —— 适配不同 LLM 的能力
- **比例预算分配** —— 更大的窗口按比例获得更多 Wiki 内容
- **60/20/5/15 分配** —— Wiki 页面 / 聊天历史 / 索引 / 系统提示

### 18. 跨平台兼容

原始设计与平台无关（抽象模式）。我们处理了具体的跨平台问题：

- **路径规范化** —— 统一的 `normalizePath()` 在 22+ 个文件中使用，反斜杠 → 正斜杠
- **Unicode 安全字符串处理** —— 基于字符而非字节的切片（防止中文文件名导致崩溃）
- **浏览器 WebUI** —— macOS、Windows、Linux 上通过无头服务 + 默认浏览器访问
- **跨平台启动脚本** —— `start.bat`（Windows）和 `start.sh`（macOS / Linux）启动本地服务并打开 WebUI

### 19. 其他新增

- **国际化** —— 中英文界面（react-i18next）
- **设置持久化** —— LLM 提供商、API 密钥、模型、上下文大小、语言保存在服务端应用状态中
- **Obsidian 配置** —— 自动生成 `.obsidian/` 目录及推荐设置
- **Markdown 渲染** —— 带边框的 GFM 表格、代码块、聊天和预览中的 wikilink 处理
- **多 LLM 提供商** —— OpenAI、Anthropic、Google、Ollama、自定义 —— 各有特定的流式传输和请求头
- **可配置 LLM 超时** —— 可针对较慢的本地模型和长任务调整请求超时
- **可配置 Firecrawl** —— 支持可选 API Key 和自定义 Base URL，可连接托管或自部署服务
- **可折叠文件侧栏** —— 可收起 Knowledge/Files 导航并保存折叠状态
- **项目维护** —— 支持 ZIP 导入导出迁移和确定性重建 `wiki/index.md`
- **dataVersion 信号** —— 图谱和 UI 在 Wiki 内容变更时自动刷新

## 技术栈

| 层级 | 技术 |
|------|------|
| 运行时 | Python 无头服务（FastAPI）+ 浏览器 WebUI |
| 前端 | React 19 + TypeScript + Vite |
| UI | shadcn/ui + Tailwind CSS v4 |
| 编辑器 | Milkdown（基于 ProseMirror 的所见即所得） |
| 图谱 | sigma.js + graphology + ForceAtlas2 |
| 搜索 | 分词搜索 + 图谱关联度 + 可选向量（LanceDB） |
| 向量数据库 | LanceDB（Python，嵌入式，可选） |
| 文档解析 | pdf-extract + MinerU 云端/本地 + docx-rs + calamine + EPUB/MOBI 提取 |
| 国际化 | react-i18next |
| 状态管理 | Zustand |
| LLM | 流式 fetch（OpenAI、Anthropic、Google、Ollama、自定义） |
| 网络搜索 | Tavily、SerpApi、SearXNG JSON API |

## 安装

### 使用 start.bat / start.sh 启动

前置条件：Node.js 20+、Python 3.12、uv。项目不再提供桌面安装包。

```bash
git clone https://github.com/nashsu/llm_wiki.git
cd llm_wiki
npm install
npm --prefix mcp-server ci && npm run mcp:build   # 可选：构建 MCP Server
uv sync
```

在项目根目录启动本地服务，WebUI 地址为 `http://127.0.0.1:19828`，脚本会自动打开默认浏览器：

```bash
./start.sh    # macOS / Linux —— Ctrl+C 停止
start.bat     # Windows —— 关闭控制台窗口停止
```

两个脚本都会先执行 `npm run build:no-typecheck`（缺少 `node_modules/` 时自动安装依赖），同时构建 WebUI 与后台摄取 Worker。设置 `LLM_WIKI_SKIP_BUILD=1` 可跳过构建、复用现有 `dist/` 与 `dist-worker/`。Linux 上资料源监听会周期性重扫大型项目目录，可用 `LLM_WIKI_LINUX_RESCAN_INTERVAL_MS` 调整间隔（默认 60 秒）。

Python 服务会托管 `node dist-worker/index.mjs`；因此 Node.js 需在运行时保持安装，而不仅用于构建。Worker 离线期间摄取命令会落盘排队，WebUI 不会作为回退执行这些命令。仅重建 Worker 可执行 `npm run build:worker`。研究、去重以及浏览器端的资料源 / 剪藏监听未迁移到 Worker。

### Docker 部署

支持使用 Docker Compose 在 Linux 服务器运行，也可在 GitHub Actions 中手动构建镜像，在运行页面下载镜像包后使用 `docker load` 导入。配置、项目文件和已保存的任务状态通过 `/data` 持久化。具体构建、SSH 隧道访问及迁移步骤见 [Docker 部署文档](DOCKER.md)。

### Chrome 扩展

1. 打开 `chrome://extensions`
2. 启用「开发者模式」
3. 点击「加载已解压的扩展程序」
4. 选择 `extension/` 目录
5. 使用 `Alt+Shift+L`（macOS 为 `Command+Shift+L`）直接剪藏当前页面；可在 `chrome://extensions/shortcuts` 中自定义快捷键

## 快速开始

1. 启动应用 → 创建新项目（选择模板）
2. 进入 **设置** → 配置 LLM 提供商（API 密钥 + 模型）
3. 可选：在 **设置** 中配置网络搜索 Provider 和 source 文件夹自动监听
4. 进入 **资料源** → 导入文档（PDF、DOCX、MD 等）
5. 观察 **活动面板** —— LLM 自动构建 Wiki 页面
6. 使用 **聊天** 查询你的知识库
7. 浏览 **知识图谱** 查看关联
8. 查看 **审核** 处理需要你关注的项目
9. 定期运行 **Lint** 维护 Wiki 健康度

## 本地 HTTP API + MCP Server + AI Agent Skill

LLM Wiki 内置一个本地 HTTP API（监听 `http://127.0.0.1:19828`，Token 鉴权，仅本机可达），任何外部工具——包括 **Claude Code**、**Codex** 这类 AI Agent，或者任意能发 HTTP 请求的脚本——都可以直接查询你的知识库：

- `GET /api/v1/health` —— 服务状态（无需鉴权）；同时以 `clip.status` / `clip.port` 上报网页剪藏桥状态
- `GET /api/v1/projects` —— 项目列表
- `GET /api/v1/projects/{id}/files` / `files/content` —— 读取文件树与内容
- `GET /api/v1/projects/{id}/wiki/pages-index` —— 批量读取全部 Wiki 页面的路径与 8 KB 头部（frontmatter + 首个标题），供侧边栏目录树使用；跳过 `index.md`、`log.md`、隐藏目录与符号链接
- `GET /api/v1/projects/{id}/ingest/traces` —— 每个任务最新的完整摄取追踪快照，用于会话回填
- `GET /api/v1/clips/pending`、`POST /api/v1/clips/project`、`POST /api/v1/clips/projects` —— 以同源方式访问网页剪藏桥的待处理队列与项目选择
- `POST /api/v1/projects/{id}/search` —— **Hybrid 混合检索**（关键词 + 向量），返回 `mode`、`tokenHits`、`vectorHits`，每条结果带 `vectorScore`
- `POST /api/v1/projects/{id}/chat` —— 非流式 Rust 后端 Agent 聊天接口，返回助手消息、引用、用量和工具事件；支持 Wiki/Source/Web/AnyTXT 检索，`mode: "deep"` 会扩展证据收集范围
- `GET /api/v1/projects/{id}/graph` —— Wikilinks 知识图谱
- `POST /api/v1/projects/{id}/sources/rescan` —— 触发后端重新扫描
- `POST /api/v1/projects/{id}/pages/embed` —— 为外部创建或更新的单个 `wiki/*.md` 页面建立向量索引，无需重建整个向量数据库

在 **设置 → API + MCP** 中开启 API、生成 Token，并按需选择是否允许本机无鉴权访问。

对于兼容 MCP 的客户端，LLM Wiki 还内置了 `mcp-server/`。执行 `npm run mcp:build` 构建后，**设置 → API + MCP** 会展示一份可复制的 MCP 客户端配置，并自动填入当前机器上的真实入口路径。MCP 工具复用同一套 API 能力，因此 Agent 可以直接列出项目、读取文件、执行 Hybrid 检索、查看图谱、触发资料源重新扫描，并调用同一套 Rust 后端 Agent 聊天接口，不需要再手写 HTTP 调用。

### 一条命令把 AI Agent 接进你的知识库

LLM Wiki 配套的 **agent skill** 单独维护在另一个仓库。把它装进 Claude Code / Codex / 任意兼容 skills 的 runtime：

```bash
npx skills add https://github.com/nashsu/llm_wiki_skill.git --skill llm-wiki
```

安装完成后，Agent 就能响应 "我的 LLM Wiki 里关于 X 是怎么说的"、"在我的知识库里搜 Y"、"展示我 wiki 图谱里 Z 的邻居"、"重新索引我的资料源" 等请求——直接调用本机运行的 App，默认只读，引用 wiki 页面路径方便你在 App 内核对。

- **Skill 仓库**：<https://github.com/nashsu/llm_wiki_skill>
- **触发约束**：刻意**不会**响应"搜我的笔记"/"看我的 Obsidian / Notion / Logseq"这类泛指的请求——只有你明确说 LLM Wiki / `我的 wiki` / `我的知识库` 时才会被调用。

## 项目结构

```
my-wiki/
├── purpose.md              # 目标、关键问题、研究范围
├── schema.md               # Wiki 结构规则、页面类型
├── raw/
│   ├── sources/            # 上传的文档（不可变）
│   └── assets/             # 本地图片
├── wiki/
│   ├── index.md            # 内容目录
│   ├── log.md              # 操作历史
│   ├── overview.md         # 全局概要（自动更新）
│   ├── entities/           # 人物、组织、产品
│   ├── concepts/           # 理论、方法、技术
│   ├── sources/            # 资料摘要
│   ├── queries/            # 保存的聊天回答 + 研究
│   ├── synthesis/          # 跨资料分析
│   └── comparisons/        # 并列对比
├── .obsidian/              # Obsidian 仓库配置（自动生成）
└── .llm-wiki/              # 应用配置、聊天历史、审核项
```

## Star History

<a href="https://www.star-history.com/?repos=nashsu%2Fllm_wiki&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=nashsu/llm_wiki&type=date&theme=dark&legend=top-left" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=nashsu/llm_wiki&type=date&legend=top-left" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=nashsu/llm_wiki&type=date&legend=top-left" />
 </picture>
</a>

## 许可证

本项目基于 **GNU 通用公共许可证 v3.0** 授权 —— 详见 [LICENSE](LICENSE)。
