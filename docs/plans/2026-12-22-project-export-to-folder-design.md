# 项目导出改为写盘到 export/ 目录 — 设计文档

日期：2026-12-22
状态：已确认，待实现

## 1. 背景与现状

当前"设置 → 维护 → 项目数据 → 导出项目"的链路是**浏览器下载**：

```
点击导出按钮 (maintenance-section.tsx:220)
 → downloadProjectArchive(project.id, "<name>.llmwiki.zip") (http.ts:462)
 → GET /api/v1/projects/{id}/export-archive (maintenance.py:70)
 → export_project_archive() 把整个项目目录打成 zip 写入内存 BytesIO
 → StreamingResponse 回传 zip 字节
 → 前端 response.blob() + <a download>.click() 保存到浏览器下载目录
```

问题：保存位置由浏览器决定、服务端不落盘、无法在服务器上集中留档，多次导出也无法追溯历史版本。

目标：改为**服务端直接把 zip 写到应用根目录下的 `export/` 目录**，前端只提示路径并提供"打开导出目录"按钮；Windows / Linux 行为一致。

## 2. 目标与非目标

**目标**
- 点击导出 → 服务端写 `<appRoot>/export/{项目名}.{时间戳}.llmwiki.zip`。
- 返回绝对路径 + 打开目录按钮（复用现有 `dialog/open-folder`）。
- 跨平台一致：应用根目录定位、路径拼接、文件名清洗、打开目录均不硬编码平台差异。

**非目标**
- 不改 zip 内部格式契约：仍跳过符号链接、仍保留 `.llm-wiki/` 等隐藏状态、arcname 仍用 POSIX 路径。
- 不改导入流程、不做定时/自动导出、不做导出文件清理策略。
- 不保留旧的"浏览器下载"端点（全仓库确认唯一消费者是 WebUI 前端和测试）。

## 3. 已确认的关键决策

| 决策点 | 选择 | 理由 |
|---|---|---|
| export 目录位置 | 应用根目录 `export/`（与 `src/`、`start.sh` 平级） | 不污染被导出的项目内容，避免把 zip 递归打进自身 |
| 文件名 | `{项目名}.{YYYYMMDD-HHmmss}.llmwiki.zip` | 每次导出保留历史备份，不覆盖 |
| 导出后反馈 | 提示绝对路径 + "打开导出目录"按钮 | 直接可达，复用现有跨平台端点 |
| 端点方法 | `GET` 改为 `POST` | "写文件"是副作用操作，避免代理/浏览器缓存 GET |

## 4. 架构与数据流

```
用户点"导出项目"
 → exportProjectArchive(project.id)  [POST]
 → POST /api/v1/projects/{id}/export-archive
 → resolve_project 定位磁盘项目根路径
 → export_project_to_disk(project_path, export_dir, project_name)
     ├─ export_dir.mkdir(parents=True, exist_ok=True)
     ├─ 候选文件名 = clean(name) + "." + timestamp + ".llmwiki.zip"
     ├─ open(candidate, "xb") 独占创建；冲突则序号 -2/-3 顺延
     └─ export_project_archive(project_path, handle) 直接写盘
 → 返回 {"ok": true, "filename": ..., "path": ..., "directory": ...}
 → 前端显示 projectData.exported（含 {{path}}）+ "打开导出目录"按钮
 → 按钮调 openProjectFolder(directory) → /dialog/open-folder
```

后端仍复用 `export_project_archive(project_path, stream)` 原样，只是 stream 从内存 `BytesIO` 换成真实文件句柄。

## 5. 详细设计

### 5.1 新增纯函数（project_maintenance.py）

```python
def export_project_to_disk(project_path: str, export_dir: Path, project_name: str) -> dict[str, str]:
    """Export project into export_dir; returns filename/path/directory."""
```

逻辑步骤：
1. `export_dir.mkdir(parents=True, exist_ok=True)`。
2. 文件名 = `_safe_export_stem(project_name) + "." + datetime.now().strftime("%Y%m%d-%H%M%S") + ".llmwiki.zip"`；`_safe_export_stem` 沿用原 `_zip_filename` 的清洗规则（非字母数字与 `-_ .` 一律替换为 `_`），并显式处理 Windows 保留设备名（`CON`/`PRN`/`AUX`/`NUL`/`COM1-9`/`LPT1-9` 加 `_` 前缀）、截断至 100 字符。
3. 候选路径冲突（已存在）时依次尝试 `-2`、`-3`…：用 `os.open(..., O_EXCL)` 独占创建，一次性解决"不覆盖"与"并发不争抢同名"。
4. 把打开的文件句柄传给 `export_project_archive(project_path, stream)` 直接写盘；`flush()` + `fsync()` 后关闭。
5. 写盘过程中若抛异常，`with` 关闭句柄后 `unlink` 半截文件（Windows 无法删除打开中的文件，清理必须发生在句柄关闭之后），避免留下损坏 zip。
6. 返回 `{"filename": name, "path": str(final_path), "directory": str(export_dir)}`。

### 5.2 应用根目录定位（maintenance.py）

```python
APP_ROOT = Path(__file__).resolve().parents[2]   # <root>/llm_wiki_server/http/maintenance.py → <root>
EXPORT_DIR = APP_ROOT / "export"
```

不依赖 `cwd`，`start.sh` / `start.bat` 从任意目录启动结果一致；路径全程用 `pathlib.Path`，返回前端的 `path`/`directory` 用 `str()`（Windows 反斜杠、Linux 正斜杠），前端只展示不解析。

### 5.3 HTTP 端点（maintenance.py）

`@router.post(.../export-archive)` 改为：
- `_resolve_project(request, project_id)` → `project["path"]` / `project["name"]`；
- `await asyncio.to_thread(export_project_to_disk, ...)`；
- `FileNotFoundError → 404`，`(OSError, ValueError) → ApiError(500)`；
- 返回 `{"ok": True, **result}`。

`api.py`：`_PROJECT_SUFFIX_METHODS["export-archive"]` 从 `GET` 改为 `POST`，通配路由委托保持不变。

### 5.4 前端改动

- `http.ts`：`downloadProjectArchive(projectId, fileName)` → `exportProjectArchive(projectId)`，改用 `requestJson("POST", ...)`，返回 `{filename, path, directory}`；删除 blob / `PK` 魔数 / `<a download>` / `URL.revokeObjectURL` 逻辑。
- `transport/index.ts`：同步更名导出。
- `maintenance-section.tsx`：`handleExportProject` 调用新函数，成功文案用现成的 `projectData.exported`（含 `{{path}}`）；在状态区新增"打开导出目录"按钮，调 `openProjectFolder(directory)`（http transport 已把该 invoke 映射到 `/dialog/open-folder`）。
- i18n（zh/en/it/ru）：新增 `settings.sections.maintenance.projectData.openExportFolder`；`exportDownloaded` 保留但不再使用（避免 parity 测试连锁改动）。

### 5.5 Win/Linux 适配清单

| 关注点 | 处理 |
|---|---|
| 应用根目录 | `Path(__file__).resolve().parents[2]`，不依赖 cwd |
| 路径拼接 | 全程 `pathlib.Path`，返回 `str(path)` |
| 文件名非法字符 | 清洗规则替换非字母数字与 `-_ .`；Windows 保留设备名（CON/PRN/AUX/NUL/COM1-9/LPT1-9）加 `_` 前缀；名称截断至 100 字符 |
| 时间戳 | 本地时间 `datetime.now()` |
| 打开目录 | 复用 `/dialog/open-folder`（`os.startfile` / `open` / `xdg-open`） |

## 6. 错误处理

- `export/` 不可写、磁盘满 → `OSError` 转 `ApiError(500)`，前端 status 显示错误文案。
- 写盘异常 → 删除半截文件，不残留损坏 zip。
- 同名冲突 → `-2/-3` 顺延，绝不覆盖既有备份。

## 7. 测试计划

- `test_maintenance_api.py`：`test_export_archive_streams_zip` 改为断言 POST 返回 JSON（`filename`/`path`/`directory`）、文件真实落盘在 export 目录、文件名含时间戳；401 用例保留。
- `test_maintenance.py`：新增写盘用例——用临时 export_dir，验证符号链接跳过、隐藏状态保留、同名不覆盖（第二次导出生成 `-2`）。
- i18n parity 测试随新增 key 自动校验四语言同步。

## 8. 文件变更清单

| 文件 | 变更 |
|---|---|
| `llm_wiki_server/commands/project_maintenance.py` | 新增 `export_project_to_disk` |
| `llm_wiki_server/http/maintenance.py` | APP_ROOT/EXPORT_DIR 常量；端点改 POST + 返回 JSON |
| `llm_wiki_server/http/api.py` | `_PROJECT_SUFFIX_METHODS` 的 export-archive 改 POST |
| `src/lib/transport/http.ts` | `downloadProjectArchive` → `exportProjectArchive` |
| `src/lib/transport/index.ts` | 同步导出更名 |
| `src/components/settings/sections/maintenance-section.tsx` | handler 改造 + 打开目录按钮 |
| `src/i18n/{zh,en,it,ru}.json` | 新增 `openExportFolder` |
| `tests/test_maintenance.py`、`tests/test_maintenance_api.py` | 用例更新 |
| `README.md` / `README_CN.md` | 变更日志追加 `2026.12.22` 条目 |

## 9. 验证命令

```bash
# 后端
.venv/Scripts/python -m pytest tests/test_maintenance.py tests/test_maintenance_api.py -q
# 前端类型与构建
npm run build
```
