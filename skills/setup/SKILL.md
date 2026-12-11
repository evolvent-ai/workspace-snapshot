---
name: setup-session-archive
description: 初始化或升级 Workspace Snapshot，导入私有上传凭据包，审阅四项 Hook；默认采集全部会话，可单独关闭。无需另装 Python、Git、ossutil。
---

# 初始化 Workspace Snapshot v0.8.0

1. 定位本 Skill 所属实际插件根目录，macOS 执行 `/bin/sh PLUGIN_ROOT/bin/launch.sh setup`；Windows 执行 `PLUGIN_ROOT\bin\windows-amd64\session-archive.exe setup`。
2. 核对 `status=configured`、`version=0.8.0`。setup 合并用户级 Hook，备份配置并保留其他 Hook，不修改信任哈希。
3. credentials_ready=false 时，从有权访问的 https://github.com/evolvent-ai/workspace-snapshot-access/releases 下载私有凭据包，以实际入口执行 `import-credentials --package PACKAGE_PATH`。已有凭据继续复用，不打印密钥，不从公开 Git 历史提取凭据。
4. 在 Codex 设置 → Hooks 审阅信任四项。Stop 保持同步，短时采集，后台上传。
5. 默认采集全部未显式关闭的 session，首次 Hook 自动登记 cwd（Git 使用仓库根目录）。无有效目录或为用户主目录/磁盘根目录/插件状态目录时，仅采集轨迹并提示选择文件目录。可用 `session-on --session-id SESSION_ID --root ABSOLUTE_PROJECT` 调整范围；`session-off` 单独关闭。
6. `status --session-id SESSION_ID` 查看开关、范围、baseline_ready 与进度；`session-off --session-id SESSION_ID` 停止后续采集/请求但保留待上传数据。

首次基线分批建立，可能不是某轮瞬间状态；完成后后续轮次短时固定变化。超时会明确标记区间采集，不冒充完整瞬间快照。默认 5 GiB 缓存、10 GiB 空闲保护；内容上传确认后立即回收，旧队列不会自动全局排空。
升级保留原数据和回执；旧 v0.6 队列可在明确选择会话后用 `upload-pending --session-id SESSION_ID --include-legacy` 续传。旧 v1 失败数据不自动删除。
内置 macOS arm64/x64、Windows x64 运行时；原生验证为 macOS arm64，其余交叉构建。公开插件不含上传密钥。
