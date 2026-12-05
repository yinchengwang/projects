---
project: victoriametrics
feature: dedup
title: 去重区间与合并期去重
page_type: feature
schema_version: 1
refs:
  - path: lib/storage/dedup.go
    symbols: [globalDedupInterval, SetDedupInterval, DeduplicateSamples, deduplicateSamplesDuringMerge, needsDedup]
  - path: lib/storage/partition.go
    symbols: [isFinalDedupNeeded, getMinDedupInterval]
---
## 一句话职责

去重回答一个时序库绕不过去的问题：**同一条序列在同一秒内有多个值时，留哪一个？** VictoriaMetrics 的答案是「按可配置的时间区间折叠，区间内取最大值，同时间戳优先非 StaleNaN」。`lib/storage/dedup.go` 提供两个几乎同构的函数（查询期用 `DeduplicateSamples`、合并期用 `deduplicateSamplesDuringMerge`），`partition` 侧用 `isFinalDedupNeeded` 判定「这个分区里的 part 是不是还没按当前区间去重过」。它不负责判断哪些样本是重复的（那是时间戳逻辑），也不负责决定去重后写回哪里。

## 机制是什么

全局状态只有一个变量：`globalDedupInterval int64`，由 `SetDedupInterval(dedupInterval time.Duration)` 设置成毫秒，注释写明「De-duplication is disabled if `dedupInterval` is 0」以及「This function must be called before initializing the storage」。`GetDedupInterval()` 读回来，`isDedupEnabled()` 就是 `globalDedupInterval > 0`。

核心算法在 `DeduplicateSamples(srcTimestamps, srcValues []int64, dedupInterval int64)`。它的骨架是「按区间边界推进游标」：先 `tsNext := srcTimestamps[0] + dedupInterval - 1`，再 `tsNext -= tsNext % dedupInterval` 把游标对齐到区间末尾；遍历后续时间戳，`if ts <= tsNext { continue }` 即落在同一区间就跳过；否则取该位置的值作为区间代表，并在**同一时间戳有多个样本**时做选择：`for j > 0 && srcTimestamps[j-1] == tsPrev` 向前回溯，若 `decimal.IsStaleNaN(srcValues[j])` 继续（优先非 stale），若前一个是 stale 就换掉 `vPrev`，否则取 `srcValues[j] > vPrev` 的较大者。

这两条规则各有 issue 编号背书：注释「if multiple samples have the same timestamp, choose the maximum value, see .../issues/3333」与「always prefer a non-decimal.StaleNaN value, see .../issues/10196」。最后一段循环处理末尾的重复时间戳，逻辑与主循环末尾对称。

`needsDedup(timestamps, dedupInterval)` 是快速预判：`len < 2 || dedupInterval <= 0` 直接假；然后用同样的区间推进逻辑扫一遍，一旦发现某个时间戳落在已覆盖区间内就返回真。这让绝大多数「本来就无重复」的序列走零拷贝快路径——`DeduplicateSamples` 开头就是 `if !needsDedup(...) { return srcTimestamps, srcValues }`。

**与 prometheus 的对照**：prometheus 没有「去重区间」这个概念——它把重复样本当作**写入错误**（`ErrDuplicateSampleForTimestamp`，只有值完全相同的精确重复才被静默接受，注释承认这是为了 federation 场景）。VictoriaMetrics 反其道而行：重复是常态（多副本写入、HA 双写、聚合后回灌），所以在读路径与合并路径都主动折叠。

## 怎么实现的

`deduplicateSamplesDuringMerge` 与 `DeduplicateSamples` 结构几乎逐行对应，差别主要在类型：它操作的是 `[]int64` 而非 `[]float64`，并用 `decimal.IsStaleNaNInt64` 判断 stale（因为合并期的值已经过 decimal 定标成整数）。它的真正调用点在 `lib/storage/block.go` 里同名的方法 `Block.deduplicateSamplesDuringMerge()`：该方法先看 `isDedupEnabled()`，未启用直接返回；`len(srcTimestamps) < 2` 直接返回；再 `GetDedupInterval()` 取区间，最后调这个自由函数，并把 `len(srcTimestamps) - len(timestamps)` 累加进 `dedupsDuringMerge` 计数器。再往上是 `block_stream_writer.go` 的 `WriteExternalBlock`——它在 `MarshalData` 之前调 `b.deduplicateSamplesDuringMerge()`，也就是说**去重发生在合并写出每个块的时刻**，而不是先把整份数据写完再扫一遍。

触发侧在 `partition`：`isFinalDedupNeeded()` 读 `GetDedupInterval()`，再 `pws := pt.GetParts(nil, false)` 拿全部分区 part，`minDedupInterval := getMinDedupInterval(pws)`，最后 `return dedupInterval > minDedupInterval`——**判定标准是「当前配置的区间比这些 part 里记录的最小去重区间更宽」**，即「这些 part 还没按新配置重写过」。`getMinDedupInterval` 遍历取 `pws[i].p.ph.MinDedupInterval` 的最小值，空集合返回 0。这个值存在 `partHeader` 的 `MinDedupInterval` 字段里——`part_header.go` 的注释说它是「minimal dedup interval in milliseconds across all the blocks in the part」，`readMinDedupInterval` 还会从一个叫 `min_dedup_interval` 的文件里读，且注释承认「The minimum dedup interval may not exist for old parts」。

因此语义是：**去重区间是可以随配置变更而「升级重写」的**，而 `isFinalDedupNeeded` 就是「要不要为此再做一次最终合并」的廉价判定。`table` 侧还有 `finalDedupScheduleInterval = time.Hour` 与 `SetFinalDedupScheduleInterval`，说明这个检查是定时做的。

## 关键取舍

**源码事实：** `lib/storage/dedup.go` 的 `SetDedupInterval` 注释「De-duplication is disabled if `dedupInterval` is 0」与「This function must be called before initializing the storage」；`DeduplicateSamples` 与 `deduplicateSamplesDuringMerge` 同构，都先 `if !needsDedup(...) { return src, src }`，都按 `tsNext = ts + dedupInterval - 1; tsNext -= tsNext % dedupInterval` 推进，都在同时间戳时取最大值并优先非 `decimal.IsStaleNaN` 值，注释分别引用 issue 3333 与 10196。`needsDedup` 对 `len < 2 || dedupInterval <= 0` 直接返回假。`lib/storage/partition.go` 的 `isFinalDedupNeeded` 判定为 `dedupInterval > minDedupInterval`，`getMinDedupInterval` 取各 part 的 `ph.MinDedupInterval` 最小值，空集返回 0。

**架构推论：** 其一，**「去重是读时语义」而非「写时约束」**——先收下所有重复，再按配置折叠，因此改配置可以追溯影响历史数据。其二，**同一套算法写两遍**（float 版与定标整数版）是刻意避免在热路径上做类型转换。其三，**区间对齐用取模而不是累加**，让游标只要「落进任意区间」就稳定，避免浮点/边界漂移。其四，**`MinDedupInterval` 存在 part header 里**，让「这个 part 是按什么区间去重的」成为 part 的不可变属性，配置变更后可以精确找出需要重写的数据。其五，**优先非 StaleNaN** 说明 stale 标记不该赢得「最大值」比较——否则一个「序列已消失」的标记会覆盖真实值。

**而有一处主核明显更强：** 主核 `engine/db/` 的数据模型是**有主键的行**，重复插入直接违反唯一约束并报错，去重根本不需要成为机制。VictoriaMetrics 因为时序场景天然多副本、无主键，只能把「重复」变成一等公民并设计一套折叠规则。主核在「重复即错误」这个语义上更强、更简单，代价是它无法承接「多源写入同一条序列」这种时序常态。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lib/storage/dedup.go` | `globalDedupInterval` / `SetDedupInterval` | 全局去重区间配置 |
| `lib/storage/dedup.go` | `DeduplicateSamples` | 查询期去重（float 值） |
| `lib/storage/dedup.go` | `deduplicateSamplesDuringMerge` | 合并期去重（定标整数） |
| `lib/storage/dedup.go` | `needsDedup` | 零拷贝快路径的前置判定 |
| `lib/storage/partition.go` | `isFinalDedupNeeded` | 判定是否需要按新区间重写 |
| `lib/storage/partition.go` | `getMinDedupInterval` | 取 part 集合里最小的已去重区间 |

## 参考

- [VictoriaMetrics 去重文档](https://docs.victoriametrics.com/victoriametrics/single-server-victoriametrics/#deduplication)
- [VictoriaMetrics 源码：lib/storage/dedup.go](https://github.com/VictoriaMetrics/VictoriaMetrics/blob/master/lib/storage/dedup.go)
- [Prometheus 重复样本语义](https://prometheus.io/docs/prometheus/latest/faq/)

## 与主核 / AI 的关系

主核 `engine/db/` 的对应机制是**唯一约束与冲突处理**：重复主键直接失败，或者用 `ON CONFLICT` 显式指定策略。VictoriaMetrics 没有主键，于是把「冲突」摊到时间轴上，用区间折叠替代唯一性校验。主核的冲突处理是**事务性的、可回滚的**；VM 的折叠是**幂等的、随时可重做**的——这是两种完全不同的正确性模型。

**具体对照**：`globalDedupInterval` ≈ 主核的隔离级别设置，都是「全局语义旋钮」，但主核影响可见性、VM 影响数据形状；`needsDedup` 的快路径 ≈ 主核唯一索引的探测（先查索引再决定是否报错），都是「先廉价判断是否真的需要做重活」；`MinDedupInterval` 记在 `partHeader` ≈ 主核表上的 `reloptions`，都是「数据自带的处理参数」；`finalDedupScheduleInterval = time.Hour` ≈ 主核 autovacuum 的周期检查，都是「定期扫一遍看有没有该重写的对象」。**主核更强的一处**是冲突的可解释性：主核违反唯一约束会报出具体键值，VM 折叠掉样本时只有丢弃计数，无法回答「这条样本为什么不见了」。

对 agent 工程直接的启示有五条。其一，**「把重复当常态而非错误」**：多来源写入同一逻辑记录时，用「时间窗口 + 确定性选择规则」折叠，而不是拒绝。其二，**「选择规则要显式且可解释」**：取最大值、优先非 stale，这类规则必须写进注释并绑 issue。其三，**「区间对齐用取模」**：时间窗口的边界计算用 `x - x % w` 而非累加，避免漂移。其四，**「把处理参数记进产物」**：像 `MinDedupInterval` 那样让每份数据知道自己是按什么规则产出的，便于配置升级后精确重算。其五，**「破坏性折叠优先用快路径预判」**：`needsDedup` 让 99% 的正常序列零成本通过。
