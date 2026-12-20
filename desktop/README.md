# 桌面源码模式（D0）

本目录是独立的 Electron 宿主项目。源码模式桌面窗口管理由本程序拥有的 Python 后端，并提供本机 API 设置与显式首次初始化；它仍不是安装包或独立发行版，也不包含 Python 依赖冻结、安装器、自动升级、托盘、日志台或备份台。

启动前需有当前仓库的 `.venv`、`backend/desktop_entry.py`、可用的 `frontend/dist` 和桌面项目依赖。桌面宿主从 `.venv/pyvenv.cfg` 解析真实 Python 可执行文件，并将子进程 `PYTHONPATH` 固定到本仓库 `.venv/Lib/site-packages`；不会通过 `py.exe` 或 PATH 搜索解释器。宿主用固定 Electron 44.9.1 与 `@electron/packager` 20.3.0，但 D0 不生成或分发打包结果。

从仓库根目录首次安装桌面项目依赖：

```powershell
Set-Location desktop
npm ci
```

在桌面项目目录运行源码模式：

```powershell
npm run dev
```

源码模式保留 `backend/.env` 作为本人开发环境的默认配置路径，兼容现有使用者。若隔离验收首次初始化，必须显式把 `--trip-config` 指向临时 `userData/config/desktop.env`，并把 `--trip-user-data-dir` 指向同一临时 userData；不能让测试读到仓库默认 `.env`：

```powershell
npm run dev -- --trip-user-data-dir "D:\temp\trip-profile" --trip-config "D:\temp\trip-profile\config\desktop.env"
```

管理窗口中的“本机 API 设置”只编辑当前外置 dotenv 配置。秘密不回填；留空保留原值，只有显式点击“清除”才删除。按钮只做本机配置校验和保存，不测试远端连通性、额度或余额。保存后下次启动生效；运行中的服务不会因保存而停止或热重启。网页地图缺少浏览器字段时只影响地图，不会自动调用地图或模型服务。

首次设置只允许在受控默认 `userData/config/desktop.env` 与 `userData/data` 均不存在旧配置/资料/已知 profile 标记时，由用户显式创建。程序会在独立 staging 中创建新 SQLite 和电脑 identity，完整性校验通过后再发布。已有 profile 缺配置或缺数据库时仅显示恢复提示，不会改当新用户或重建空库。中断的初始化只能接续同一 setup 标记。

本阶段自动验收仅使用临时配置和资料。接续已有正式资料前，仍须按部署门确认旧服务停写、完成备份校验；不要把源码模式通过当作已完成正式资料切换。

宿主关闭窗口时只向它启动的 Python 子进程发送协议化停止命令并等待实际退出；若停止尚未确认，它不会强制终止进程。端口冲突会显示错误，不自动接管端口上已有的服务。`--trip-user-data-dir` 是源码/隔离验收用参数，要求绝对路径，并应在申请单实例锁前指定；管理页面不能更改该路径或其他启动参数。

## 隔离 Electron 验收

此命令复用 `frontend/node_modules/playwright` 中的 `_electron` API，不增加 Playwright 依赖。原有服务启动/同源网页登录/端口冲突/单实例场景仍使用临时配置、资料和非 8000 端口；另有首次设置场景用临时 `userData/config/desktop.env` 与假 API 参数，实际走可信桌面设置 IPC → Python control stdin → 新 SQLite/identity → health 与登录。profile 的共享 Worker 保持开启；隔离 trip/图片 fixture 在第一实例正常退出后，通过原有取消流程结清队列，再冷启动测试保存下一端口、现有进程不热重启、重开后新值生效及 trip/图片摘要/identity 保持。假 Provider 请求计数必须为零。成功/失败截图和不含凭据、nonce、原始子进程流的 JSON 摘要默认写到 `%LOCALAPPDATA%\TripPlanner\M0Toolchain\logs\desktop-d0-electron-*\`；可用 `TRIP_DESKTOP_EVIDENCE_DIR` 指定证据根目录。

```powershell
Set-Location desktop
npm run test:electron:isolated
```

该验收只使用临时隔离资料，不应用默认正式配置测试；它也不代表用户正式资料已迁移、手机网络/防火墙已连通或桌面发行版已经可独立安装。

## D1 Windows portable 目录

D1 的发布形式是可解压的 Windows x64 目录，不是管理员安装器。它把 Electron 宿主、冻结后端和 `frontend/dist` 放在可替换程序目录中；配置、SQLite 与知识/酒店图片必须留在程序目录之外。不会自动搜索仓库 `.env`、工作区 Python、虚拟环境或 `PYTHONPATH`。

运行时配置默认位于 Electron `userData/config/desktop.env`，或可给程序传入绝对 `--trip-config`。已有配置必须明确指定绝对 `APP_DATA_DIR`，其目录和 `trip_planner.sqlite3` 必须已存在且位于程序目录外。首次用户可以从桌面管理窗口显式创建受控默认配置与独立数据库；缺少已知 profile 的配置或数据库不会自动初始化，旧实例必须恢复备份/原文件。

只有在 `desktop/build/runtime-*/backend-runtime/` 中已有通过验收的 `trip-backend.exe` 与 `runtime-manifest.json`，且 `frontend/dist` 已由项目既有流程生成后，才运行打包脚本：

```powershell
Set-Location desktop
npm run package:portable -- --backend-runtime (Resolve-Path ".\build\runtime-<id>\backend-runtime").Path
```

脚本要求明确指定冻结后端目录，不扫描或猜测“最新”stage；它核对 runtime manifest 与当前后端源码哈希，只复制宿主白名单、后端运行目录和前端静态资源。临时工作区在忽略的 `desktop/build/` 下，portable 目录写入新的 `desktop/dist/portable-*`，`overwrite` 固定为 `false`；不会覆盖已有包、外置配置或资料。输出的 `portable-manifest.json` 记录全部包内文件的 SHA-256、大小、版本与许可引用；manifest 自身不计入其文件哈希清单。

打包后的真实 smoke 和“同 schema 程序目录替换＋backup_project.py 备份/恢复”验收使用显式 `--package-dir` 及全新的临时安装、配置、data、userData 与非 8000 端口。额外覆盖默认 `userData/config/desktop.env` 的实际首次设置、显式建库、共享 Worker/核心能力、保存后不热重启、再启动加载新端口及完整截图/酒店能力；只填本机 fake API 参数，要求 Provider 请求数为零。冷重开应复用同一 userData 的合法登录 Cookie，并通过同源 session API 验证；首次设置仍须真实登录。SQLite trip、原图 SHA 与 identity 在 seed/取消任务及设置重启前后保持，serve/control/inspect 子进程分别归类并逐阶段收尾。缺失默认配置现应显示可显式设置的 fresh/idle；已有 profile 丢 DB 仍禁止自动建库。

```powershell
Set-Location desktop
npm run test:electron:packaged -- --package-dir "D:\path\to\行旅计划-win32-x64"
```

该命令只在显式传入已构建的 portable 目录时启动 Electron；不会构建或覆盖产品包。完整包、缺配置/缺库/端口冲突、单实例、两目录接续及备份恢复均以测试证据为准。隔离 smoke 不等于批准切换正式资料；切换前仍须停写并完成已校验备份。
