---
name: archive-to-oss
description: 按 session 启用或关闭 Workspace Snapshot，选择采集目录，查看实时进度、重试分批上传、备份索引或恢复快照。默认全部会话采集，支持逐会话关闭，未变化内容复用，小文件合包。
---

# Workspace Snapshot v0.8

凭据可用且信任 Hook 后，默认归档所有未关闭会话至公司 OSS。自动模式无需预登记目录。按会话采集当前 Git 工作树、工具参数涉及的外部文件及用户明确引用的目录（递归）。若文件或目录位于其他本地 Git 仓库，范围会扩展到该仓库的完整工作树和 Git 历史。普通非 Git 当前目录、仅用于搜索的目录不会因此被整棵采集。
使用实际插件根目录：macOS `/bin/sh PLUGIN_ROOT/bin/launch.sh COMMAND`；Windows `PLUGIN_ROOT\bin\windows-amd64\session-archive.exe COMMAND`。无需系统 Python、Git、ossutil。

Windows 上可运行 `hook-check`，用隔离的模拟会话测试当前安装版本的 Hook 命令。它不会触发 Stop、改写真实会话或上传。自检成功后仍需核对 Codex 信任状态和真实会话回执。

## 选择会话与范围

- `session-on --session-id SESSION_ID --root /absolute/project` 固定手动范围。重复 --root 可一次指定多个目录。自动模式暂停后可用不带 --root 的 session-on 恢复自动识别。
- `--exclude node_modules --exclude .venv`：可选显式排除。默认不排除这些文件；排除项会写入清单，须说明恢复仅覆盖选定范围。
- `session-off --session-id SESSION_ID`：停止该会话采集与后续上传请求，保留待上传数据。已经发出的请求可能完成；重新启用建立新采集代次，不补录关闭期间的轨迹。
- `register --session-id SESSION_ID --cwd CWD --paths-json PATHS_JSON`：为已启用会话追加根目录（JSON 字符串数组），范围变更重新建立基线。
- `status --session-id SESSION_ID`：查看开关、范围、baseline_ready、实时阶段、已处理文件/字节、共享待上传字节、最后更新时间。旧的 uploaded 记录不能代表当前轮完成。

工具文件由参数推断，可能包含尝试访问的路径，也可能漏掉脚本或搜索内部读写。请说明这些限制。只处理本会话启用边界后的新轨迹，不补录关闭期间的内容。手动指定根目录后不再自动扩展。status 的 root_sources 说明来源，coverage_gaps 列出已知限制，progress.workspace_files 为完成时确认的普通文件数。

## 时序与上传

工具 Hook 识别路径并记录活动，不递归扫描、不复制内容、不打开 SQLite。Stop 保持同步，但普通变化捕获预算 5 秒，随后交给独立后台 worker；不要改成 async=true。
首轮 baseline_interval 后台分批建立，不声称是回复结束瞬间。基线完成后快速冻结成功为 turn；超时或容量不足改为 deferred_interval。区间采集过程中发生变化会标记 partial。都不是文件系统原子快照。
未完成的区间基线会复用任务，不把每个 Stop 都排成一份全量扫描；此时被合并轮次没有独立瞬间快照。已固定清单等待上传时，后续轮次仍能固定自己的版本。
每份清单记录完整文件树、删除、轨迹块、Git refs/对象。未变化内容通过 SHA256 和本地索引复用；macOS 元数据未变可跳过重新哈希，Windows 保守重算。
小于等于 1 MiB 的新增对象按约 16 MiB 打包，最多两个 pack 并发 PUT；大文件单独上传。上传确认立即清理本地内容。每批持久化回执，重试会重枚举目录但复用已上传内容，不从零重传。
OSS 路径 `oss://seed-data/workspace/v2/devices/<device_id>/stores/<store_id>/`：大内容在 blobs/<sha256>，小内容在 packs/<pack_sha256>，manifest.objects 记录 key/offset/size。完整清单与 complete.json 在 workspaces/<workspace_id>/snapshots/<snapshot_id>/。
所有引用确认上传后才写 complete.json。丢失响应允许同键重传相同字节，不能保证网络层绝对零重复。

## 运维与容量

- `upload-pending --session-id SESSION_ID`：仅重试此启用会话的当前代次。后台对网络/容量错误最多退避重试 3 次（5/10/20 秒），之后保留队列，下次 Stop 或手动重试恢复；不无限占用进程。
- `upload-pending --session-id SESSION_ID --include-legacy`：显式接管该会话旧 v0.6 或重新启用前的已固定队列。可能含旧版较大范围；先确认原队列范围。不开全局排空、不扫描旧队列的当前目录冒充旧快照。
- `cleanup`：回收已上传副本、过期清单/日志、孤立临时文件；不丢弃未上传数据。
- `backup-index --output NEW_DIRECTORY`：备份身份、SQLite、待上传内容、待传 pack 和会话配置；有活跃采集时稍后重试。
- `import-index --backup BACKUP_DIRECTORY`：仅导入全新数据目录，会话恢复为关闭，须明确重新启用。
- `restore --manifest MANIFEST_JSON --complete COMPLETE_JSON --objects-dir LOCAL_OBJECT_MIRROR --output NEW_DIRECTORY`：校验 pack、内容和完整清单，在新目录恢复。
- `cleanup-legacy` 只读预览；`cleanup-legacy --apply` 仅清理有完整成功回执的旧全量 ZIP。

默认内容队列和索引预算 5 GiB，空闲保护 10 GiB；预留 pack 开销，分批上传释放空间。基线总量可大于缓存预算。网络不可用、其他暂停会话占满缓存或磁盘空闲不足时仍会 waiting_capacity，不删除未上传数据换空间。
默认成功清单最近 20 份/7 天（每 workspace 至少一份），日志 100 MiB/7 天。配置 PLUGIN_DATA/v2/settings.json。device_id、去重索引与游标为必要元数据；不要自行删除。
设备 ID 由 macOS Hardware UUID / Windows SMBIOS UUID 经固定命名空间 SHA256 派生，原始 UUID 不上传。同机硬件标识不变可跨重装；随机兜底时需备份。索引丢失需导入备份，否则新 store_id，不能靠只写凭据查询远端去重。
恢复须使用有读权限的身份预先下载 complete、manifest 及所有 objects.key，按 key 存入本地镜像；只写凭据不能下载。所有 partial/error/waiting 状态如实说明，不能宣称备份完成。

## 内置上传凭据（v0.8.4）

公开便携安装包包含维护者明确授权公开分发的共享只写 AK/SK，目的地 oss://seed-data/workspace/。任何下载者都能提取并使用这组上传身份；它不是员工身份或用户隔离机制。
全新用户运行 setup 即自动安装内置凭据，无需下载私有包、手填密钥或另装依赖。已有本机凭据保留。setup 后仍需本人审阅信任四项 Hook，随后默认采集全部未单独关闭的会话。
不在对话、日志、测试报告中打印密钥。初始化将内置配置与本机凭据路径加入采集排除项。
import-credentials 命令仍保留用于主动换用其他授权凭据；不是新用户必需步骤。

## OSS 中的归属

路径按 device_id / store_id / workspace_id / snapshot_id 分层；manifest 与 complete 记录 session_id 和 turn_id。device_id 是设备标识，不是人员身份。相同设备的不同系统账号通常有独立 store_id；同一账号共用本地索引则无法区分使用者。不同电脑不会自动归并为同一个人。共享 OSS 凭据只表示上传授权，不提供员工身份或用户级隔离。
