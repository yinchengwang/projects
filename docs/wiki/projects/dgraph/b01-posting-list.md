---
project: dgraph
feature: posting-list
title: Posting List 分层与倒排读取
page_type: feature
schema_version: 1
refs:
  - path: posting/list.go
    symbols: [NewList, Iterate, setMutationAfterCommit]
  - path: posting/mvcc.go
    symbols: [ReadPostingList, GetNew]
---
## 一句话职责

以 (谓词, 值/UID) 为键维护可追加的倒排列表，并在给定读时间戳下合并不可变基线与未提交/已提交增量。

## 机制是什么

Posting List 是 Dgraph 最小的存储单元。每个 UID 或值对应一条 `pb.PostingList`，内部由若干 `pb.Posting` 组成，记录 UID、值类型、facet 与操作位。`posting.List` 把数据分成两层：持久化的基线 `plist`，以及 `mutationMap`（`MutableLayer`）承载的增量。`MutableLayer` 用 `committedEntries` 按 commitTs 保存已提交版本，用 `currentEntries` 保存当前事务尚未提交的变更，并缓存 `committedUids`、`lastEntry`、`deleteAllMarker` 等加速结构。`clone` 只对已提交映射做引用复制，刻意丢弃当前事务的字段，让不同事务看到同一份已提交基线而互不污染。

`ReadPostingList` 从 Badger 的多版本迭代器构造 List。Badger 的 key 版本就是提交时间戳；迭代器从高版本往低版本走，遇到 `BitCompletePosting` 就反序列化整段基线并记下 `minTs`，遇到 `BitDeltaPosting` 则把增量挂进 `mutationMap` 并统计 `deltaCount`。若 key 带 `HasStartUid` 说明这是拆分后的分片，不能直接读，必须回到主 key；注释记录了历史上因分片被重复 rollup 而触发 uid-set Jepsen 测试的教训。`deltaCount` 超过 500 走高优先级批量 rollup，否则走低优先级，把“读时顺便整理”的策略显式化。

`pickPostings` 把两层数据按读时间戳合并：对每条 posting 计算 effective 时间戳——已提交且 commitTs ≤ readTs 用 commitTs；startTs == readTs 表示“这是我自己的变更”，也可见；其余视为 0 不可见。然后按 UID 升序、时间降序排序，保证同一 UID 的最新可见版本在前。`Iterate` 在读锁下遍历合并结果，注释特别提醒迭代必须便宜，否则会阻塞变更。

## 怎么实现的

写入侧，`setMutation` 在 `List` 的写锁里把 `currentEntries` 设为当前事务时间戳对应的 posting list，并更新 `maxTs`。提交侧，`setMutationAfterCommit` 给整个 posting list 及内部 posting 打上 commitTs；`refresh` 为真时先深拷贝 `committedEntries`，避免多个 List 共享 map 时被原地改写；然后更新 `committedUids`、`deleteAllMarker`、`length`，最后清空 `currentEntries/readTs/currentUids` 并重置 UID 预热状态。删除标记 `deleteAllMarker` 会让长度归零，语义是“整个谓词被删空”。

`NewList` 是已将基线/增量读入后的构造函数；`GetNew` 则是上层取 List 的统一入口，它把 Badger 迭代器与本地缓存合并。`MutableLayer` 的 `get(ts)` 明确区分：readTs 命中当前事务就返回 `currentEntries`，否则按 commitTs 从已提交映射取。`listLen(readTs)` 只用于粗略判断是否有数据，注释提醒不要在需要精确长度的地方使用它，精确长度由合并后的长度字段维护。

分片机制由 `shouldSplit` 与 `binSplit` 支持：当列表体积超阈值时按 UID 二分拆成多段，主 key 保存分段元信息。读取时 `ReadPostingList` 对分片 key 直接拒绝，强制从主 key 进入，避免同一分片被多次 rollup。整个设计把“版本可见性”压在 Posting List 内部，上层查询只需给出一个 readTs。

## 关键取舍

**源码事实：**

- `MutableLayer` 把已提交增量与当前事务增量分开，`clone` 只复制已提交部分。
- `ReadPostingList` 按 `BitCompletePosting`/`BitDeltaPosting` 区分基线与增量，并用 `deltaCount > 500` 选择高优先级 rollup。
- `pickPostings` 的可见性规则允许“startTs == readTs 的自己的变更”可见。
- 分片 key 被 `ReadPostingList` 明确拒绝，必须经主 key 读取。

**架构推论：**

- 读时合并 + 后台 rollup 把写放大从提交路径移走，代价是读路径要处理更多版本。
- “自己的写可见”是交互事务语义的必要条件，Dgraph 把它下沉到 posting 层，避免每个调用点重复判断。
- 以复制代替共享可变 map，降低并发 bug 密度，但增加提交时的分配成本。

**而有一处主核明显更强：** `engine/db/` 的 MVCC 实现（`src/txn/mvcc.c`）把版本链与可见性判定集中在事务层，并通过 `latch_lock/latch_unlock` 成对保护页；Dgraph 的可见性规则散落在 `posting/list.go` 的 `pickPostings`、`posting/mvcc.go` 的读取路径与 `posting/oracle.go` 的状态机三处，新增一种读语义要同时理解三份代码。主核“版本判定单点化”的做法对 agent 更友好。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `posting/list.go` | `NewList` | 构造带分层增量的 posting list |
| `posting/list.go` | `Iterate` | 读锁下遍历可见 posting |
| `posting/list.go` | `setMutationAfterCommit` | 提交后合并增量到已提交层 |
| `posting/mvcc.go` | `ReadPostingList` | 从 Badger 多版本读取并重建 List |
| `posting/mvcc.go` | `GetNew` | 上层取 List 的统一入口 |

## 参考

- [Dgraph 官方文档：Architecture 与 posting list](https://dgraph.io/docs/design/)
- [Dgraph 源码：posting list 实现](https://github.com/dgraph-io/dgraph/blob/master/posting/list.go)
- [Badger 文档：MVCC 与多版本读取](https://github.com/dgraph-io/badger/blob/master/docs.md)

## 与主核 / AI 的关系

`engine/db/` 把 MVCC 版本判定集中在 `src/txn/mvcc.c`，Dgraph 则把它与 posting 存储层、`oracle` 状态机耦合。主核的 `latch_lock/latch_unlock` 成对约束也让并发入口更可审计。

给 agent 的启示：

1. 版本可见性尽量单点实现，避免读路径、提交路径各写一套判断。
2. “自己的写可见”要在存储层显式支持，别留给每个调用点重复实现。
3. 用复制隔离事务间的可变状态，比共享 map 加锁更易推理。
4. 读时合并 + 后台整理是可用策略，但要给整理任务分优先级，别让它拖慢在线读。
5. 分片 key 的读取入口要收窄到一个主入口，防止历史性的重复处理 bug 复发。
