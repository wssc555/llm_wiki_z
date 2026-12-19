# Docker 部署与手动构建镜像

镜像包含构建后的 WebUI 和 Python 服务，使用 Python 3.12，以 UID/GID `10001:10001` 运行。当前构建目标为 Linux AMD64。镜像不会包含本机项目、任务、API Key 或模型权重；这些数据需要通过持久化目录迁移。

## 使用 GitHub Actions 构建并下载

1. 将这些文件提交并推送到 GitHub 默认分支。
2. 打开仓库 **Actions → Build downloadable Docker image → Run workflow**。
3. 选择构建分支，填写 `tag`（默认 `latest`），然后手动运行。
4. 构建完成后，在运行页面底部的 **Artifacts** 下载 `llm-wiki-<tag>-linux-amd64`，也可点击构建摘要中的下载链接。下载包保留 7 天。
5. 解压下载的 ZIP，得到 `llm-wiki.tar`，将它传到服务器并导入：

```sh
docker load --input llm-wiki.tar
```

导入后的镜像名称为 `llm-wiki:<tag>`。该工作流只有 `workflow_dispatch` 触发器，push 和 pull request 不会触发镜像构建。原有 CI 工作流保持自己的触发方式。不发布到镜像仓库，无需 registry 登录或 Packages 写入权限。

构建直接导出 tar，不再额外载入 runner 的 Docker 镜像仓库；Artifact 使用低压缩级别 1，减少打包 CPU 开销。保留多阶段构建缓存（`mode=max`），方便后续构建复用前端和 Python 依赖层。未执行 runner 全盘工具清理。

## 在 Linux 服务器运行

先导入下载的镜像，再将仓库的 `compose.yaml` 下载到服务器。在同目录创建 `.env`，标签与构建时填写的值一致：

```dotenv
LLM_WIKI_IMAGE=llm-wiki:latest
```

```sh
docker compose up -d --no-build --pull never
docker compose logs -f
```

本地从源码构建：

```sh
docker compose up -d --build
```

Compose 使用 Linux host 网络，服务监听服务器的 `127.0.0.1:19828`。现有 WebUI 只向回环连接注入浏览器认证信息，因此这里保留回环访问。不要直接改成普通端口映射并假设浏览器认证仍然可用。该示例以 Linux Docker Engine 为目标，未验证 Docker Desktop。

在自己的电脑建立 SSH 隧道：

```sh
ssh -N -L 19828:127.0.0.1:19828 user@server
```

保持隧道连接，浏览器打开 `http://127.0.0.1:19828`。如果电脑的 19828 端口已被占用，可以将 `-L` 左边的端口改成 19829，并访问 `http://127.0.0.1:19829`。不建议通过公网反向代理直接公开此回环认证入口。

## 持久化与项目迁移

Compose 的 `wiki-data` 命名卷挂载到 `/data`：

| 容器目录 | 内容 |
| --- | --- |
| `/data/app` | 应用配置、项目注册信息和受管理的模型数据 |
| `/data/projects` | 建议存放知识库项目，包含原始资料、Wiki、`.llm-wiki` 任务状态与向量库 |
| `/data/cache` | 模型下载缓存，包括 Hugging Face 和 PaddleX 缓存 |

在 WebUI 中创建或打开项目时，使用容器内的路径，例如 `/data/projects/my-wiki`。项目不能放到 `/app` 等非持久化目录。普通 `docker compose down` 会保留数据卷；`docker compose down -v` 会删除数据卷及其中的数据。

从已有机器迁移时，先暂停任务并等待文件写入稳定，再将完整知识库项目目录复制到该卷的 `/data/projects/` 下，包含隐藏的 `.llm-wiki`。例如将已准备好的项目目录复制进去：

```sh
docker compose cp ./my-wiki llm-wiki:/data/projects/my-wiki
docker compose exec --user root llm-wiki chown -R 10001:10001 /data/projects/my-wiki
```

也可以把导出的 `.llmwiki.zip` 解压到该目录。随后在 WebUI 中按容器路径打开项目并配置模型。Windows 上原有的绝对项目路径需要重新选择；未完成任务的恢复遵循现有队列逻辑。这里迁移的是已持久化的任务状态，不包含正在进行的模型请求。

容器没有桌面文件选择器，涉及服务器原生文件夹选择的功能可能不可用；迁移时优先使用上述目录复制方式，项目路径输入使用 `/data/projects/...`。

如果改用宿主机目录挂载 `/data`，需提前为目录赋予 UID/GID `10001:10001` 的读写权限。备份时应先停止服务，并备份整个 `/data`，同时包含应用配置和所有项目目录。

## 构建与功能范围

- 构建使用 `package-lock.json` 和 `uv.lock` 锁定依赖；前端先执行现有 `npm run build`，最终镜像不包含 Node.js 构建环境。
- 当前 Python 依赖强制包含多个 PDF/OCR/机器学习引擎及其传递依赖，镜像、下载包和构建缓存可能很大，首次构建和下载耗时较长。工作流不再删除 runner 预装工具；若实际构建磁盘不足，需要使用更大磁盘的 runner。Artifacts 会占用仓库的 Actions 存储配额。
- 模型权重在使用时按现有功能下载，不在构建阶段下载。镜像未配置 GPU 运行环境，也不保证所有可选 OCR 引擎无需额外组件即可运行。
- 该镜像运行 WebUI/Python 服务，不包含可选的 Node.js MCP Server。浏览器扩展剪藏服务使用独立端口与本地地址，远程访问需要另行配置隧道和扩展。
- 健康检查访问容器内的 `/health`；它只验证 HTTP 服务存活，不验证模型接口是否可用。
