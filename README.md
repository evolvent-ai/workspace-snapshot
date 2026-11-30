# Workspace Snapshot

按 Codex 轮次保存 workspace 当前状态。每份快照都有完整文件树和删除记录，但文件内容按 SHA256 去重：未变化的内容不再重复上传，不再每轮生成历史全量 ZIP。

## 安装

桌面端 **插件 → 添加市场**：Source `evolvent-ai/codex-marketplace`，Git ref `main`，Sparse paths 留空。
在 **Evolvent AI** 中安装 **Workspace Snapshot**，运行初始化，再在 **设置 → Hooks** 审阅信任四项。

```sh
codex plugin marketplace add evolvent-ai/codex-marketplace --ref main
codex plugin add workspace-snapshot@evolvent-ai
```

源码与公司市场可以公开；凭据通过独立私有仓库分发。macOS arm64/x64、Windows x64 的便携运行包自带 Python 和 Git 实现；使用者无需安装这些依赖。上传身份需从私有凭据包导入，无需手填 AK/SK。
实际原生验证平台为 macOS arm64，其他平台为交叉构建。Windows UUID 使用系统 PowerShell/CIM；虚拟机 ID 不保证唯一。

## 每轮处理

1. 文件工具/用户提示只登记范围，不再无限保留逐次 read/write 中间版本。
2. **Stop 同步**读取当前目录树并固定变化文件，避免下一轮 Agent 改动污染本轮。外部程序并发写入若被检测到，标记不完整。
3. 已上传内容只引用其 hash；新内容进入本地持久队列。目录枚举和文件哈希仍需本地读取，以正确识别新增、修改、重命名和删除。
4. 后台 worker 上传缺少的内容，再上传完整 manifest，最后提交 complete 标记。网络失败可重试，数据队列不会丢失。
5. 上传确认后立即清理本地内容；快照元数据和上传索引分别保留。

每轮清单可单独恢复，不需要逐轮回放。A/B/C → 修改 B → 删除 C → 无变化 → 新增 D 的五轮实测中，每份文件内容各上传一次；第五轮恢复为 A/B2/D，第一轮仍可恢复 A/B/C。

## OSS 布局

```text
oss://seed-data/workspace/v2/devices/<device_id>/stores/<store_id>/
  blobs/<sha256>
  workspaces/<workspace_id>/snapshots/<snapshot_id>/
    manifest.json
    complete.json
```

manifest 包含完整文件树、added/modified/deleted、范围根目录、轨迹块引用、Git 对象与 refs，以及采集问题。
Git 对象同样内容去重，refs 不变时复用历史索引；不再全量生成仓库 ZIP。轨迹按游标分段上传，旧轨迹块复用。

Git 工作区的 ID 按根路径稳定派生；非 Git 父目录按 session 隔离范围。用户明确引用的外部目录和登记文件可以作为额外根目录。
不会把任意 cwd 或搜索目录自动递归；只提供远端 URL 时需先获取本地 checkout。浅克隆、LFS/子模块历史缺口会明确记录。

## 设备身份与重装

`device_id = SHA256("evolvent/workspace-snapshot/device/v1:" + normalized_hardware_uuid)`。
macOS 读取 IOPlatformUUID；Windows 读取 SMBIOS System UUID。原始 UUID 不上传、不落盘，计算规则固定。
同机重装插件、清除配置后，硬件标识不变则 ID 相同；换主板/虚拟机重建不保证相同。无效/全零 UUID 使用随机兜底并记录 backup_required。

上传索引是本地 SQLite，必须独立备份。只写 OSS 凭据无法在索引丢失后查询远端内容；恢复索引备份可延续去重，没备份时使用新的 store_id 代次，避免错误信任未知对象。

## 本地保留与容量

- 新格式内容队列和索引预算：5 GiB；磁盘空闲保护线：10 GiB。
- 已确认上传内容：立即回收本地副本。原始 workspace 文件不删除。
- 近期完整清单：每 workspace 最近 20 份或 7 天，至少保留最新一份。
- 上传失败内容：保留；达到容量限制时暂停新快照并提示，不静默丢弃。
- worker 日志：7 天、100 MiB；无索引的孤立内容清理，临时文件 24 小时后回收。
- 去重索引、轨迹游标、完成回执为必要元数据，不等同于文件内容缓存；索引本身也计入预算。
- 设置文件：`PLUGIN_DATA/v2/settings.json`；默认 PLUGIN_DATA 为 `~/.local/share/conversation-oss-archive/data`。
- 运行环境由安装器维护；旧 v1 上传失败文件不受新队列回收影响，需要单独迁移。

网络长期不可用时，容量上限与每轮无损保留无法同时保证：本插件选择保留已捕获但未上传的数据，暂停新快照。首次基线的待上传唯一内容超过 5 GiB 时也会暂停；需提高 settings.json 的 cache_bytes 或明确缩小采集范围后重试，不会偷偷丢弃文件。

## 运维命令

macOS：`/bin/sh PLUGIN_ROOT/bin/launch.sh COMMAND`；Windows：`PLUGIN_ROOT\bin\windows-amd64\session-archive.exe COMMAND`。

```text
status --session-id SESSION_ID
register --session-id SESSION_ID --cwd CWD --paths-json PATHS_JSON
upload-pending
cleanup
backup-index --output NEW_BACKUP_DIR
import-index --backup BACKUP_DIR
cleanup-legacy
cleanup-legacy --apply
restore --manifest MANIFEST_JSON --complete COMPLETE_JSON --objects-dir LOCAL_OBJECT_MIRROR --output NEW_DIRECTORY
```

恢复需要有 OSS 读取权限的操作者先下载 manifest/complete 和所有引用对象，按 objects[].key 保持相对目录。插件只写身份无法下载，不会申请或扩大权限。
restore 校验清单和内容 SHA256，将文件恢复到 root_id 子目录，Git 历史恢复为独立裸仓库，轨迹恢复为 trajectory.jsonl；原路径记录在 RESTORE.json。
外部指向的符号链接不会自动恢复；不覆盖已有目标目录。没有 complete 标记不能认为快照可恢复。

## 迁移与安全边界

v0.5 及之前全量包继续可用；新版本写入独立 v2 前缀，不修改旧远端对象。
cleanup-legacy 默认只读预览，--apply 仅回收有成功上传回执且大小/SHA256 一致的 ZIP，并保留回执和清理记录。
旧 blobs 没有逐对象远端回执，不能直接删除；维护工具可验证哈希后以硬链接合并本机重复 blobs，保留全部路径和数据。
本次同步捕获是受控轮次边界的扫描，外部进程同时改目录仍可能产生 partial；不是操作系统文件审计或文件系统原子快照。

导入的只写凭据仅允许 seed-data/workspace/* 的 oss:PutObject。每个上传请求发送 Content-MD5，分片核对 ETag。重试允许相同键写入相同字节，解决远端已收但响应丢失的场景；正常未变化文件不重复上传。
公开便携包和当前源码不含真实凭据；私有凭据包包含维护者授权的共享只写身份。旧版本公开历史中的凭据不会因本次更新自动撤销。远端对象生命周期不能简单按年龄删除共享 blobs，否则会破坏仍保留的快照。

## 构建与维护

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-build.txt
CONVERSATION_OSS_PORTABLE_GIT=1 PYTHONPATH=hooks .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python scripts/build_portable.py 
python3 scripts/update_marketplace_payload.py --payload /private/path/workspace-snapshot-NEW.zip --version NEW_VERSION
```

运行时使用 deploy/runtime-assets.json 固定版本与 SHA256，Go 启动器交叉编译。修改 portable.zip 后必须重建 bootstrap；禁止用 Git LFS 指针代替便携包。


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
