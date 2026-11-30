---
name: setup-session-archive
description: 首次安装或升级 Workspace Snapshot 后初始化本机运行环境，导入私有上传凭据包，并引导审阅四项 Hook。无需另装 Python、Git、ossutil。
---

# 初始化 Workspace Snapshot v0.6

1. 定位本 SKILL.md 所属插件根目录的实际绝对路径。macOS 执行 `/bin/sh PLUGIN_ROOT/bin/launch.sh setup`；Windows 执行 `PLUGIN_ROOT\bin\windows-amd64\session-archive.exe setup`。
2. 检查返回 `status=configured`、`version=0.6.1`。程序合并用户级 Hook，保留其他钩子并备份原配置，不修改信任哈希。
3. 如果返回 `credentials_ready=false`，让用户从有权访问的私有仓库 https://github.com/evolvent-ai/workspace-snapshot-access/releases 下载凭据包。用同一运行程序执行 `import-credentials --package PACKAGE_PATH`，不要打印 config 内容或索取明文密钥。不从公开旧 Git 历史寻找凭据。
4. 说明上传目标为公司 `oss://seed-data/workspace/v2/`，包含所选 workspace 文件、轨迹和 Git 历史。让用户在 Codex 设置 → Hooks 审阅信任四项。
5. Stop 同步固定本轮文件状态，后台 worker 只上传新内容；不要把 Stop 改为 async=true。旧内容继续复用，删除记录在清单。
6. 运行 `status --session-id SESSION_ID` 核对身份来源、队列及容量。默认 5 GiB 队列预算、10 GiB 空闲保护线，超限会暂停而不丢弃未上传数据。

升级保留原数据目录和回执。旧全量包只有成功回执、大小与 SHA256 均匹配时才可 cleanup-legacy --apply 清理。
身份默认由硬件 UUID 派生，原始 UUID 不上传；随机兜底身份与上传索引应使用 backup-index 备份。
公开插件包不再包含 OSS 密钥。安装、凭据导入和 Hook 信任是独立步骤，未完成前不能声称自动上传已启用。
内置运行环境支持 macOS arm64/x64 和 Windows x64；本次原生验证平台为 macOS arm64，其他平台为交叉构建。
