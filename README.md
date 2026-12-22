# Workspace Snapshot

按 Codex 轮次保存 workspace 当前状态。每份快照都有完整文件树和删除记录，但文件内容按 SHA256 去重：未变化的内容不再重复上传，不再每轮生成历史全量 ZIP。

## 安装

桌面端 **插件 → 添加市场**：Source `evolvent-ai/codex-marketplace`，Git ref `main`，Sparse paths 留空。
在 **Evolvent AI** 中安装 **Workspace Snapshot**，运行初始化，再在 **设置 → Hooks** 审阅信任四项。

```sh
codex plugin marketplace add evolvent-ai/codex-marketplace --ref main
codex plugin add workspace-snapshot@evolvent-ai
```

v0.8.1 起，一体包内置维护者授权公开分发的共享 OSS 只写 AK/SK。macOS arm64/x64、Windows x64 的便携运行包自带 Python 和 Git 实现；使用者无需安装这些依赖。首次初始化自动安装内置凭据，无需单独下载凭据包或手填 AK/SK。
便携包支持 macOS arm64、macOS x64 和 Windows x64。Windows UUID 使用系统 PowerShell/CIM；虚拟机 ID 不保证唯一。

## v0.8.4 Windows Hook 启动修复

Codex 可使用 CMD、Windows PowerShell 或 PowerShell 7 执行 Hook。Setup 生成的命令直接启动 EXE，遇到空格或特殊字符时显式调用系统 PowerShell。插件进程自行选择用户数据目录，不再依赖 CMD 的环境变量语法。

更新后重新运行 Setup，核对 `version=0.8.4`、`status=configured`、`credentials_ready=true`。Windows 还应返回 `hook_self_test.ok=true`。本人在 Codex 设置中重新审阅四项用户 Hook。无需开启 Full Access。建议只保留一套生效的归档 Hook。

Windows Setup 写入配置前，用临时用户目录和模拟输入验证 CMD、Windows PowerShell 及安装在标准位置的 PowerShell 7。自检失败会保留原 Hook 配置。可执行 `hook-check` 复测已安装的当前版本。自检不运行 Stop 或访问 OSS，也不能替代真实会话测试。

Windows 自检摘要在 `data/diagnostics/last-setup.json`。进入插件后的 Hook 异常按动作保留最近一条 `last-<action>-error.json`，仅记录时间、动作、异常类型和错误码。Shell 在插件启动前的错误需查看 Codex 运行记录。

## v0.8.3 恢复 v0.6.1 的自动采集范围

自动模式无需预登记目录。按会话采集当前 Git 工作树、工具参数涉及的外部文件及用户明确引用的目录（递归）。若文件或目录位于其他本地 Git 仓库，范围会扩展到该仓库的完整工作树和 Git 历史。普通非 Git 当前目录、仅用于搜索的目录不会因此被整棵采集。

- 工具路径来自本会话 Hook 和启用后新增的会话轨迹。路径是从参数推断的，可能包含尝试访问的文件，不能证明读取成功。脚本内部、搜索过程及动态拼接的路径可能无法识别。
- 信任前先确认外部文件和关联仓库也允许上传到公司 OSS。使用 `session-on --root` 固定范围后，不再自动补充外部路径。使用 `session-off` 关闭单个会话。
- 用 `status --session-id SESSION_ID` 检查 `scope_source`、`root_sources`、`scope_notice` 和 `coverage_gaps`。首次没有文件时继续识别后续事件，只有轨迹时标记采集不完整。完成后可查看 `progress.workspace_files`。
- 保留 v0.8 系列的分批上传、缓存保护、会话关闭和启用边界。升级后重新运行 Setup 并本人审阅四项 Hook。

## v0.8.2 Windows 兼容性与 Git 还原

Windows 便携启动器为插件及其后台进程使用 UTF-8，避免中文配置和路径被错误解码。安装命令遇到异常时返回非零退出码。备份与导入结束后释放 SQLite 文件锁。还原 Git 历史时保留原有分支和 HEAD，避免额外创建默认分支。

升级后重新运行 Setup 并审阅四项 Hook。在新会话完成一轮后查看 `status`。若仍为 `enabled_waiting_for_first_hook`，请核对会话 ID、Hook 信任状态以及命令是否指向当前版本运行时。

## v0.8.0：默认采集全部会话、分批上传

**默认采集全部会话**。初始化、上传凭据就绪并信任 Hook 后，每个会话由 Hook 自动识别范围。无需逐个 session-on；可以用下面命令调整范围或单独关闭：

```text
session-on --session-id SESSION_ID --root /absolute/project --root /absolute/output
status --session-id SESSION_ID
session-off --session-id SESSION_ID
```

命令使用下方便携运行入口。可以显式 `--exclude node_modules --exclude .venv` 缩小范围，排除项写入清单；默认不静默排除用户文件。工具命令中的执行器路径不再扩展采集范围。

1. 未启用会话立即返回；普通工具 Hook 解析路径并记录活动，不递归扫描目录、复制内容或打开 SQLite。
2. 首次基线后台分批采集、上传、释放缓存。基线总量可以超过 5 GiB，不必先全部落盘。重启重新枚举目录，已确认内容复用。
3. 基线完成后，Stop 在约 5 秒预算内固定变化；网络上传在后台。超过预算转为明确的区间采集。已有固定清单等待上传时，后续轮次仍保存自己的版本。
4. ≤1 MiB 的新增内容按约 16 MiB 合包，最多两个 pack 并行上传；较大文件单独上传。每批回执持久化，确认后立即删除本地副本。
5. 每份完成清单记录完整文件树、删除、轨迹块与 Git 历史；内容按 SHA256 去重，可直接恢复所选范围。

**时间语义**：`turn` 表示快速轮次采集；`baseline_interval` / `deferred_interval` 是时间区间，不能声称为回复结束瞬间。基线未就绪的 Stop 会合并到正在进行的基线，该轮没有独立瞬间快照。外部写入可能产生 partial；本实现不是文件系统原子快照。

```text
oss://seed-data/workspace/v2/devices/<device_id>/stores/<store_id>/
  blobs/<content_sha256>
  packs/<pack_sha256>
  workspaces/<workspace_id>/snapshots/<snapshot_id>/
    manifest.json
    complete.json
```

manifest.objects 将内容哈希映射到 blob key 或 pack key + offset + size。只在所有引用已确认上传后写 complete.json。恢复校验 pack 和文件哈希。旧 v2 blob 与新 pack 可共存。
轨迹只采集启用边界以后的新增字节，关闭后再启用不补录关闭期间内容。自动模式按会话和当前 Git 根目录区分 workspace_id，手动模式按根目录和排除项区分。远程仓库先取得本地 checkout 后再加入范围。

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

网络长期不可用时，容量上限与每轮无损保留无法同时保证：本插件选择保留已捕获但未上传的数据，暂停新快照。首次基线可边传边清理，不要求全量内容小于缓存。其他暂停会话占满共享缓存或磁盘不足时仍会等待；可显式续传这些队列或缩小所选范围。后台最多 3 次退避重试（5/10/20 秒），之后保留数据，下一次 Stop/手动命令重试。

## 运维命令

macOS：`/bin/sh PLUGIN_ROOT/bin/launch.sh COMMAND`；Windows：`PLUGIN_ROOT\bin\windows-amd64\session-archive.exe COMMAND`。

```text
status --session-id SESSION_ID
register --session-id SESSION_ID --cwd CWD --paths-json PATHS_JSON
upload-pending --session-id SESSION_ID
upload-pending --session-id SESSION_ID --include-legacy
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
公开便携 ZIP 内含维护者授权分发的共享只写身份，任何下载者均可提取并使用其上传权限；源代码文件不直接写入密钥。远端对象生命周期不能简单按年龄删除共享 blobs，否则会破坏仍保留的快照。

## 构建与维护

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-build.txt
CONVERSATION_OSS_PORTABLE_GIT=1 PYTHONPATH=hooks .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python scripts/build_portable.py
python3 scripts/update_marketplace_payload.py --payload /private/path/workspace-snapshot-NEW.zip --version NEW_VERSION
```

运行时使用 deploy/runtime-assets.json 固定版本与 SHA256，Go 启动器交叉编译。修改 portable.zip 后必须重建 bootstrap；禁止用 Git LFS 指针代替便携包。


## 内置上传凭据（v0.8.1）

公开市场安装包与 Release ZIP 包含现有共享 OSS 只写 AK/SK，目的地为 `oss://seed-data/workspace/`。维护者已明确授权公开分发；获得安装包的人可提取并使用该上传身份。共享密钥不提供员工身份识别或用户级隔离。
全新用户安装插件 → 运行初始化 → 在设置中审阅四项 Hook，即可默认采集。无需单独导入凭据、安装 Python/Git/ossutil 或填写上传目标。
初始化仅在本机尚无凭据时自动安装内置身份，保留已有本机凭据；不打印密钥。内置配置与本机凭据路径加入采集排除项。Hook 信任仍由使用者完成。
仍保留 `import-credentials --package PATH`，供使用其他获授权凭据或旧版本迁移使用，但新用户不必执行。
维护者构建一体包：`python scripts/build_portable.py --credentials /absolute/path/upload-credentials.json`，然后更新市场 payload 时显式添加 `--allow-bundled-credentials`。普通不带 --credentials 的构建仍可生成不含凭据的包。

## 从 v0.6.1 升级

在公司市场更新 Workspace Snapshot，再运行内置初始化 Skill，检查版本为 0.8.4 并重新审阅 Hook。已有私有凭据无需重导。新版本默认采集未显式关闭的会话；已有 session-off 仍有效。旧 v0.6 队列保留且不会自动上传；明确确认旧范围后用带 --include-legacy 的指定会话续传命令。

用户主目录、磁盘根目录和插件状态目录不能作为自动递归根目录。自动登记不扫描旧会话，不补录升级前历史轨迹或重建过去的文件版本。

## 不同使用者在 OSS 中如何区分

当前按设备 device_id、索引 store_id、工作区 workspace_id、快照 snapshot_id 区分，清单含 session_id/turn_id。未实现员工 user_id：不同设备通常分开，同一人的多台电脑不会自动归并，同一系统账号共用插件索引无法区分不同人员。不同系统账号的索引通常不同，因此 store_id 不同。共享 OSS AK/SK 是上传凭据，不是人员身份；目录区分不等于用户权限隔离。
