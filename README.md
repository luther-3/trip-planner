# 行旅计划 · Trip Planner

旅行中，选出想去的景点往往不难。更费时间的是：住在哪儿才顺路？酒店列表里的“近地铁”到底有多近？收藏的餐厅适合哪一顿？

行旅计划把这些问题放到同一份行程里处理。先排景点，再选住宿。你在订房平台上按预算筛选，把列表截图交给程序核对，从最多 5 家候选里选定酒店，最后按实际住宿位置安排每天的行程。**程序不会替你下单、订房或购票。**

[首发说明](docs/first-beta.md) · [从源码启动](#从源码启动) · [配置与使用](docs/guide.md) · [开发与验证](docs/development.md) · [安全与隐私](SECURITY.md)

<p>
  <img src="docs/images/workspace.png" width="66%" alt="桌面工作台：新建旅程，选择日期和旅行偏好">
  <img src="docs/images/mobile.png" width="20%" alt="移动端页面：连接电脑、打开工作台和查看离线行程">
</p>

上图来自隔离环境的桌面工作台和移动端网页，不含私人行程。

## 一次旅行怎么规划

1. **选城市、日期和交通偏好。** 模型根据高德地点和已审核的本地资料组织景点。没有知识库也能开始。
2. **比较住宿区域。** 开启酒店功能后，比较不同区域的通勤与价格潜力，选定搜索范围。列表需自己从订房平台获取，不需要把平台账号交给程序。
3. **上传列表截图。** 核对识别出的名称，选择均衡、通勤或低价偏好。列表起价不是指定房型的成交价；开业、装修和距离信息缺失时不要当成已核实。
4. **选一家酒店完成行程。** 结合酒店和每日路线安排活动。餐饮候选尽量兼顾距离、类型和重复次数，候选不足时不保证每餐凑满。预约信息缺少可靠来源时仍需自行核对。
5. **带到手机上。** 手机在线工作台使用电脑的服务。出发前把行程保存到手机，断开电脑后仍能查看已保存的内容。

## 运行方式

| 方式 | 能做什么 | 条件 |
| --- | --- | --- |
| Windows 桌面端 | 管理 API、启动服务、进入规划工作台 | 推荐使用 Windows x64，源码启动见下文 |
| 浏览器 | 规划、导入资料、筛选酒店、查看和导出行程 | 需要运行中的电脑服务 |
| Android 伴侣 | 在线规划、保存行程、离线查看、资料暂存与备份 | 新规划需连接电脑；首次登录可能需要再次输入密码 |
| iOS | 有共享源码与工程 | 尚未完成独立构建和真机验收 |

**当前是源码测试版，不含安装包。** 项目面向个人实例，不提供公共云服务或多用户资料隔离。行程和原图保存在本地，但模型、视觉识别和地图查询会向所配置的服务发送数据，可能计费。

## 从源码启动

使用 Windows PowerShell、系统安装的 **CPython 3.13 x64** 和 **Node.js 24**。在仓库根目录打开新终端，不要从另一个已激活的虚拟环境创建环境。先创建虚拟环境：

```powershell
py -3.13 -m venv .venv
```

如果系统提示找不到 `py` 或 `No installed Python found`，先确认已安装 3.13，再用实际解释器路径替代上一条命令。例如，使用 Windows 默认的个人安装位置：

```powershell
& "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe" -m venv .venv
```

以上两种方式只需成功执行一种。然后安装依赖并构建网页：

```powershell
.\.venv\Scripts\python.exe -m pip install --require-hashes -r backend\requirements-windows-py313.lock
.\.venv\Scripts\python.exe -m pip check
npm.cmd ci --prefix frontend --ignore-scripts
npm.cmd run build --prefix frontend
```

**选一种方式启动即可。** 桌面向导和下方网页模式默认使用不同的资料目录，不要为同一端口同时启动两个后端。

### 方式一：桌面向导

```powershell
Set-Location desktop
npm.cmd ci
node node_modules/electron/install.js
$profileDir = Join-Path $env:LOCALAPPDATA 'TripPlannerSource'
npm.cmd run dev -- --trip-user-data-dir "$profileDir" --trip-config "$profileDir\config\desktop.env"
```

首次安装 Electron 需要下载对应版本的运行时，`npm ci` 成功不代表运行时已下载。若下载长时间没有进展，请检查网络或参阅[开发说明](docs/development.md#桌面运行时下载)，不要关闭 TLS 校验。

首次使用请选择一个未使用过的目录。以后用相同的目录和参数启动。填写连接密码、模型地址、模型 ID、模型密钥和高德 Web 服务 Key，确认创建本机资料。等服务就绪，点击“打开规划工作台”。桌面向导会启用局域网访问，仅在可信网络使用；只想在本机使用，请选方式二。

### 方式二：仅在本机用浏览器

```powershell
if (!(Test-Path backend\.env)) { Copy-Item backend\.env.example backend\.env }
notepad backend\.env
```

设置 `APP_ENV=production`，填写自己的 `APP_ACCESS_PASSWORD`、`LLM_BASE_URL`、`LLM_MODEL_ID`、`LLM_API_KEY`、`AMAP_API_KEY`。保留默认的回环地址和前端路径。保存后运行：

```powershell
.\.venv\Scripts\python.exe backend\run.py
```

打开 [本机工作台](http://127.0.0.1:8000/)。若看到 JSON 而不是网页，先确认已设置生产模式并重启。基础配置不会自动开启截图、餐饮等可选能力，见[配置对照表](docs/guide.md)。

## 项目来源与许可

本项目在 Datawhale [《从零开始构建智能体》第十三章旅行助手示例](https://github.com/datawhalechina/hello-agents/tree/main/code/chapter13/helloagents-trip-planner)的基础上改编。重构了规划与地图核验流程，增加了本地知识、截图筛选、持久化任务、行程版本、桌面管理和移动端。当前规划主路径使用高德 REST，不需要单独启动高德 MCP 服务。

改编作品沿用 [CC BY-NC-SA 4.0](LICENSE)，需署名、非商业性使用、相同方式共享。第三方组件另按各自许可使用，见[来源与第三方声明](THIRD_PARTY_NOTICES.md)。

