# 来源、改动与第三方组件

本项目改编自 Datawhale 社区 [Hello-Agents 教程](https://github.com/datawhalechina/hello-agents) 的 [第十三章智能旅行助手示例](https://github.com/datawhalechina/hello-agents/tree/main/code/chapter13/helloagents-trip-planner)。感谢原作者和贡献者。原作[许可](https://github.com/datawhalechina/hello-agents/blob/main/LICENSE.txt)及本项目改编材料沿用 [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/deed.zh-hans)，见 [LICENSE](LICENSE)。本项目为独立改编，未主张上游背书。

主要变更：用受约束的高德 REST 查询与事实核验替代原示例的主要 MCP 调用流程；加入本地知识审核、住宿区域与截图筛选、餐饮候选、票务与准备提示、SQLite 任务及行程版本、桌面与移动应用；重新设计界面与图标。

## 组件和服务

- 模型调用使用 [HelloAgents](https://github.com/jjyaoao/HelloAgents)（Python 包 `hello-agents==0.2.9`，安装元数据为 CC-BY-NC-SA-4.0）。模型及[高德](https://lbs.amap.com/)服务需自行开通，服务条款不随本项目许可转让。
- 后端使用 FastAPI、Uvicorn、Pydantic、HTTPX、Pillow 等，版本和哈希见 [Windows Python 锁文件](backend/requirements-windows-py313.lock)。构建工具另见 [构建依赖](backend/requirements-desktop-build.txt)。
- Web 与移动端使用 Vue、Ant Design Vue、Capacitor、Axios、jsPDF 等，版本及可用许可元数据见 [前端锁文件](frontend/package-lock.json)。桌面使用 Electron、Electron Packager，见 [桌面锁文件](desktop/package-lock.json)。
- Android 工程使用 [Gradle Wrapper](https://github.com/gradle/gradle)（[Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0)）。移动端生成的框架文件及第三方资源遵循原组件的许可。

以上为源码来源索引，不将第三方依赖统一改授本项目许可。分发二进制时还需保留 Electron、Chromium、Python、原生组件及捆绑依赖的许可与通知，逐项核对实际包内的文件；仅有包名或自动生成的元数据不能代替必需的完整通知。
