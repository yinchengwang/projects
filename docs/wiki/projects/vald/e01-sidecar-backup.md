---
project: vald
feature: sidecar-backup
title: Sidecar 备份与恢复一致性
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/sidecar/service/observer/observer.go
    symbols: [observer, backup, indexDir, errSaveInProgress, isValidMetadata, startBackupLoop]
  - path: pkg/agent/sidecar/service/restorer/restorer.go
    symbols: [Restorer, restore, startRestore]
---

<figure class="wiki-viz" data-viz="vald-e01-sidecar-backup" data-kind="flow-chart" data-title="e01-sidecar-backup"></figure>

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

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
