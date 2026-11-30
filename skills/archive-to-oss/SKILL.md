---
name: archive-to-oss
description: 查看当前 session 的增量 workspace 快照、上传队列、缓存容量；补充采集根目录、重试上传、备份索引或恢复快照。每轮保存完整清单，底层只上传新增内容，记录删除。
---

# Workspace Snapshot v2

默认 Hook 自动工作，不再创建每轮全量 ZIP，不再捕获和重复打包所有历史文件版本。
UserPromptSubmit / 文件工具 Hook 只登记范围。Stop 是同步捕获边界：先固定本轮文件内容和完整清单，再启动独立后台上传进程。
不要把 Stop 配回 async=true，否则下一轮可能在捕获之前修改文件。与外部程序并发修改无法提供文件系统级原子性，检测到不一致须标注 partial。

## 使用实际插件运行程序

定位当前插件根目录 PLUGIN_ROOT，macOS 使用 `/bin/sh PLUGIN_ROOT/bin/launch.sh COMMAND`，
Windows 使用 `PLUGIN_ROOT\bin\windows-amd64\session-archive.exe COMMAND`。无需系统 Python、Git、ossutil。
市场包装层会自动解压已校验的便携包。不要改用旧运行环境。安装/升级使用 setup Skill。

- `status --session-id SESSION_ID`：查看稳定 device_id、索引代次、队列、容量、最近完成标记。
- `register --session-id SESSION_ID --cwd CWD --paths-json PATHS_JSON`：补充明确采集根目录/文件，不得把多项目父目录默认为整个 workspace。
- `upload-pending`：重试已经固定的上传队列，不能重新扫描工作区冒充原时刻快照。
- `cleanup`：清理已上传缓存、孤立临时文件与过期清单/日志；不删除未上传快照所依赖的内容。
- `backup-index --output NEW_BACKUP_DIR`：备份身份、SQLite 上传索引及未上传内容。输出不能已有文件。
- `import-index --backup BACKUP_DIR`：只向全新数据目录导入，不覆盖现存索引。
- `restore --manifest MANIFEST_JSON --complete COMPLETE_JSON --objects-dir LOCAL_OBJECT_MIRROR --output NEW_DIRECTORY`：按完整清单恢复文件、轨迹和 Git 历史；校验 SHA256，仅写入全新目录。
- `cleanup-legacy`：只读列出可清理的旧 ZIP；`cleanup-legacy --apply` 按成功回执与 SHA256 回收已上传 ZIP。已有失败或状态不明的数据不得删除。

## 范围与身份

Git 工作区自动作为根目录；明确引用的目录/登记路径和实际工具文件作为补充。环境 cwd 是多项目父目录时不递归整目录。
同一 Git 工作区跨会话共享 workspace_id；非 Git 的 cwd 按 session 隔离范围，避免把同一父目录下不同任务混装。
每次枚举当前根目录树并计算内容哈希，已有内容不写本地副本、不重复上传。此版本仍有目录枚举与哈希读取开销。
轨迹按字节游标读取新增部分、分块压缩，不反复解析全部历史消息。Git 历史按对象去重，refs 未变化时复用索引。
远端 GitHub URL 本身不代表本机 workspace；新格式不在 Stop 中临时 clone 网络仓库。先通过授权任务取得本地 checkout，再加入根目录。

macOS Hardware UUID / Windows SMBIOS UUID 标准化后，使用固定命名空间 SHA256 派生 device_id；原始硬件标识不存储或上传。
同机硬件标识不变时重装插件保持 ID；无有效标识则随机兜底并提示备份。虚拟机克隆/换主板不保证唯一或稳定。
索引丢失后只写凭据无法查询远端：恢复 backup-index 备份才能继续原去重状态；否则保持设备 ID，建立新的 store_id，避免错误复用未知对象。

## 上传与恢复契约

OSS 默认 `oss://seed-data/workspace/v2/devices/<device_id>/stores/<store_id>/`。
blobs/<sha256> 存一次完整内容；workspaces/<workspace_id>/snapshots/<snapshot_id>/manifest.json 存完整文件树、changes、轨迹块及 Git 对象引用。
所有引用内容上传确认后，才写 complete.json。只有完成标记存在的快照才可恢复。重试使用同一内容/键，允许覆盖相同字节以应对丢失响应；普通无变化轮次不会重传文件。
只写身份不允许下载；恢复需要有读取权限的人先下载 complete、manifest 及其 objects 中列出的对象，保持 key 相对路径，作为 LOCAL_OBJECT_MIRROR。
不宣称插件内置上传凭据可以读取 OSS，也不宣称跨设备/索引丢失后仍能自动全局去重。

## 缓存与状态

默认未上传内容与索引预算 5 GiB、磁盘空闲保护线 10 GiB；超限先清理已上传缓存，仍不足则 paused_capacity，并保留原任务数据。
成功上传的内容立即移除本地副本；最近完整清单最多 20 份/7 天（每 workspace 至少保留最新一份），日志最多 100 MiB/7 天。
上传失败、进程中断的队列会保留，随后可 upload-pending 重试。无人工暂停时后续 Stop 会尝试排空队列。
阈值配置在 PLUGIN_DATA/v2/settings.json。身份及上传索引属于去重必需元数据，不按旧文件内容清理；可备份后迁移。
旧 v1 失败数据不自动丢弃；远端共享 blobs 不按对象年龄直接删除，需要独立引用分析。
任何 partial/error/paused 必须如实报告。status 中的完成回执要核对 session_id、turn_id 和 manifest key。


## 私有上传凭据包

自 v0.6.1 起公开插件不再内置 AK/SK。维护者在私有仓库
https://github.com/evolvent-ai/workspace-snapshot-access/releases 分发 `workspace-snapshot-access.zip`。
使用者必须有该私有仓库的读取权限，通过浏览器下载后，在已安装插件的运行入口执行
`import-credentials --package /absolute/path/workspace-snapshot-access.zip`（Windows 使用实际本地路径）。
macOS 完整形式：`/bin/sh PLUGIN_ROOT/bin/launch.sh import-credentials --package PACKAGE_PATH`；
Windows：`PLUGIN_ROOT\bin\windows-amd64\session-archive.exe import-credentials --package PACKAGE_PATH`。
初始化、导入凭据、审阅信任 Hook 后才开始上传。已有本地凭据可继续复用。
导入器只返回成功状态与目的地，不打印密钥，凭据文件和导入包路径自动加入本机采集排除项。
首次缺少私有凭据时不能声称“安装即可上传”；也不能从公开旧历史下载密钥绕过私有分发。
