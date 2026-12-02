---
project: vald
feature: sidecar-backup
title: Sidecar 备份与恢复一致性
page_type: feature
schema_version: 1
refs:
  - path: pkg/agent/sidecar/service/observer/observer.go
    symbols: [observer, backup, indexDir, errSaveInProgress, isValidMetadata, startBackupLoop]
  - path: pkg/agent/sidecar/service/restorer/restorer.go
    symbols: [Restorer, restore, startRestore]
---
## 一句话职责

把 agent 索引目录流式打包上传到对象存储，并在容器启动前恢复，用 metadata 前后校验保证不上传混合代次。

## 机制是什么

**sidecar 把「索引持久化」从 agent 主进程拆出去**：`observer` 监听文件变化或定时器触发备份，`restorer` 在 init container 阶段把备份拉回本地目录。

**第一个独有机制是「metadata 前后 stat 一致性校验」**。`backup` 在 tar 遍历前 `os.Stat(metadataPath)` 拿到 `pmfi`，遍历后再 `Stat` 拿 `mfi`，用 `os.SameFile`、`ModTime().Equal`、`Size()` 三者比较；任一变化就返回错误并**在 `sw.Close()` 之前中止上传**——注释写明「索引在归档过程中被保存，上传可能混合索引代次」。对于 in-place 布局还额外检查：普通文件 ModTime 晚于遍历前的 metadata 说明保存仍在进行，返回 `errSaveInProgress`。

**第二个独有机制是「失败不提交部分对象」**。`io.Pipe` 一边 `filepath.Walk` 写 tar，一边 `io.Copy(sw, prr)` 上传。`pw.CloseWithError(walk())` 把遍历/打包错误（含 `safety.RecoverFunc` 捕获的 panic）传给读端——普通 `Close()` 只会产生干净 EOF，截断的 tar 会被当成成功上传。上传 writer 的 context 独立可取消，失败路径先 `cancel()` 再 `Close()`，让 S3 multipart/gocloud writer 的最终请求失败，**不会把部分对象提交覆盖上一次好备份**。

**第三个独有机制是「恢复的失败清理与路径逃逸防护」**。`restore` 记录本次创建的 `written` 文件列表，失败时逐一删除，避免重试误认为已有数据；tar-slip 防护用 `file.Join(r.dir, header.Name)` 规范化后检查目标是否仍在 `r.dir` 内——注释明确「`..` 子串检查无效，因为 clean 会解析掉 `..`」。目标文件已存在时提前停止且 `io.ErrClosedPipe` 视为正常停止，不污染进程级 errgroup。

## 怎么实现的

`observer.Start` 同时支持三种触发：定时器（`startTicker`）、文件写入事件（`onWrite`/`onCreate`）与手动 `requestBackup`（非阻塞 channel，满则 Debug 丢弃）。`isValidMetadata` 校验备份文件里的元数据有效性；`indexDir` 返回实际索引目录与 metadata 路径，兼容 origin 布局与 copy-on-write 布局。`startBackupLoop` 串行消费备份请求，避免并发备份互相覆盖。

`backup` 通过 `o.storage.Writer(wctx)` 拿对象存储 writer，`BackupInfo` 记录起止时间与字节数，hooks 的 `BeforeProcess`/`AfterProcess` 包住整个流程；`swClosed` 标志避免成功路径重复 Close。

`restorer` 的 `startRestore` 用 backoff 重试 `restore`；上传/下载 goroutine 的错误只通过 pipe 传递，不返回进程级 errgroup（否则一次失败会取消整个守护进程 context）。

## 关键取舍

**源码事实：** `pkg/agent/sidecar/service/observer/observer.go`（716 行）的 `backup`（第 480 行）注释原文「committing a partial object over the last good backup」与「a metadata file that changed during the walk means the archive may mix index generations」；第 643 行用 `pw.CloseWithError(walk())` 传播打包错误。`restorer.go` 的 `restore`（第 177 行）注释原文「A plain Close() surfaces a clean io.EOF, so a truncated archive would be accepted as complete」；tar-slip 检查在第 305–312 行。

**架构推论：** 「额外一次 stat」换来代次一致性，**是长操作校验源未变的经典手段**。

**架构推论：** 「失败先取消再关闭」把对象存储的多段上传语义纳入一致性协议，**避免部分提交**。

**架构推论：** 「错误只走 pipe」避免备份失败拖垮守护进程，**是可恢复错误的正确隔离**。

**架构推论：** 「路径规范化后检查」防 tar-slip，**比字符串匹配 `..` 正确得多**。

**而有一处主核明显更强：「备份的一致点与恢复验证要可查询」。** vald 用 stat 比较与 hook；PG 有 WAL LSN、`pg_backup_start/stop`、基础备份与时间点恢复协议，**一致性点有明确标识且可验证**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/agent/sidecar/service/observer/observer.go` | `observer` / `indexDir` | 目录发现与布局兼容 |
| `pkg/agent/sidecar/service/observer/observer.go` | `backup` / `errSaveInProgress` | metadata 前后校验与流式上传 |
| `pkg/agent/sidecar/service/observer/observer.go` | `startBackupLoop` / `isValidMetadata` | 串行备份触发与有效性校验 |
| `pkg/agent/sidecar/service/restorer/restorer.go` | `Restorer` / `restore` | 恢复、失败清理与 tar-slip 防护 |

## 参考

- [Vald 源码：sidecar observer](https://github.com/vdaas/vald/blob/main/pkg/agent/sidecar/service/observer/observer.go)
- [Vald 源码：sidecar restorer](https://github.com/vdaas/vald/blob/main/pkg/agent/sidecar/service/restorer/restorer.go)
- [PostgreSQL 时间点恢复文档](https://www.postgresql.org/docs/current/continuous-archiving.html)
- [Go io.Pipe 文档](https://pkg.go.dev/io#Pipe)

## 与主核 / AI 的关系

Sidecar 备份与主核（多模态数据库内核）在「**长操作如何保证一致点并安全失败**」这个问题上同构——而 PG 的在线备份与 WAL 是成熟答案。

**「metadata 前后 stat 校验」在主核里有精确对应：`pg_backup_start` / `pg_backup_stop` 的一致性点与 `pg_locks`。** 两者都保证导出期间源不变化，**PG 的一致性点有 LSN 标识可查询，vald 只有文件 ModTime**。

**「失败先取消再关闭 writer」在主核里有教科书级对应：WAL 的 checksum 与两阶段提交的 prepared 状态。** 部分写入不得提交，**PG 有明确协议，vald 依赖对象存储 writer 的 Close 语义**。

**「错误只走 pipe」在主核里有对照：`COPY` 的错误传播与事务回滚。** 局部失败不污染全局 context，**两者都追求失败隔离**。

**「失败清理 written 文件」在主核里有对照：`VACUUM FULL` 的临时文件清理与 `pg_locks`。** 重试前清理半成品，**是幂等恢复的前提**。

**「tar-slip 路径规范化」在主核里有对照：`search_path` 与文件权限校验。** 外部输入路径必须限制在允许范围，**是安全纪律**。

**对 agent 的启示极其重要**：**agent 导出长期状态（记忆库、向量快照）时必须校验源未变并保证失败不覆盖上次好版本**。**vald 的双 stat + 先取消再关闭是现成模板**；**但「一致点要可标识、可查询」**——PG 的 LSN 是现成参考。

对 agent 工程最直接的价值有五条。其一，**「源未变校验」**：长导出前后比对元数据。其二，**「失败不提交」**：部分对象不能覆盖好版本。其三，**「错误隔离」**：备份失败不拖垮守护进程。其四，**「失败清理」**：重试前删除半成品。其五，**「路径逃逸防护」**：规范化后校验目标范围。
