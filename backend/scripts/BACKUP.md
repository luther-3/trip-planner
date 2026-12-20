# 代码与本地资料备份

本工具不调用模型，不覆盖已有目录，不导出 `.env`。SQLite 使用 online backup，包含 WAL 中已提交的数据；按数据库引用复制知识图片及酒店原图，检查 SHA-256、数据库完整性和外键。Git bundle 只包含**已提交**的历史，工作区状态另存到清单，不能代替提交未完成代码。

## 操作顺序

1. 等待页面任务结束，关闭后端进程，避免备份期间新增图片或改变数据库引用。不要在任务处理时备份。
2. 从工程根目录执行以下命令。确认实际数据目录；默认路径如下。目的地必须是数据目录外、尚不存在的目录。

   ```powershell
   .\.venv\Scripts\python.exe backend\scripts\backup_project.py create --database backend\data\trip_planner.sqlite3 --destination D:\trip-backups\20261002 --repository (Get-Location).Path
   .\.venv\Scripts\python.exe backend\scripts\backup_project.py verify D:\trip-backups\20261002
   ```

3. 将整份备份复制到另一块磁盘或可信备份位置，再执行 `verify`。备份含私人旅行资料及图片，应按私人数据保存；目录内不含运行所需API密钥。
4. 恢复演练只能选**新目录**，不能直接覆盖正式 `backend/data`：

   ```powershell
   .\.venv\Scripts\python.exe backend\scripts\backup_project.py restore D:\trip-backups\20261002 --destination D:\trip-restore-check\20261002
   git clone D:\trip-backups\20261002\code.bundle D:\trip-restore-check\code
   ```

5. 核对恢复目录中数据库和 `knowledge-assets`、`hotel-assets` 均存在；在隔离副本配置 `APP_DATA_DIR` 后再进行页面验收。密钥需另行配置。正式替换数据前必须停服务并保留原数据，不由此脚本自动执行。

## 范围与限制

- 不备份日志、虚拟环境、依赖缓存、构建文件、未被数据库引用的孤立图片和未提交源码；代码可通过 bundle 恢复后重新安装和构建。
- 清单哈希检测意外损坏，不是对恶意篡改的数字签名；只恢复可信来源备份。
- 本地备份不等于异地备份，也不等于已推送Git远程。未配置远程仓库时不会自动创建或推送。
- 缺图、哈希不符、活动任务、恢复目标已存在都会报错，不能绕过检查宣称备份完成。
