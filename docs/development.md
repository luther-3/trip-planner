# 开发与验证

## 从哪里读代码

前端以 Vue 3、TypeScript 和 Ant Design Vue 构建。桌面管理窗口由 Electron 提供，规划工作台仍使用同一套网页；Capacitor 将手机的本地页面和设备能力连接起来。服务端用 FastAPI 和 SQLite 在本机保存任务与版本。

```mermaid
flowchart TD
  A[网页 / 手机在线工作台] --> B[FastAPI 会话与规划请求]
  M[Android 本地伴侣] -->|连接与保存| B
  M -->|断开电脑| S[已保存行程和本地资料]
  E[桌面管理窗口] -->|设置与启动| B
  B --> D[(SQLite 任务与版本)]
  D --> W[后台 Worker]
  W --> K[已审核知识与高德地点核验]
  K --> P[模型组织景点行程]
  P --> H[可选：区域选择与酒店列表识别]
  H --> U[用户确认酒店]
  U --> F[最终行程与餐饮、票务准备]
  F --> D
```

| 入口 | 职责 |
| --- | --- |
| [后端应用](../backend/app/api/main.py) | 组装配置、服务、路由和后台 Worker |
| [规划请求](../backend/app/api/routes/planning_requests.py) | 异步提交、重查与结果读取；旧同步接口仅用于兼容 |
| [规划器](../backend/app/agents/trip_planner_agent.py) | 整理已核验的地图与知识事实，调用模型并验证结果 |
| [酒店流程](../backend/app/api/routes/hotel_thin_flow.py) | 住宿区域、列表名称、候选核对与最终酒店选择 |
| [前端路由](../frontend/src/main.ts) | 网页会话、断线重试与手机恢复保护 |
| [桌面宿主](../desktop/src/main.js) | 区分管理窗口和无管理权限的业务窗口，管理自有服务 |

## Windows 开发环境

先完成[根目录安装](../README.md)。Windows 源码宿主需要标准库 venv 的 `pyvenv.cfg` 提供实际解释器路径。不要用已激活的其他虚拟环境或 `uv venv` 替代这一步。安装二进制包前请检查 Python 3.13 和 Node 24 均为 x64。只使用主页面时无需 JDK 和 Android SDK。

前端开发可在一个终端启动配置为 development 的后端，在另一终端进入 frontend 执行 `npm.cmd run dev`。默认 Vite 会代理到 8000，切勿用它替代隔离测试服务器。使用生产同源入口验证网页地图和完整的发行行为。

## 桌面运行时下载

在 desktop 目录执行 `node node_modules/electron/install.js` 下载锁定版本。若 npm 依赖已装好但出现运行时缺失，请单独重试这一条，不必重建 Python 环境或清空资料。

已有可信的 Electron 下载缓存时，可在当前 PowerShell 会话把 `$env:electron_config_cache` 指向缓存根目录，再执行安装命令。这里需要的是下载工具的缓存目录结构，不是单个 ZIP 或解压后的应用目录。使用依赖包提供的校验值，不跳过完整性验证。

## 测试顺序

在仓库根目录运行。测试环境不需要个人 API Key。不要在后端或桌面测试运行时重建前端，避免 Vite 暂时清空 dist。

```powershell
Set-Location frontend
npm.cmd run build
npx.cmd --no-install cap copy
node --test tests/*.test.mjs
npx.cmd --no-install playwright install chromium
npm.cmd run test:e2e
Set-Location ..\desktop
npm.cmd ci
node node_modules/electron/install.js
npm.cmd run test:node
npm.cmd run test:electron:isolated
Set-Location ..
node desktop/scripts/run-backend-isolated.cjs
```

- 浏览器测试使用独立回环端口，不代理 8000。未模拟的 API 返回 503。可用 `E2E_BROWSER` 指定本机 Chromium 浏览器的绝对路径。仅验证会话与恢复时可用 `npm.cmd run test:e2e:session-guard`。
- 涉及真实 HTTP 的套件单独运行。先在**临时空数据库、模拟服务**上启动相应测试夹具，再指定 `E2E_REAL_SUITE`、`E2E_BASE_URL` 和 `--config tests/playwright-real.config.ts`。见[套件与端口约束](../frontend/tests/real-fixture.ts)。这些测试可能写入资料，不要指向日常使用的实例。
- 后端启动器使用独立临时目录、空配置指针和 pytest 文件/网络检查。报告位置会打印到终端。Windows 符号链接权限不足时，相关用例可能跳过。
- 图标测试区分本机重新渲染与已审核的整套资源摘要。不同浏览器的像素结果可能不同；修改 SVG 后必须重新导出并审核所有目标尺寸。

## 依赖和打包

`backend/requirements.txt` 是直接依赖，Windows 发行与 CI 使用带哈希的锁文件。若更新依赖，在标准 Python 3.13 x64 环境中运行以下命令，审查差异后再用新虚拟环境重新安装。更新 certifi 时需要独立核对公共 CA 证书包的 SHA-256 和桌面打包白名单，不允许任意 PEM 文件入包。

```powershell
uv pip compile backend/requirements.txt --python .venv/Scripts/python.exe --generate-hashes --only-binary :all: --no-header --no-annotate -o backend/requirements-windows-py313.lock
uvx pip-audit --disable-pip --no-deps -r backend/requirements-windows-py313.lock
npm.cmd audit --prefix frontend
npm.cmd audit --prefix desktop
```

[Windows 独立打包](../desktop/README.md)需在已提交且干净的 Git 副本中进行。先执行 `./backend/packaging/build_runtime.ps1 -StageId local-check`，再按桌面说明指定 runtime 目录。编译 Android 前在 frontend 执行 `npm.cmd run cap:sync`，用 Android Studio 打开 android 工程；调试 APK 不作为正式分发包。iOS 需要独立的 Mac、签名环境和真机测试。

## 反馈问题

请提供运行方式、系统、最短复现步骤、预期与实际结果。图片先打码；不要附带配置文件、数据库或个人备份。有关凭据或资料暴露的问题，请按[安全说明](../SECURITY.md)处理。
