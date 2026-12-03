---
project: dgraph
feature: raft-apply
title: Raft 提案、Apply 通道与 WAL
page_type: feature
schema_version: 1
refs:
  - path: worker/proposal.go
    symbols: [proposeAndWait]
  - path: worker/draft.go
    symbols: [applyCommitted, applyMutations]
  - path: raftwal/storage.go
    symbols: [InitEncrypted]
---
## 一句话职责

把变更封装成 Raft 提案，在组内达成多数派后由串行 apply 通道落到本地存储，并用 WAL/快照持久化 Raft 状态。

## 机制是什么

Dgraph 的 alpha 节点各自运行 Raft 组，zero 负责成员关系与 tablet 分配而不是直接写数据。`worker/proposal.go` 的 `node.proposeAndWait` 是提案入口：先检查 Raft 已初始化、context 未取消；对每条边调用 `checkTablet` 验证谓词确实由本组服务，对 schema 更新做 `checkSchema` 并禁用超时重试；然后生成一个唯一 key，把 key 与序列化的 `pb.Proposal` 拼成 `data`，通过 `n.Raft().Propose` 发出。提案 key 保持稳定，重试时用同一个 key，让各节点能识别重复工作并跳过。

提案进入 Raft 日志后，由 `worker/draft.go` 的 `processApplyCh` 从 apply 通道串行取出。它从每条 entry 的前 8 字节解出 key，反序列化 proposal，设置 index 并更新 startTs；用 `previous` map 记录已成功应用的 (key, size)，若相同 key 与 size 已处理过就跳过，避免重复 apply。真正分派由 `applyCommitted` 完成：变更走 `applyMutations`，KV 走 `populateKeyValues`，成员状态走 `groups().applyState`，谓词清理等待 checksum 匹配，Oracle delta 走 `commitOrAbort`，快照/外部快照状态另有分支。处理完调用 `n.Proposals.Done(key, perr)` 与 `n.Applied.Done(index)`，把等待提案的客户端唤醒并推进已应用索引。

`applyMutations` 覆盖各种 drop 操作与常规变更。drop 前先重置 Oracle 中对应命名空间的待决事务，避免提交提案继续写盘；drop all 还会重建初始 schema 与类型。常规变更里，schema/type 更新先取 `MaxAssigned`、检测待决事务，再运行 schema mutation；普通边则由调度器按 (subject, predicate) 串行化，注释强调因为 Raft 已提交日志是串行的，这里可以无锁派生 schema。

WAL 由 `raftwal/storage.go` 的 `InitEncrypted` 打开：`newMetaFile` 读元数据与快照，`openWal` 打开日志段；初始化时校验快照 index + 1 等于 WAL 首索引，并为异常关闭留下的索引区间补写删除记录。`DiskStorage` 实现 Raft 的 Storage 接口，把 HardState、快照与日志项持久化到磁盘。

## 怎么实现的

`proposeAndWait` 有两类重试：普通变更用内部重试，schema 变更设 `noTimeout = true` 走用户指定超时；提案通过 `conn.ProposalCtx` 注册到 `n.Proposals`，结果通过 errCh 回传。注释明确“提案 key 保持稳定”，所以每次重试的数据前 8 字节相同，各副本可据此去重。

`processApplyCh` 的串行性由注释“must be run serially”保证，这一设计让 `applyCommitted` 内部不必为大多数状态加锁。去重不仅比较 key，还比较 entry 大小，防止不同提案复用同一 key 时的误判。超过 30 秒的 apply 会打 warning；`pendingSize` 用原子减法跟踪待处理字节数。

`applyMutations` 对 drop 的检查顺序很讲究：先 `posting.Oracle().ResetTxns*`，再删数据，保证“任何东西都不会因后续 commit 提案写盘”。schema 更新后还会 `posting.ResetCache()`，因为索引重建会使缓存状态失效。这些细节说明 Dgraph 把“日志已提交”当作可以简化并发的原始凭证。

`InitEncrypted` 的初始化断言快照与 WAL 首索引严格衔接，异常关闭时补写删除项，属于典型的“用启动检查弥补崩溃窗口”做法。

## 关键取舍

**源码事实：**

- 提案 key 在重试间保持稳定，apply 端用 (key, size) 去重。
- `processApplyCh` 明确串行执行，`applyCommitted` 因此可少用锁。
- drop 前先重置 Oracle 待决事务，防止提交提案回写。
- WAL 初始化校验 snap.index + 1 == first，并为异常关闭补写删除区间。

**架构推论：**

- 以 Raft 日志串行性换取 apply 端简单并发模型，是典型的“用顺序换简单”。
- key 稳定 + 大小双检，让重试幂等且不误伤不同提案。
- 启动期自检把崩溃恢复的复杂度集中到一处，而不是散布在每次读取中。

**而有一处主核明显更强：** `engine/db/` 的 WAL 层（`src/wal/`）把日志记录格式、头部与恢复分成 `wal_hdr.c`、`recovery.c` 等文件，职责边界清晰；Dgraph 的 `worker/draft.go` 把提案去重、apply 分派、指标统计与状态推进都放在 `processApplyCh` 一个文件里，单文件超过两千行。让 agent 修改 apply 语义时，主核的文件级分层更容易限定改动范围。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `worker/proposal.go` | `proposeAndWait` | 提案构造、注册与等待 |
| `worker/draft.go` | `applyCommitted` | 按提案类型分派 apply |
| `worker/draft.go` | `applyMutations` | drop/schema/常规变更落地 |
| `raftwal/storage.go` | `InitEncrypted` | WAL 与快照初始化校验 |

## 参考

- [Dgraph 官方文档：Architecture](https://dgraph.io/docs/architecture/)
- [Dgraph 源码：Raft apply 通道](https://github.com/dgraph-io/dgraph/blob/master/worker/draft.go)
- [etcd Raft 文档：Storage 接口](https://pkg.go.dev/go.etcd.io/raft/v3#Storage)

## 与主核 / AI 的关系

`engine/db/` 把 WAL 和恢复拆成独立目录，apply 端靠分层门禁约束依赖方向；Dgraph 的 apply 逻辑集中在 `worker/draft.go`。主核的文件级边界更利于控制变更半径。

给 agent 的启示：

1. 用日志顺序换简单并发：串行 apply 让大量状态无需加锁。
2. 重试提案保持同一 key，消费端再做 (key, size) 双检去重。
3. 破坏性操作前先清理待决事务，避免“删完又被提交写回”。
4. 启动自检（快照/WAL 索引衔接）把崩溃恢复问题集中处理。
5. 对照主核 WAL 分层：日志格式、恢复与应用分文件，便于局部验证。
